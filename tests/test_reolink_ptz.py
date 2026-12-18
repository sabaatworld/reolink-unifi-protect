"""Protect's PTZ joystick/zoom -> Reolink PtzCtrl, with a fake camera API only.

Sign conventions (x>0=right, y>0=up, z>0=zoom in), the "zoom and pan/tilt never arrive
together" shape, that diagonal pan/tilt ops are accepted but never move this camera, and that
its zoom pair is the opposite of the official doc's naming, were all read from a real Reolink
E1 Zoom during manual testing (session 2026-10-12), not guessed; see reolink_ptz.py's module
docstring.
"""

import argparse
import asyncio
import copy
import logging

import aiohttp
import pytest

from unifi.cams.rtsp import RTSPCam
from unifi.reolink_light import ReolinkLight
from unifi.reolink_ptz import (
    ReolinkPtz,
    _multipart_image_body,
    ffmpeg_thumbnail,
    plan_move,
)

LOG = logging.getLogger("test")


def test_deadzone_is_a_stop():
    assert plan_move(0, 0, 0) is None
    assert plan_move(5, -5, 10) is None


def test_cardinal_directions():
    assert plan_move(1000, 0, 0)[0] == "Right"
    assert plan_move(-1000, 0, 0)[0] == "Left"
    assert plan_move(0, 1000, 0)[0] == "Up"
    assert plan_move(0, -1000, 0)[0] == "Down"


def test_diagonal_drags_pick_the_dominant_axis_instead_of_a_diagonal_op():
    # Diagonal ops (LeftUp, RightDown, ...) are in the official doc and this camera's
    # GetAbility, and it answers code 0 for them, but never actually moves: confirmed by
    # sending one directly and watching the camera. So a diagonal-leaning drag has to
    # resolve to whichever cardinal axis is strongest, never a diagonal op.
    assert plan_move(1000, 999, 0)[0] == "Right"
    assert plan_move(999, 1000, 0)[0] == "Up"
    assert plan_move(-1000, -999, 0)[0] == "Left"
    assert plan_move(-999, -1000, 0)[0] == "Down"


def test_small_jitter_on_one_axis_stays_cardinal():
    assert plan_move(1000, 5, 0)[0] == "Right"
    assert plan_move(5, -1000, 0)[0] == "Down"


def test_pan_tilt_takes_priority_over_zoom():
    # Protect's own messages never mix them, but the mapping shouldn't assume that.
    op, _ = plan_move(1000, 0, 1000)
    assert op == "Right"


def test_zoom_direction_is_the_opposite_of_the_official_docs_naming():
    # The official doc says ZoomDec is zoom in and ZoomInc is zoom out, but on this camera
    # that's backwards: confirmed by commanding each op directly and watching it zoom the
    # wrong way. z>0 (what the UI treats as zoom in) has to map to ZoomInc here.
    assert plan_move(0, 0, 1000)[0] == "ZoomInc"
    assert plan_move(0, 0, -1000)[0] == "ZoomDec"


def test_speed_scales_from_the_strongest_axis():
    from unifi.reolink_ptz import MAX_SPEED

    assert plan_move(1000, 0, 0)[1] == MAX_SPEED
    assert plan_move(500, 0, 0)[1] == round(MAX_SPEED / 2)
    assert plan_move(20, 0, 0)[1] == 1  # at the deadzone edge, never 0


class FakeCam(ReolinkPtz):
    def __init__(self, fail=False, guard=None, ignore_guard=False, thumbnailer=None):
        super().__init__(
            "cam",
            "u",
            "p",
            LOG,
            thumbnailer=thumbnailer or (lambda snap: b"\xff\xd8\xff\xe0fake-thumb"),
        )
        self.fail = fail
        self.ignore_guard = ignore_guard
        self.guard = guard or {
            "benable": 0,
            "bexistPos": 1,
            "channel": 0,
            "timeout": 60,
        }
        self.calls = []
        # Firmware-faithful PTZ state (live-proven semantics: nested param
        # required for GetPtzCurPos/SetPtzPreset, plain param refused;
        # moves quantise to a minimum realisable step; Right increases
        # Ppos; Up increases Tpos — both live-verified).
        self.ppos = 100
        self.tpos = 50
        self.zpos = 540
        self.fpos = 457
        self.zoom = 0
        self.presets = {}
        self.move_step = None
        self.ignore_preset = False
        self.ignore_preset_name = False
        # Guard point is hidden camera-side state, distinct from the
        # current position: setPos+bSaveCurrentPos captures current into
        # it; toPos drives back to it (live-proven semantics).
        self.guard_pos = (0, 0)
        self.ignore_guard_capture = False
        self.fpos_drift = False
        # Thumbnail state (live-proven semantics: the camera stores image
        # files by name; SetPtzPreset/SetPtzGuard only reference them via
        # imgName — the file must arrive via ImportImg first).
        self.snap_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        self.images = {}
        self.import_calls = []
        self.fail_import = False

    def _move_delta(self, param):
        if self.move_step is not None:
            return self.move_step
        # Idealised steps by speed (live E1: speed1 ~17, speed3 ~350;
        # the exact values do not matter, only convergence per tier).
        return max(10, int(param.get("speed") or 0) * 20)

    async def _post(self, query, body):
        self.calls.append(body)
        out = []
        for c in body:
            if c["cmd"] == "Login":
                out.append({"code": 0, "value": {"Token": {"name": "t"}}})
            elif c["cmd"] == "GetPtzGuard":
                out.append({"code": 0, "value": {"PtzGuard": dict(self.guard)}})
            elif c["cmd"] == "SetPtzGuard":
                pg = c["param"]["PtzGuard"]
                if getattr(self, "fail_guard_write", False):
                    out.append({"code": 1})
                    continue
                if not self.ignore_guard and not self.fail:
                    for key, value in pg.items():
                        if key != "channel":
                            self.guard[key] = value
                if not self.fail:
                    if (
                        pg.get("cmdStr") == "setPos"
                        and pg.get("bSaveCurrentPos") == 1
                        and not self.ignore_guard_capture
                    ):
                        self.guard_pos = (self.ppos, self.tpos)
                    elif pg.get("cmdStr") == "toPos":
                        self.ppos, self.tpos = self.guard_pos
                out.append({"code": 1 if self.fail else 0})
            elif c["cmd"] == "GetPtzCurPos":
                if "PtzCurPos" not in c["param"]:
                    out.append({"code": 1, "error": {"rspCode": -1}})
                else:
                    if self.fpos_drift:
                        self.fpos += 1
                    out.append(
                        {
                            "code": 0,
                            "value": {
                                "PtzCurPos": {
                                    "channel": 0,
                                    "Ppos": self.ppos,
                                    "Tpos": self.tpos,
                                    "Zpos": self.zpos,
                                    "Fpos": self.fpos,
                                }
                            },
                        }
                    )
            elif c["cmd"] == "GetZoomFocus":
                out.append(
                    {
                        "code": 1 if self.fail else 0,
                        "value": {"ZoomFocus": {"zoom": {"pos": self.zoom}}},
                    }
                )
            elif c["cmd"] == "SetPtzPreset":
                pp = c["param"].get("PtzPreset")
                if pp is None:
                    out.append({"code": 1, "error": {"rspCode": -1}})
                else:
                    if not self.ignore_preset and not self.fail:
                        if pp.get("enable") == 1:
                            self.presets[pp["id"]] = {
                                "enable": 1,
                                "name": (
                                    ""
                                    if self.ignore_preset_name
                                    else pp.get("name", "")
                                ),
                                "imgName": pp.get("imgName", ""),
                                "ppos": self.ppos,
                                "tpos": self.tpos,
                            }
                        else:
                            self.presets[pp["id"]] = {
                                "enable": 0,
                                "name": "",
                                "imgName": pp.get("imgName", ""),
                                "ppos": 0,
                                "tpos": 0,
                            }
                    out.append({"code": 1 if self.fail else 0})
            elif c["cmd"] == "GetPtzPreset":
                slots = [
                    {
                        "channel": 0,
                        "id": i,
                        "enable": (self.presets.get(i) or {}).get("enable", 0),
                        "name": (self.presets.get(i) or {}).get("name", ""),
                        "imgName": (self.presets.get(i) or {}).get("imgName", ""),
                    }
                    for i in range(64)
                ]
                out.append({"code": 0, "value": {"PtzPreset": slots}})
            elif c["cmd"] == "PtzCtrl":
                if not self.fail:
                    op = c["param"].get("op")
                    delta = self._move_delta(c["param"])
                    if op == "Right":
                        self.ppos += delta
                    elif op == "Left":
                        self.ppos -= delta
                    elif op == "Up":
                        self.tpos += delta
                    elif op == "Down":
                        self.tpos -= delta
                    elif op == "ZoomInc":
                        self.zoom = min(27, self.zoom + 1)
                    elif op == "ZoomDec":
                        self.zoom = max(0, self.zoom - 1)
                    elif op == "ToPos":
                        saved = self.presets.get(c["param"].get("id")) or {}
                        if saved.get("enable") == 1:
                            self.ppos, self.tpos = saved["ppos"], saved["tpos"]
                out.append({"code": 1 if self.fail else 0})
            elif c["cmd"] == "ExportImg":
                # Live-proven: nested param required; absent file -> -13.
                img = c["param"].get("ExportImg")
                if img is None:
                    out.append({"code": 1, "error": {"rspCode": -1}})
                elif img.get("FileName", "") in self.images:
                    out.append({"code": 0, "value": {}})
                else:
                    out.append(
                        {
                            "code": 1,
                            "error": {"rspCode": -13, "detail": "set config failed"},
                        }
                    )
            elif c["cmd"] == "DeleteImg":
                # Live-proven: nested FileName; absent file -> -13.
                img = c["param"].get("DeleteImg")
                if img is None or self.fail:
                    out.append({"code": 1, "error": {"rspCode": -1}})
                elif img.get("FileName", "") in self.images:
                    self.images.pop(img["FileName"])
                    out.append({"code": 0})
                else:
                    out.append(
                        {
                            "code": 1,
                            "error": {"rspCode": -13, "detail": "set config failed"},
                        }
                    )
            else:
                out.append({"code": 1 if self.fail else 0})
        return out

    async def _get_raw(self, query):
        if "cmd=Snap" in query:
            return b"[]" if self.fail else self.snap_bytes
        return b""

    async def _post_form(self, query, filename, blob):
        self.import_calls.append((query, filename, blob))
        if self.fail or self.fail_import:
            return [{"code": 1, "error": {"rspCode": -4}}]
        parts = filename.split("&")
        if len(parts) != 4 or not parts[0]:
            return [{"code": 1, "error": {"rspCode": -4}}]
        self.images[parts[1]] = blob
        return [{"code": 0, "value": {"rspCode": 200}}]


