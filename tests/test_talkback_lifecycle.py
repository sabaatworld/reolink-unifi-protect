"""Talk sessions belong to the current Protect connection and negotiated port."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from unifi.cams.base import UnifiCamBase
from unifi.cams.rtsp import RTSPCam
from unifi.talkback import TalkbackBridge


class FakeTransport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeBridge:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.closed = False

    def feed(self, data):
        pass

    async def close(self):
        self.closed = True


def make_cam():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = SimpleNamespace(
        talkback_bridge=True,
        reolink_ai_host="127.0.0.1",
        reolink_ai_user="dummy",
        reolink_ai_password="dummy",
    )
    cam.logger = logging.getLogger("talk-lifecycle")
    return cam


async def test_listener_rebinds_only_when_negotiated_port_changes(monkeypatch):
    monkeypatch.setattr("unifi.talkback.TalkbackBridge", FakeBridge)
    endpoints = []

    async def create(factory, *, local_addr):
        transport = FakeTransport()
        endpoints.append((local_addr, transport))
        return transport, factory()

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", create)
    cam = make_cam()
    await cam._start_talkback_listener(7004)
    first_bridge = getattr(cam, "_talkback_bridge", None)
    await cam._start_talkback_listener(7004)
    assert len(endpoints) == 1
    await cam._start_talkback_listener(7005)
    assert len(endpoints) == 2
    assert endpoints[0][1].closed
    assert first_bridge is not None and first_bridge.closed
    assert endpoints[1][0] == ("0.0.0.0", 7005)


async def test_base_close_releases_talkback_socket_and_speaker_session():
    cam = make_cam()
    transport = cam._talkback_transport = FakeTransport()
    bridge = cam._talkback_bridge = FakeBridge()
    cam._talkback_port = 7004
    cam._watchdog_task = None
    cam.trigger_motion_stop = AsyncMock()
    cam.close_streams = Mock()
    cam._remove_scratch_files = Mock()
    await UnifiCamBase.close(cam)
    assert transport.closed
    assert bridge.closed
    assert cam._talkback_transport is None
    assert cam._talkback_bridge is None
    assert cam._talkback_port is None


async def test_bridge_close_cancels_and_drains_an_active_session():
    bridge = TalkbackBridge("rtsp://127.0.0.1/example", "u", "p", logging.getLogger())
    started, released = asyncio.Event(), asyncio.Event()

    async def run():
        started.set()
        try:
            await asyncio.Future()
        finally:
            released.set()

    task = bridge._task = asyncio.create_task(run())
    await started.wait()
    bridge._queue.put_nowait(b"dummy-audio")
    await bridge.close()
    assert task.done() and released.is_set()
    assert bridge._task is None and bridge._queue.empty()
    await bridge.close()  # teardown is idempotent
