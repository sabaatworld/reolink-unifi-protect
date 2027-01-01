"""Consistency checks for the native doorbell systemd templates.

The bridge advertises stream geometry/fps to Protect, the sub worker
re-encodes the camera's Fluent stream to CFR, and the fan-out publishes
the main profile. These must agree with each other and with the
camera's encoder settings (CGI GetEnc readback, 2026-12-12: Clear
2560x1920@20 4096 kbit/s GOP2, Fluent 640x480@15 384 kbit/s GOP4) —
a drift between --lo-fps and the worker rate (or a missing 1 s GOP)
reintroduces the Protect MSE stall this re-encode exists to fix.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE = REPO_ROOT / "deploy" / "native"


def _unit(name):
    return (NATIVE / name).read_text()


def _flag(unit_text, flag):
    m = re.search(rf"{re.escape(flag)}\s+(\S+)", unit_text)
    assert m, f"{flag} not found"
    return m.group(1).rstrip("\\")


def test_doorbell_hi_matches_camera_main():
    bridge = _unit("reolink-doorbell-bridge.service")
    assert _flag(bridge, "--hi-width") == "2560"
    assert _flag(bridge, "--hi-height") == "1920"
    assert _flag(bridge, "--hi-fps") == "20"
    assert _flag(bridge, "--hi-codec") == "h264"


def test_doorbell_lo_matches_camera_sub_and_worker():
    bridge = _unit("reolink-doorbell-bridge.service")
    worker = _unit("reolink-doorbell-worker-sub.service")
    assert _flag(bridge, "--lo-width") == "640"
    assert _flag(bridge, "--lo-height") == "480"
    assert _flag(bridge, "--lo-codec") == "h264"
    lo_fps = int(_flag(bridge, "--lo-fps"))
    assert lo_fps == 15
    # Worker re-encodes to CFR at the same rate with a 1 s GOP
    # (-g == -r) at the camera's configured bitrate.
    assert _flag(worker, "-r") == str(lo_fps)
    assert _flag(worker, "-g") == str(lo_fps)
    assert _flag(worker, "-b:v") == "384k"
    assert "-fps_mode cfr" in worker
    assert "-c:v libx264" in worker


def _env(unit_text, key):
    m = re.search(rf'Environment="{re.escape(key)}=([^"]+)"', unit_text)
    assert m, f"Environment {key} not found"
    return m.group(1)


def test_doorbell_fanout_publishes_main_at_camera_rate():
    fanout = _unit("reolink-doorbell-fanout.service")
    bridge = _unit("reolink-doorbell-bridge.service")
    relay = _unit("mediamtx.yml.example")
    assert _env(fanout, "PROFILE") == "main"
    assert _env(fanout, "AI_POST_FAST_MS") == "100"
    assert _env(fanout, "AI_POST_HEARTBEAT_MS") == "400"
    publish = _env(fanout, "PUBLISH_PATH")
    assert publish.endswith("/doorbell_main")
    # The bridge's first (hi) source is the fan-out's publish path, and
    # the relay exposes that path as publisher-fed.
    assert publish in bridge
    assert "doorbell_main:" in relay and "source: publisher" in relay
    # Sink port: fan-out posts where the bridge listens.
    sink_port = re.search(r"SINK_URL=http://127\.0\.0\.1:(\d+)/", fanout).group(1)
    assert _flag(bridge, "--ai-sink-port") == sink_port == "18099"


def test_e1_fanout_wiring_matches_worker_bridge_and_relay():
    fanout = _unit("reolink-e1-fanout.service")
    bridge = _unit("reolink-e1-bridge.service")
    worker_sub = _unit("reolink-e1-worker-sub.service")
    relay = _unit("mediamtx-e1.yml.example")
    assert _env(fanout, "PROFILE") == "sub"
    assert _env(fanout, "AI_POST_FAST_MS") == "100"
    assert _env(fanout, "AI_POST_HEARTBEAT_MS") == "400"
    publish = _env(fanout, "PUBLISH_PATH")
    assert publish.endswith("/e1_sub_raw")
    # Worker-sub transcodes from the fan-out's raw loopback path, the
    # relay exposes it publisher-fed, and the bridge listens on the
    # fan-out's sink port.
    assert publish in worker_sub
    assert "e1_sub_raw:" in relay and "source: publisher" in relay
    sink_port = re.search(r"SINK_URL=http://127\.0\.0\.1:(\d+)/", fanout).group(1)
    assert _flag(bridge, "--ai-sink-port") == sink_port == "18100"
    # E1 lo geometry/fps match the worker's CFR output.
    assert _flag(bridge, "--lo-width") == "640"
    assert _flag(bridge, "--lo-height") == "360"
    assert _flag(bridge, "--lo-fps") == "15"
    assert "-r 15" in worker_sub and "-g 15" in worker_sub


def test_boxes_only_rollback_units_have_no_publisher_path():
    for instance, port in (("doorbell", "18099"), ("e1", "18100")):
        unit = _unit(f"reolink-{instance}-boxes.service")
        assert "PUBLISH_PATH" not in unit
        assert f"SINK_URL=http://127.0.0.1:{port}/detections" in unit
        assert "fanout.mjs" in unit


def test_fanout_units_set_no_frame_rate():
    # The publisher stamps frames as they arrive; no unit declares a rate.
    for instance in ("doorbell", "e1"):
        for role in ("fanout", "boxes"):
            assert "VIDEO_FPS" not in _unit(f"reolink-{instance}-{role}.service")


def test_native_units_no_longer_pass_deprecated_movement_reports():
    for instance in ("doorbell", "e1"):
        assert "--ai-movement-reports" not in _unit(
            f"reolink-{instance}-bridge.service"
        )


@pytest.mark.parametrize("instance", ["doorbell", "e1"])
def test_bridge_units_send_opus_for_the_low_latency_viewer(instance):
    bridge = _unit(f"reolink-{instance}-bridge.service")

    command = bridge.split(" rtsp ", 1)[1]
    assert "--opus-audio" in command.split()


@pytest.mark.parametrize(
    "unit",
    [
        f"reolink-{instance}-worker-{profile}.service"
        for instance in ("e1", "doorbell")
        for profile in ("main", "sub")
    ],
)
def test_workers_do_not_let_ffmpeg_correct_timestamp_overflows(unit):
    # A stream whose first timestamp is just below zero is taken to sit at the
    # top of the 32-bit range: 13 h 14 min later ffmpeg subtracts 2^32 and the
    # video freezes there. The RTSP demuxer already counts in 64 bits.
    command = _unit(unit).split("ExecStart=")[1].splitlines()[0]

    assert "-correct_ts_overflow 0" in command.split(" -i ")[0]