def sent_ops(cam):
    return [
        c["param"]["op"] for call in cam.calls for c in call if c["cmd"] == "PtzCtrl"
    ]


def sent_speeds(cam):
    return [
        c["param"].get("speed")
        for call in cam.calls
        for c in call
        if c["cmd"] == "PtzCtrl"
    ]


def test_continuous_move_sends_the_op():
    cam = FakeCam()
    asyncio.run(cam.continuous_move(1000, 0, 0))
    assert sent_ops(cam) == ["Right"]


def test_identical_op_and_speed_is_not_resent():
    cam = FakeCam()
    asyncio.run(cam.continuous_move(1000, 0, 0))
    # x=995 rounds to the same speed as x=1000 (18): a genuine no-op tick, not just
    # the same direction, so it must not cause a second send.
    asyncio.run(
        cam.continuous_move(995, 5, 0)
    )  # still "Right" at the same speed: y=5 is inside the deadzone
    assert sent_ops(cam) == ["Right"]


def test_speed_change_mid_hold_is_resent():
    # Regression for the bug where a held direction kept whatever speed the first
    # tick sent: Reolink has no speed-only update, so a weaker/stronger push in the
    # same direction must still issue a new PtzCtrl, not be deduped away.
    cam = FakeCam()
    asyncio.run(cam.continuous_move(1000, 0, 0))
    asyncio.run(cam.continuous_move(500, 0, 0))
    assert sent_ops(cam) == ["Right", "Right"]
    assert sent_speeds(cam)[0] != sent_speeds(cam)[1]


def test_release_sends_stop_once():
    cam = FakeCam()
    asyncio.run(cam.continuous_move(1000, 0, 0))
    asyncio.run(cam.continuous_move(0, 0, 0))
    asyncio.run(cam.continuous_move(0, 0, 0))
    assert sent_ops(cam) == ["Right", "Stop"]


def test_failed_op_is_retried_next_tick():
    cam = FakeCam(fail=True)
    asyncio.run(cam.continuous_move(1000, 0, 0))
    cam.fail = False
    asyncio.run(cam.continuous_move(1000, 0, 0))
    assert sent_ops(cam) == ["Right", "Right"]


def make_ptz_cam(ptz_flag=True, host="cam"):
    c = RTSPCam.__new__(RTSPCam)
    c.args = argparse.Namespace(
        ptz=ptz_flag, reolink_ai_host=host, reolink_ai_user="u", reolink_ai_password="p"
    )
    c.logger = LOG
    return c


def test_rtspcam_hook_off_without_ptz_flag():
    c = make_ptz_cam(ptz_flag=False)
    asyncio.run(c.continuous_move(1000, 0, 0))
    assert not hasattr(c, "_ptz_task")


def test_rtspcam_hook_off_without_camera_host():
    c = make_ptz_cam(host=None)
    asyncio.run(c.continuous_move(1000, 0, 0))
    assert not hasattr(c, "_ptz_task")


def test_rtspcam_hook_never_cancels_an_in_flight_request_and_drains_the_next_tick():
    # The first cut of this cancelled the in-flight request on every new tick; since
    # Protect sends ticks faster than an HTTP round trip, no request ever survived long
    # enough to reach the camera. The worker must let each send finish, then
    # automatically pick up whatever tick is now latest, with no further message needed.
    c = make_ptz_cam()
    sent = []
    started = asyncio.Event()
    finish = asyncio.Event()

    class SlowPtz:
        async def continuous_move(self_inner, x, y, z):
            started.set()
            await finish.wait()
            sent.append((x, y, z))

    c._ptz = SlowPtz()

    async def scenario():
        await c.continuous_move(1000, 0, 0)
        await started.wait()  # the worker has genuinely picked this up and is blocked
        first = c._ptz_task
        await c.continuous_move(0, 1000, 0)  # must not cancel the in-flight send
        finish.set()
        await first
        return first

    first = asyncio.run(scenario())
    assert not first.cancelled()
    assert sent == [(1000, 0, 0), (0, 1000, 0)]


def test_rtspcam_hook_coalesces_ticks_that_arrive_while_sending():
    # The send already in flight (100,0,0) isn't cancelled and still completes, but a
    # middle tick (200,0,0) that lands before the worker reads the next one is coalesced
    # away by (300,0,0) rather than being queued and sent too.
    c = make_ptz_cam()
    sent = []
    started = asyncio.Event()
    finish = asyncio.Event()

    class SlowPtz:
        async def continuous_move(self_inner, x, y, z):
            started.set()
            await finish.wait()
            sent.append((x, y, z))

    c._ptz = SlowPtz()

    async def scenario():
        await c.continuous_move(100, 0, 0)
        await started.wait()  # the worker is now sending (100,0,0)
        await c.continuous_move(200, 0, 0)  # superseded before the worker reads again
        await c.continuous_move(300, 0, 0)
        finish.set()
        await c._ptz_task

    asyncio.run(scenario())
    assert sent == [(100, 0, 0), (300, 0, 0)]


def test_protect_continuous_move_message_reaches_the_hook_through_process():
    # Real regression: ContinuousMove always has responseExpected=False, and process()'s
    # early-return guard (for messages needing no reply) didn't list it as one that still
    # needs ACTING on, so every joystick tick was silently dropped before reaching any
    # handler. This exercises the real dispatcher, not just the hook directly.
    import json

    c = make_ptz_cam()
    calls = []

    async def hook(x, y, z):
        calls.append((x, y, z))

    c.continuous_move = hook
    msg = json.dumps(
        {
            "functionName": "ContinuousMove",
            "messageId": 1,
            "responseExpected": False,
            "payload": {"x": 500, "y": -250, "z": 0},
        }
    )
    asyncio.run(c.process(msg.encode()))
    assert calls == [(500, -250, 0)]


class _Resp:
    def __init__(self, fail):
        self.fail = fail

    async def __aenter__(self):
        if self.fail:
            raise aiohttp.ServerDisconnectedError()
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return [{"code": 0}]


def _fake_sessions(monkeypatch, fail_first_post=False):
    made = []

    class Session:
        def __init__(self):
            self.closed = False
            self.posts = 0
            made.append(self)

        def post(self, *a, **kw):
            self.posts += 1
            return _Resp(fail_first_post and len(made) == 1)

        async def close(self):
            self.closed = True

    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    return made


def test_commands_share_one_kept_alive_connection(monkeypatch):
    # A fresh TLS handshake per PtzCtrl took ~420 ms vs ~100 ms reused, so Stop landed
    # late and quick jogs overshot.
    made = _fake_sessions(monkeypatch)
    ptz = ReolinkPtz("cam", "u", "p", LOG)

    async def go():
        for _ in range(3):
            await ptz._post("token=t", [])
        await ptz.close()

    asyncio.run(go())
    assert len(made) == 1 and made[0].posts == 3 and made[0].closed


def test_dropped_connection_reconnects_once(monkeypatch):
    made = _fake_sessions(monkeypatch, fail_first_post=True)
    ptz = ReolinkPtz("cam", "u", "p", LOG)
    res = asyncio.run(ptz._post("token=t", []))
    assert res == [{"code": 0}]
    assert len(made) == 2 and made[0].closed


def _home_cam():
    c = make_ptz_cam()
    c.args.ptz_home_preset = 0
    c.args.ptz_zoom_steps = 27
    # This instance's geometry as unit config (measured values in
    # PROTOCOL-NOTES 6.4) — per-camera config, not code constants.
    c.args.ptz_range_pan = "0,7240"
    c.args.ptz_range_tilt = "0,945"
    c.args.ptz_pan_travel_deg = 355.0
    c.args.ptz_tilt_travel_deg = 50.0
    c.sent = []
    c.gotos = []
    c.guard_gotos = []
    c.guard_captures = []
    c.guard_capture_ok = True
    c.captures = []
    c.deletes = []
    c.renames = []
    c.rename_ok = True
    c.camera_names = {}
    c.enabled_ids = set()
    c.pos = None

    async def send(msg):
        c.sent.append(msg)

    class Client:
        async def goto_preset(self_inner, preset_id, speed=32):
            c.gotos.append(preset_id)
            return True

        async def goto_guard(self_inner):
            c.guard_gotos.append(True)
            return True

        async def capture_guard(self_inner):
            c.guard_captures.append(True)
            return c.guard_capture_ok

        async def preset_enabled(self_inner, preset_id):
            return preset_id in c.enabled_ids

        async def delete_preset(self_inner, preset_id):
            c.deletes.append(preset_id)
            c.enabled_ids.discard(preset_id)
            return True

        async def get_ptz_position(self_inner):
            return c.pos

        async def set_preset_from_current(self_inner, preset_id, name, thumbnail=True):
            c.captures.append((preset_id, name))
            c.enabled_ids.add(preset_id)
            c.camera_names[preset_id] = name
            return True

        async def preset_entry(self_inner, preset_id):
            return {
                "id": preset_id,
                "enable": 1 if preset_id in c.enabled_ids else 0,
                "name": c.camera_names.get(preset_id, ""),
                "imgName": "",
            }

        async def preset_entries(self_inner):
            return [
                {
                    "id": i,
                    "enable": 1 if i in c.enabled_ids else 0,
                    "name": c.camera_names.get(i, ""),
                    "imgName": "",
                }
                for i in range(64)
            ]

        async def rename_preset_from_current(
            self_inner, preset_id, name, expected=None
        ):
            c.renames.append((preset_id, name))
            if expected is not None and c.pos is not None:
                if (c.pos.get("ppos"), c.pos.get("tpos")) != (expected[0], expected[1]):
                    return False
            if c.rename_ok:
                c.camera_names[preset_id] = name
            return c.rename_ok

    c.send = send
    c._ptz = Client()
    c.gen_msg_id = lambda: 1
    return c


def _msg(fn, payload, expected=False, mid=7):
    import json

    return json.dumps(
        {
            "functionName": fn,
            "messageId": mid,
            "responseExpected": expected,
            "payload": payload,
        }
    ).encode()


