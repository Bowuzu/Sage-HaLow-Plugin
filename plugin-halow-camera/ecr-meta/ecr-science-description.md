# HaLow Camera Bridge

Ingests JPEGs and scene-FSM telemetry from a network of ESP32-S3 HaLow
(802.11ah) camera nodes over MQTT and publishes them to the Sage data
repository.

The camera nodes run an on-device scene finite-state machine that scores each
frame and adapts its capture cadence and resolution. Images are transmitted over
a HaLow (sub-GHz, long-range, low-bandwidth) link to a router, then to an MQTT
broker. Large frames (QXGA) arrive chunked and are reassembled here.

This plugin performs no inference. Scene scoring happens on the ESP32; this app
is a transport bridge that makes the imagery and telemetry queryable in Beehive.
