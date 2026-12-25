# Energy Manager

The Energy Manager turns one business decision ("charge to 80 % now") into a battery dispatch command.
The admin GUI page **Energy Manager** and the REST API share one control path. Around it sit read-only
inputs (spot prices, solar forecast, consumption history) and a **read-only charging plan preview**
that proposes when to charge from the grid.

![Energy Manager spot-market configuration and day-ahead price preview](assets/screenshot_02.png)

<div class="grid cards" markdown>

-   :material-chart-timeline-variant:{ .lg .middle } **Charging Plan**

    ---

    Read-only preview of when to charge from the grid, from prices, solar and consumption forecast.

    [:octicons-arrow-right-24: Charging Plan](energy/charging-plan.md)

-   :material-home-lightning-bolt:{ .lg .middle } **Consumption**

    ---

    15-minute measurement history, daily backfill from the inverter's logger, forecast learning.

    [:octicons-arrow-right-24: Consumption](energy/consumption.md)

-   :material-battery-lock:{ .lg .middle } **Battery Control**

    ---

    Off / Manual / External, write access, hardware verification gates, charge limits.

    [:octicons-arrow-right-24: Battery Control](energy/battery-control.md)

-   :material-clipboard-check-outline:{ .lg .middle } **Hardware Verification**

    ---

    What is verified on real hardware and what is not.

    [:octicons-arrow-right-24: Hardware Verification](reference/hardware-verification.md)

</div>

## What writes to the inverter, and what does not

| Component                                                      | Writes to the inverter? | Purpose                                                        |
| -------------------------------------------------------------- | ----------------------- | -------------------------------------------------------------- |
| Spot Market                                                    | No                      | Day-ahead prices for the dashboard and the plan                |
| Weather                                                        | No                      | Solar production forecast for the dashboard and the plan       |
| Consumption history and backfill                               | No (read-only queries)  | Household consumption record and forecast                      |
| **Charging plan**                                              | **No**                  | Read-only charging plan preview (Dry-Run); proposes a schedule |
| Automatic hardware verification                                | Yes, a short 0 W hold    | Checks each inverter once write access is on                   |
| Energy Manager actions (`charge`, `discharge`, `hold`, `auto`) | Yes, behind four gates  | Battery dispatch                                               |

```mermaid
flowchart LR
    subgraph IN["Read-only inputs"]
        SP[Spot prices]
        SOL[Solar forecast]
        CON[Consumption forecast]
        BAT[Battery state]
    end
    IN --> OPT[Pure optimizer]
    OPT --> PLAN[Read-only plan<br/>preview]
    OP[Operator or external app] --> EM[Energy Manager]
    EM --> GATES{{Safety gates}}
    GATES --> DISP[(Battery dispatch)]
    PLAN -.->|no connection| DISP
```

## Charging plan in short

The planner reads stored data only (spot prices, solar forecast, consumption forecast and the current
battery state). It places the grid energy needed to protect the reserve into the **latest permitted
slots**. It sends no command to the inverter.

| Input                | Source                                                                     |
| -------------------- | -------------------------------------------------------------------------- |
| Spot prices          | Energy-Charts, stored locally                                              |
| Solar forecast       | Open-Meteo, stored locally                                                 |
| Consumption forecast | Local 15-minute history, adaptive or median                                |
| Battery state        | Cached SoC, rated inventory estimate or Expert capacity, configured power limits |

Details, status codes and the preview API: [Charging Plan](energy/charging-plan.md).