def test_get_current_position_reply_has_steps_for_protect_to_build_its_home_preset():
    # Protect crashed ("reading 'pan'") because we echoed the request, which has no steps.
    c = _home_cam()
    asyncio.run(
        c.process(_msg("GetCurrentPosition", {"inDegree": True, "inSteps": True}, True))
    )
    reply = c.sent[0]["payload"]
    assert set(reply["steps"]) >= {"pan", "tilt", "zoom", "focus"}
    assert set(reply["degrees"]) >= {"pan", "tilt", "zoom"}


def test_get_current_position_reports_real_steps_and_scaled_degrees():
    c = _home_cam()

    async def get_ptz_position():
        return {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 9}

    async def get_zoom_position():
        return 9

    c._ptz.get_ptz_position = get_ptz_position
    c._ptz.get_zoom_position = get_zoom_position
    asyncio.run(
        c.process(_msg("GetCurrentPosition", {"inDegree": True, "inSteps": True}, True))
    )
    reply = c.sent[0]["payload"]
    assert reply["steps"] == {"pan": 3780, "tilt": 443, "zoom": 9, "focus": 457}
    # Configured scales: pan 355/7240, tilt 50/945 (see PROTOCOL-NOTES 6.4).
    assert reply["degrees"] == {"pan": 185, "tilt": 23, "zoom": 0}
    assert reply["inDegree"] is True and reply["inSteps"] is True


def test_get_current_position_read_failure_falls_back_to_origin():
    c = _home_cam()

    async def boom():
        raise RuntimeError("camera rebooting")

    c._ptz.get_ptz_position = boom
    reply = asyncio.run(c.ptz_position())
    assert reply["steps"] == {"pan": 0, "tilt": 0, "zoom": 0, "focus": 0}
    assert reply["degrees"] == {"pan": 0, "tilt": 0, "zoom": 0}


def test_degree_scales_come_from_config_travel_and_range():
    # Scales are gear ratios (configured travel degrees / configured
    # operational steps) — per-camera config, never code constants.
    c = _home_cam()
    scales = c._degree_scales()
    assert scales["pan"] == 355.0 / 7240
    assert scales["tilt"] == 50.0 / 945
    # Unconfigured or invalid range/travel: neutral fallback scale.
    c.args.ptz_range_pan = ""
    c.args.ptz_pan_travel_deg = 0.0
    assert c._degree_scales()["pan"] == 0.1
    assert c._ptz_ranges()["pan"] is None
    c.args.ptz_range_pan = "7240,0"
    c.args.ptz_pan_travel_deg = 355.0
    assert c._ptz_ranges()["pan"] is None
    assert c._degree_scales()["pan"] == 0.1


def test_home_view_goto_drives_the_cameras_default_preset():
    c = _home_cam()
    c.args.ptz_home_preset = 3
    # responseExpected False must still reach the handler (same trap as ContinuousMove).
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": -1})))
    assert c.gotos == [3]


def test_home_view_goto_is_found_inside_an_item_too():
    c = _home_cam()
    asyncio.run(c.process(_msg("Preset", {"action": "go", "item": {"index": -1}})))
    assert c.gotos == [0]


def test_setting_the_home_preset_does_not_move_the_camera():
    c = _home_cam()
    payload = {"action": "set", "item": {"index": -1, "name": "Home view", "pan": 0}}
    asyncio.run(c.process(_msg("Preset", payload, expected=True)))
    assert c.gotos == []
    assert c.sent  # still acknowledged so Protect does not stall


def test_other_protect_presets_are_not_mapped():
    # No coords, no mapping, nothing verified: a logged no-op.
    c = _home_cam()
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 2})))
    assert c.gotos == []


def _preset_config(c, **item):
    item.setdefault("index", 0)
    item.setdefault("name", "Preset 1")
    asyncio.run(c.process(_msg("Preset", {"action": "config", "items": [item]})))


def test_preset_config_coords_are_captured_per_index():
    c = _home_cam()
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert c._preset_coords[0] == {
        "pan": 3780,
        "tilt": 443,
        "zoom": 2,
        "focus": 457,
        "name": "Preset 1",
    }


def test_preset_config_at_current_view_fallback_captures_camera_preset():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert c.captures == [(0, "Preset 1")]
    record = c._preset_records[0]
    assert record["camera_preset_id"] == 0
    assert record["captured_by"] == "config"
    assert record["steps"] == {"pan": 3780, "tilt": 443, "zoom": 2, "focus": 457}


def test_preset_config_fallback_capture_uses_id_offset():
    c = _home_cam()
    c.args.ptz_preset_id_offset = 1
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert c.captures == [(1, "Preset 1")]


def test_preset_config_never_captures_zero_or_mismatched_coords():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 2}
    _preset_config(c, pan=0, tilt=0, zoom=0, focus=0)  # legacy zero slot
    assert c.captures == []
    _preset_config(c, pan=100, tilt=100, zoom=0, focus=0)  # not at that view
    assert c.captures == []


def test_preset_recall_mapped_index_uses_camera_preset():
    c = _home_cam()
    c.args.ptz_preset_map = "1:5"
    c.enabled_ids = {5}
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 1})))
    assert c.gotos == [5]


def test_preset_recall_mapped_but_not_enabled_is_no_op():
    c = _home_cam()
    c.args.ptz_preset_map = "1:5"
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 1})))
    assert c.gotos == []


def test_preset_recall_captured_index_uses_camera_preset():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    c.gotos.clear()
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == [0]


def test_preset_recall_record_id_survives_offset_change():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    c.args.ptz_preset_id_offset = 5  # config changed after capture
    c.gotos.clear()
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == [0]


def test_preset_recall_unmapped_without_verified_preset_is_no_op():
    c = _home_cam()
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == []


def test_preset_recall_derived_verified_after_restart():
    # Bridge restarted (no in-memory record), camera preset persists:
    # derived id is verified by readback before any ToPos.
    c = _home_cam()
    c.enabled_ids = {0}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == [0]


def test_preset_recall_zero_coords_is_a_no_op_even_if_preset_exists():
    c = _home_cam()
    c.enabled_ids = {0}
    _preset_config(c, pan=0, tilt=0, zoom=0, focus=0)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == [] and c.captures == []


def test_preset_recall_genuine_zero_record_applies():
    # A save-time capture AT (0,0) is genuine: the verified record
    # distinguishes it from a legacy zero slot.
    c = _home_cam()
    c._preset_records = {
        0: {
            "slot": 0,
            "name": "Preset 1",
            "steps": {"pan": 0, "tilt": 0, "zoom": 0, "focus": 0},
            "pct": {"pan": None, "tilt": None, "zoom": None},
            "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
            "camera_preset_id": 3,
            "captured_by": "save",
        }
    }
    c.enabled_ids = {3}
    _preset_config(c, pan=0, tilt=0, zoom=0, focus=0)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": 0})))
    assert c.gotos == [3]


def test_preset_config_mismatch_clears_verified_and_deletes_bridge_preset():
    c = _home_cam()
    c._preset_records = {
        0: {
            "slot": 0,
            "name": "Preset 1",
            "steps": {"pan": 100, "tilt": 50, "zoom": 0, "focus": 0},
            "pct": {"pan": None, "tilt": None, "zoom": None},
            "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
            "camera_preset_id": 2,
            "captured_by": "save",
        }
    }
    c.enabled_ids = {2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert c._preset_records[0]["camera_preset_id"] is None
    assert c.deletes == [2]


def test_preset_config_mismatch_never_deletes_manual_preset():
    c = _home_cam()
    c._preset_records = {
        0: {
            "slot": 0,
            "name": "Preset 1",
            "steps": {"pan": 100, "tilt": 50, "zoom": 0, "focus": 0},
            "pct": {"pan": None, "tilt": None, "zoom": None},
            "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
            "camera_preset_id": 2,
            "captured_by": None,
        }
    }
    c.enabled_ids = {2}
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert c._preset_records[0]["camera_preset_id"] is None
    assert c.deletes == []


def test_home_set_captures_guard_in_background():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 540, "zoom_steps": 0}

    async def scenario():
        await c.process(
            _msg(
                "Preset",
                {"action": "set", "item": {"index": -1, "pan": 3780, "tilt": 443}},
                expected=True,
            )
        )
        await c._home_capture_task

    asyncio.run(scenario())
    assert c.guard_captures == [True]
    assert c.gotos == [] and c.guard_gotos == []


def test_home_set_capture_skips_when_camera_moved():
    c = _home_cam()
    c.pos = {"ppos": 100, "tpos": 50, "fpos": 457, "zpos": 540, "zoom_steps": 0}

    async def scenario():
        await c.process(
            _msg(
                "Preset",
                {"action": "set", "item": {"index": -1, "pan": 3780, "tilt": 443}},
                expected=True,
            )
        )
        await c._home_capture_task

    asyncio.run(scenario())
    assert c.guard_captures == []


def test_home_go_uses_guard_when_flagged_even_with_coords():
    c = _home_cam()
    c.args.ptz_home_guard = True
    _preset_config(c, index=-1, name="Home view", pan=3780, tilt=443, zoom=0, focus=0)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": -1})))
    assert c.guard_gotos == [True] and c.gotos == []


def test_home_go_uses_home_preset_when_unflagged():
    c = _home_cam()
    c.args.ptz_home_preset = 3
    _preset_config(c, index=-1, name="Home view", pan=3780, tilt=443, zoom=0, focus=0)
    asyncio.run(c.process(_msg("Preset", {"action": "go", "index": -1})))
    assert c.gotos == [3] and c.guard_gotos == []


def test_ptz_ranges_and_pct():
    c = _home_cam()
    ranges = c._ptz_ranges()
    assert ranges["pan"] == (0, 7240)
    assert ranges["tilt"] == (0, 945)
    assert ranges["zoom"] == (0, 27)
    c.args.ptz_zoom_steps = 0
    assert c._ptz_ranges()["zoom"] is None
    # Ranges come from this instance's config, not code.
    c.args.ptz_range_pan = "10,110"
    assert c._ptz_ranges()["pan"] == (10, 110)
    c.args.ptz_range_pan = "junk"
    assert c._ptz_ranges()["pan"] is None
    assert c._pct(3620, (0, 7240)) == 50.0
    assert c._pct(472, (0, 945)) == 49.95
    assert c._pct(10, None) is None


