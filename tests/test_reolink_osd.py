"""Protect Overlay Information -> Reolink OSD (GetOsd/SetOsd).

Payload shape captured live from Protect (2026-12-11): per-stream blocks
``_1``..``_4`` with tag/enableDate/enableLogo/enableStreamerStatsLevel,
plus top-level ``overlayLocation``. Camera name is enabled iff the tag
is non-empty. Baseline Osd below is the E1's live value.
"""

import argparse
import asyncio
import copy
import logging

from unifi.cams.rtsp import RTSPCam
from unifi.reolink_isp import ReolinkIsp, osd_to_protect, plan_osd_write

LOG = logging.getLogger("test")

BASE_OSD = {
    "bgcolor": 0,
    "channel": 0,
    "osdChannel": {"enable": 0, "name": "Test Camera", "pos": ""},
    "osdTime": {"enable": 1, "pos": "Top Center"},
    "watermark": 0,
}

# The toggled-live capture: Time + Camera Name + Logo on, Bottom Right.
PAYLOAD_ON = {
    "_1": {
        "tag": "Test Camera",
        "enableDate": 1,
        "enableLogo": 1,
        "enableStreamerStatsLevel": 0,
    },
    "_2": {
        "tag": "Test Camera",
        "enableDate": 1,
        "enableLogo": 1,
        "enableStreamerStatsLevel": 0,
    },
    "datetimeFormat": "%Y-%m-%d  %r",
    "overlayLocation": "bottomRight",
}

# The connect-time baseline capture: everything off, tag empty, Top Left.
PAYLOAD_OFF = {
    "_1": {"tag": "", "enableDate": 0, "enableLogo": 0, "enableStreamerStatsLevel": 0},
    "datetimeFormat": "%Y-%m-%d  %r",
    "overlayLocation": "topLeft",
}


def test_plan_osd_write_maps_toggles_and_position():
    planned = plan_osd_write(PAYLOAD_ON, copy.deepcopy(BASE_OSD), "Fallback")
    assert planned["osdTime"] == {"enable": 1, "pos": "Lower Right"}
    # The firmware rejects both elements enabled at the same position
    # (SetOsd rspCode -4, verified live), so the name element takes the
    # same-row opposite corner while time keeps Protect's location.
    assert planned["osdChannel"] == {
        "enable": 1,
        "name": "Test Camera",
        "pos": "Lower Left",
    }
    assert planned["watermark"] == 1
    assert planned["bgcolor"] == 0
    assert planned["channel"] == 0


def test_plan_osd_write_empty_tag_disables_name_and_keeps_text():
    planned = plan_osd_write(PAYLOAD_OFF, copy.deepcopy(BASE_OSD), "Fallback")
    assert planned["osdChannel"]["enable"] == 0
    assert planned["osdChannel"]["name"] == "Test Camera"
    assert planned["osdTime"]["enable"] == 0
    assert planned["osdTime"]["pos"] == "Upper Left"
    assert planned["watermark"] == 0


def test_plan_osd_write_unknown_location_keeps_current_positions():
    payload = copy.deepcopy(PAYLOAD_ON)
    payload["overlayLocation"] = "middleOfNowhere"
    planned = plan_osd_write(payload, copy.deepcopy(BASE_OSD), "Fallback")
    assert planned["osdTime"]["pos"] == "Top Center"
    assert planned["osdChannel"]["pos"] == ""


def test_osd_to_protect_corners():
    osd = {
        "osdChannel": {"enable": 1, "name": "X", "pos": "Upper Right"},
        "osdTime": {"enable": 1, "pos": "Lower Left"},
        "watermark": 1,
    }
    # Time element wins the single Protect location when it is on.
    assert osd_to_protect(osd) == {
        "isDateEnabled": True,
        "isNameEnabled": True,
        "isLogoEnabled": True,
        "overlayLocation": "bottomLeft",
    }


def test_osd_to_protect_center_position_omits_location():
    osd = {
        "osdChannel": {"enable": 0, "name": "X", "pos": ""},
        "osdTime": {"enable": 1, "pos": "Top Center"},
        "watermark": 0,
    }
    result = osd_to_protect(osd)
    assert result["isDateEnabled"] is True
    assert result["isLogoEnabled"] is False
    assert "overlayLocation" not in result


def test_osd_to_protect_uses_name_position_when_time_off():
    osd = {
        "osdChannel": {"enable": 1, "name": "X", "pos": "Upper Left"},
        "osdTime": {"enable": 0, "pos": "Bottom Center"},
        "watermark": 0,
    }
    assert osd_to_protect(osd)["overlayLocation"] == "topLeft"


