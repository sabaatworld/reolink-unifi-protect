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

from unifi.core import Core


class FakeCam:
    def __init__(self):
        self.runs = 0

    async def _run(self, ws):
        self.runs += 1
        return None

    async def run(self):
        return None

    async def close(self):
        return None


def make_core(cam):
    core = Core.__new__(Core)
    core.host = "protect"
    core.token = "token"
    core.mac = "AA:BB:CC:DD:EE:FF"
    core.args = argparse.Namespace(sysid=None, ip=None, fw_version=None)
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
