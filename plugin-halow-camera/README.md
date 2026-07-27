# plugin-halow-camera

Waggle edge app that bridges a network of ESP32-S3 HaLow (802.11ah) camera nodes
into the Sage data repository.

The camera nodes publish JPEGs and scene-FSM telemetry over Wi-Fi HaLow to an
MQTT broker. This plugin subscribes to that broker, reassembles chunked images,
embeds EXIF metadata, and hands each image to `plugin.upload_file()` instead of
writing to local disk. The scene-FSM heartbeat becomes published measurements.

Derived from `base_station/recieve_images.py`, with the local `images/` sink
replaced by pywaggle.

## MQTT contract

This is fixed by the deployed ESP32 firmware. Do not change topic names, payload
schemas, or ACK semantics.

```
camera/meta/NODEID          JSON: node id, ISO8601 capture time, time_synced bool
camera/image/NODEID         raw JPEG bytes (single-message, all res except QXGA)
camera/chunk/NODEID/meta    JSON: {"chunks": N, "total": BYTES}
camera/chunk/NODEID/0..N-1  raw chunk bytes
camera/state/NODEID         JSON: scene-FSM heartbeat
camera/ack/NODEID           we publish "1" (complete) or "0" (incomplete)
camera/config_ack/NODEID    node confirms an applied config
```

### ACK ordering is load-bearing

The ACK is published **after** `upload_file()` returns. `upload_file()` moves the
image into the node's local upload spool, and that is the earliest moment the
image is durably queued — so it is the earliest moment the ESP32 can safely
delete its SD-cached copy. ACKing before the upload risks losing an image.

Truncated images are ACKed with `"0"` on purpose and uploaded with a `_PARTIAL`
marker. The source file on the SD card is already truncated, so a retry would
reproduce the same bytes; the `"0"` just records that it was incomplete.

## Published measurements

| name | type | notes |
|---|---|---|
| `upload` | file | the JPEG, with `meta.filename` |
| `halow.camera.image.bytes` | int | wire byte count |
| `halow.camera.image.complete` | int | 1 / 0 |
| `halow.camera.scene.score` | float | from the FSM heartbeat |
| `halow.camera.scene.state` | str | |
| `halow.camera.sleep.seconds` | int | |
| `halow.camera.resolution` | str | |
| `halow.camera.override.active` | int | |

## Timestamps

Measurements are timestamped in **nanoseconds**. When a node reports
`time_synced=true`, the node's own capture time from `camera/meta` is used, not
the receive time — so Beehive indexes images at the moment they were taken.

This has a practical consequence when querying: an image captured five hours ago
but received now will *not* appear in a "last hour" query. Widen the window.

When a node's clock was never NTP-synced, the receive time is used instead, the
filename gets a `_CLOCKUNSET` marker, and `meta.time_synced` is `"false"`.

## Environment variables

| var | default | meaning |
|---|---|---|
| `BROKER_HOST` | `43.154.113.203` | MQTT broker |
| `BROKER_PORT` | `1883` | |
| `KEEP_LOCAL` | `0` | `"1"` also retains a copy under `images/`. **Debugging only** — node disk is scarce and the uploader is the system of record. |

## Build and run on a node

```
sudo pluginctl build .
sudo pluginctl run --name halow-bridge 10.31.81.1:5000/local/plugin-halow-camera
sudo pluginctl logs -f halow-bridge
```

`pluginctl run` attaches to the log stream and does not return; background it if
you need the shell back.

## Local dry run

pywaggle is not installed on node hosts — it ships inside plugin images. For a
no-container run, install the requirements first. On Ubuntu 24.04 a bare
`pip3 install` is blocked by PEP 668, so use a venv:

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
PYWAGGLE_LOG_DIR=test-run .venv/bin/python main.py
```

Uploads are then captured under `test-run/uploads/` and measurements appended to
`test-run/data.ndjson` instead of requiring a configured Beehive.

Note: in log-directory mode pywaggle renders whole-second timestamps as
`...T12:34:56000` (no decimal separator). That is a cosmetic quirk of
`isoformat_time_ns()` in the run-log writer, not a bad timestamp — the integer
sent on the real publish path is correct.

## Verifying data reached Beehive

An upload in the plugin log only proves it was queued into the node's local
spool at `/media/plugin-data/uploads/Pluginctl/halow-bridge/latest`. The
`wes-upload-agent` daemon ships it separately. Confirm files drain out of that
directory rather than accumulating, then query:

```
curl -s -H 'Content-Type: application/json' https://data.sagecontinuum.org/api/v1/query \
  -d '{"start":"-8h","filter":{"vsn":"H03D","name":"upload"}}'
```

## Notes

- Base image is `waggle/plugin-base:1.1.1-base`, deliberately not the `-ml` or
  CUDA variant. This app moves bytes and touches no GPU; the ML base unpacks to
  roughly 25 GB and causes pods to stick in `Pending` on disk-constrained nodes.
  The built image is ~950 MB.
- `paho-mqtt` is pinned `<2.0` — the callbacks use the v1 signature
  `on_connect(client, userdata, flags, rc)`, which paho-mqtt 2.x changed.
- Scene scoring happens on the ESP32. This app is a bridge; it adds no model,
  inference, or GPU dependency.