class _FakeResp:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return ""


class _FakePresetSession:
    """Routes by URL substring; counts preset GETs. ``preset_statuses``
    is a queue consumed per preset GET (last value repeats)."""

    def __init__(self, presets, home, preset_statuses=(200,)):
        self.presets = presets
        self.home = home
        self.preset_statuses = list(preset_statuses)
        self.preset_gets = 0
        self.closed = False

    def get(self, url, **kw):
        if "ptz/preset" in url:
            self.preset_gets += 1
            status = (
                self.preset_statuses.pop(0)
                if len(self.preset_statuses) > 1
                else self.preset_statuses[0]
            )
            return _FakeResp(status, self.presets if status == 200 else {})
        if "ptz/home" in url:
            if self.home is None:
                return _FakeResp(404, {})
            return _FakeResp(200, self.home)
        return _FakeResp(200, [{"id": "cam1", "mac": "AABBCCDDEEFF"}])

    async def close(self):
        self.closed = True


def _api_entry(slot, pan, tilt, zoom=2, focus=457, name=None, eid=None):
    return {
        "id": eid or f"e{slot}",
        "camera": "cam1",
        "name": name or f"Preset {slot + 1}",
        "slot": slot,
        "ptz": {"pan": pan, "tilt": tilt, "zoom": zoom, "focus": focus},
        "snapshot": f"/snap/{slot}?hash=h{slot}",
    }


def _norm_wire(entry):
    ptz = entry["ptz"]
    return {
        "id": entry.get("id"),
        "slot": entry["slot"],
        "name": entry["name"],
        "pan": ptz["pan"],
        "tilt": ptz["tilt"],
        "zoom": ptz["zoom"],
        "focus": ptz["focus"],
    }


def _wire_fetch(c, preset_pages, home=None):
    """Monkeypatch _fetch_protect_presets to serve preset_pages in
    order (last repeats), normalised like the real fetch; home is a
    raw API-shaped object or None."""
    state = {"i": 0}

    async def fake():
        page = preset_pages[min(state["i"], len(preset_pages) - 1)]
        state["i"] += 1
        return ([_norm_wire(e) for e in page], _norm_wire(home) if home else None)

    c._fetch_protect_presets = fake
    return state


def test_poll_primes_without_capture():
    c = _home_cam()
    # Camera sits exactly at the preset view: a capture here would be
    # wrong (priming must never capture), so [] proves the priming rule.
    # (Later non-prime polls may retry-capture unverified presets —
    # see test_poll_retry_captures_missed_save_at_view.)
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(c, [[_api_entry(0, 3780, 443)]])
    asyncio.run(c._poll_preset_changes("slow"))
    assert c.captures == []


def test_poll_retry_captures_missed_save_at_view():
    # Slot 1 saved, but the user jogged away before the save-time
    # capture check (skip: camera moved). On a later poll where the
    # camera sits exactly at slot 1's coords, retry captures it.
    c = _home_cam()
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, name="Preset 1")],
            [
                _api_entry(0, 100, 100, name="Preset 1"),
                _api_entry(1, 200, 200, name="Preset 2"),
            ],
        ],
    )
    c.pos = {"ppos": 999, "tpos": 999, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    asyncio.run(c._poll_preset_changes("fast"))  # slot 1 diff, camera elsewhere
    assert c.captures == []
    c.pos = {"ppos": 200, "tpos": 200, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    asyncio.run(c._poll_preset_changes("slow"))  # no diff, retry fires
    assert c.captures == [(1, "Preset 2")]
    assert c._preset_records[1]["camera_preset_id"] == 1
    assert c._preset_records[1]["captured_by"] == "save"


def test_poll_retry_no_capture_when_camera_elsewhere():
    c = _home_cam()
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, name="Preset 1")],
            [
                _api_entry(0, 100, 100, name="Preset 1"),
                _api_entry(1, 200, 200, name="Preset 2"),
            ],
        ],
    )
    c.pos = {"ppos": 999, "tpos": 999, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    asyncio.run(c._poll_preset_changes("slow"))
    asyncio.run(c._poll_preset_changes("fast"))  # missed capture
    asyncio.run(c._poll_preset_changes("slow"))  # retry pass, still elsewhere
    assert c.captures == []
    assert 1 not in c._preset_records


def test_poll_diff_captures_at_saved_view_with_pct():
    c = _home_cam()
    _wire_fetch(
        c,
        [[_api_entry(0, 100, 100)], [_api_entry(0, 4900, 472, zoom=7, focus=9)]],
    )
    c.pos = {"ppos": 4900, "tpos": 472, "fpos": 9, "zpos": 0, "zoom_steps": 7}
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    asyncio.run(c._poll_preset_changes("fast"))  # diff -> capture
    assert c.captures == [(0, "Preset 1")]
    record = c._preset_records[0]
    assert record["captured_by"] == "save"
    assert record["camera_preset_id"] == 0
    assert record["pct"]["pan"] == round(100 * 4900 / 7240, 2)
    assert record["pct"]["tilt"] == round(100 * 472 / 945, 2)
    assert record["pct"]["zoom"] == round(100 * 7 / 27, 2)


def test_poll_diff_skips_when_camera_moved_and_clears_stale():
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [[_api_entry(0, 100, 100)], [_api_entry(0, 4900, 472)]],
    )
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    c._preset_records[0] = {
        "slot": 0,
        "name": "Preset 1",
        "steps": {"pan": 100, "tilt": 100, "zoom": 2, "focus": 457},
        "pct": {"pan": None, "tilt": None, "zoom": None},
        "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
        "camera_preset_id": 0,
        "captured_by": "save",
    }
    c.enabled_ids = {0}
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []
    assert c._preset_records[0]["camera_preset_id"] is None
    assert c.deletes == [0]


def test_poll_diff_skips_on_move_generation_change():
    c = _home_cam()
    _wire_fetch(
        c,
        [[_api_entry(0, 100, 100)], [_api_entry(0, 4900, 472)]],
    )
    asyncio.run(c._poll_preset_changes("slow"))

    async def moved_pos():
        c._ptz_move_generation = getattr(c, "_ptz_move_generation", 0) + 1
        return {"ppos": 4900, "tpos": 472, "fpos": 457, "zpos": 0, "zoom_steps": 2}

    c._ptz.get_ptz_position = moved_pos
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []


def test_poll_deleted_slot_clears_record():
    c = _home_cam()
    _wire_fetch(c, [[_api_entry(0, 100, 100)], []])
    asyncio.run(c._poll_preset_changes("slow"))
    c._preset_records[0] = {
        "slot": 0,
        "name": "Preset 1",
        "steps": {"pan": 100, "tilt": 100, "zoom": 2, "focus": 457},
        "pct": {"pan": None, "tilt": None, "zoom": None},
        "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
        "camera_preset_id": 0,
        "captured_by": "save",
    }
    asyncio.run(c._poll_preset_changes("slow"))
    assert 0 not in c._preset_records
    assert c.deletes == [0]
    assert c.captures == []


def test_poll_name_and_focus_only_changes_do_not_capture():
    c = _home_cam()
    c.pos = {"ppos": 100, "tpos": 100, "fpos": 2, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, focus=1, name="Old name")],
            [_api_entry(0, 100, 100, focus=2, name="New name")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    c._preset_records[0] = {
        "slot": 0,
        "name": "Old name",
        "steps": {"pan": 100, "tilt": 100, "zoom": 2, "focus": 1},
        "pct": {"pan": None, "tilt": None, "zoom": None},
        "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
        "camera_preset_id": None,
        "captured_by": None,
    }
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []
    assert c._preset_records[0]["name"] == "New name"
    assert c._preset_records[0]["steps"]["focus"] == 2


def _tour_setup(c):
    """Camera elsewhere (position P); preset views for the tour legs."""
    away = {"ppos": 500, "tpos": 600, "fpos": 1, "zpos": 0, "zoom_steps": 5}
    target = {"ppos": 100, "tpos": 100, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    c.pos = dict(away)
    views = {0: dict(target), 63: dict(away)}

    async def goto_preset(preset_id, speed=32):
        c.gotos.append(preset_id)
        c.pos = dict(views[preset_id])
        return True

    c._ptz.goto_preset = goto_preset
    return away


def test_poll_name_only_tours_to_rename_when_camera_elsewhere():
    c = _home_cam()
    away = _tour_setup(c)
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, name="Old name")],
            [_api_entry(0, 100, 100, name="New name")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    _seed_record(c, 0, 100, 100, 0, name="Old name")
    c.camera_names[0] = "Old name"
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.renames == [(0, "New name")]
    assert c.gotos == [0, 63]  # to the preset, then back via the scratch slot
    assert c.deletes == [63]  # scratch slot cleaned up
    assert (c.pos["ppos"], c.pos["tpos"], c.pos["zoom_steps"]) == (
        away["ppos"],
        away["tpos"],
        away["zoom_steps"],
    )
    assert c._preset_records[0]["name"] == "New name"
    assert c._preset_records[0]["camera_preset_id"] == 0


def test_poll_name_only_skips_tour_when_no_scratch_slot_available():
    c = _home_cam()
    c.pos = {"ppos": 500, "tpos": 600, "fpos": 1, "zpos": 0, "zoom_steps": 5}
    c.enabled_ids = set(range(64))  # every slot taken: no scratch available
    c.camera_names[0] = "Old name"
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, name="Old name")],
            [_api_entry(0, 100, 100, name="New name")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    _seed_record(c, 0, 100, 100, 0, name="Old name")
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.renames == []
    assert c.gotos == []
    assert c._preset_records[0]["name"] == "New name"


def test_poll_name_only_aborts_tour_rename_on_move_generation_tick():
    c = _home_cam()
    away = _tour_setup(c)
    base_goto = c._ptz.goto_preset

    async def goto_preset(preset_id, speed=32):
        ok = await base_goto(preset_id, speed)
        if preset_id == 0:  # user jogged during the tour
            c._ptz_move_generation = getattr(c, "_ptz_move_generation", 0) + 1
        return ok

    c._ptz.goto_preset = goto_preset
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, name="Old name")],
            [_api_entry(0, 100, 100, name="New name")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    _seed_record(c, 0, 100, 100, 0, name="Old name")
    c.camera_names[0] = "Old name"
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.renames == []  # rename aborted, never at an unverified view
    assert c.gotos == [0, 63]  # but the return leg still ran
    assert c.deletes == [63]
    assert (c.pos["ppos"], c.pos["tpos"]) == (away["ppos"], away["tpos"])


def test_poll_prime_reconciles_stale_record_name_at_view():
    c = _home_cam()
    c.pos = {"ppos": 100, "tpos": 100, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    _seed_record(c, 0, 100, 100, 0, name="Stale")
    c.camera_names[0] = "Stale"
    _wire_fetch(c, [[_api_entry(0, 100, 100, name="Fresh")]])
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    assert c._preset_records[0]["name"] == "Fresh"
    assert c.renames == [(0, "Fresh")]
    assert c.captures == []


def test_recall_syncs_camera_name_after_landing():
    c = _home_cam()
    c.pos = {"ppos": 100, "tpos": 100, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    _seed_record(c, 0, 100, 100, 0, name="Fresh")
    c.camera_names[0] = "Old"

    async def scenario():
        await c.ptz_preset({"action": "go", "index": 0})
        task = getattr(c, "_preset_name_sync_task", None)
        assert task is not None
        await task

    asyncio.run(scenario())
    assert c.gotos == [0]
    assert c.renames == [(0, "Fresh")]


def test_poll_slot_renumber_migrates_record_and_keeps_camera_preset():
    # Preset A (slot 0) deleted; preset B renumbered slot 1 -> slot 0.
    # B's record migrates to slot 0 KEEPING its camera preset id (1):
    # the record is the mapping source of truth, the camera preset
    # still holds B's exact view, and recall follows the record.
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 200, 200, eid="B", name="Preset 2"),
            ],
            [_api_entry(0, 200, 200, eid="B", name="Preset 2")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))  # prime both
    c._preset_records[1] = {
        "slot": 1,
        "name": "Preset 2",
        "steps": {"pan": 200, "tilt": 200, "zoom": 2, "focus": 457},
        "pct": {"pan": None, "tilt": None, "zoom": None},
        "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
        "camera_preset_id": 1,
        "captured_by": "save",
    }
    c.enabled_ids = {1}
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []
    assert 1 not in c._preset_records
    assert c._preset_records[0]["steps"] == {
        "pan": 200,
        "tilt": 200,
        "zoom": 2,
        "focus": 457,
    }
    assert c._preset_records[0]["camera_preset_id"] == 1
    assert c.deletes == []


