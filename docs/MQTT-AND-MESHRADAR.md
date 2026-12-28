# MQTT and Meshradar

Meshpoint can send data to Meshradar and to as many as two MQTT brokers.
Each destination has its own settings. For example, you can send eligible
LongFast broadcasts to the community broker and only sensor readings to
Home Assistant on your LAN. You can also run either MQTT connection alone.
For configuration syntax see [Configuration > Upstream](CONFIGURATION.md#upstream-cloud)
and [Configuration > MQTT](CONFIGURATION.md#mqtt-feed).

---

## Side-by-Side

| | Meshradar (`upstream`) | MQTT (`mqtt` and `mqtt_secondary`) |
|---|---|---|
| Default | **On** (after setup) | **Off** (opt-in) |
| Transport | WebSocket to `wss://api.meshradar.io` | MQTT/TCP to broker (default `mqtt.meshtastic.org:1883`) |
| Auth | API key from your Meshradar account | Separate broker credentials, community defaults on primary only |
| Dual protocol | Yes (Meshtastic + MeshCore) | Yes (Meshtastic protobuf, MeshCore JSON) |
| Packets sent | Eligible public LongFast packets and public MeshCore advertisements | Only packets on channels in `publish_channels` allowlist |
| Undecodable packets | Excluded | **Never sent** |
| Heartbeats | Device ID and timestamp every 9 minutes while connected | No |
| Where it appears | Meshradar map and packet history on a compatible server | meshmap.net, Liam Cottle, NHmesh, your HA dashboard |
| Remote commands | No | No |
| Cost to operator | Free for personal use | Free (public broker) or your own broker |

---

## Meshradar Cloud Uplink

New setups enable the uplink by default. Meshpoint uses a secure WebSocket
(`wss://api.meshradar.io` by default). Keep your API key private. If you
change the server host or port, supply the key for the new destination.
The server must support public radio uploads. A connection alone does
not confirm that packets have reached the map.

### What gets sent

Meshpoint registers with its device ID and sends a timestamped heartbeat
every nine minutes while connected. Registration omits the dashboard name
and saved coordinates. Heartbeats omit the node roster, statistics and logs.
The uplink does not accept remote commands.

- **Meshtastic.** Only the main concentrator receiver qualifies. Meshpoint
  checks the original radio frame against the default public LongFast key
  and channel hash. It can report broadcast positions, broadcast NodeInfo
  and text. **Text addressed to one node with the public LongFast key is
  eligible, too.** Anyone with the public key can read that text. Use a
  PKI direct message or private channel for private conversations.
- **MeshCore.** A USB serial companion can report a fresh, signed public
  advertisement received as an unscoped flood. Meshpoint sends the original
  receive record. Zero-hop and scoped advertisements, contact exports,
  contact messages and group messages are excluded.
- **Signal and location.** Uploads include the device ID, timestamp and
  original radio evidence, with last-hop signal readings when available.
  An eligible public position can appear at the precision broadcast over
  the air. A MeshCore advertisement without coordinates supplies no position.

### Privacy posture

Meshpoint excludes private channels, PKI messages, unknown or ambiguous
channel matches, MQTT traffic, additional receive networks and decoded-only
inputs from this uplink. Meshtastic serial and daemon sources and MeshCore
TCP connections cannot supply the required evidence. Adding a private
key for local decoding does not authorize uploads to Meshradar.

Public broadcasts can reach other gateways even when your own uplink
is disabled. Review **Configuration → GPS** before broadcasting a position.
MQTT has its own channel allowlist and location controls on each connection.

### Running offline (no Meshradar cloud)

Set `upstream.enabled: false` in `local.yaml` and restart Meshpoint.
Keep the API key in `upstream.auth_token` because the service still checks
activation at startup. Local capture, decoding, dashboard and storage
continue to work. Disable both MQTT connections separately if you want
to stop broker publishing as well.

---

## Community MQTT Gateway

### Two independent connections

Under **Configuration → MQTT**, configure and save each connection separately.
The existing `mqtt` block remains the primary connection. A new
`mqtt_secondary` block starts disabled, with no broker, credentials, channels
or selected outputs. It defaults to hiding location. Existing installations
keep their primary settings.

For example, to keep your existing community feed and add Home Assistant on
a private broker, add this block to `local.yaml` alongside `mqtt`. Replace
the hostname and configure any credentials required by your broker.

```yaml
mqtt_secondary:
  enabled: true
  broker: "broker.home.arpa"
  port: 8883
  tls_enabled: true
  publish_channels: ["LongFast", "MeshCore"]
  publish_packets: false
  homeassistant_discovery: true
  location_precision: "none"
```

With these settings the private broker gets Home Assistant discovery and
eligible sensor updates without a packet feed or chat messages. Choose
`approximate` or `exact` on that connection if you want GPS trackers.
Enable `publish_packets` to send the regular packet feed. The optional
`publish_json` mirror applies only to Meshtastic packets in that feed.
Only the primary connection can send native MapReports.

Each client reconnects independently. Meshpoint never subscribes to either
broker or redirects messages to the other during an outage. Keep Home
Assistant discovery on one connection per broker because its retained topics
are shared across topic roots. Meshpoint checks matching hostnames and ports.
If two addresses point to the same broker, choose one for discovery.

Changing a connection in the dashboard pauses its publisher after a successful
save. The other connection keeps running. Restart Meshpoint to apply the new
settings. When changing the host, port or TLS setting, re-enter or explicitly
clear any saved password. Review the channel list and location precision
before saving. Retained data on a previous broker needs separate cleanup.

### Privacy on each connection

Both the connection and its selected output must be enabled. Each connection
checks its own `publish_channels` list before sending packet or Home Assistant
data. The primary defaults to `LongFast` and `MeshCore`. The secondary starts
with an empty list. Add custom channels only to the intended destination.

Encrypted packets (those the Meshpoint could not decrypt) are **always**
blocked from MQTT regardless of channel configuration.

Only broadcasts are eligible. Meshtastic direct messages (PKI or legacy) and
MeshCore contact messages stay off MQTT even when their channel is allowlisted.
Packets with missing or unrecognized destinations are also blocked. These
restrictions apply to protobuf, JSON, and Home Assistant output without changing
local message history.
Blocked destinations are counted in runtime MQTT status and reported through a
rate-limited INFO log that does not include message text or node IDs.

Other Meshtastic nodes must explicitly allow MQTT forwarding. Meshpoint checks
the OK-to-MQTT bit on concentrator, USB and API input. A missing, invalid or
cleared consent bit blocks protobuf, JSON and Home Assistant output and
increments `blocked_opt_out_count`. A valid opt-in is preserved in the outgoing
protobuf. This applies even to private broker addresses because a local broker
can forward traffic elsewhere.

The configured local node is exempt from the sender check only. Broadcast,
channel and location safeguards still apply. MeshCore and Meshradar reporting
are unchanged.

Merlan1 contributed the consent check in [#199](https://github.com/KMX415/meshpoint/pull/199).
The all-broker policy follows [valolen's AXON implementation](https://github.com/valolen/meshpoint/blob/32172dbf07bc60a6f7089e0b22611666a8d49c56/src/relay/mqtt_publisher.py#L253-L256).

This two-gate approach is informed by active community discussion around
MQTT privacy in the Meshtastic firmware:
[firmware#5507 (explicit opt-in)](https://github.com/meshtastic/firmware/issues/5507),
[firmware#5404 (private channel leakage)](https://github.com/meshtastic/firmware/issues/5404),
[firmware#3549 (user-controlled publishing)](https://github.com/meshtastic/firmware/issues/3549).

### Minimum configuration

```yaml
mqtt:
  enabled: true
```

That's it. Broker, port, username, and password all default to the public
Meshtastic server (`mqtt.meshtastic.org:1883`, `meshdev` / `large4cats`).
Your Meshpoint appears on community maps with a unique gateway ID generated
from your node identity.

Select **Use TLS (mqtts)** on each broker that requires it. A port number
alone does not enable TLS. For a private certificate authority set
`tls_ca_cert` to its CA file path in that broker's YAML block.

### Verifying it is publishing

After restarting, open **Configuration → MQTT**. Each connection shows its
own status, publish count and connection drops. A publish count means the
local MQTT client accepted a packet or Home Assistant state. Check receipt
at your broker or subscriber separately. To inspect the service log, run

```bash
sudo journalctl -u meshpoint --since "5 min ago" | grep -i mqtt
```

You should see `MQTT publisher started as !XXXXXXXX` followed by
`MQTT pub rc=0 topic=...` lines as packets arrive. If you see nothing,
the most common cause is the missing `paho-mqtt` package after a
`git pull` that did not re-run `pip install`. See
[Common Errors > MQTT enabled but no traffic on the broker](COMMON-ERRORS.md#mqtt-enabled-but-no-traffic-on-the-broker-no-mqtt-lines-in-logs)
for the full diagnostic table.

### Publishing private channels (your own broker)

If you want to publish a private channel into your own MQTT broker
(typical: feed Home Assistant on your LAN), point the broker at your local
server and explicitly add the channel to the allowlist:

```yaml
mqtt:
  enabled: true
  broker: "192.168.1.100"        # your local broker
  username: ""
  password: ""
  publish_channels:
    - "LongFast"
    - "MyPrivateChannel"         # explicitly opted in
```

**Never add private channel names when publishing to a public broker.**

### Topic format

Published topics are built as:

```
<topic_root>/<region>/2/e/<channel_name>/<gateway_id>
```

The two parts you control are `mqtt.topic_root` (default `"msh"`) and
`mqtt.region` (default `"US"`). The Meshpoint concatenates them with
a slash, so a default install publishes to
`msh/US/2/e/LongFast/!XXXXXXXX`.

If your broker expects `msh/2/e/LongFast/!XXXXXXXX`, clear **Region segment**
under **Configuration → MQTT**, save and restart the service. In YAML, use
`region: ""` under `mqtt`. This leaves the radio region unchanged.

A common mistake when coming from the Meshtastic Android app is to
write the regional path into `topic_root` itself:

```yaml
mqtt:
  topic_root: "msh/US/FL"   # wrong: doubles the region
  region: "US"              # default
# Result: msh/US/FL/US/2/e/LongFast/!XXXXXXXX
```

The right form is to keep `topic_root` as `"msh"` and put any regional
segment in `mqtt.region`:

```yaml
mqtt:
  topic_root: "msh"
  region: "US/FL"           # state or sub-region in the right slot
# Result: msh/US/FL/2/e/LongFast/!XXXXXXXX
```

`mqtt.region` is intentionally independent of `radio.region` because
the regional MQTT prefix (e.g., `US/FL`, `EU_868/DE`) is a community
naming convention, not a regulatory band. A US Meshpoint can still
publish under `EU` if it serves an EU community broker, and vice versa.

### Location precision

Set `mqtt.location_precision` to choose how much GPS detail from captured
packets leaves the device via MQTT. The same policy applies to Meshtastic
protobuf, JSON, MeshCore JSON, and retained Home Assistant position state:

| Value | Behavior |
|---|---|
| `exact` | Full GPS coordinates (default) |
| `approximate` | Coordinates rounded to 2 decimal places (about 1.1 km latitude); altitude and other location detail removed |
| `none` | Location fields removed; position-only protobuf messages suppressed |

Incomplete or invalid coordinates are omitted. Local packets are preserved at
their original precision. With Home Assistant discovery enabled, when a new eligible position packet has hidden or
invalid coordinates, Meshpoint clears that node's retained Home Assistant
position topic, including when the JSON mirror is disabled.

Changing this setting does not erase historical data. Retained positions for
offline nodes or nodes no longer allowed by the channel policy require separate
cleanup on your broker, as does retained state after Home Assistant discovery
is disabled. Review only the affected `meshpoint/<node_id>/position`
topics; clearing unrelated retained topics can disrupt other applications.
Subscriber databases and archives must be handled separately.

The optional native MapReport below is a separate, explicit publication of this
Meshpoint's own configured position and uses `map_report_position_precision`.

MQTT location precision affects that broker only. Meshradar uses the
position in eligible public radio packets, which may have a different
precision or omit the location entirely.

### Official Meshtastic map

The normal MQTT gateway publishes packets captured from other nodes under
`/2/e/`. To publish the Meshpoint's own configured transmit identity on the
official Meshtastic map, explicitly enable native MapReport publishing:

```yaml
mqtt:
  enabled: true
  map_reporting_enabled: true
  map_report_interval_seconds: 3600
  map_report_position_precision: 14
```

This publishes a public, unencrypted `MAP_REPORT_APP` ServiceEnvelope to
`<topic_root>/<region>/2/map/`. The envelope uses `transmit.node_id` as both
the packet source and gateway ID. It is MQTT-only and does not consume LoRa
airtime.

Reports require configured `device.latitude`, `device.longitude`, and
`transmit.node_id`. The minimum interval is one hour. Position precision must
be between 12 and 15 bits; 12 shares the least precise position.

### Home Assistant

Enable Home Assistant discovery on your local connection to announce battery,
temperature and GPS entities as eligible packets arrive. The
[two-broker example](#two-independent-connections) shows how to send only
Home Assistant data to that broker. The Meshtastic JSON mirror is optional.

Sensors appear as `sensor.meshpoint_<node_id>_battery`,
`sensor.meshpoint_<node_id>_temperature`,
`device_tracker.meshpoint_<node_id>`.

For MeshCore, include `MeshCore` in that connection's `publish_channels`. A GPS tracker
updates when a companion advert matches one recent radio log with a complete
position for the same public key. Contact imports, key-only adverts and
ambiguous matches leave the tracker alone. The MQTT publish count includes
other packets and does not confirm that Home Assistant received a GPS update.

The MeshCore JSON stream and retained `meshpoint/<node_id>/position` topic
use the same location precision. Nested `adv_lat` and `adv_lon` follow that
setting too. MQTT includes selected advert metadata and omits raw frames
and saved contact routes even at exact precision. With discovery enabled,
the next matched advert with a hidden, invalid or explicitly unset position
clears that node's retained position. This does not erase history.

---

## Choosing One, Both, or Neither

| Goal | Configuration |
|---|---|
| Meshradar cloud only (default) | `upstream.enabled: true`, `mqtt.enabled: false` |
| Community MQTT only (no cloud) | `upstream.enabled: false`, `mqtt.enabled: true` |
| Both: cloud + community presence | `upstream.enabled: true`, `mqtt.enabled: true` |
| Fully offline / private | `upstream.enabled: false`, `mqtt.enabled: false`, `mqtt_secondary.enabled: false` |
| Cloud + private HA dashboard on your LAN | `upstream.enabled: true`, `mqtt.enabled: true`, `mqtt.broker: <your-local-broker>`, your private channels in `publish_channels` |

These examples assume the secondary connection is disabled unless you
configure it separately.

---

## See Also

- [Configuration > Upstream](CONFIGURATION.md#upstream-cloud)
- [Configuration > MQTT](CONFIGURATION.md#mqtt-feed)
- [Common Errors > MQTT](COMMON-ERRORS.md#mqtt)
- [Common Errors > Cloud (Meshradar)](COMMON-ERRORS.md#cloud-meshradar)
- [FAQ > Do I have to use the Meshradar cloud?](FAQ.md#do-i-have-to-use-the-meshradar-cloud)
