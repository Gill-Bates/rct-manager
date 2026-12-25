# Protocol Specification

The gateway implements the RCT Power Serial Communication Protocol (document
version 1.14) over TCP port 8899. The vendor document is the normative source for
frame layout, CRC, escaping, data types and the object registry.

[Download the specification (PDF)](6707-RCT-Power-Serial-Communication-Protocol.pdf){ .md-button }

Which protocol assumptions are verified on hardware: [Hardware Verification](hardware-verification.md).
Connection level analysis: [Transport Diagnostics](transport-diagnostics.md).

## Protocol catalog

The shipped object registry holds 894 of the 895 IDs from the protocol PDF v1.14 (all but
`wifi_password`). The registry, frame parser and codecs are supplied by the pinned
`gillbates-rct-protocol` package. The write policy describes 848 scalar objects; write approvals are
managed in the GUI. `net_slave_data` is a structured diagnostic read. The write reference
[rctpower_writesupport at 4a0d2e9](https://github.com/do-gooder/rctpower_writesupport/blob/4a0d2e9296b8d45abfaa1dfe437e6a7945b2b619/rct.py)
informed the ten supported parameters and the one-byte encoding of the 15 enum objects.

Logger history objects are read-only query resources, not scalar metrics, write targets or actions.
Daily history decoding uses the pinned `gillbates-rct-history` package; the gateway retains the
device-specific local-wall-clock query encoding described in
[Consumption History](../energy/consumption.md#logger-semantics-hardware-observations).

## Value semantics

- Subnormal `t_float` readings preserve their IEEE 754 value and sign in the decoder.
- Battery power, voltage and current are separate device variables; the power need not equal voltage
  times current.
- Grid feed-in energies are passed through as the device sends them; the protocol defines no sign.

!!! note
    The PDF is a third-party document provided for reference. All rights remain
    with the vendor.
