"""Optical-zoom advertisement and Protect zoomPosition -> camera zoom.

Protect derives its zoom slider range from featureFlags.zoom.steps and
the "xx" labels from zoom.ratio (canOpticalZoom from the opticalZoom
hello key). Dragging the slider PATCHes ispSettings.zoomPosition, which
the bridge must translate to the camera motor via a feedback loop.
Protect-wins at connect: the first zoomPosition push after a restart
drives the camera to Protect's stored percent (like native cameras);
Reolink-side zoom changes flow back via EventCommandStatus.
"""

import argparse
import asyncio
import logging
import time

from unifi.cams.rtsp import RTSPCam
from unifi.reolink_ptz import ReolinkPtz

LOG = logging.getLogger("test")


def make_cam(*options):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = parser.parse_args(["--source", "rtsp://192.0.2.10/main", *options])
    cam.logger = LOG
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = False
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.stream_fps = (20, 15)
    return cam


async def test_zoom_flags_advertised_when_steps_set():
    cam = make_cam("--ptz", "--ptz-zoom-steps", "27", "--ptz-zoom-ratio", "5")
    flags = await cam.get_feature_flags()
    assert flags["opticalZoom"] is True
    assert flags["canOpticalZoom"] is True
    assert flags["zoom"]["ratio"] == 5
    assert flags["zoom"]["steps"] == {"min": 0, "max": 27, "step": 1}


async def test_no_zoom_flags_by_default():
    cam = make_cam("--ptz")
    flags = await cam.get_feature_flags()
    assert "opticalZoom" not in flags
    assert "zoom" not in flags


async def test_ptz_advertises_vehicle_tracking_support():
    cam = make_cam("--ptz")
    flags = await cam.get_feature_flags()
    assert "PTZVehicleTracking" in flags["smartDetect"]
    assert "PTZTrackingTimeout" in flags["smartDetect"]


async def test_no_vehicle_tracking_support_without_ptz():
    cam = make_cam()
    flags = await cam.get_feature_flags()
    assert "PTZVehicleTracking" not in flags["smartDetect"]


async def test_no_vehicle_tracking_support_when_configured_off():
    cam = make_cam("--ptz", "--no-ptz-auto-track-vehicle")
    flags = await cam.get_feature_flags()
    assert "PTZVehicleTracking" not in flags["smartDetect"]
    assert "PTZTrackingTimeout" in flags["smartDetect"]


class FakeZoomCam(ReolinkPtz):
    def __init__(self):
        super().__init__("cam", "u", "p", LOG)
        self.pos = 0
        self.ops = []

    async def _post(self, query, body):
        out = []
        for c in body:
            if c["cmd"] == "Login":
                out.append({"code": 0, "value": {"Token": {"name": "t"}}})
            elif c["cmd"] == "GetZoomFocus":
                out.append(
                    {
                        "code": 0,
                        "value": {
                            "ZoomFocus": {
                                "channel": 0,
                                "zoom": {"pos": self.pos},
                                "focus": {"pos": 81},
                            }
                        },
                    }
                )
            elif c["cmd"] == "PtzCtrl":
                op = c["param"]["op"]
                self.ops.append(op)
                if op == "ZoomInc":
                    self.pos = min(27, self.pos + 2)
                elif op == "ZoomDec":
                    self.pos = max(0, self.pos - 2)
                out.append({"code": 0})
            else:
                out.append({"code": 0})
        return out


async def test_goto_zoom_position_feedback_loop():
    cam = FakeZoomCam()
    assert await cam.goto_zoom_position(6) is True
    assert cam.pos == 6
    assert cam.ops[-1] == "Stop"


async def test_goto_zoom_position_down():
    cam = FakeZoomCam()
    cam.pos = 20
    assert await cam.goto_zoom_position(10) is True
    assert cam.pos == 10


class FakeZoomClient:
    def __init__(self):
        self.targets = []

    async def goto_zoom_position(self, target):
        if callable(target):
            target = target()
        self.targets.append(target)
        return True

    async def get_zoom_position(self):
        return 21