class FakeOsdIsp(ReolinkIsp):
    """Stateful Osd fake; ignores SetOsd when ignore_write is set."""

    def __init__(self, osd=None, ignore_write=False):
        super().__init__("cam", "u", "p", LOG)
        self.calls = []
        self.ignore_write = ignore_write
        self.set_delays = []
        self._applied = {}
        self.osd = copy.deepcopy(osd or BASE_OSD)

    async def get_anti_flicker(self):
        return "60HZ"

    async def _call(self, cmds):
        self.calls.append(cmds)
        out = []
        for c in cmds:
            if c["cmd"] == "GetOsd":
                out.append({"code": 0, "value": {"Osd": copy.deepcopy(self.osd)}})
            elif c["cmd"] == "SetOsd":
                if self.set_delays:
                    await asyncio.sleep(self.set_delays.pop(0))
                if not self.ignore_write:
                    self.osd = copy.deepcopy(c["param"]["Osd"])
                out.append({"code": 0})
            else:
                out.append({"code": 0})
        return out


def test_get_osd_returns_camera_dict():
    cam = FakeOsdIsp()
    assert asyncio.run(cam.get_osd()) == BASE_OSD


def test_set_osd_writes_nested_and_verifies():
    cam = FakeOsdIsp()
    planned = copy.deepcopy(BASE_OSD)
    planned["osdTime"] = {"enable": 0, "pos": "Upper Left"}
    planned["watermark"] = 1
    assert asyncio.run(cam.set_osd(planned)) is True
    assert cam.osd["watermark"] == 1
    sets = [c for call in cam.calls for c in call if c["cmd"] == "SetOsd"]
    assert sets[0]["param"] == {"Osd": planned}


def test_set_osd_reports_failure_when_write_does_not_stick():
    cam = FakeOsdIsp(ignore_write=True)
    planned = copy.deepcopy(BASE_OSD)
    planned["watermark"] = 1
    assert asyncio.run(cam.set_osd(planned)) is False


def _osd_cam(fake):
    c = RTSPCam.__new__(RTSPCam)
    c.args = argparse.Namespace(
        ptz=False,
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
        reolink_isp=True,
        reolink_scheme="https",
        name="Test Camera",
        protect_ring_user=None,
        protect_ring_password=None,
        host="nvr",
        mac="02:00:00:00:00:04",
    )
    c.logger = LOG
    c._msg_id = 0
    c._isp = fake
    return c


def test_osd_handler_applies_payload_and_replies_with_applied_state():
    fake = FakeOsdIsp()
    c = _osd_cam(fake)

    async def go():
        reply = await c.process_osd_settings(
            {"messageId": 7, "payload": copy.deepcopy(PAYLOAD_ON)}
        )
        await c._osd_task  # the camera write runs off the message loop
        return reply

    reply = asyncio.run(go())
    # Reply mirrors the toggles Protect asked for, stats always off.
    block = reply["payload"]["_1"]
    assert block["enableDate"] == 1
    assert block["enableLogo"] == 1
    assert block["tag"] == "Test Camera"
    assert block["enableStreamerStatsLevel"] == 0
    assert reply["payload"]["overlayLocation"] == "bottomRight"
    assert fake.osd["osdTime"] == {"enable": 1, "pos": "Lower Right"}
    assert fake.osd["watermark"] == 1
    assert c._osd_applied == {
        "isDateEnabled": True,
        "isNameEnabled": True,
        "isLogoEnabled": True,
        "overlayLocation": "bottomRight",
    }
    assert c._osd_known == c._osd_applied


def test_osd_handler_without_isp_flag_still_replies():
    fake = FakeOsdIsp()
    c = _osd_cam(fake)
    c.args.reolink_isp = False
    reply = asyncio.run(
        c.process_osd_settings({"messageId": 7, "payload": copy.deepcopy(PAYLOAD_ON)})
    )
    assert reply["payload"]["_1"]["enableDate"] == 1
    assert fake.osd == BASE_OSD  # untouched


def test_osd_handler_failure_leaves_known_for_poll_retry():
    fake = FakeOsdIsp(ignore_write=True)
    c = _osd_cam(fake)

    async def go():
        await c.process_osd_settings(
            {"messageId": 7, "payload": copy.deepcopy(PAYLOAD_ON)}
        )
        await c._osd_task

    asyncio.run(go())
    # Known is recorded before the apply; applied stays unset on failure
    # so the poll can retry the same desired state.
    assert c._osd_known == {
        "isDateEnabled": True,
        "isNameEnabled": True,
        "isLogoEnabled": True,
        "overlayLocation": "bottomRight",
    }
    assert getattr(c, "_osd_applied", None) != c._osd_known
    fake.ignore_write = False
    asyncio.run(c._sync_isp_once())
    assert c._osd_applied == c._osd_known


def test_osd_apply_tasks_run_in_push_order():
    fake = FakeOsdIsp()
    fake.set_delays = [0.3, 0]  # first write is slow, second is fast
    c = _osd_cam(fake)

    async def go():
        await c.process_osd_settings(
            {"messageId": 1, "payload": copy.deepcopy(PAYLOAD_ON)}
        )
        first = c._osd_task
        await c.process_osd_settings(
            {"messageId": 2, "payload": copy.deepcopy(PAYLOAD_OFF)}
        )
        await first
        await c._osd_task

    asyncio.run(go())
    # The later push (all off) must be the final camera state even though
    # its write was faster than the first push's.
    assert fake.osd["osdTime"]["enable"] == 0
    assert fake.osd["watermark"] == 0
