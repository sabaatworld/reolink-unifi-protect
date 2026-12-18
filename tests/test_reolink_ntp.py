"""Periodic Reolink NTP sync triggers SetNtp(synchronize=1) generically."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from unifi.cams.rtsp import RTSPCam
from unifi.reolink_isp import ReolinkIsp


def _make_isp():
    return ReolinkIsp("192.0.2.10", "admin", "pass", logging.getLogger("test-ntp"))


async def test_sync_ntp_preserves_camera_server_and_triggers_synchronize():
    isp = _make_isp()
    calls = []

    async def fake_call(body):
        calls.append(body)
        cmd = body[0]["cmd"]
        if cmd == "GetNtp":
            return [
                {
                    "cmd": "GetNtp",
                    "code": 0,
                    "value": {
                        "Ntp": {
                            "enable": 1,
                            "server": "192.0.2.30",
                            "port": 123,
                            "interval": 60,
                        }
                    },
                }
            ]
        return [{"cmd": "SetNtp", "code": 0, "value": {"rspCode": 200}}]

    isp._call = fake_call
    ok = await isp.sync_ntp()
    assert ok is True
    assert len(calls) == 2
    assert calls[1][0] == {
        "cmd": "SetNtp",
        "action": 0,
        "param": {
            "Ntp": {
                "enable": 1,
                "server": "192.0.2.30",
                "port": 123,
                "interval": 60,
                "synchronize": 1,
            }
        },
    }


async def test_sync_ntp_skips_when_disabled_or_unset():
    isp = _make_isp()
    calls = []

    async def fake_call(body):
        calls.append(body)
        return [
            {
                "cmd": "GetNtp",
                "code": 0,
                "value": {
                    "Ntp": {
                        "enable": 0,
                        "server": "192.0.2.30",
                        "port": 123,
                        "interval": 60,
                    }
                },
            }
        ]

    isp._call = fake_call
    assert await isp.sync_ntp() is False
    assert len(calls) == 1


async def test_ntp_sync_loop_runs_periodically_and_cancels_cleanly():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = SimpleNamespace(reolink_ntp_sync_interval=0.01)
    cam.logger = logging.getLogger("test-ntp-loop")

    calls = 0
    done = asyncio.Event()

    async def fake_sync():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient camera timeout")
        if calls >= 2:
            done.set()
        return True

    client = SimpleNamespace(sync_ntp=AsyncMock(side_effect=fake_sync))
    cam._reolink_client = lambda: client

    task = asyncio.create_task(cam._reolink_ntp_sync_loop())
    await asyncio.wait_for(done.wait(), timeout=2.0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert calls >= 2
