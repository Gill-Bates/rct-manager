<!-- Parent: ../AGENTS.md -->

# Weather and location providers

**Purpose:** Supply PV forecasts and provider-neutral location search results.

## Entry files

- `open_meteo.py`: Open-Meteo irradiance-to-PV forecast and preview adapter.
- `geocoding.py`: Photon/Open-Meteo location search and validated results.
- `models.py`: weather configuration and fixed provider metadata.
- `snapshot_cache.py`: bounded last-known-good solar snapshot cache.
- `timezone.py`: site-timezone handling.

## Boundaries

- Preserve fixed HTTPS origins, same-origin redirects and bounded HTTP/retry behavior.
- Keep provider units, preceding-interval semantics and horizon trimming explicit.
- Invalid or missing irradiance is not measured zero production.
- Retain timezone-aware quarter-hour alignment and site-local preview day boundaries.
- Validate location/country/timezone results and preserve last-good snapshots on fetch failure.

## Owning tests

Paths are repository-root-relative: `tests/test_weather.py`,
`tests/test_weather_geocoding.py`, `tests/test_weather_geocoding_photon.py`,
`tests/test_weather_preview_buckets.py`.
