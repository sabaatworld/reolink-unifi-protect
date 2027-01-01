"""The supervised AI box fan-out: how the proxy drives it (no Node needed)."""

import argparse
import asyncio
import logging
import re
from pathlib import Path

import pytest

from unifi.cams.rtsp import RTSPCam


def make_cam(**over):
    c = RTSPCam.__new__(RTSPCam)
    args = dict(
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
        ai_sink_port=8099,
        ai_fanout=True,
        ai_fanout_profile="main",
    )
    args.update(over)
    c.args = argparse.Namespace(**args)
    c.logger = logging.getLogger("test")
    c._ai_active = None
    c._motion_event_ts = None
    c._motion_event_id = 0
    c._smart_snapshots = []
    c._smart_snapshot_files = {}
    return c


def test_fanout_env_points_the_fanout_at_loopback_without_publishing():
    env = make_cam()._fanout_env()
    assert env["CAM_IP"] == "cam" and env["CAM_USER"] == "u" and env["CAM_PASS"] == "p"
    assert env["PROFILE"] == "main"
    assert env["SINK_URL"] == "http://127.0.0.1:8099/detections"
    # Boxes-only supervised mode: no publisher path, no legacy knobs.
    for stale in ("PUBLISH_PATH", "STATE_URL", "POST_INTERVAL_MS"):
        assert stale not in env


def test_only_the_meaningful_fanout_lines_are_logged_at_info(caplog):
    c = make_cam()
    with caplog.at_level(logging.DEBUG, logger="test"):
        c._log_fanout_line(
            "fanout: baichuan login OK; profile=sub mode=boxes-only publish=-"
        )
        c._log_fanout_line("[SocketPool] Socket connected")
        c._log_fanout_line("fanout session ended: boom")
    levels = {r.getMessage(): r.levelno for r in caplog.records}
    assert (
        levels[
            "AI fanout: fanout: baichuan login OK; profile=sub mode=boxes-only publish=-"
        ]
        == logging.INFO
    )
    assert levels["AI fanout: [SocketPool] Socket connected"] == logging.DEBUG
    assert levels["AI fanout: fanout session ended: boom"] == logging.INFO


def test_real_boxes_replace_the_centred_placeholder_crop(tmp_path):
    c = make_cam()
    placeholder = c.synthetic_tracker_id()  # (0 + 1) * 100
    crop = Path(tmp_path, f"detect_{c._motion_event_id}_{placeholder}.jpg")
    crop.write_bytes(b"x")
    c._smart_snapshot_files[crop.name] = crop
    c._smart_snapshots = [
        {"trackerID": placeholder, "smartDetectSnapshot": crop.name},
        {"trackerID": 3, "smartDetectSnapshot": "detect_3.jpg"},
    ]
    c._drop_placeholder_crop()
    assert [e["trackerID"] for e in c._smart_snapshots] == [3]
    assert crop.name not in c._smart_snapshot_files and not crop.exists()


def test_dropping_a_placeholder_that_is_not_there_is_a_no_op():
    c = make_cam()
    c._smart_snapshots = [{"trackerID": 3, "smartDetectSnapshot": "detect_3.jpg"}]
    c._drop_placeholder_crop()
    assert len(c._smart_snapshots) == 1


@pytest.mark.parametrize("flag", [True, False])
def test_flag_defaults_parse(flag):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser.add_subparsers().add_parser("rtsp"))
    ns = parser.parse_args(
        ["rtsp", "-s", "rtsp://x"] + (["--ai-fanout"] if flag else [])
    )
    assert ns.ai_fanout is flag
    assert ns.ai_fanout_profile == "main"
    assert ns.ai_fanout_path == "/opt/ai-fanout/fanout.mjs"


class _Stdout:
    def __init__(self, lines):
        self.lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.lines:
            return self.lines.pop(0)
        await asyncio.sleep(3600)  # the fan-out stays up


class _Proc:
    pid = 42

    def __init__(self, lines):
        self.stdout = _Stdout(lines)
        self.terminated = False
        self.killed = False
        self.returncode = None

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        return self.returncode if self.returncode is not None else 0