!!! note "Usable battery capacity"
    The plan accepts a rated estimate from a complete, supported module inventory or an Expert
    override. Neither the module estimate nor live Ah readings prove present-day degraded capacity.
    Without either usable source it reports `battery_state_unavailable`. See
    [Usable battery capacity](energy/charging-plan.md#usable-battery-capacity).

## Consumption in short

The service keeps its own 15-minute `household_load_power` history (no additional inverter reads,
rolling 60 days). The inverter's daily load logger fills missed days with daily totals only; it never
becomes quarter-hour data and never trains the forecast. Details:
[Consumption](energy/consumption.md).

## Safety model

| Gate                         | Switch                                                                           |
| ---------------------------- | -------------------------------------------------------------------------------- |
| 1. **Write access**          | Inverters page, global; choosing a mode never turns it on                        |
| 2. **Operating mode**        | Off / Manual / External, per inverter                                            |
| 3. **Hardware verification** | Per device, checked automatically in the background; an Expert override remains available |
| 4. **Dispatch**              | Charge power clamped to the configured limit, commands expire after one hour     |

!!! warning "Battery control is off until you enable and verify it"
    A newly added inverter has no confirmed mode. Commands answer 409 `energy_manager_off` until an
    operator selects Manual or External in the GUI. With write access on, the automatic hardware
    verification can send a short 0 W hold to the inverter before any mode is selected. Flow and details: [Battery Control](energy/battery-control.md#safety-gates).

### Modes in short

| Mode     | Who may command                                                                   | Use                                |
| -------- | --------------------------------------------------------------------------------- | ---------------------------------- |
| Off      | Nobody; the inverter runs its Internal SoC strategy                               | Default and hand-back              |
| Manual   | The admin GUI (charge, keep idle, discharge)                                      | Operator control                   |
| External | The REST API with a read/write token (`POST /api/v1/devices/{id}/energy/command`) | Home automation or an external app |

Actions, error codes, restore behaviour and the GUI layers: [Battery Control](energy/battery-control.md).

## When forecasts are fetched

Spot prices and the solar forecast are fetched only while **at least one inverter is in Manual**.
External and Off do not fetch. There is no separate on/off switch: a saved configuration is used.
Stored data stays when fetching pauses.

## Spot Market

In **Energy Manager > Spot Market**, choose a bidding zone and save it. Nothing is fetched before a
zone is saved. Currency and unit are read-only; network fees are not added.

The preview shows the zone's prices for yesterday, today and tomorrow. The source reports EUR/MWh;
prices are shown as cents per kWh. Tomorrow's curve is published around 12:45 CET (SDAC auction), so
it is normally absent in the morning. A complete day has 96 quarter-hour intervals (92 or 100 on
daylight-saving days).

- Page views, previews and restarts show stored prices and never call the provider.
- Tomorrow's prices are fetched from 13:00 Europe/Berlin, only while they are missing. On first start
  today and yesterday are fetched too.
- A failed retrieval is retried with a growing delay (5 minutes up to 1 hour) and logged as a warning.
  While due data is missing, the preview and dashboard show a stale warning. A missing tomorrow counts
  as a failure only from one hour after 13:00. The retry delay remains capped during a long outage.
- Only the current three local days are kept. Inverter control is never affected.

The current price comes from the stored interval containing the current time, independently of
tomorrow's curve and its minimum/maximum summary. Unpublished tomorrow prices do not hide today's
current price.

!!! note "Raw market price"
    The displayed price is the day-ahead market (exchange) price only. It is **not** a complete
    household electricity price: it excludes network fees, taxes, levies and supplier margin.

## Weather and solar forecast

In **Energy Manager > Weather**, configure a solar production forecast from
[Open-Meteo](https://open-meteo.com/). It is a read-only input and never charges or discharges the
battery. A configuration with all forecast values is used; an incomplete one can be saved but makes
no forecast request.

Type a city or postal code into the location search and pick a result. The environment variable
`GEOCODING_PROVIDER` selects the search service (`photon` by default, `open_meteo` as legacy option).
The forecast itself always comes from Open-Meteo. The search request is sent by the server, not by
your browser. The site time zone is determined from the coordinates through Open-Meteo.

Describe your PV array so the forecast can turn irradiance into expected power:

| Field                 | Meaning                                                                                                             |
| --------------------- | ------------------------------------------------------------------------------------------------------------------- |
| **Location**          | Latitude and longitude; a descriptive name is optional.                                                             |
| **Peak power**        | PV nameplate DC power in kilowatt-peak (kWp), for example 10.0.                                                     |
| **Tilt**              | Module angle from horizontal: 0 degrees flat, 90 degrees vertical.                                                  |
| **Azimuth**           | Open-Meteo convention: 0 = south, -90 = east, +90 = west, +-180 = north.                                            |
| **Performance ratio** | A single factor in (0, 1] (default 0.85) for inverter, wiring, soiling and temperature losses.                      |

A missing, negative or mistyped provider value is reported as an error, never corrected.

The preview shows the production curve and energy for the next 24 hours. The same forecast feeds the
dashboard solar widget and the charging plan.

- The forecast for the latest three local days is refreshed once per local day. No history is kept.
- A failed retrieval is retried with a growing delay and logged; while data is missing, the preview
  and dashboard show a warning.
- Changing the saved configuration discards the previous forecast.

Spot Market and Weather previews refresh local data every minute while their tab and browser page
are visible. Each request is bounded to 15 seconds; leaving the tab cancels pending preview work.
Retries respect the API rate-limit cooldown and keep the last preview during a background refresh.
These preview polls never call the external providers.

!!! note "Attribution"
    The free Open-Meteo Open-Access endpoint needs no API key and is for non-commercial use under
    CC BY 4.0 ("Weather data by Open-Meteo.com"), with no availability guarantee. Location search
    attribution follows the active geocoder: Photon, "Location data from Photon (c) OpenStreetMap
    contributors" (ODbL); Open-Meteo geocoder, "Location data based on GeoNames via Open-Meteo". The
    Weather tab itself does not display these credits.

## Where to go next

| Topic                                                | Page                                                        |
| ---------------------------------------------------- | ----------------------------------------------------------- |
| Plan inputs, policy, replanning, preview API         | [Charging Plan](energy/charging-plan.md)                    |
| Measurement history, backfill, daily consumption API | [Consumption](energy/consumption.md)                        |
| Modes, actions, gates, restore, GUI                  | [Battery Control](energy/battery-control.md)                |
| REST routes                                          | [API endpoints](api/endpoints.md#energy-manager)            |
| Verified versus unverified hardware behaviour        | [Hardware Verification](reference/hardware-verification.md) |
| Forecast algorithm                                   | [Consumption Forecast](development/consumption-forecast.md) |
