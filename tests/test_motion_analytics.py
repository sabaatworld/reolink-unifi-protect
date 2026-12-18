"""Tests for decoupled EventAnalytics (motion) and EventSmartDetect lifecycles."""

import argparse
import asyncio
import logging
import sys
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from unifi.cams.base import SmartDetectObjectType
from unifi.cams.rtsp import RTSPCam


def _make_cam(tmp_path: Path, **arg_overrides) -> RTSPCam:
    cam = RTSPCam.__new__(RTSPCam)
    defaults = dict(
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
        reolink_push_button=False,
        reolink_push_ai=True,
        reolink_push_motion=None,
        reolink_visitor_poll=False,
        reolink_ntp_sync_interval=0.0,
        http_api=0,
        ai_sink_port=0,
        ai_fanout=False,
        ai_classes="person,vehicle,animal",
        ai_min_movement=0,
        ai_min_confidence=0.0,
        ai_confidence_overrides="",
        ai_movement_box_ratio=0.25,
        ai_push_grace_s=0.0,
        snapshot_url="http://cam/snap.jpg",
    )
    defaults.update(arg_overrides)
    cam.args = argparse.Namespace(**defaults)
    cam.logger = logging.getLogger("test.motion")
    cam._msg_id = 0
    cam._init_time = time.time() - 10.0
    cam._event_id_seq = 0
    cam._motion_event_id = 0
    cam._motion_event_ts = None
    cam._motion_object_type = None
    cam._motion_stopping = False
    cam._motion_snapshot = None
    cam._motion_snapshot_file = None
    cam._motion_snapshot_task = None
    cam._analytics_event_id = None
    cam._analytics_event_ts = None
    cam._analytics_start_wall_ms = None
    cam._analytics_starting = False
    cam._analytics_stopping = False
    cam._legacy_analytics_active = False
    cam._analytics_snapshot = None
    cam._analytics_snapshot_file = None
    cam._analytics_snapshot_task = None
    cam._smart_snapshots = []
    cam._smart_snapshot_files = {}
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._watchdog_task = None
    cam._sync_task = None
    cam._talkback_task = None
    cam._ssl_context = None
    cam._session = None
    cam.motion_detect_enabled = None
    cam.smart_detect_enabled = None
    cam.smart_detect_zones = None
    cam.smart_exclude_zones = None
    cam.snapshot_dir = str(tmp_path)
    cam.snapshot_stream = None
    cam.runner = None
    cam.sink_runner = None
    cam._sink_last_ts = 0.0
    cam._sink_last_boxes_ts = 0.0
    cam._ai_tracks = []
    cam._ai_track_seq = 0
    cam._ai_active_lead = None
    cam._ai_class_state = {}
    cam._ai_active = None
    cam._ai_generation = 0
    cam._ai_last_event_ts = 0.0
    cam._push_fallback_task = None
    cam._analytics_reasons = set()
    cam._md_last_event_ts = 0.0
    cam._snapshot_inflight = None

    snap_file = tmp_path / "screen.jpg"
    snap_file.write_bytes(b"\xff\xd8\xff\xd9")

    async def fake_fetch(dst: Path):
        dst.write_bytes(b"\xff\xd8\xff\xd9")
        return True

    cam._fetch_snapshot = fake_fetch
    cam._make_object_crop = AsyncMock(return_value=None)

    cam.sent = []

    async def fake_send(msg):
        cam.sent.append(msg)

    cam.send = fake_send
    return cam


def _events(cam: RTSPCam, fn: str | None = None) -> list[dict]:
    out = [m for m in cam.sent if fn is None or m["functionName"] == fn]
    return out


async def test_concurrent_analytics_and_smart_have_distinct_event_ids(tmp_path):
    cam = _make_cam(tmp_path)
    await cam.trigger_analytics_start()
    await cam.trigger_motion_start(SmartDetectObjectType.PERSON)

    analytics = _events(cam, "EventAnalytics")
    smart = _events(cam, "EventSmartDetect")
    assert len(analytics) == 1
    assert len(smart) == 1
    assert analytics[0]["payload"]["edgeType"] == "start"
    assert smart[0]["payload"]["edgeType"] == "enter"
    assert analytics[0]["payload"]["eventId"] != smart[0]["payload"]["eventId"]

    await cam.trigger_motion_stop()
    await cam.trigger_analytics_stop()
    analytics = _events(cam, "EventAnalytics")
    smart = _events(cam, "EventSmartDetect")
    assert analytics[-1]["payload"]["edgeType"] == "stop"
    assert analytics[-1]["payload"]["eventId"] == analytics[0]["payload"]["eventId"]
    assert analytics[-1]["payload"]["motionHeatmap"] == ""
    assert smart[-1]["payload"]["edgeType"] == "leave"
    assert smart[-1]["payload"]["eventId"] == smart[0]["payload"]["eventId"]
    cam._remove_scratch_files()