def test_poll_middle_delete_keeps_migrated_and_allocates_freed_slot():
    # A(0) B(1) C(2) on camera ids 0/1/2. Delete B in Protect: C
    # renumbers to slot 1 keeping camera id 2; only B's preset (1) is
    # deleted. A new preset D then saved at slot 2 must not clobber
    # C's id 2 — it allocates the freed id 1 (first available).
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 200, 200, eid="B", name="Preset 2"),
                _api_entry(2, 300, 300, eid="C", name="Preset 3"),
            ],
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 300, 300, eid="C", name="Preset 3"),
            ],
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 300, 300, eid="C", name="Preset 3"),
                _api_entry(2, 400, 400, eid="D", name="Dee"),
            ],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    _seed_record(c, 0, 100, 100, 0)
    _seed_record(c, 1, 200, 200, 1)
    _seed_record(c, 2, 300, 300, 2)
    asyncio.run(c._poll_preset_changes("fast"))  # B deleted, C renumbered
    assert c.deletes == [1]
    assert c._preset_records[1]["camera_preset_id"] == 2
    assert c._preset_records[1]["steps"]["pan"] == 300
    assert 2 not in c._preset_records
    c.pos = {"ppos": 400, "tpos": 400, "fpos": 457, "zpos": 0, "zoom_steps": 2}
    asyncio.run(c._poll_preset_changes("fast"))  # D saved at slot 2
    assert c.captures == [(1, "Dee")]
    assert c._preset_records[2]["camera_preset_id"] == 1
    assert c._preset_records[1]["camera_preset_id"] == 2


def test_poll_prime_reconciles_deletions_and_migrations_while_down():
    # Bridge was down while B (slot 1) was deleted and C renumbered
    # 2 -> 1. Priming must match records by steps: C's record migrates
    # keeping camera id 2, B's record is cleared and its camera
    # preset deleted — baseline-only must not orphan either.
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _seed_record(c, 0, 100, 100, 0)
    _seed_record(c, 1, 200, 200, 1)
    _seed_record(c, 2, 300, 300, 2)
    _wire_fetch(
        c,
        [
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 300, 300, eid="C", name="Preset 3"),
            ]
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    assert sorted(c._preset_records) == [0, 1]
    assert c._preset_records[1]["camera_preset_id"] == 2
    assert c._preset_records[1]["steps"]["pan"] == 300
    assert c.deletes == [1]
    assert c.captures == []


def test_poll_prime_tail_deletion_while_down():
    # Live orphan scenario: slot 1 deleted in Protect while the bridge
    # was restarting; priming sees only slot 0. The slot 1 record and
    # its bridge-captured camera preset must be cleaned up at prime.
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _seed_record(c, 0, 100, 100, 0)
    _seed_record(c, 1, 200, 200, 1)
    _wire_fetch(c, [[_api_entry(0, 100, 100, eid="A")]])
    asyncio.run(c._poll_preset_changes("slow"))  # prime
    assert sorted(c._preset_records) == [0]
    assert c.deletes == [1]


def test_alloc_camera_preset_id_derived_first_available_and_map():
    c = _home_cam()
    _seed_record(c, 0, 100, 100, 0)
    _seed_record(c, 1, 300, 300, 2)  # C migrated to slot 1, keeps id 2

    async def scenario():
        # Derived 2 is referenced by slot 1's record: first available
        # disabled unreferenced id wins (0 and 2 enabled/referenced).
        assert await c._alloc_camera_preset_id(2, None) == 1
        # Derived free: used as before.
        assert await c._alloc_camera_preset_id(3, None) == 3
        # A record reuses its own camera id on re-save.
        own = c._preset_records[1]
        assert await c._alloc_camera_preset_id(1, own) == 2
        # Explicit map wins over everything.
        c.args.ptz_preset_map = "3:9"
        assert await c._alloc_camera_preset_id(3, None) == 9

    asyncio.run(scenario())


def test_poll_reorder_without_move_captures_nothing():
    # Same entities, same coords, slots swapped; camera elsewhere:
    # records follow their entity to the new slot, no captures.
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, eid="A"), _api_entry(1, 200, 200, eid="B")],
            [_api_entry(1, 100, 100, eid="A"), _api_entry(0, 200, 200, eid="B")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []


def test_poll_home_diff_captures_guard():
    c = _home_cam()
    home_a = {
        "id": "h",
        "camera": "cam1",
        "name": "HomeView",
        "slot": -1,
        "ptz": {"pan": 100, "tilt": 100, "zoom": 0, "focus": 0},
    }
    home_b = {
        "id": "h",
        "camera": "cam1",
        "name": "HomeView",
        "slot": -1,
        "ptz": {"pan": 4900, "tilt": 472, "zoom": 0, "focus": 0},
    }
    c.pos = {"ppos": 4900, "tpos": 472, "fpos": 0, "zpos": 0, "zoom_steps": 0}

    async def fake():
        fake.calls += 1
        return ([], _norm_wire(home_a if fake.calls == 1 else home_b))

    fake.calls = 0
    c._fetch_protect_presets = fake
    asyncio.run(c._poll_preset_changes("slow"))
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.guard_captures == [True]


def test_note_position_query_dedupes_task_and_extends_deadline():
    c = _home_cam()

    async def scenario():
        c._note_position_query()
        task = c._preset_poll_task
        first_deadline = c._preset_fast_until
        c._note_position_query()
        assert c._preset_poll_task is task
        assert c._preset_fast_until >= first_deadline
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_close_preset_poll_cancels_task_and_closes_session():
    c = _home_cam()
    session = _FakePresetSession([], None)

    async def scenario():
        c._note_position_query()
        task = c._preset_poll_task
        c._preset_session = session
        await c._close_preset_poll()
        assert task.done()
        assert session.closed

    asyncio.run(scenario())


def test_fetch_presets_404_backs_off_without_relogin():
    c = _home_cam()
    c.args.host = "protect"
    c.args.mac = "AA:BB:CC:DD:EE:FF"
    c.args.protect_ring_user = "u"
    c.args.protect_ring_password = "p"
    session = _FakePresetSession([], None, preset_statuses=(404,))
    logins = {"n": 0}

    async def fake_session():
        logins["n"] += 1
        return session, "csrf"

    c._preset_api_session = fake_session
    assert asyncio.run(c._fetch_protect_presets()) is None
    assert getattr(c, "_preset_api_backoff_until", 0) > 0
    assert asyncio.run(c._fetch_protect_presets()) is None
    assert logins["n"] == 1  # second call backed off before any login


def test_fetch_presets_home_404_is_partial_success():
    c = _home_cam()
    c.args.host = "protect"
    c.args.mac = "AA:BB:CC:DD:EE:FF"
    c.args.protect_ring_user = "u"
    c.args.protect_ring_password = "p"
    entries = [_api_entry(0, 4900, 472)]
    session = _FakePresetSession(entries, None)

    async def fake_session():
        return session, "csrf"

    c._preset_api_session = fake_session
    presets, home = asyncio.run(c._fetch_protect_presets())
    assert [p["slot"] for p in presets] == [0]
    assert presets[0]["pan"] == 4900
    assert home is None
    assert not getattr(c, "_preset_api_backoff_until", 0)


def test_fetch_presets_without_creds_makes_no_session():
    c = _home_cam()

    async def boom():
        raise AssertionError("session must not be created without creds")

    c._preset_api_session = boom
    assert asyncio.run(c._fetch_protect_presets()) is None


def test_fetch_presets_401_relogins_once():
    c = _home_cam()
    c.args.host = "protect"
    c.args.mac = "AA:BB:CC:DD:EE:FF"
    c.args.protect_ring_user = "u"
    c.args.protect_ring_password = "p"
    entries = [_api_entry(0, 4900, 472)]
    bad = _FakePresetSession(entries, None, preset_statuses=(401,))
    good = _FakePresetSession(entries, None)
    made = {"n": 0}

    async def fake_session():
        made["n"] += 1
        return (bad if made["n"] == 1 else good), "csrf"

    c._preset_api_session = fake_session
    presets, home = asyncio.run(c._fetch_protect_presets())
    assert made["n"] == 2
    assert [p["slot"] for p in presets] == [0]


def test_preset_records_persist_and_reload(tmp_path):
    path = str(tmp_path / "preset-records.json")
    c = _home_cam()
    c.args.preset_state_file = path
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457)
    assert (tmp_path / "preset-records.json").exists()
    fresh = _home_cam()
    fresh.args.preset_state_file = path
    records = fresh._records()
    assert records[0]["steps"] == {"pan": 3780, "tilt": 443, "zoom": 2, "focus": 457}


