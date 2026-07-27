#!/usr/bin/env python3
"""
Waggle edge app: bridges the HaLow camera network into the Sage data repository.

This is receive_images.py with the local `images/` sink replaced by pywaggle.
The MQTT/HaLow side is unchanged — the node still ACKs on camera/ack/<node_id>
so it can drop its SD-cached copy — but instead of accumulating JPEGs on the
Waggle node's disk, each image is handed to plugin.upload_file() and the
scene-FSM heartbeat is turned into published measurements.

upload_file() writes into the node's local upload spool; the Waggle uploader
daemon ships it to Beehive on its own schedule. So the ACK is sent *after*
upload_file() returns: at that point the image is durably queued on the node,
which is the earliest moment the ESP32 can safely delete its copy.

Env vars:
    BROKER_HOST   MQTT broker (default 43.154.113.203)
    BROKER_PORT   default 1883
    KEEP_LOCAL    "1" to also retain a copy under images/ (default off — node
                  disk is scarce and the uploader is the system of record)
"""

import os
import io
import re
import json
import time
import datetime
import tempfile

import paho.mqtt.client as mqtt
import piexif
from piexif import helper as exif_helper

from waggle.plugin import Plugin

BROKER_HOST = os.environ.get("BROKER_HOST", "43.154.113.203")
BROKER_PORT = int(os.environ.get("BROKER_PORT", "1883"))
KEEP_LOCAL = os.environ.get("KEEP_LOCAL", "0") == "1"
LOCAL_DIR = "images"

if KEEP_LOCAL:
    os.makedirs(LOCAL_DIR, exist_ok=True)

pending = {}    # node_id -> {"total": N, "bytes": B, "chunks": [...]}
node_meta = {}  # node_id -> last camera/meta payload


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------

def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def iso_to_ns(iso):
    """'2026-07-02T13:45:09Z' -> nanoseconds since epoch, or None if the string
    isn't a real timestamp (e.g. the literal 'unknown' a clock-unset node sends).
    Waggle timestamps are always ns, never seconds."""
    if not iso or not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", iso):
        return None
    dt = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() * 1_000_000_000)


def compact_capture_time(iso):
    digits = re.sub(r"\D", "", iso or "")
    if len(digits) < 14:
        return None
    return f"{digits[:8]}_{digits[8:14]}"


def humanize_iso(iso):
    if iso and re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", iso):
        return f"{iso[:10]} {iso[11:19]} UTC"
    return iso


# --------------------------------------------------------------------------
# JPEG validation + EXIF (unchanged from receive_images.py)
# --------------------------------------------------------------------------

def is_complete_jpeg(data, expected_bytes=None):
    if len(data) < 4:
        return False
    if data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
        return False
    if expected_bytes is not None and len(data) != expected_bytes:
        return False
    return True


def build_exif_bytes(node_id, capture_time, time_synced, received_at_str, complete, num_bytes):
    zeroth = {piexif.ImageIFD.ImageDescription: node_id.encode()}
    exif_ifd = {}
    if time_synced and capture_time:
        exif_dt = capture_time.replace("-", ":").rstrip("Z").replace("T", " ")
        zeroth[piexif.ImageIFD.DateTime] = exif_dt.encode()
        exif_ifd[piexif.ExifIFD.DateTimeOriginal] = exif_dt.encode()

    comment = json.dumps({
        "capture_time": humanize_iso(capture_time) if time_synced else None,
        "time_synced": time_synced,
        "received_at": received_at_str,
        "bytes": num_bytes,
        "complete": complete,
    })
    exif_ifd[piexif.ExifIFD.UserComment] = exif_helper.UserComment.dump(
        comment, encoding="unicode")

    return piexif.dump({"0th": zeroth, "Exif": exif_ifd})


# --------------------------------------------------------------------------
# upload path
# --------------------------------------------------------------------------