async def test_md_only_starts_and_stops_analytics_without_smart_detect(tmp_path):
    cam = _make_cam(tmp_path)
    await cam._apply_md_state(True)
    assert len(_events(cam, "EventAnalytics")) == 1
    assert _events(cam, "EventAnalytics")[0]["payload"]["edgeType"] == "start"
    assert _events(cam, "EventSmartDetect") == []

    await cam._apply_md_state(False)
    assert len(_events(cam, "EventAnalytics")) == 2
    assert _events(cam, "EventAnalytics")[1]["payload"]["edgeType"] == "stop"
    assert _events(cam, "EventSmartDetect") == []
    cam._remove_scratch_files()


async def test_union_md_and_ai_keeps_single_continuous_analytics_event(tmp_path):
    cam = _make_cam(tmp_path)
    box = {"type": "person", "confidence": 0.9, "coord": [400, 300, 100, 400]}

    # 1. MD starts analytics
    await cam._apply_md_state(True)
    # 2. AI box joins — must NOT restart analytics
    await cam._on_ai_boxes([box])
    # 3. MD clears while AI is still active — analytics must stay open
    await cam._apply_md_state(False)
    assert len(_events(cam, "EventAnalytics")) == 1
    assert len(_events(cam, "EventSmartDetect")) == 1

    # 4. AI clears — now both stop
    cam._sink_last_boxes_ts = time.time() - cam.AI_CLEAR_AFTER_SEC - 1.0
    await cam._on_ai_boxes([])
    analytics = _events(cam, "EventAnalytics")
    smart = _events(cam, "EventSmartDetect")
    assert [e["payload"]["edgeType"] for e in analytics] == ["start", "stop"]
    assert [e["payload"]["edgeType"] for e in smart] == ["enter", "leave"]
    cam._remove_scratch_files()


async def test_ai_only_opens_analytics_before_smart_and_shares_clock(tmp_path):
    cam = _make_cam(tmp_path)
    box = {"type": "person", "confidence": 0.9, "coord": [400, 300, 100, 400]}
    stamp_ms = int(round(time.time() * 1000)) - 200

    await cam._on_ai_boxes([box], frame_wall_ms=stamp_ms)
    assert [m["functionName"] for m in cam.sent] == [
        "EventAnalytics",
        "EventSmartDetect",
    ]
    assert cam.sent[0]["payload"]["clockBestWall"] == stamp_ms

    cam._sink_last_boxes_ts = time.time() - cam.AI_CLEAR_AFTER_SEC - 1.0
    await cam._on_ai_boxes([])
    analytics = _events(cam, "EventAnalytics")
    assert analytics[0]["payload"]["clockBestWall"] == stamp_ms
    assert analytics[1]["payload"]["clockBestWall"] == stamp_ms
    cam._remove_scratch_files()


async def test_ai_class_upgrade_does_not_flap_analytics(tmp_path):
    cam = _make_cam(tmp_path)
    animal = {"type": "animal", "confidence": 0.85, "coord": [400, 300, 100, 400]}
    person = {"type": "person", "confidence": 0.92, "coord": [410, 300, 100, 400]}

    await cam._on_ai_boxes([animal])
    await cam._on_ai_boxes([person])

    # EventSmartDetect restarted (enter -> leave -> enter);
    # EventAnalytics stayed open (single start).
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventSmartDetect")] == [
        "enter",
        "leave",
        "enter",
    ]
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start"
    ]
    cam._remove_scratch_files()


