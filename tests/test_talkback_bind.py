"""Talkback bind must not kill the bridge when the port is taken.

Two bridge instances on one host can be assigned the same talk UDP port
by Protect. The second instance's camera must keep working (video, AI,
adoption); its talk listener waits and retries instead of crashing the
process, and binds the advertised local IP when that is usable so two
instances on distinct IPs can coexist.
"""

import asyncio
import errno
import logging
from types import SimpleNamespace

from unifi.talkback import TalkbackBridge  # noqa: F401  (patched below)

LOG = logging.getLogger("talk-bind")


class FakeTransport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeBridge:
    def __init__(self, *args, **kwargs):
        self.closed = False

    def feed(self, data):
        pass

    async def close(self):
        self.closed = True


def make_cam(**overrides):
    from unifi.cams.rtsp import RTSPCam

    cam = RTSPCam.__new__(RTSPCam)
    args = dict(
        talkback_bridge=False,
        reolink_ai_host=None,
        reolink_ai_user="dummy",
        reolink_ai_password="dummy",
        ip="192.0.2.5",
    )
    args.update(overrides)
    cam.args = SimpleNamespace(**args)
    cam.logger = LOG
    cam._talkback_retry_s = 0.01
    return cam


def install_endpoint(monkeypatch, fail_times=0):
    calls = []

    async def create(factory, *, local_addr):
        calls.append(local_addr)
        if len(calls) <= fail_times:
            raise OSError(errno.EADDRINUSE, "Address already in use")
        return FakeTransport(), factory()

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", create)
    monkeypatch.setattr("unifi.talkback.TalkbackBridge", FakeBridge)
    return calls


async def test_bind_in_use_does_not_raise_and_retries(monkeypatch):
    calls = install_endpoint(monkeypatch, fail_times=1)
    cam = make_cam()
    await cam._start_talkback_listener(7004)
    assert getattr(cam, "_talkback_transport", None) is None
    # The retry loop binds once the port frees, without killing the cam.
    for _ in range(100):
        if getattr(cam, "_talkback_transport", None) is not None:
            break
        await asyncio.sleep(0.01)
    assert cam._talkback_transport is not None
    assert cam._talkback_port == 7004
    await cam._stop_talkback_listener()
    assert calls[0][1] == 7004


async def test_stop_cancels_pending_retry(monkeypatch):
    calls = install_endpoint(monkeypatch, fail_times=1000)
    cam = make_cam()
    await cam._start_talkback_listener(7004)
    await cam._stop_talkback_listener()
    attempts = len(calls)
    await asyncio.sleep(0.05)
    assert len(calls) == attempts
    assert getattr(cam, "_talkback_transport", None) is None


async def test_binds_advertised_ip_when_local(monkeypatch):
    calls = install_endpoint(monkeypatch)
    cam = make_cam(ip="127.0.0.1")
    await cam._start_talkback_listener(7004)
    assert calls == [("127.0.0.1", 7004)]
    await cam._stop_talkback_listener()


async def test_falls_back_to_wildcard_when_advertised_ip_not_local(monkeypatch):
    calls = install_endpoint(monkeypatch)
    cam = make_cam(ip="192.0.2.5")
    await cam._start_talkback_listener(7004)
    assert calls == [("0.0.0.0", 7004)]
    await cam._stop_talkback_listener()


async def test_binds_route_source_ip_to_host_when_advertised_ip_not_local(monkeypatch):
    # Two instances on one host (one with a non-local advertised --ip, one on a
    # second NIC/alias) must not collide on 0.0.0.0:7004: bind the local IP
    # routing to Protect (--host) instead of wildcard.
    calls = install_endpoint(monkeypatch)
    cam = make_cam(ip="192.0.2.5", host="127.0.0.1")
    await cam._start_talkback_listener(7004)
    assert calls == [("127.0.0.1", 7004)]
    await cam._stop_talkback_listener()
