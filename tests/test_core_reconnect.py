"""Core.connect boot-race resilience: unreachable network must retry, not die.

Live incident (bridge host reboot): both bridges exited once with
``OSError: [Errno 101] Network is unreachable`` inside
``websockets.connect`` before routes were installed, and only systemd's
restart saved them. The connect loop must treat OSError as retryable
(like timeout/refused) while a 403 adoption failure still raises.
"""

import argparse
import asyncio
import logging

import pytest
import websockets.exceptions

from unifi.core import CameraOfflineError, Core, RetryableError


class FakeWS:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class FakeCam:
    def __init__(self):
        self.runs = 0
        self.closes = 0

    async def _run(self, ws):
        self.runs += 1
        return None

    async def run(self):
        return None

    async def close(self):
        self.closes += 1
        return None


def make_core(cam, offline_timeout=0.0, offline_poll_interval=0.01):
    core = Core.__new__(Core)
    core.host = "protect"
    core.token = "token"
    core.mac = "AA:BB:CC:DD:EE:FF"
    core.args = argparse.Namespace(
        sysid=None,
        ip=None,
        fw_version=None,
        offline_timeout=offline_timeout,
        offline_poll_interval=offline_poll_interval,
    )
    core.logger = logging.getLogger("test-core")
    core.cam = cam
    core.guid = "guid"
    core.ssl_context = object()
    return core