async def test_motion_detect_disabled_suppresses_and_reenable_reconciles(tmp_path):
    cam = _make_cam(tmp_path)
    await cam._apply_md_state(True)
    assert len(_events(cam, "EventAnalytics")) == 1

    # Protect disables motion detection -> closes open EventAnalytics
    await cam.process_smart_motion_settings(
        {
            "functionName": "ChangeSmartMotionSettings",
            "messageId": 1,
            "payload": {"enable": False},
        }
    )
    assert cam.motion_detect_enabled is False
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
    ]

    # While disabled, new reason does not start analytics
    await cam._set_analytics_reason("ai", True)
    assert len(_events(cam, "EventAnalytics")) == 2

    # Re-enabling reconciles immediately because reasons are still active
    await cam.process_smart_motion_settings(
        {
            "functionName": "ChangeSmartMotionSettings",
            "messageId": 2,
            "payload": {"enable": True},
        }
    )
    assert cam.motion_detect_enabled is True
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
        "start",
    ]
    cam._remove_scratch_files()


async def test_trigger_analytics_start_reentrancy_and_stop_cancellation(tmp_path):
    cam = _make_cam(tmp_path)
    gate = asyncio.Event()

    async def slow_send(msg):
        await gate.wait()
        cam.sent.append(msg)

    cam.send = slow_send
    t1 = asyncio.create_task(cam.trigger_analytics_start())
    t2 = asyncio.create_task(cam.trigger_analytics_start())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(t1, t2)
    assert len(_events(cam, "EventAnalytics")) == 1

    # Restore fast send and test caller cancellation during snapshot wait
    cam.send = AsyncMock(side_effect=lambda m: cam.sent.append(m))
    snap_gate = asyncio.Event()

    async def hanging_snap():
        await snap_gate.wait()

    cam._analytics_snapshot_task = asyncio.create_task(hanging_snap())
    stop_task = asyncio.create_task(cam.trigger_analytics_stop())
    await asyncio.sleep(0)
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task
    assert len(_events(cam, "EventAnalytics")) == 1
    assert cam._analytics_event_ts is not None
    cam._remove_scratch_files()


async def test_legacy_trigger_motion_shim_does_not_clobber_md_analytics(tmp_path):
    cam = _make_cam(tmp_path)
    # Legacy callers: trigger_motion_start(None) + trigger_motion_stop()
    await cam.trigger_motion_start()
    await cam.trigger_motion_stop()
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
    ]

    # MD-owned analytics must NOT be hijacked or stopped by legacy shim calls
    cam.sent.clear()
    await cam._apply_md_state(True)
    await cam.trigger_motion_start()
    await cam.trigger_motion_stop()
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start"
    ]
    cam._remove_scratch_files()


async def test_reolink_push_motion_flag_matrix(tmp_path):
    assert (
        _make_cam(
            tmp_path, reolink_push_ai=True, reolink_push_motion=None
        )._reolink_push_motion_enabled()
        is True
    )
    assert (
        _make_cam(
            tmp_path, reolink_push_ai=False, reolink_push_motion=None
        )._reolink_push_motion_enabled()
        is False
    )
    assert (
        _make_cam(
            tmp_path, reolink_push_ai=True, reolink_push_motion=False
        )._reolink_push_motion_enabled()
        is False
    )
    assert (
        _make_cam(
            tmp_path, reolink_push_ai=False, reolink_push_motion=True
        )._reolink_push_motion_enabled()
        is True
    )


async def test_single_flight_get_snapshot_and_heatmap_skip(tmp_path):
    cam = _make_cam(tmp_path)
    calls = 0
    gate = asyncio.Event()

    async def slow_fetch(dst: Path):
        nonlocal calls
        calls += 1
        await gate.wait()
        dst.write_bytes(b"\xff\xd8\xff\xd9")
        return True

    cam._fetch_snapshot = slow_fetch
    t1 = asyncio.create_task(cam.get_snapshot())
    t2 = asyncio.create_task(cam.get_snapshot())
    await asyncio.sleep(0)
    gate.set()
    p1, p2 = await asyncio.gather(t1, t2)
    assert p1 == p2
    assert calls == 1

    # motionHeatmap must NOT trigger a live get_snapshot() call
    cam.get_snapshot = AsyncMock()
    resp = await cam.process_snapshot_request(
        {
            "functionName": "GetRequest",
            "messageId": 9,
            "responseExpected": True,
            "payload": {"what": "motionHeatmap", "uri": "https://nvr/upload"},
        }
    )
    assert resp is not None
    cam.get_snapshot.assert_not_called()
    cam._remove_scratch_files()


