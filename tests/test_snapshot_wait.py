"""A snapshot request landing before the capture process's first frame exists.

Real bug (session 2026-10-12): a GetRequest arriving right after adoption/reconnect, before
the ffmpeg-fed screen.jpg existed yet, failed outright with no retry ("not ready yet, skipping
upload") and nothing asked again, leaving Protect's PTZ panel with no image for that request.
process_snapshot_request now waits briefly for the file instead of giving up immediately.
"""

import argparse
import asyncio
import logging
from pathlib import Path

import pytest

from unifi.cams.rtsp import RTSPCam

LOG = logging.getLogger("test")


def make_cam(snapshot_path: Path) -> RTSPCam:
    c = RTSPCam.__new__(RTSPCam)
    c.logger = LOG
    c.args = argparse.Namespace()
    c._smart_snapshot_files = {}
    c._ssl_context = (
        False  # aiohttp accepts False for "no TLS verification needed here"
    )

    async def get_snapshot():
        return snapshot_path

    c.get_snapshot = get_snapshot
    return c


def msg(uri="http://127.0.0.1:1/upload"):
    return {
        "payload": {"what": "snapshot", "uri": uri, "formFields": {}},
        "responseExpected": False,
        "messageId": 1,
    }


def test_waits_for_a_file_that_appears_shortly_after(tmp_path, caplog):
    path = tmp_path / "screen.jpg"
    cam = make_cam(path)

    async def write_shortly():
        await asyncio.sleep(0.3)
        path.write_bytes(b"\xff\xd8\xff\xd9")

    async def scenario():
        writer = asyncio.create_task(write_shortly())
        with caplog.at_level("WARNING"):
            await cam.process_snapshot_request(msg())
        await writer

    asyncio.run(scenario())
    assert path.exists()
    assert "not ready yet" not in caplog.text


def test_gives_up_after_the_bounded_wait(tmp_path, caplog):
    path = tmp_path / "screen.jpg"  # never written
    cam = make_cam(path)

    async def scenario():
        with caplog.at_level("WARNING"):
            await cam.process_snapshot_request(msg())

    asyncio.run(scenario())
    assert "not ready yet" in caplog.text


def test_network_guard_blocks_real_upload_targets(tmp_path):
    # process_snapshot_request posts the file straight to whatever uri Protect gave it;
    # confirm a non-local target is still caught by the test-wide guard, not just the
    # PTZ/ISP modules' own clients.
    path = tmp_path / "screen.jpg"
    path.write_bytes(b"\xff\xd8\xff\xd9")
    cam = make_cam(path)

    async def scenario():
        await cam.process_snapshot_request(msg(uri="http://192.0.2.156:1/upload"))

    with pytest.raises(AssertionError, match="192.0.2.156"):
        asyncio.run(scenario())


def _make_motion_cam(snapshot_path: Path, delay_s: float) -> RTSPCam:
    import time as _time

    c = make_cam(snapshot_path)
    c._motion_event_ts = None
    c._motion_event_id = 1
    c._motion_object_type = None
    c._motion_snapshot = None
    c._motion_snapshot_file = None
    c._smart_snapshots = []
    c._init_time = _time.time()
    c._msg_id = 0
    c._sent = []

    async def fake_send(msg):
        c._sent.append(msg)

    async def slow_snapshot():
        await asyncio.sleep(delay_s)
        snapshot_path.write_bytes(b"\xff\xd8\xff\xd9")
        return snapshot_path

    c.send = fake_send
    c.get_snapshot = slow_snapshot
    return c


def test_trigger_motion_start_does_not_block_on_slow_snapshot(tmp_path):
    # A slow camera HTTP snapshot (~850 ms on real Reolink cameras) must not
    # stall trigger_motion_start and delay the next AI box update.
    import time as _time

    from unifi.cams.base import SmartDetectObjectType

    path = tmp_path / "snap.jpg"
    cam = _make_motion_cam(path, delay_s=0.4)

    async def scenario():
        t0 = _time.monotonic()
        await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
        elapsed = _time.monotonic() - t0
        assert elapsed < 0.15, f"trigger_motion_start blocked for {elapsed:.3f}s"
        # Snapshot finishes in the background and populates _motion_snapshot.
        await asyncio.sleep(0.5)
        assert cam._motion_snapshot is not None
        assert cam._motion_snapshot.exists()
        await cam.trigger_motion_stop()
        cam._remove_scratch_files()

    asyncio.run(scenario())


def test_trigger_motion_stop_waits_briefly_for_inflight_snapshot(tmp_path):
    # For a very short event that stops while the start snapshot is still in
    # flight, trigger_motion_stop waits briefly so motionsnap.jpg is ready.
    from unifi.cams.base import SmartDetectObjectType

    path = tmp_path / "snap.jpg"
    cam = _make_motion_cam(path, delay_s=0.15)

    async def scenario():
        await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
        assert cam._motion_snapshot is None
        await cam.trigger_motion_stop()
        assert cam._motion_snapshot is not None
        assert cam._motion_snapshot.exists()

    asyncio.run(scenario())


def test_trigger_motion_stop_propagates_caller_cancellation(tmp_path):
    from unifi.cams.base import SmartDetectObjectType

    path = tmp_path / "snap.jpg"
    cam = _make_motion_cam(path, delay_s=0.5)

    async def scenario():
        await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
        stop_task = asyncio.create_task(cam.trigger_motion_stop())
        await asyncio.sleep(0.05)
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task
        # Caller cancellation must not have sent a leave or bumped event_id.
        assert len(cam._sent) == 1
        assert cam._motion_event_id == 1
        cam._remove_scratch_files()

    asyncio.run(scenario())


def test_concurrent_trigger_motion_stop_sends_single_leave(tmp_path):
    from unifi.cams.base import SmartDetectObjectType

    path = tmp_path / "snap.jpg"
    cam = _make_motion_cam(path, delay_s=0.15)

    async def scenario():
        await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
        await asyncio.gather(cam.trigger_motion_stop(), cam.trigger_motion_stop())
        assert len(cam._sent) == 2  # one enter + one leave
        assert cam._motion_event_id == 2
        cam._remove_scratch_files()

    asyncio.run(scenario())


def test_remove_scratch_files_cancels_inflight_motion_snapshot(tmp_path):
    from unifi.cams.base import SmartDetectObjectType

    path = tmp_path / "snap.jpg"
    cam = _make_motion_cam(path, delay_s=0.5)

    async def scenario():
        await cam.trigger_motion_start(SmartDetectObjectType.PERSON)
        task = cam._motion_snapshot_task
        assert task is not None and not task.done()
        cam._remove_scratch_files()
        await asyncio.sleep(0.02)
        assert task.cancelled() or task.done()
        assert cam._motion_snapshot is None

    asyncio.run(scenario())