def test_cancelling_the_supervisor_terminates_the_node_process(monkeypatch):
    # A demoted or stopping pod must not leave a stream open on the camera.
    procs = []

    async def fake_exec(*argv, **kw):
        assert argv[0] == "node" and argv[1].endswith("fanout.mjs")
        assert kw["env"]["PROFILE"] == "main"
        procs.append(_Proc([b"baichuan login OK\n"]))
        return procs[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    c = make_cam(ai_fanout_path="/opt/ai-fanout/fanout.mjs")

    async def scenario():
        task = asyncio.create_task(c._supervise_fanout())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(procs) == 1 and procs[0].terminated


def test_a_missing_node_binary_never_raises_out_of_the_supervisor(monkeypatch):
    async def fake_exec(*a, **kw):
        raise FileNotFoundError("node")

    async def no_sleep(_):
        raise asyncio.CancelledError  # stop after the first failed start

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    c = make_cam(ai_fanout_path="/nope")

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await c._supervise_fanout()

    asyncio.run(scenario())


def _watchdog_cam(monkeypatch):
    procs = []

    async def fake_exec(*argv, **kw):
        procs.append(_Proc([b"baichuan login OK\n"]))
        return procs[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    c = make_cam(ai_fanout_path="/opt/x/fanout.mjs")
    c._fanout_watchdog_interval_s = 0.05
    c._fanout_wedge_timeout_s = 0.2
    return c, procs


def test_wedged_fanout_is_terminated_and_restarted(monkeypatch):
    # Always-on helper alive but reporting nothing (frozen): the
    # supervisor must terminate it and spawn a replacement. Long
    # sleeps (restart backoff) are capped so the respawn is observed
    # inside the test window; short watchdog sleeps pass through.
    c, procs = _watchdog_cam(monkeypatch)
    real_sleep = asyncio.sleep

    async def capped(seconds):
        await real_sleep(min(seconds, 0.05))

    monkeypatch.setattr(asyncio, "sleep", capped)

    async def scenario():
        task = asyncio.create_task(c._supervise_fanout())
        await real_sleep(0.8)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert len(procs) >= 2
    assert procs[0].terminated


def test_healthy_fanout_is_not_terminated(monkeypatch):
    # Sink reports keep arriving: never wedged.
    c, procs = _watchdog_cam(monkeypatch)

    async def scenario():
        task = asyncio.create_task(c._supervise_fanout())
        for _ in range(8):
            await asyncio.sleep(0.05)
            c._sink_last_mono = __import__("time").monotonic()
        assert len(procs) == 1
        assert not procs[0].terminated
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def _push_cam(**over):
    """A camera wired like test_reolink_push, with the boxes path recorded."""
    c = make_cam(**over)
    c.args.reolink_push_ai = True
    c.args.ai_classes = "person,vehicle,animal"
    c.args.ai_min_movement = 0
    c.args.ai_min_confidence = 0.0
    c.args.ai_confidence_overrides = ""
    c._ai_class_state = {}
    c._ai_last_event_ts = 0.0
    c._sink_last_ts = 0.0
    c._sink_last_boxes_ts = 0.0
    c._ai_active_lead = None
    c._ai_tracks = []
    c._ai_track_seq = 0
    c.args.ai_movement_box_ratio = 0.25
    c.smart_detect_enabled = None
    c.smart_detect_zones = None
    c.smart_exclude_zones = None
    c.events = []

    async def start(object_type=None, descriptors=None, *, frame_wall_ms=None):
        c.events.append(("start", object_type, descriptors))
        c._motion_event_ts = 1.0

    async def stop():
        c.events.append(("stop",))
        c._motion_event_ts = None

    async def update(descriptors, *, frame_wall_ms=None):
        c.events.append(("update", len(descriptors)))

    async def crop(*a, **k):
        return None

    c.trigger_motion_start, c.trigger_motion_stop = start, stop
    c.trigger_motion_update, c._make_object_crop = update, crop

    async def analytics_start(*, frame_wall_ms=None):
        c._analytics_event_ts = 1.0

    async def analytics_stop():
        c._analytics_event_ts = None

    c.trigger_analytics_start = analytics_start
    c.trigger_analytics_stop = analytics_stop
    return c


BOX = {"type": "person", "confidence": 0.9, "coord": [400, 300, 100, 400]}


def test_boxes_start_and_end_events():
    c = _push_cam()
    asyncio.run(c._on_ai_boxes([BOX]))
    assert c.events and c.events[0][0] == "start"  # boxes may start events
    c.events.clear()
    c._motion_event_ts = 1.0
    c._sink_last_boxes_ts = 0.0
    asyncio.run(c._on_ai_boxes([]))
    assert c.events == [("stop",)]  # and end them when the boxes disappear


def _gated_cam(**over):
    c = _push_cam(**over)
    c.args.ai_min_confidence = 0.75  # the event-creation gates, as deployed
    c.args.ai_min_movement = 10
    c.args.ai_movement_box_ratio = 0.25
    c.args.ai_confidence_overrides = ""
    c._ai_track_seq = 0
    return c


STILL_CAT = {"type": "animal", "confidence": 0.33, "coord": [772, 572, 22, 46]}


def test_event_creation_gates_apply():
    c = _gated_cam()
    c._motion_event_ts = 1.0
    asyncio.run(c._on_ai_boxes([dict(STILL_CAT)]))
    # 33% and never moved: filtered out, so no box update, and with nothing left the
    # fan-out ends the event
    assert c.events == [("stop",)]


def test_slow_object_keeps_one_stable_track_id():
    c = _gated_cam()
    c._motion_event_ts = 1.0
    ids = []
    for dx in (0, 3, 6):
        box = dict(STILL_CAT, coord=[772 + dx, 572, 22, 46])
        asyncio.run(c._on_ai_boxes([box]))
        ids.append(box["track_id"])
    assert len(set(ids)) == 1


def test_push_start_resets_the_per_event_crop_bookkeeping():
    c = _push_cam()
    c.args.ai_push_grace_s = 0  # immediate synthetic start, as before
    c._ai_crops_made = {7, 8, 9}
    asyncio.run(c._apply_ai_states({"people": True}))
    assert c._ai_crops_made == set()


def _grace_cam(**over):
    # Fan-out sink gone stale (dead node): a push must wait out the
    # grace for boxes before starting a synthetic event.
    over.setdefault("ai_push_grace_s", 0.15)
    c = _push_cam(**over)
    c._sink_last_ts = 0.0
    return c


def test_grace_push_starts_nothing_before_the_grace_expires():
    c = _grace_cam()
    asyncio.run(c._apply_ai_states({"people": True}))
    assert c.events == []


def test_grace_boxes_within_grace_start_the_event_not_the_synthetic():
    c = _grace_cam()

    async def scenario():
        await c._apply_ai_states({"people": True})
        await c._on_ai_boxes([BOX])
        await asyncio.sleep(0.3)  # past the grace

    asyncio.run(scenario())
    starts = [e for e in c.events if e[0] == "start"]
    assert len(starts) == 1  # the box-started event only, no synthetic after it
    assert starts[0][2]  # carrying the real box descriptors


def test_grace_expiry_starts_a_synthetic_event_when_sink_stays_stale():
    c = _grace_cam()

    async def scenario():
        await c._apply_ai_states({"people": True})
        await asyncio.sleep(0.3)

    asyncio.run(scenario())
    assert [e[0] for e in c.events] == ["start"]
    assert c.events[0][2] is None  # synthetic: no descriptors


def test_grace_clear_within_grace_starts_nothing():
    c = _grace_cam()

    async def scenario():
        await c._apply_ai_states({"people": True})
        await c._apply_ai_states({})  # clear before boxes ever arrive
        await asyncio.sleep(0.3)

    asyncio.run(scenario())
    assert c.events == []


def test_grace_applies_with_standalone_fanout_sink():
    # Standalone fan-out feeds the sink with no supervised fan-out:
    # the push must still wait out the grace, not start synthetically at once.
    c = _grace_cam(ai_fanout=False)

    async def scenario():
        await c._apply_ai_states({"people": True})
        assert c.events == []  # grace pending, no immediate synthetic
        await asyncio.sleep(0.3)
        assert [e[0] for e in c.events] == ["start"]
        assert c.events[0][2] is None

    asyncio.run(scenario())


def test_grace_zero_keeps_the_immediate_synthetic_start():
    c = _grace_cam(ai_push_grace_s=0)
    asyncio.run(c._apply_ai_states({"people": True}))
    assert [e[0] for e in c.events] == ["start"]


def test_grace_flag_defaults_and_parses():
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser.add_subparsers().add_parser("rtsp"))
    ns = parser.parse_args(["rtsp", "-s", "rtsp://x"])
    assert ns.ai_push_grace_s == 1.5
    ns = parser.parse_args(["rtsp", "-s", "rtsp://x", "--ai-push-grace-s", "0"])
    assert ns.ai_push_grace_s == 0.0


def test_two_distant_objects_stay_two_tracks():
    c = _gated_cam()
    c._motion_event_ts = 1.0
    a = dict(STILL_CAT, coord=[100, 600, 100, 90])
    b = dict(STILL_CAT, coord=[800, 600, 100, 90])
    asyncio.run(c._on_ai_boxes([a, b]))
    assert a["track_id"] != b["track_id"]


def test_post_interval_flags_default_and_env():
    # Old-style namespace (no new attrs) still works via getattr defaults.
    env = make_cam()._fanout_env()
    assert env["AI_POST_FAST_MS"] == "100"
    assert env["AI_POST_HEARTBEAT_MS"] == "400"
    env = make_cam(ai_post_fast_ms=50, ai_post_heartbeat_ms=250)._fanout_env()
    assert env["AI_POST_FAST_MS"] == "50"
    assert env["AI_POST_HEARTBEAT_MS"] == "250"


def test_movement_confirm_resolution():
    assert make_cam()._ai_movement_confirm_s() == 0.2
    assert make_cam(ai_movement_confirm_ms=350)._ai_movement_confirm_s() == 0.35
    assert make_cam(ai_movement_confirm_ms="x")._ai_movement_confirm_s() == 0.2


def test_movement_flag_defaults_are_unset():
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser.add_subparsers().add_parser("rtsp"))
    ns = parser.parse_args(["rtsp", "-s", "rtsp://x"])
    assert ns.ai_post_fast_ms == 100
    assert ns.ai_post_heartbeat_ms == 400
    assert ns.ai_movement_confirm_ms is None