def handle_jpeg(plugin, client, node_id, data, note="", chunked=False, expected_bytes=None):
    complete = is_complete_jpeg(data, expected_bytes)
    received_at = utcnow()
    received_at_str = received_at.strftime("%Y-%m-%d %H:%M:%S UTC")

    meta = node_meta.pop(node_id, None)
    capture_time = meta.get("time") if meta else None
    time_synced = bool(meta.get("time_synced")) if meta else False

    # Beehive indexes by the measurement timestamp, so prefer the node's own
    # capture time when its clock was NTP-synced. Otherwise fall back to our
    # receive time and record in meta that the true capture time is unknown.
    ts_ns = iso_to_ns(capture_time) if time_synced else None
    if ts_ns is None:
        ts_ns = time.time_ns()

    prefix = compact_capture_time(capture_time) if time_synced else None
    if prefix is None:
        prefix = received_at.strftime("%Y%m%d_%H%M%S")
    unsynced = "_CLOCKUNSET" if (meta and not time_synced) else ""
    suffix = "" if complete else "_PARTIAL"
    filename = f"{prefix}_{node_id}{unsynced}{suffix}.jpg"

    exif_bytes = build_exif_bytes(node_id, capture_time, time_synced,
                                  received_at_str, complete, len(data))
    try:
        out_buf = io.BytesIO()
        piexif.insert(exif_bytes, data, out_buf)
        data_to_write = out_buf.getvalue()
    except Exception as e:
        print(f"[{node_id}] EXIF embed failed ({e}) — uploading raw bytes")
        data_to_write = data

    # Stage in a scratch dir. upload_file() consumes the file (moves it into the
    # node's upload spool) unless keep=True, so the scratch dir stays empty and
    # the plugin never grows the node's disk usage over a long deployment.
    scratch = tempfile.mkdtemp(prefix="halow-")
    path = os.path.join(scratch, filename)
    with open(path, "wb") as f:
        f.write(data_to_write)

    # Meta tags become queryable columns in the data API. Values must be strings.
    upload_meta = {
        "node_id": node_id,
        "camera": node_id,
        "complete": str(complete).lower(),
        "time_synced": str(time_synced).lower(),
        "transport": "chunked" if chunked else "single",
        "received_at": received_at_str,
    }

    plugin.upload_file(path, meta=upload_meta, timestamp=ts_ns, keep=KEEP_LOCAL)

    # Scalar companions so the image stream is searchable without pulling files.
    plugin.publish("halow.camera.image.bytes", len(data),
                   meta={"node_id": node_id}, timestamp=ts_ns)
    plugin.publish("halow.camera.image.complete", int(complete),
                   meta={"node_id": node_id}, timestamp=ts_ns)

    if KEEP_LOCAL:
        os.replace(path, os.path.join(LOCAL_DIR, filename))
    else:
        try:
            os.rmdir(scratch)
        except OSError:
            pass

    size_note = f"{len(data)/1024:.1f} KB"
    if expected_bytes is not None and len(data) != expected_bytes:
        size_note += f", expected {expected_bytes/1024:.1f} KB"
    when = (f"taken {humanize_iso(capture_time)}" if (meta and time_synced)
            else "capture time UNKNOWN (node clock not set)" if meta
            else "no capture metadata received")
    state = "Uploaded" if complete else "Uploaded INCOMPLETE"
    print(f"{state} {filename} ({size_note}) [node {node_id}, {when}]{note}", flush=True)

    # Only now is the image durably queued on the node — safe for the ESP32 to
    # drop its SD copy. Incomplete images are still ACKed ("0"): the source file
    # is already truncated, so a retry would reproduce the same bytes.
    client.publish(f"camera/ack/{node_id}", "1" if complete else "0")
    print(f"[{node_id}] ACK sent" + ("" if complete else " (incomplete — accepted, no retry)"),
          flush=True)


# --------------------------------------------------------------------------
# MQTT callbacks — plugin handle rides along in userdata
# --------------------------------------------------------------------------

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print("Connected to broker. Listening for images...", flush=True)
        client.subscribe("camera/meta/#")
        client.subscribe("camera/image/#")
        client.subscribe("camera/chunk/#")
        client.subscribe("camera/state/#")
    else:
        print(f"Connection failed, rc={rc}", flush=True)


