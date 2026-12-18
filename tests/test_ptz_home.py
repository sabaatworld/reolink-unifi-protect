"""Protect Home -> Reolink guard point (--ptz-home-guard).

Some cameras have no saved presets at all; their only named position is
the guard point, reachable with SetPtzGuard/toPos (proven against the
camera this flag is for). Home must drive there when the flag is set and
keep driving the configured preset when it is not.
"""

import argparse
import asyncio
import logging

from unifi.cams.rtsp import RTSPCam
from unifi.reolink_ptz import ReolinkPtz

LOG = logging.getLogger("test")


class FakeCam(ReolinkPtz):
    def __init__(self, fail=False):
        super().__init__("cam", "u", "p", LOG)
        self.fail = fail
        self.calls = []

    async def _post(self, query, body):
        self.calls.append(body)
        out = []
        for c in body:
            if c["cmd"] == "Login":
                out.append({"code": 0, "value": {"Token": {"name": "t"}}})
            else:
                out.append({"code": 1 if self.fail else 0})
        return out


def guard_calls(cam):
    return [c for call in cam.calls for c in call if c["cmd"] == "SetPtzGuard"]


def test_goto_guard_sends_setptzguard_topos_and_resets_dedup():
    cam = FakeCam()
    cam._last_sent = ("Right", 18)
    assert asyncio.run(cam.goto_guard()) is True
    calls = guard_calls(cam)
    assert len(calls) == 1
    assert calls[0]["param"] == {"PtzGuard": {"channel": 0, "cmdStr": "toPos"}}
    assert cam._last_sent == (None, None)


def test_goto_guard_returns_false_on_rejection():
    cam = FakeCam(fail=True)
    assert asyncio.run(cam.goto_guard()) is False


class FakePtzClient:
    def __init__(self):
        self.presets = []
        self.guards = 0

    async def goto_preset(self, preset_id, speed=32):
        self.presets.append(preset_id)
        return True

    async def goto_guard(self):
        self.guards += 1
        return True


def make_cam(home_guard):
    c = RTSPCam.__new__(RTSPCam)
    c.args = argparse.Namespace(
        ptz=True,
        ptz_home_preset=3,
        ptz_home_guard=home_guard,
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
    )
    c.logger = LOG
    c._ptz = FakePtzClient()
    return c


def test_home_drives_to_guard_when_flag_set():
    c = make_cam(home_guard=True)
    asyncio.run(c.ptz_preset({"function": "Home"}))
    assert c._ptz.guards == 1
    assert c._ptz.presets == []


def test_home_slot_drives_to_guard_when_flag_set():
    c = make_cam(home_guard=True)
    asyncio.run(c.ptz_preset({"action": "go", "index": -1}))
    assert c._ptz.guards == 1
    assert c._ptz.presets == []


def test_home_drives_to_preset_when_flag_unset():
    c = make_cam(home_guard=False)
    asyncio.run(c.ptz_preset({"function": "Home"}))
    assert c._ptz.presets == [3]
    assert c._ptz.guards == 0