def test_descriptor_uses_valid_frame_stamp():
    import time as _time

    c = RTSPCam.__new__(RTSPCam)
    now_ms = int(_time.time() * 1000)
    d = c.build_smart_descriptor(
        "person", [0, 0, 100, 100], 0.9, 42, stamp_ms=now_ms - 500
    )
    assert d["firstShownTimeMs"] == now_ms - 500


def test_descriptor_rejects_bad_frame_stamps():
    import time as _time

    c = RTSPCam.__new__(RTSPCam)
    now_ms = int(_time.time() * 1000)
    # Fresh tracker id per case: build_smart_descriptor memoizes
    # firstShown per tracker id, so reusing one id would let later
    # cases pass vacuously on the first case's fallback.
    for i, bad in enumerate((0, -5, now_ms - 120000, now_ms + 120000, True)):
        d = c.build_smart_descriptor(
            "person", [0, 0, 100, 100], 0.9, 4300 + i, stamp_ms=bad
        )
        assert abs(d["firstShownTimeMs"] - now_ms) < 1000, bad


def test_on_ai_boxes_threads_frame_stamp_to_descriptors():
    import time as _time

    c = _push_cam()
    stamp = int(_time.time() * 1000) - 250
    asyncio.run(c._on_ai_boxes([dict(BOX)], frame_wall_ms=stamp))
    assert c.events and c.events[0][0] == "start"
    descriptors = c.events[0][2]
    assert descriptors and descriptors[0]["firstShownTimeMs"] == stamp