def test_network_unreachable_oserror_is_retried(monkeypatch):
    attempts = {"n": 0}

    async def flaky_connect(*a, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError(101, "Network is unreachable")
        return object()

    monkeypatch.setattr(websockets, "connect", flaky_connect)
    core = make_core(FakeCam())
    asyncio.run(core.run())  # must complete, not raise the OSError
    assert attempts["n"] == 2


def test_invalid_adoption_token_still_raises(monkeypatch):
    async def forbidden(*a, **kw):
        raise websockets.exceptions.InvalidStatusCode(403, {})

    monkeypatch.setattr(websockets, "connect", forbidden)
    core = make_core(FakeCam())
    with pytest.raises(websockets.exceptions.InvalidStatusCode):
        asyncio.run(core.run())


def test_pre_connect_gate_waits_while_camera_offline(monkeypatch):
    # Camera is offline for first 3 probes, then online for 2 consecutive probes.
    probes = iter([False, False, False, True, True])
    probe_count = {"n": 0}
    connect_at_probe = []

    class HealthCam(FakeCam):
        async def is_upstream_healthy(self):
            probe_count["n"] += 1
            return next(probes, True)

    async def fake_connect(*a, **kw):
        connect_at_probe.append(probe_count["n"])
        return FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = HealthCam()
    core = make_core(cam, offline_timeout=0.05, offline_poll_interval=0.01)
    asyncio.run(core.run())

    # Must not connect until after 3 False + 2 consecutive True probes.
    assert connect_at_probe == [5]
    assert cam.runs == 1


def test_disconnects_ws_when_camera_goes_offline_and_reconnects_on_recovery(
    monkeypatch,
):
    sockets = []
    state = {"healthy": True, "offline_probes": 0}

    class LifecycleCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            if self.runs == 1:
                # Simulate camera going offline shortly after first connect.
                await asyncio.sleep(0.01)
                state["healthy"] = False
                await asyncio.sleep(10)  # cancelled when Core disconnects
            return None  # second session completes test

        async def is_upstream_healthy(self):
            if not state["healthy"]:
                state["offline_probes"] += 1
                # Recover after several offline probes (so we also test waiting while down).
                if state["offline_probes"] >= 6:
                    state["healthy"] = True
            return state["healthy"]

        def has_recent_stream_progress(self, max_age_s):
            return False

    async def fake_connect(*a, **kw):
        ws = FakeWS()
        sockets.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = LifecycleCam()
    core = make_core(cam, offline_timeout=0.03, offline_poll_interval=0.01)
    asyncio.run(core.run())

    assert len(sockets) == 2
    assert sockets[0].closed is True
    assert sockets[1].closed is True
    assert cam.runs == 2
    assert cam.closes == 2


def test_brief_camera_blip_below_timeout_does_not_disconnect(monkeypatch):
    sockets = []
    probes = iter([True, False, True, True])

    class BlipCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            await asyncio.sleep(0.06)
            return None

        async def is_upstream_healthy(self):
            return next(probes, True)

        def has_recent_stream_progress(self, max_age_s):
            return False

    async def fake_connect(*a, **kw):
        ws = FakeWS()
        sockets.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = BlipCam()
    core = make_core(cam, offline_timeout=0.1, offline_poll_interval=0.01)
    asyncio.run(core.run())

    assert len(sockets) == 1
    assert cam.runs == 1


def test_flowing_stream_skips_active_probe(monkeypatch):
    probe_calls = {"n": 0}

    class FlowingCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            await asyncio.sleep(0.05)
            return None

        async def is_upstream_healthy(self):
            probe_calls["n"] += 1
            return True

        def has_recent_stream_progress(self, max_age_s):
            return True

    async def fake_connect(*a, **kw):
        return FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = FlowingCam()
    core = make_core(cam, offline_timeout=0.03, offline_poll_interval=0.01)
    asyncio.run(core.run())

    # Only 1 pre-connect probe; 0 probes during active flowing session.
    assert probe_calls["n"] == 1
    assert cam.runs == 1


def test_nvr_stream_stall_with_healthy_camera_does_not_disconnect(monkeypatch):
    sockets = []

    class NvrStallCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            await asyncio.sleep(0.06)
            return None

        async def is_upstream_healthy(self):
            return True

        def has_recent_stream_progress(self, max_age_s):
            return False

    async def fake_connect(*a, **kw):
        ws = FakeWS()
        sockets.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = NvrStallCam()
    core = make_core(cam, offline_timeout=0.02, offline_poll_interval=0.01)
    asyncio.run(core.run())

    assert len(sockets) == 1
    assert cam.runs == 1


def test_protect_restart_while_camera_online_reconnects_with_backoff(monkeypatch):
    attempts = {"n": 0}

    class ProtectDropCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            if self.runs == 1:
                raise RetryableError()
            return None

        async def is_upstream_healthy(self):
            return True

    async def flaky_connect(*a, **kw):
        attempts["n"] += 1
        if attempts["n"] == 2:
            raise ConnectionRefusedError("Protect restarting")
        return FakeWS()

    real_sleep = asyncio.sleep

    async def fast_sleep(_delay):
        await real_sleep(0)

    monkeypatch.setattr(websockets, "connect", flaky_connect)
    monkeypatch.setattr("unifi.core.asyncio.sleep", fast_sleep)
    cam = ProtectDropCam()
    core = make_core(cam, offline_timeout=0.05, offline_poll_interval=0.01)
    asyncio.run(core.run())

    assert attempts["n"] == 3
    assert cam.runs == 2


def test_offline_timeout_zero_disables_health_gate(monkeypatch):
    probe_calls = {"n": 0}

    class DeadCam(FakeCam):
        async def is_upstream_healthy(self):
            probe_calls["n"] += 1
            return False

    async def fake_connect(*a, **kw):
        return FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = DeadCam()
    core = make_core(cam, offline_timeout=0.0, offline_poll_interval=0.01)
    asyncio.run(core.run())

    assert probe_calls["n"] == 0
    assert cam.runs == 1


async def test_cancellation_during_offline_wait_exits_cleanly(monkeypatch):
    connect_calls = {"n": 0}

    class AlwaysOfflineCam(FakeCam):
        async def is_upstream_healthy(self):
            return False

    async def fake_connect(*a, **kw):
        connect_calls["n"] += 1
        return FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    core = make_core(
        AlwaysOfflineCam(), offline_timeout=0.05, offline_poll_interval=0.01
    )
    task = asyncio.create_task(core.run())
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connect_calls["n"] == 0
    assert CameraOfflineError is not RetryableError


def test_backoff_delay_caps_without_overflow():
    core = make_core(FakeCam())
    assert core._backoff_delay(1) == 2.0
    assert core._backoff_delay(3) == 8.0
    assert core._backoff_delay(4) == 10.0
    assert core._backoff_delay(2000) == 10.0


async def test_cancellation_during_active_session_closes_ws_and_cam(monkeypatch):
    sockets = []

    class HangingCam(FakeCam):
        async def _run(self, ws):
            self.runs += 1
            await asyncio.sleep(10)

        async def is_upstream_healthy(self):
            return True

    async def fake_connect(*a, **kw):
        ws = FakeWS()
        sockets.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", fake_connect)
    cam = HangingCam()
    core = make_core(cam, offline_timeout=0.5, offline_poll_interval=0.05)
    task = asyncio.create_task(core.run())
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(sockets) == 1
    assert sockets[0].closed is True
    assert cam.closes == 1


def test_recovery_confirmation_resets_on_flapping_probe(monkeypatch):
    # Initial offline, then True -> False (reset!) -> True -> True (confirmed).
    probes = iter([False, True, False, True, True])
    probe_count = {"n": 0}
    connect_at = []

    class FlappingCam(FakeCam):
        async def is_upstream_healthy(self):
            probe_count["n"] += 1
            return next(probes, True)

    async def fake_connect(*a, **kw):
        connect_at.append(probe_count["n"])
        return FakeWS()

    monkeypatch.setattr(websockets, "connect", fake_connect)
    core = make_core(FlappingCam(), offline_timeout=0.05, offline_poll_interval=0.01)
    asyncio.run(core.run())
    assert connect_at == [5]
