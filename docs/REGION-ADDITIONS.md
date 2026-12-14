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
and the entire channel inside the band. The SX1302 service channel supports SF7-SF12.

In legacy mode, these four regions use up to two nearby 125 kHz listeners.
The planner disables any listener that extends outside the band. In explicit
mode, the [additional receive planner](ADDITIONAL-RECEIVE.md) from #164
(merged into `feat/v0.8.1` via #189) replaces those listeners with up to
eight configured 125 kHz networks. Each must fit the regional band, and the
enabled frequencies must fit the available RF chains. These listeners are
receive-only and cannot trigger replies or relays on the main channel.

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

### Live packet checks

- On the [earlier candidate](https://github.com/KMX415/meshpoint/issues/173#issuecomment-7269036093),
  MY_919 LongFast delivered 2/2 packets in each direction. Public MediumFast
  delivered 9/20 across the normal service and isolated tests.
- On candidate `52f93274`, the USB receiver decoded 4/4 MediumFast packets
  on MY_919 slot 9 and 2/4 on US slot 77. RC delivered 8/8 on US slot 77
  across the two comparison runs. Both slots use 921.125 MHz.
- The [larger comparison](https://github.com/KMX415/meshpoint/pull/213)
  used **US slot 77 on both builds** with synthetic private-channel traffic.
  The USB receiver decoded 30/32 packets from `52f93274` and 28/32 from RC
  `4b9218a6`. All six misses occurred consecutively across a build change.
  Both devices' original settings were verified after testing.

One gateway and one USB receiver without independent RF capture cannot
establish where packets were lost. JP, TW and TH have startup checks only
on hardware. Power calibration, multi-SF reliability, endurance and other
board variants remain unverified.

Software tests cover slot edges, frequency overrides, API rejection before
mutation, native TX power guards and unchanged legacy-region behavior.

Existing installations are not migrated or retuned. Broader table
consolidation and the EU slot investigation remain deferred.
