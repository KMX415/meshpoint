# Additional gateway regions (#173)

Adds MY_919 (Malaysia), JP (Japan), TW (Taiwan), and TH (Thailand) to setup
and gateway radio settings. The MY_919 request came from fachos in #91 / #173;
Japan, Taiwan and Thailand were added to the agreed scope. Existing
US, EU_868, ANZ, IN, KR and SG_923 behavior is unchanged.

| Region | Band MHz | LongFast default MHz |
| --- | --- | --- |
| MY_919 | 919-924 | 922.875 |
| JP | 920.5-923.5 | 923.375 |
| TW | 920-925 | 923.875 |
| TH | 920-925 | 923.875 |

Reference: [Meshtastic region and slot definitions](https://github.com/meshtastic/firmware/blob/65961e2cd524f1746e855357c1991a9d3f639892/src/mesh/RadioInterface.cpp).

Use the peer's actual frequency and modem settings. Selecting MediumFast does
not rename the primary channel or retune an explicit frequency. Malaysia
MediumFast with primary channel name MediumFast and 250 kHz bandwidth resolves
to 921.125 MHz (slot 9). Select MY_919, MediumFast and that frequency or slot
in the dashboard. A different channel name can select a different auto slot.

In YAML, radio.frequency_mhz wins. Otherwise radio.slot selects a 1-based
slot; zero or absent derives a slot from meshtastic.primary_channel_name
(default LongFast). These additions require 125/250/500 kHz gateway bandwidth
and the entire channel inside the band. SX1302 plans support SF7-SF12 with
at most two nearby 125 kHz receivers; out-of-band receivers are disabled.
This does not incorporate #164's mapping work.

Software coverage does not establish hardware or regulatory approval. Use
an RF front end and antenna suitable for the band. No power-table changes,
transmit enablement or new duty-cycle overrides are included. Native TX rejects
configured power above the pinned Meshtastic ceilings: JP 13 dBm, the other
three 27 dBm. Reduce power before enabling TX in Japan; existing settings are
not silently clamped. Actual EIRP still depends on antenna gain and calibration. The existing
conservative 1% software duty limit is explicitly retained for these regions. Check local power, airtime and
access requirements before transmitting. SX1301 and MeshCore regions remain
separate.

## Validation

On one RAK V2 / SX1302 test gateway, all 12 receive-only startup cases
completed: each new region at 125, 250 and 500 kHz. The runner exercised
receive polling for three seconds per case and never called transmit.
Original configuration and code were unchanged; the normal service and
HTTP dashboard were verified restored afterward.

This establishes HAL startup compatibility on that unit, not packet reception,
TX delivery, power calibration, multi-SF reliability, endurance or coverage
across different board variants. Controlled RF packet testing remains pending.
Software tests cover slot edges, frequency overrides, API rejection before
mutation, native TX power guards and unchanged legacy-region behavior.

Existing installations are not migrated or retuned. Broader table
consolidation and the EU slot investigation remain deferred.
