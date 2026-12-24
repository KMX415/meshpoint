# Direct NodeInfo exchange

On a native Meshtastic concentrator, an administrator can open a remote node's
details and choose **Request node info**, then select a configured channel and
hop limit. Meshpoint sends its configured NodeInfo to that node and requests a
reply. This does not change periodic NodeInfo broadcasts or Send Now.

A successful transmission leaves the exchange pending. Only a matching RF
NodeInfo response completes it; a routing ACK does not. The wait expires after
90 seconds. Remote firmware can suppress replies after a recent NodeInfo send,
so timeout does not prove that a node is offline. There are no automatic retries.

Requests are limited to one every five seconds globally and one per destination
per minute. Automatic directed replies have a one-minute per-source cooldown,
a shared five-second send limit, and bounded duplicate suppression. Existing
TX enablement and airtime limits still apply. Request status is process-local,
limited to 128 entries, retained for up to ten minutes, and lost on restart.

Public and private configured channel keys are supported. Missing or invalid
keys fail closed; there is no public-key fallback or broadcast fallback. Replies
use the key that actually decrypted the request. PKI-only exchanges, companion
backends, MQTT bridging and native-app TCP-server compatibility are not supported
by this API. This is directed RF, not a promise of single-hop delivery.

## Unmonitored messaging

On a native Meshtastic concentrator, go to **Configuration → Radio → NodeInfo
settings** and select **Mark this Meshpoint as unmonitored** if nobody regularly
checks its messages. Some apps hide the option to start a direct message.
Meshpoint still sends and receives messages, acknowledges packets and relays
according to its existing settings. The node's role stays the same.

The setting is off by default. Saving it alone leaves the broadcast timer
unchanged, including during startup or while broadcasts are paused. Other nodes
learn the status from the next NodeInfo broadcast, directed request or reply
they receive. With transmit enabled, use **Send Now** to announce it sooner.

The admin endpoint `PUT /api/config/nodeinfo` accepts a boolean `unmonitored`
when `GET /api/config` reports `nodeinfo.unmonitored_supported`. Existing
installations omit the optional Meshtastic `User.is_unmessagable` field until
configured. Turning the setting off sends explicit `false` to clear the flag.

## Authenticated API

Use the dashboard admin session cookie or an admin bearer token:

- `POST /api/messages/nodeinfo/{destination}?channel=0&hop_limit=3` sends one request.
  Destination is an eight-digit hexadecimal node ID, optionally prefixed with `!`.
  Self and broadcast destinations are rejected. Channel and hop limit are 0–7.
- The response contains `success`, `request_id`, `status`, and `error`.
  A successful send is normally `pending`; a fast reply may already have completed.
- `GET /api/messages/nodeinfo/status/{request_id}` returns `request_id`,
  `destination`, `status`, and `error`. Status is `pending`, `response_received`,
  `timeout`, or `transmission_failed`. Unknown/expired IDs return 404.
- Unavailable native TX returns `success: false`, `status: unsupported`; rate
  limits return `status: rate_limited`. Validation failures return `status: rejected`, `success: false`.
  Clients must check `success`, not just the HTTP status.

Response matching includes the RF source/destination, request ID, channel hash
and actual decryption key. Unrelated or expired responses do not replace stored
metadata for a local exchange. A newer observed announcement takes precedence
over a delayed response. NodeInfo has no authoritative metadata revision, so
this cannot establish global freshness of a remote name or public key.