def test_event_clocks_fall_back_on_bad_frame_stamp(tmp_path):
    """Start/update payload clocks must validate the observation stamp
    exactly like descriptors do (one clock per batch): a stale/future
    frameWallMs falls back to receipt time instead of stamping the
    event clocks with the bad value."""
    import logging as _logging
    import time as _time

    from unifi.cams.base import SmartDetectObjectType

    c = RTSPCam.__new__(RTSPCam)
    c.logger = _logging.getLogger("test")
    c._motion_event_ts = None
    c._motion_event_id = 7
    c._motion_object_type = None
    c.get_uptime = lambda: 12345
    c.gen_event = lambda kind, payload: payload
    sent = []

    async def send(msg):
        sent.append(msg)

    async def no_snapshot():
        raise FileNotFoundError

    c.send = send
    c.get_snapshot = no_snapshot
    c._motion_snapshot_scratch = lambda: Path(tmp_path) / "snap.jpg"

    now_ms = int(_time.time() * 1000)
    bad = now_ms + 120000  # future stamp: outside the 30 s window
    descriptors = [c.build_smart_descriptor("person", [0, 0, 100, 100], 0.9, 77)]
    asyncio.run(
        c.trigger_motion_start(
            SmartDetectObjectType.PERSON, descriptors, frame_wall_ms=bad
        )
    )
    assert sent and sent[0]["clockWall"] != bad
    assert abs(sent[0]["clockWall"] - now_ms) < 1000
    assert sent[0]["clockBestWall"] == sent[0]["clockWall"]
    asyncio.run(c.trigger_motion_update(descriptors, frame_wall_ms=bad))
    assert abs(sent[-1]["clockWall"] - now_ms) < 1000
    assert sent[-1]["clockBestWall"] == sent[-1]["clockWall"]
    # A valid stamp still passes through to the clocks unchanged.
    good = now_ms - 250
    asyncio.run(c.trigger_motion_update(descriptors, frame_wall_ms=good))
    assert sent[-1]["clockWall"] == good


def test_dockerfile_copies_every_fanout_module():
    """The image copies fan-out files by name; a missed module fails at start."""
    root = Path(__file__).resolve().parents[1]
    fanout = root / "deploy" / "ai-fanout"
    needed, todo = set(), ["fanout.mjs"]
    while todo:
        name = todo.pop()
        if name in needed:
            continue
        needed.add(name)
        todo += re.findall(r'from "\./([\w.-]+\.mjs)"', (fanout / name).read_text())
    copied = re.search(
        r"^COPY (deploy/ai-fanout/fanout\.mjs.*)$",
        (root / "Dockerfile.vaapi").read_text(),
        re.M,
    ).group(1)
    assert {"mpegts.mjs", "publisher.mjs"} <= needed
    for name in needed:
        assert f"deploy/ai-fanout/{name}" in copied