def on_message(client, userdata, msg):
    plugin = userdata
    parts = msg.topic.split("/")
    if len(parts) < 2:
        return

    if parts[1] == "meta":
        node_id = parts[2] if len(parts) >= 3 else "unknown"
        try:
            info = json.loads(msg.payload)
        except ValueError:
            print(f"[{node_id}] bad meta payload — ignoring", flush=True)
            return
        node_meta[node_id] = info
        if info.get("time_synced"):
            print(f"[{node_id}] meta: taken {humanize_iso(info.get('time'))}", flush=True)
        else:
            print(f"[{node_id}] meta: capture time unknown (node clock not set)", flush=True)
        return

    if parts[1] == "state":
        node_id = parts[2] if len(parts) >= 3 else "unknown"
        try:
            hb = json.loads(msg.payload)
        except ValueError:
            print(f"[{node_id}] bad state payload — ignoring", flush=True)
            return
        ts_ns = iso_to_ns(hb.get("ts")) if hb.get("time_synced") else None
        if ts_ns is None:
            ts_ns = time.time_ns()
        m = {"node_id": node_id}
        # The FSM heartbeat is a natural timeseries — publish it so the scene
        # score and cadence are plottable in the portal next to the images.
        if hb.get("score") is not None:
            plugin.publish("halow.camera.scene.score", float(hb["score"]),
                           meta=m, timestamp=ts_ns)
        if hb.get("state") is not None:
            plugin.publish("halow.camera.scene.state", str(hb["state"]),
                           meta=m, timestamp=ts_ns)
        if hb.get("next_sleep_s") is not None:
            plugin.publish("halow.camera.sleep.seconds", int(hb["next_sleep_s"]),
                           meta=m, timestamp=ts_ns)
        if hb.get("resolution") is not None:
            plugin.publish("halow.camera.resolution", str(hb["resolution"]),
                           meta=m, timestamp=ts_ns)
        plugin.publish("halow.camera.override.active",
                       int(bool(hb.get("override_active"))), meta=m, timestamp=ts_ns)
        print(f"[{node_id}] state={hb.get('state')} score={hb.get('score')} "
              f"res={hb.get('resolution')} next_sleep={hb.get('next_sleep_s')}s", flush=True)
        return

    if parts[1] == "image":
        node_id = parts[2] if len(parts) >= 3 else "unknown"
        handle_jpeg(plugin, client, node_id, bytes(msg.payload))
        return

    if parts[1] == "chunk" and len(parts) >= 4:
        node_id, kind = parts[2], parts[3]
        if kind == "meta":
            try:
                info = json.loads(msg.payload)
            except ValueError:
                print(f"[{node_id}] bad chunk meta — ignoring", flush=True)
                return
            n = info["chunks"]
            pending[node_id] = {"total": n, "bytes": info.get("total"),
                                "chunks": [None] * n}
            print(f"[{node_id}] chunked transfer: {n} chunks, {info['total']} bytes",
                  flush=True)
        elif kind.isdigit():
            idx = int(kind)
            if node_id not in pending:
                print(f"[{node_id}] chunk {idx} arrived before meta — ignoring", flush=True)
                return
            st = pending[node_id]
            if idx >= st["total"]:
                return
            st["chunks"][idx] = bytes(msg.payload)
            received = sum(1 for c in st["chunks"] if c is not None)
            print(f"[{node_id}] chunk {idx + 1}/{st['total']} received", flush=True)
            if received == st["total"]:
                st = pending.pop(node_id)
                handle_jpeg(plugin, client, node_id, b"".join(st["chunks"]),
                            " [chunked/QXGA]", chunked=True,
                            expected_bytes=st.get("bytes"))


def main():
    with Plugin() as plugin:
        client = mqtt.Client(userdata=plugin)
        client.on_connect = on_connect
        client.on_message = on_message
        while True:
            try:
                client.connect(BROKER_HOST, BROKER_PORT, keepalive=60)
                client.loop_forever()
            except Exception as e:
                # A plugin is long-lived and restarted by k3s on exit; reconnect
                # in-process so a broker blip doesn't churn the pod.
                print(f"broker connection lost ({e}) — retrying in 10s", flush=True)
                time.sleep(10)


if __name__ == "__main__":
    main()