async def test_stale_md_and_stale_fanout_box_expiry(tmp_path):
    cam = _make_cam(tmp_path)
    await cam._apply_md_state(True)
    cam._md_last_event_ts = time.time() - 95.0
    await cam._expire_stale_md()
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
    ]
    assert "md" not in cam._analytics_reasons

    # Box-started smart event with fan-out silent > 30 s
    cam.sent.clear()
    box = {"type": "person", "confidence": 0.9, "coord": [400, 300, 100, 400]}
    await cam._on_ai_boxes([box])
    cam._sink_last_ts = time.time() - 35.0
    await cam._expire_stale_ai()
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventSmartDetect")] == [
        "enter",
        "leave",
    ]
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
    ]
    assert cam._analytics_reasons == set()
    cam._remove_scratch_files()


async def test_dead_wss_close_resets_all_state_and_cancels_push_task(tmp_path):
    cam = _make_cam(tmp_path, reolink_push_ai=False, reolink_push_motion=True)
    assert cam._reolink_push_motion_enabled() is True

    await cam._apply_md_state(True)
    await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
    cam._ai_active = SmartDetectObjectType.PERSON
    cam._ai_active_lead = "person"
    cam.motion_detect_enabled = True

    # Simulate dead WSS during close()
    async def dead_send(msg):
        raise RuntimeError("ConnectionClosed")

    cam.send = dead_send

    cancelled = False

    async def fake_push():
        nonlocal cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise

    cam._push_task = asyncio.create_task(fake_push())
    await asyncio.sleep(0)

    await cam.close()
    assert cancelled is True
    assert cam._push_task is None
    assert cam._analytics_reasons == set()
    assert cam._analytics_event_ts is None
    assert cam._analytics_event_id is None
    assert cam._motion_event_ts is None
    assert cam._motion_object_type is None
    assert cam._ai_active is None
    assert cam._ai_active_lead is None
    assert cam.motion_detect_enabled is None


async def test_push_reolink_preseeds_md_and_forwards_events(tmp_path, monkeypatch):
    cam = _make_cam(tmp_path, reolink_push_ai=False, reolink_push_motion=True)
    cam._push_min_delay = 0.01
    cam._push_max_delay = 0.02
    cam._push_watch_interval = 0.01

    callbacks = []
    created_hosts = []
    disconnected = asyncio.Event()

    class FakeBaichuan:
        session_active = True

        async def login(self):
            pass

        def register_callback(self, name, cb, cmd_id=None, channel=None):
            callbacks.append(cb)

        async def subscribe_events(self):
            pass

        async def logout(self):
            disconnected.set()

    class FakeHost:
        def __init__(self, *a, **k):
            self._ai_detection_states = {}
            self._motion_detection_states = {}
            self.baichuan = FakeBaichuan()
            created_hosts.append(self)

        def motion_detected(self, ch):
            return self._motion_detection_states.get(ch, False)

    mod_root = types.ModuleType("reolink_aio")
    mod_api = types.ModuleType("reolink_aio.api")
    mod_api.Host = FakeHost
    monkeypatch.setitem(sys.modules, "reolink_aio", mod_root)
    monkeypatch.setitem(sys.modules, "reolink_aio.api", mod_api)

    task = asyncio.create_task(cam._push_reolink())
    for _ in range(50):
        if callbacks:
            break
        await asyncio.sleep(0.01)
    assert callbacks
    host = created_hosts[0]
    assert host._motion_detection_states[0] is False

    host._motion_detection_states[0] = True
    callbacks[0]()
    for _ in range(50):
        if _events(cam, "EventAnalytics"):
            break
        await asyncio.sleep(0.01)
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start"
    ]

    host._motion_detection_states[0] = False
    callbacks[0]()
    for _ in range(50):
        if len(_events(cam, "EventAnalytics")) >= 2:
            break
        await asyncio.sleep(0.01)
    assert [e["payload"]["edgeType"] for e in _events(cam, "EventAnalytics")] == [
        "start",
        "stop",
    ]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert disconnected.is_set()
    cam._remove_scratch_files()
