# Meshtastic transmitter markers

Based on [@flynnr2's PR #162](https://github.com/KMX415/meshpoint/pull/162).

For both locally generated packets and native relays, byte 15 identifies the
most recent transmitter. Use the low byte of its node ID, substituting
`0xFF` when that byte is zero. This matches the firmware's
[NodeDB helper](https://github.com/meshtastic/firmware/blob/master/src/mesh/NodeDB.h)
and [Router](https://github.com/meshtastic/firmware/blob/master/src/mesh/Router.cpp).
The marker alone cannot uniquely identify a node or establish a hop count.

A native relay decrements the remaining hop count in byte 12 and replaces
byte 15. The maximum-size frame test checks that all other bits and bytes
survive, including the original source, destination, packet ID, next hop,
channel hash and encrypted payload. The traceroute test also checks that
the decoder preserves the return route.