def test_preset_records_corrupt_file_starts_empty(tmp_path):
    path = tmp_path / "preset-records.json"
    path.write_text("not json{")
    c = _home_cam()
    c.args.preset_state_file = str(path)
    assert c._records() == {}


def _seed_record(
    c, slot, pan, tilt, cam_id, captured_by="save", zoom=2, focus=457, name=None
):
    c._records()[slot] = {
        "slot": slot,
        "name": name or f"Preset {slot + 1}",
        "steps": {"pan": pan, "tilt": tilt, "zoom": zoom, "focus": focus},
        "pct": {"pan": None, "tilt": None, "zoom": None},
        "range_snapshot": {"pan": None, "tilt": None, "zoom": None},
        "camera_preset_id": cam_id,
        "captured_by": captured_by,
    }
    if cam_id is not None:
        c.enabled_ids.add(cam_id)


def test_poll_reorder_migrates_seeded_records_keeping_camera_ids():
    c = _home_cam()
    c.pos = {"ppos": 111, "tpos": 222, "fpos": 0, "zpos": 0, "zoom_steps": 2}
    _wire_fetch(
        c,
        [
            [
                _api_entry(0, 100, 100, eid="A", name="Preset 1"),
                _api_entry(1, 200, 200, eid="B", name="Preset 2"),
            ],
            [
                _api_entry(1, 100, 100, eid="A", name="Preset 1"),
                _api_entry(0, 200, 200, eid="B", name="Preset 2"),
            ],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    _seed_record(c, 0, 100, 100, 0)
    _seed_record(c, 1, 200, 200, 1)
    asyncio.run(c._poll_preset_changes("fast"))
    assert c.captures == []
    assert c.deletes == []  # both camera presets survive the swap
    assert c._preset_records[0]["steps"]["pan"] == 200
    assert c._preset_records[0]["camera_preset_id"] == 1
    assert c._preset_records[1]["steps"]["pan"] == 100
    assert c._preset_records[1]["camera_preset_id"] == 0


def test_recall_drift_warning_only_when_ranges_changed(caplog):
    import logging

    def seeded(snapshot):
        c = _home_cam()
        c._records()[0] = {
            "slot": 0,
            "name": "Preset 1",
            "steps": {"pan": 3620, "tilt": 443, "zoom": 2, "focus": 457},
            "pct": {"pan": 50.0, "tilt": None, "zoom": None},
            "range_snapshot": snapshot,
            "camera_preset_id": 0,
            "captured_by": "save",
        }
        c.enabled_ids = {0}
        c.pos = {"ppos": 3620, "tpos": 443, "fpos": 457, "zpos": 0, "zoom_steps": 2}
        return c

    same = seeded({"pan": [0, 7240], "tilt": [0, 945], "zoom": [0, 27]})
    with caplog.at_level(logging.INFO, logger="test"):
        asyncio.run(same.process(_msg("Preset", {"action": "go", "index": 0})))
    assert same.gotos == [0]
    assert "range drift" not in caplog.text
    assert "pct target" in caplog.text

    drifted = seeded({"pan": [0, 7000], "tilt": [0, 945], "zoom": [0, 27]})
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="test"):
        asyncio.run(drifted.process(_msg("Preset", {"action": "go", "index": 0})))
    assert drifted.gotos == [0]
    assert "range drift" in caplog.text


def test_home_capture_dedupes_within_window():
    c = _home_cam()
    c.pos = {"ppos": 3780, "tpos": 443, "fpos": 457, "zpos": 0, "zoom_steps": 0}

    async def scenario():
        await c._capture_home_guard((3780, 443))
        await c._capture_home_guard((3780, 443))

    asyncio.run(scenario())
    assert c.guard_captures == [True]


def test_ptz_disabled_position_schedules_nothing():
    c = _home_cam()
    c.args.ptz = False
    assert asyncio.run(c.ptz_position()) is None
    assert getattr(c, "_preset_poll_task", None) is None


class _RaisingPresetSession(_FakePresetSession):
    def __init__(self, presets, home, raise_on):
        super().__init__(presets, home)
        self.raise_on = raise_on

    def get(self, url, **kw):
        if self.raise_on == "preset" and "ptz/preset" in url:
            raise ConnectionError("protect down")
        if self.raise_on == "home" and "ptz/home" in url:
            raise ConnectionError("protect down")
        return super().get(url, **kw)


def _fetch_cam(session_maker):
    c = _home_cam()
    c.args.host = "protect"
    c.args.mac = "AA:BB:CC:DD:EE:FF"
    c.args.protect_ring_user = "u"
    c.args.protect_ring_password = "p"
    c._preset_api_session = session_maker
    return c


def test_fetch_home_network_error_is_partial_success():
    session = _RaisingPresetSession([_api_entry(0, 4900, 472)], None, "home")
    c = _fetch_cam(lambda: _session_pair(session))
    presets, home = asyncio.run(c._fetch_protect_presets())
    assert [p["slot"] for p in presets] == [0]
    assert home is None
    assert not getattr(c, "_preset_api_backoff_until", 0)


def test_fetch_preset_network_error_no_long_backoff():
    made = {"n": 0}

    async def maker():
        made["n"] += 1
        return _RaisingPresetSession([], None, "preset"), "csrf"

    c = _fetch_cam(maker)
    assert asyncio.run(c._fetch_protect_presets()) is None
    assert made["n"] == 2  # retried once after drop
    assert not getattr(c, "_preset_api_backoff_until", 0)


def test_fetch_login_failure_backs_off():
    async def boom():
        raise RuntimeError("login failed")

    c = _fetch_cam(boom)
    assert asyncio.run(c._fetch_protect_presets()) is None
    assert getattr(c, "_preset_api_backoff_until", 0) > 0


def test_fetch_preset_500_no_long_backoff():
    session = _FakePresetSession([], None, preset_statuses=(500,))
    c = _fetch_cam(lambda: _session_pair(session))
    assert asyncio.run(c._fetch_protect_presets()) is None
    assert not getattr(c, "_preset_api_backoff_until", 0)


async def _session_pair(session):
    return session, "csrf"


def test_fetch_skips_malformed_entries():
    good = _api_entry(0, 4900, 472)
    bad = {
        "id": "x",
        "slot": 1,
        "name": "Bad",
        "ptz": {"pan": 1, "zoom": 1, "focus": 1},
    }
    session = _FakePresetSession([good, bad], None)
    c = _fetch_cam(lambda: _session_pair(session))
    presets, home = asyncio.run(c._fetch_protect_presets())
    assert [p["slot"] for p in presets] == [0]


def test_poll_migration_persists(tmp_path):
    path = str(tmp_path / "preset-records.json")
    c = _home_cam()
    c.args.preset_state_file = path
    _wire_fetch(
        c,
        [
            [_api_entry(0, 100, 100, eid="A"), _api_entry(1, 200, 200, eid="B")],
            [_api_entry(0, 200, 200, eid="B")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    _seed_record(c, 1, 200, 200, 1)
    c._save_preset_records()
    asyncio.run(c._poll_preset_changes("fast"))
    fresh = _home_cam()
    fresh.args.preset_state_file = path
    records = fresh._records()
    assert 1 not in records
    assert records[0]["steps"]["pan"] == 200


def test_config_name_only_update_persists(tmp_path):
    path = str(tmp_path / "preset-records.json")
    c = _home_cam()
    c.args.preset_state_file = path
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457, name="Before")
    # Position unreadable on the rename pass: _preset_config returns
    # early, but the rename must still persist (reviewer I2).
    c.pos = None
    _preset_config(c, pan=3780, tilt=443, zoom=2, focus=457, name="After")
    fresh = _home_cam()
    fresh.args.preset_state_file = path
    assert fresh._records()[0]["name"] == "After"


def test_poll_pure_migration_persists(tmp_path):
    # Renumber with NO verified camera preset (nothing cleared, no
    # capture): the reinserted record must still persist.
    path = str(tmp_path / "preset-records.json")
    c = _home_cam()
    c.args.preset_state_file = path
    _wire_fetch(
        c,
        [
            [
                _api_entry(0, 100, 100, eid="A", name="Ay"),
                _api_entry(1, 200, 200, eid="B", name="Bee"),
            ],
            [_api_entry(0, 200, 200, eid="B", name="Bee")],
        ],
    )
    asyncio.run(c._poll_preset_changes("slow"))
    _seed_record(c, 1, 200, 200, None, captured_by=None, name="Bee")
    c._save_preset_records()
    asyncio.run(c._poll_preset_changes("fast"))
    fresh = _home_cam()
    fresh.args.preset_state_file = path
    records = fresh._records()
    assert 1 not in records
    assert records[0]["steps"]["pan"] == 200


def test_ptz_geometry_flags_parse_and_removed_flags_do_not():
    import argparse

    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser.add_subparsers().add_parser("rtsp"))
    removed = [
        "--ptz-pulse-goto",
        "--ptz-pulse-tolerance",
        "--ptz-range-zoom",
        "--ptz-pan-degree-scale",
        "--ptz-tilt-degree-scale",
    ]
    for flag in removed:
        with pytest.raises(SystemExit):
            parser.parse_args(["rtsp", "-s", "rtsp://x", flag, "0,1"])
    # Per-camera geometry + zoom capability are unit config.
    ns = parser.parse_args(
        [
            "rtsp",
            "-s",
            "rtsp://x",
            "--ptz-range-pan",
            "0,7240",
            "--ptz-range-tilt",
            "0,945",
            "--ptz-pan-travel-deg",
            "355",
            "--ptz-tilt-travel-deg",
            "50",
            "--ptz-zoom-steps",
            "27",
            "--ptz-zoom-ratio",
            "5",
        ]
    )
    assert ns.ptz_range_pan == "0,7240"
    assert ns.ptz_range_tilt == "0,945"
    assert ns.ptz_pan_travel_deg == 355.0
    assert ns.ptz_tilt_travel_deg == 50.0
    assert ns.ptz_zoom_steps == 27
    assert ns.ptz_zoom_ratio == 5
    # Unset by default: no percentages, neutral degree fallback.
    ns_default = parser.parse_args(["rtsp", "-s", "rtsp://x"])
    assert ns_default.ptz_range_pan == ""
    assert ns_default.ptz_range_tilt == ""
    assert ns_default.ptz_pan_travel_deg == 0.0
    assert ns_default.ptz_tilt_travel_deg == 0.0


def test_preset_map_parse_sanitisation():
    parse = RTSPCam._parse_preset_map
    assert parse("1:0,2:1") == {1: 0, 2: 1}
    assert parse("junk,3:99,1:7,1:0,4:-1,5:x,") == {1: 7}
    assert parse("") == {}
    assert parse(None) == {}


def test_goto_preset_sends_topos_and_resets_dedup():
    cam = FakeCam()
    cam._last_sent = ("Right", 18)
    assert asyncio.run(cam.goto_preset(0))
    call = [c for call in cam.calls for c in call if c["cmd"] == "PtzCtrl"][0]
    assert call["param"]["op"] == "ToPos" and call["param"]["id"] == 0
    assert cam._last_sent == (None, None)


# --- position readback, preset capture/delete, guard capture ---


def test_get_ptz_position_returns_all_keys_via_nested_param():
    cam = FakeCam()
    cam.zoom = 7
    pos = asyncio.run(cam.get_ptz_position())
    assert pos == {
        "ppos": 100,
        "tpos": 50,
        "fpos": 457,
        "zpos": 540,
        "zoom_steps": 7,
    }
    # The fake encodes the firmware refusal: plain param is rejected, so
    # the driver above could only have read via the nested form.
    assert asyncio.run(cam._api_value("GetPtzCurPos", {"channel": 0})) is None


def test_get_ptz_position_failure_returns_none():
    cam = FakeCam(fail=True)
    assert asyncio.run(cam.get_ptz_position()) is None


def test_set_preset_from_current_captures_and_verifies():
    cam = FakeCam()
    assert asyncio.run(cam.set_preset_from_current(2, "Preset 1"))
    assert cam.presets[2]["enable"] == 1 and cam.presets[2]["ppos"] == 100
    assert asyncio.run(cam.delete_preset(2))
    assert cam.presets[2]["enable"] != 1


def test_set_preset_reports_failure_when_write_is_silently_ignored():
    cam = FakeCam()
    cam.ignore_preset = True  # code 0, nothing stored (firmware trap)
    assert not asyncio.run(cam.set_preset_from_current(2, "Preset 1"))


def test_set_preset_reports_failure_when_name_not_stored():
    cam = FakeCam()
    cam.ignore_preset_name = True  # position stored, name silently dropped
    assert not asyncio.run(cam.set_preset_from_current(2, "Preset 1"))


def test_rename_preset_from_current_renames_at_view_preserving_position_and_image():
    cam = FakeCam()
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    imports_before = len(cam.import_calls)
    blob_before = cam.images["preset_03"]
    assert asyncio.run(cam.rename_preset_from_current(3, "Front yard"))
    assert cam.presets[3]["name"] == "Front yard"
    assert (cam.presets[3]["ppos"], cam.presets[3]["tpos"]) == (100, 50)
    assert cam.presets[3]["imgName"] == "preset_03"
    # A rename is not a re-capture: no new thumbnail upload, same file.
    assert len(cam.import_calls) == imports_before
    assert cam.images["preset_03"] is blob_before


def test_rename_preset_from_current_guards_expected_position():
    cam = FakeCam()
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    cam.ppos, cam.tpos = 500, 80  # camera no longer at the preset view
    assert not asyncio.run(
        cam.rename_preset_from_current(3, "Front yard", expected=(100, 50, None))
    )
    assert cam.presets[3]["name"] == "Preset 4"
    assert (cam.presets[3]["ppos"], cam.presets[3]["tpos"]) == (100, 50)


def test_rename_preset_rejects_disabled_slot():
    cam = FakeCam()
    assert not asyncio.run(cam.rename_preset_from_current(5, "Nope"))
    assert _preset_writes(cam) == []
    assert (cam.presets.get(5) or {}).get("enable") != 1


def test_no_pulse_goto_anywhere():
    # Owner directive: no pulse jogging anywhere (removed Dec 12 and
    # again after the brief rescue experiment, same day).
    assert not hasattr(ReolinkPtz, "goto_ptz_position")
    assert not hasattr(FakeCam(), "pulse_tolerance")


@pytest.fixture
def fast_sleep(monkeypatch):
    async def immediate(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", immediate)


def _guard_cmdstrs(cam):
    return [
        c["param"]["PtzGuard"].get("cmdStr")
        for call in cam.calls
        for c in call
        if c["cmd"] == "SetPtzGuard"
    ]


def test_capture_guard_captures_current_and_verifies(fast_sleep):
    cam = FakeCam()
    assert asyncio.run(cam.capture_guard()) is True
    assert cam.guard_pos == (100, 50)
    cam.ppos, cam.tpos = 500, 80
    assert asyncio.run(cam.goto_guard()) is True
    assert (cam.ppos, cam.tpos) == (100, 50)


def test_capture_guard_reports_failure_when_write_is_silently_ignored(fast_sleep):
    cam = FakeCam()
    cam.ignore_guard_capture = True  # code 0, guard point unchanged
    assert asyncio.run(cam.capture_guard()) is False
    assert cam.guard_pos == (0, 0)


def test_capture_guard_tolerates_focus_drift(fast_sleep):
    # Focus drifts under autofocus on real hardware; verification must
    # compare pan/tilt only, never the whole position dict.
    cam = FakeCam()
    cam.fpos_drift = True
    assert asyncio.run(cam.capture_guard()) is True


def test_capture_guard_rejected_write_skips_verification_drive(fast_sleep):
    # Reads succeed, only the setPos write is rejected: capture must
    # return False WITHOUT the verification toPos drive.
    cam = FakeCam()
    cam.fail_guard_write = True
    assert asyncio.run(cam.capture_guard()) is False
    assert _guard_cmdstrs(cam) == ["setPos"]


def test_preset_enabled_reflects_camera_state():
    cam = FakeCam()
    assert asyncio.run(cam.preset_enabled(2)) is False
    assert asyncio.run(cam.set_preset_from_current(2, "Preset 1"))
    assert asyncio.run(cam.preset_enabled(2)) is True
    assert asyncio.run(FakeCam(fail=True).preset_enabled(2)) is False


# --- preset/guard preview thumbnails (ImportImg + imgName, live-proven) ---


def _preset_writes(cam):
    return [
        c["param"]["PtzPreset"]
        for call in cam.calls
        for c in call
        if c["cmd"] == "SetPtzPreset"
    ]


def test_set_preset_uploads_thumbnail_and_writes_imgname():
    cam = FakeCam()
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    thumb = cam.images["preset_03"]
    assert thumb[:3] == b"\xff\xd8\xff"
    _query, filename, blob = cam.import_calls[0]
    assert filename == f"bridge&preset_03&{len(thumb)}&0"
    assert blob == thumb
    assert _preset_writes(cam)[0]["imgName"] == "preset_03"
    slots = asyncio.run(cam._api_value("GetPtzPreset", {"channel": 0}))["PtzPreset"]
    assert [s for s in slots if s["id"] == 3][0]["imgName"] == "preset_03"


def test_set_preset_without_snapshot_still_captures_position():
    cam = FakeCam()
    cam.snap_bytes = b"not-a-jpeg"
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    assert cam.presets[3]["enable"] == 1
    assert cam.import_calls == []
    assert "imgName" not in _preset_writes(cam)[0]


def test_capture_guard_uploads_guard_thumbnail(fast_sleep):
    cam = FakeCam()
    assert asyncio.run(cam.capture_guard()) is True
    assert cam.images["guard"][:3] == b"\xff\xd8\xff"
    guard_writes = [
        c["param"]["PtzGuard"]
        for call in cam.calls
        for c in call
        if c["cmd"] == "SetPtzGuard"
        and c["param"]["PtzGuard"].get("cmdStr") == "setPos"
    ]
    assert guard_writes[0]["imgName"] == "guard"


def test_multipart_body_keeps_literal_ampersands_in_filename():
    # The camera splits the upload filename on literal '&' fields; aiohttp's
    # FormData percent-encodes them to %26 and the camera rejects the upload
    # (rspCode -4, live-verified). The driver must encode multipart itself.
    body = _multipart_image_body("bridge&preset_62&1367&0", b"\xff\xd8\xffxx", "BND")
    assert b'filename="bridge&preset_62&1367&0"' in body
    assert b"%26" not in body.split(b"\xff\xd8\xffxx")[0]
    assert body.startswith(b"--BND\r\n")
    assert body.endswith(b"\r\n--BND--\r\n")
    assert b'name="ptz-image"' in body
    assert b"Content-Type: image/jpeg" in body


def test_delete_preset_removes_stored_thumbnail():
    cam = FakeCam()
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    assert "preset_03" in cam.images
    assert asyncio.run(cam.delete_preset(3))
    assert cam.presets[3]["enable"] != 1
    assert "preset_03" not in cam.images


def test_delete_preset_without_thumbnail_file_is_quiet(caplog):
    # No file was ever stored (pre-thumbnail capture): DeleteImg answers
    # -13, which already is the desired end state — no warning.
    cam = FakeCam()
    cam.snap_bytes = b"not-a-jpeg"
    assert asyncio.run(cam.set_preset_from_current(3, "Preset 4"))
    assert cam.presets[3]["imgName"] == ""
    with caplog.at_level(logging.WARNING, logger="test"):
        assert asyncio.run(cam.delete_preset(3))
    assert cam.presets[3]["enable"] != 1
    assert "thumbnail file not deleted" not in caplog.text


def test_ffmpeg_thumbnail_fits_limits_preserving_aspect():
    import shutil
    import struct
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")
    src = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=1",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    ).stdout
    thumb = ffmpeg_thumbnail(src)

    def jpeg_size(data):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return (w, h)
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seglen = struct.unpack(">H", data[i + 2 : i + 4])[0]
            i += 2 + seglen
        return None

    assert thumb[:3] == b"\xff\xd8\xff"
    assert len(thumb) <= 14336
    assert jpeg_size(thumb) == (100, 75)


# --- spotlight (Protect's TurnOnColorNightVision) ---


class FakeLight:
    def __init__(self):
        self.calls = []

    async def set_spotlight(self, on, brightness=None):
        self.calls.append((on, brightness))
        return True

    async def close(self):
        pass


def _light_cam(seconds_default=15, brightness=None):
    c = _home_cam()
    c.args.spotlight = True
    c.args.spotlight_brightness = brightness
    c.args.spotlight_default_seconds = seconds_default
    return c


def test_spotlight_flag_advertises_has_flash():
    c = _light_cam()

    async def go():
        return await c.get_feature_flags()

    flags = asyncio.run(go())
    assert flags["hasFlash"] is True and flags["flash"] is True
    assert "flash" not in asyncio.run(_home_cam().get_feature_flags())


def test_turn_on_color_night_vision_reaches_the_handler_without_a_response_expected():
    c = _light_cam()
    seen = []

    async def spot(d):
        seen.append(d)

    c.spotlight = spot
    asyncio.run(
        c.process(_msg("TurnOnColorNightVision", {"spotlightDuration": 7}, False))
    )
    assert seen == [7]


def test_spotlight_turns_on_then_off_after_the_duration(monkeypatch):
    c = _light_cam(brightness=60)
    light = FakeLight()
    c._light = light
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def go():
        await c.spotlight(5)
        await c._light_task

    asyncio.run(go())
    assert light.calls == [(True, 60), (False, None)]
    assert slept == [5]


def test_spotlight_zero_duration_uses_the_default(monkeypatch):
    c = _light_cam(seconds_default=22)
    c._light = FakeLight()
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def go():
        await c.spotlight(0)
        await c._light_task

    asyncio.run(go())
    assert slept == [22]


def test_new_spotlight_request_replaces_the_old_and_ends_on():
    c = _light_cam()
    light = FakeLight()
    c._light = light

    async def go():
        await c.spotlight(300)
        await asyncio.sleep(0)  # let the first one switch on
        await c.spotlight(300)
        await asyncio.sleep(0)
        c._light_task.cancel()
        await asyncio.gather(c._light_task, return_exceptions=True)

    asyncio.run(go())
    # on, (old one cancelled -> off), on, (cancelled -> off): never on at the end
    assert [on for on, _ in light.calls] == [True, False, True, False]


def test_spotlight_is_off_without_the_flag():
    c = _home_cam()
    asyncio.run(c.spotlight(5))
    assert not hasattr(c, "_light_task")


class FakeLightApi(ReolinkLight):
    """Stateful WhiteLed fake modeling the probed firmware quirks (Task 0):

    nested partial writes apply; a wlAiDetectType write of all-zero is
    silently ignored (the camera rejects an empty class set).
    """

    def __init__(self, led=None, ignore_wlai=False, ignore_mode=False):
        super().__init__("cam", "u", "p", LOG)
        self.calls = []
        self.ignore_wlai = ignore_wlai
        self.ignore_mode = ignore_mode
        self.led = {
            "channel": 0,
            "mode": 0,
            "state": 0,
            "bright": 100,
            "wlAiDetectType": {"people": 1, "vehicle": 0, "dog_cat": 0},
        }
        if led:
            self.led.update(led)

    async def _post(self, query, body):
        self.calls.append(body)
        out = []
        for c in body:
            if c["cmd"] == "Login":
                out.append({"code": 0, "value": {"Token": {"name": "t"}}})
            elif c["cmd"] == "GetWhiteLed":
                out.append({"code": 0, "value": {"WhiteLed": copy.deepcopy(self.led)}})
            elif c["cmd"] == "SetWhiteLed":
                for key, value in c["param"]["WhiteLed"].items():
                    if key == "wlAiDetectType" and (
                        self.ignore_wlai or not any(value.values())
                    ):
                        continue
                    if key == "mode" and self.ignore_mode:
                        continue
                    self.led[key] = copy.deepcopy(value)
                out.append({"code": 0})
            else:
                out.append({"code": 0})
        return out


def test_set_spotlight_writes_only_state_and_brightness():
    cam = FakeLightApi()
    assert asyncio.run(cam.set_spotlight(True, 40))
    led = [c for call in cam.calls for c in call if c["cmd"] == "SetWhiteLed"][0]
    assert led["param"]["WhiteLed"] == {"channel": 0, "state": 1, "bright": 40}
    cam.calls.clear()
    assert asyncio.run(cam.set_spotlight(False, 40))
    led = [c for call in cam.calls for c in call if c["cmd"] == "SetWhiteLed"][0]
    assert led["param"]["WhiteLed"] == {"channel": 0, "state": 0}


def test_spotlight_slider_value_is_the_default_duration(monkeypatch):
    c = _light_cam(seconds_default=15)
    c._light = FakeLight()
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def go():
        await c.change_video_settings({"spotlightDuration": 45, "brightness": 50})
        await c.spotlight(0)  # an alarm without its own duration
        await c._light_task
        await c.spotlight(7)  # an alarm with one wins
        await c._light_task

    asyncio.run(go())
    assert slept == [45, 7]


def test_spotlight_slider_is_ignored_without_the_flag():
    c = _home_cam()
    asyncio.run(c.change_video_settings({"spotlightDuration": 45}))
    assert not hasattr(c, "_spotlight_slider_s")


def test_color_night_vision_toggle_sets_the_cameras_auto_mode():
    c = _light_cam()
    c.args.reolink_ai_host = "cam"
    modes = []

    class Light(FakeLight):
        async def set_auto_mode(self_inner, enabled):
            modes.append(enabled)
            return True

    c._light = Light()
    asyncio.run(c.change_video_settings({"colorNightVision": 1, "brightness": 50}))
    asyncio.run(c.change_video_settings({"colorNightVision": 0}))
    asyncio.run(c.change_video_settings({"brightness": 60}))  # untouched: no write
    assert modes == [True, False]


def test_color_night_vision_is_ignored_without_the_spotlight_flag():
    c = _home_cam()
    c.args.reolink_ai_host = "cam"
    asyncio.run(c.change_video_settings({"colorNightVision": 0}))
    assert not hasattr(c, "_light")


def test_set_auto_mode_on_forces_all_smart_classes():
    # CNV on: Night Smart Mode plus every wlAiDetectType class on,
    # verified by readback (the fake starts from people-only, like a
    # camera whose owner never enabled the other triggers).
    cam = FakeLightApi()
    assert asyncio.run(cam.set_auto_mode(True)) is True
    assert cam.led["mode"] == 1
    assert cam.led["wlAiDetectType"] == {"people": 1, "vehicle": 1, "dog_cat": 1}


def test_set_auto_mode_off_writes_only_the_mode():
    cam = FakeLightApi(led={"mode": 1})
    assert asyncio.run(cam.set_auto_mode(False)) is True
    assert cam.led["mode"] == 0
    # Classes are left as they were when switching the mode off.
    assert cam.led["wlAiDetectType"] == {"people": 1, "vehicle": 0, "dog_cat": 0}
    leds = [
        c["param"]["WhiteLed"]
        for call in cam.calls
        for c in call
        if c["cmd"] == "SetWhiteLed"
    ]
    assert leds == [{"channel": 0, "mode": 0}]


def test_set_auto_mode_on_reports_failure_when_classes_do_not_stick():
    # Firmware that accepts the write but ignores wlAiDetectType must
    # surface as failure (readback), not silent success.
    cam = FakeLightApi(ignore_wlai=True)
    assert asyncio.run(cam.set_auto_mode(True)) is False


def test_get_whiteled_reads_the_camera_state():
    cam = FakeLightApi()
    led = asyncio.run(cam.get_whiteled())
    assert led["mode"] == 0
    assert led["wlAiDetectType"]["people"] == 1


def test_get_guard_return_reads_enable_and_timeout():
    cam = FakeCam()
    assert asyncio.run(cam.get_guard_return()) == (False, 60)


def test_get_guard_return_none_without_guard_position():
    cam = FakeCam(guard={"benable": 1, "bexistPos": 0, "channel": 0, "timeout": 30})
    assert asyncio.run(cam.get_guard_return()) is None


def test_set_guard_return_writes_and_verifies():
    cam = FakeCam()
    assert asyncio.run(cam.set_guard_return(True, 30)) is True
    assert cam.guard["benable"] == 1 and cam.guard["timeout"] == 30
    # Disabling without an interval keeps the camera's timeout.
    assert asyncio.run(cam.set_guard_return(False)) is True
    assert cam.guard["benable"] == 0 and cam.guard["timeout"] == 30


def test_set_guard_return_clamps_timeout_to_camera_range():
    cam = FakeCam()
    assert asyncio.run(cam.set_guard_return(True, 999)) is True
    assert cam.guard["timeout"] == 300


def test_set_guard_return_reports_failure_when_write_does_not_stick():
    cam = FakeCam(ignore_guard=True)
    assert asyncio.run(cam.set_guard_return(True, 30)) is False


def test_plan_move_custom_max_speed():
    assert plan_move(1000, 0, 0, 7) == ("Right", 7)
    assert plan_move(500, 0, 0, 10)[1] == 5


def test_color_night_vision_records_known_and_applied():
    c = _light_cam()
    c.args.reolink_ai_host = "cam"

    class Light(FakeLight):
        async def set_auto_mode(self_inner, enabled):
            return True

    c._light = Light()
    asyncio.run(c.change_video_settings({"colorNightVision": 1}))
    assert c._cnv_known is True
    assert c._cnv_applied is True
    asyncio.run(c.change_video_settings({"colorNightVision": 0}))
    assert c._cnv_known is False
    assert c._cnv_applied is False


def test_set_auto_mode_off_reports_failure_when_mode_does_not_stick():
    cam = FakeLightApi(led={"mode": 1}, ignore_mode=True)
    assert asyncio.run(cam.set_auto_mode(False)) is False


def test_get_whiteled_waits_for_the_client_lock():
    # Poll reads must not interleave with a locked write/token renewal
    # on the shared CGI session.
    cam = FakeLightApi()

    async def go():
        await cam._lock.acquire()
        try:
            task = asyncio.create_task(cam.get_whiteled())
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            cam._lock.release()
        return await task

    led = asyncio.run(go())
    assert led["mode"] == 0