def make_zoom_cam():
    c = make_cam("--ptz", "--ptz-zoom-steps", "27")
    c.args.reolink_ai_host = "cam"
    c.args.reolink_ai_user = "u"
    c.args.reolink_ai_password = "p"
    c.args.spotlight = False
    c.args.reolink_isp = False
    c._ptz = FakeZoomClient()
    c.sent_msgs = []

    async def send(msg):
        c.sent_msgs.append(msg)

    c.send = send
    return c


async def test_zoom_position_push_drives_including_first():
    # zoomPosition is a percent (0-100), not motor steps: 74% of 27 = 20.
    # First push after connect drives too (Protect-wins baseline).
    c = make_zoom_cam()
    await c.change_video_settings({"zoomPosition": 0})
    await asyncio.sleep(0.05)
    assert c._ptz.targets == [0]
    await c.change_video_settings({"zoomPosition": 74})
    await asyncio.sleep(0.05)
    assert c._ptz.targets == [0, 20]
    # Same value again: no re-drive.
    await c.change_video_settings({"zoomPosition": 74})
    await asyncio.sleep(0.05)
    assert c._ptz.targets == [0, 20]
    if getattr(c, "_zoom_task", None):
        await c._zoom_task


async def test_zoom_message_reaches_handler_without_response_expected():
    # Regression: Protect sends Zoom with responseExpected absent/false;
    # the dispatcher gate used to drop it before the handler.
    import json

    c = make_zoom_cam()
    sent = []

    async def send(msg):
        sent.append(msg)

    c.send = send
    msg = json.dumps(
        {
            "functionName": "Zoom",
            "messageId": 1,
            "responseExpected": False,
            "payload": {"action": "DIRECT", "position": 10, "speed": 50},
        }
    ).encode()
    await c.process(msg)
    await asyncio.sleep(0.05)
    assert c._ptz.targets == [10]
    if getattr(c, "_zoom_task", None):
        await c._zoom_task


async def test_ptz_zoom_message_normalized_position_is_steps():
    # Live payload: {"action":"direct","position":21,"speed":1000,
    # "scale":"normalized"} — position is absolute motor steps even
    # with scale=normalized (Protect persists round(pos/max*100)).
    c = make_zoom_cam()
    await c.ptz_zoom({"position": 21, "speed": 1000, "scale": "normalized"})
    await asyncio.sleep(0.05)
    assert c._ptz.targets == [21]
    if getattr(c, "_zoom_task", None):
        await c._zoom_task


async def test_sync_zoom_status_reports_actual_position():
    c = make_zoom_cam()
    sent = []

    async def send(msg):
        sent.append(msg)

    c.send = send
    await c._sync_zoom_status()
    assert sent[0]["functionName"] == "EventCommandStatus"
    assert sent[0]["payload"]["status"] == {
        "status": "Completed",
        "position": {"zoom": 21},
    }


async def test_zoom_worker_reports_status_on_completion():
    c = make_zoom_cam()
    cam = FakeZoomCam()
    c._ptz = cam
    sent = []

    async def send(msg):
        sent.append(msg)

    c.send = send
    c._drive_zoom_to(6)
    await asyncio.wait_for(c._zoom_task, timeout=10)
    assert cam.pos == 6
    statuses = [m for m in sent if m["functionName"] == "EventCommandStatus"]
    assert statuses[-1]["payload"]["status"]["position"]["zoom"] == 6


async def test_zoom_worker_retries_failed_drive():
    c = make_zoom_cam()
    attempts = []

    class FlakyClient(FakeZoomClient):
        async def goto_zoom_position(self, target):
            if callable(target):
                target = target()
            attempts.append(target)
            return len(attempts) >= 3

    c._ptz = FlakyClient()
    c._zoom_retry_s = 0.01
    c._drive_zoom_to(6)
    await asyncio.wait_for(c._zoom_task, timeout=10)
    assert attempts == [6, 6, 6]
    statuses = [m for m in c.sent_msgs if m["functionName"] == "EventCommandStatus"]
    assert statuses[-1]["payload"]["status"]["position"]["zoom"] == 6


async def test_ptz_zoom_message_direct_steps():
    c = make_zoom_cam()
    await c.ptz_zoom({"position": 10})
    await asyncio.sleep(0)
    assert c._ptz.targets == [10]
    if getattr(c, "_zoom_task", None):
        await c._zoom_task
