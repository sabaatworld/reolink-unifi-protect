"""Protect's PTZ Auto Tracking toggle -> Reolink native aiTrack.

Protect sends ChangePTZAutoTrackSettings when the user toggles per-class
auto-tracking. The bridge maps it onto the camera's own tracking
(GetAiCfg/SetAiCfg): aiTrack on/off plus the per-class trackType flags.
Verified live on the E1 firmware: the nested {"AiCfg": {...}} write form
returns success but silently ignores aiTrack/trackType/aiStopBackTime;
only flat SetAiCfg writes apply. FakeAiCam below simulates that firmware
behavior so a regression to nested writes fails these tests.
"""

import argparse
import asyncio
import copy
import logging
from unittest import mock

from unifi import reolink_ptz as reolink_ptz_module
from unifi.cams import rtsp as rtsp_module
from unifi.cams.rtsp import RTSPCam
from unifi.reolink_ptz import ReolinkPtz

LOG = logging.getLogger("test")

AI_CFG = {
    "AiDetectType": {"dog_cat": 1, "face": 0, "people": 1, "vehicle": 1},
    "aiDisappearBackTime": 10,
    "aiStopBackTime": 20,
    "aiTrack": 0,
    "bSmartTrack": 0,
    "channel": 0,
    "trackPriorities": [0, 2, 3, 1],
    "trackTask": "1111",
    "trackType": {"dog_cat": 0, "face": 0, "people": 0, "vehicle": 0},
}


class FakeAiCam(ReolinkPtz):
    """Stateful fake with the real firmware's write semantics."""

    def __init__(self, fail=False, login_error=None, **kw):
        super().__init__("cam", "u", "p", LOG, **kw)
        self.fail = fail
        self.login_error = login_error
        self.calls = []
        self.cfg = copy.deepcopy(AI_CFG)

    async def _post(self, query, body):
        self.calls.append(body)
        out = []
        for c in body:
            if c["cmd"] == "Login":
                if self.login_error is not None:
                    out.append({"code": 1, "error": {"rspCode": self.login_error}})
                else:
                    out.append({"code": 0, "value": {"Token": {"name": "t"}}})
            elif c["cmd"] == "GetAiCfg":
                out.append({"code": 0, "value": copy.deepcopy(self.cfg)})
            elif c["cmd"] == "SetAiCfg":
                if self.fail:
                    out.append({"code": 1})
                else:
                    param = c["param"]
                    if "AiCfg" not in param:
                        # Flat form applies; nested form is silently
                        # ignored by the firmware (code 0, no effect).
                        for key, value in param.items():
                            if key != "channel":
                                self.cfg[key] = copy.deepcopy(value)
                    out.append({"code": 0})
            else:
                out.append({"code": 1 if self.fail else 0})
        return out

    def sent(self, cmd):
        return [c for call in self.calls for c in call if c["cmd"] == cmd]


def test_set_auto_track_enables_and_sets_track_type():
    cam = FakeAiCam()
    assert asyncio.run(cam.set_auto_track(True, {"person"})) is True
    assert cam.cfg["aiTrack"] == 1
    assert cam.cfg["bSmartTrack"] == 1
    # Default animal mode links dog_cat to the people bit.
    assert cam.cfg["trackType"] == {
        "people": 1,
        "vehicle": 0,
        "dog_cat": 1,
        "face": 0,
    }
    # Flat writes only (nested {"AiCfg": ...} is ignored by the
    # firmware); untouched fields survive because flat writes never
    # mention them.
    assert all("AiCfg" not in c["param"] for c in cam.sent("SetAiCfg"))
    assert cam.cfg["trackPriorities"] == [0, 2, 3, 1]
    assert cam.cfg["AiDetectType"] == AI_CFG["AiDetectType"]


def test_set_auto_track_animal_link_person():
    # Default mode: Animal follows Person exactly (Protect has no
    # Animal toggle, so its Person toggle drives both Reolink bits).
    cam = FakeAiCam()
    assert asyncio.run(cam.set_auto_track(True, {"person"})) is True
    assert cam.cfg["trackType"]["dog_cat"] == 1
    assert asyncio.run(cam.set_auto_track(True, {"vehicle"})) is True
    assert cam.cfg["trackType"] == {
        "people": 0,
        "vehicle": 1,
        "dog_cat": 0,
        "face": 0,
    }


def test_set_auto_track_animal_preserve_mode():
    cam = FakeAiCam(animal_mode="preserve")
    cam.cfg["trackType"]["dog_cat"] = 1
    assert asyncio.run(cam.set_auto_track(True, {"vehicle"})) is True
    assert cam.cfg["trackType"]["dog_cat"] == 1
    assert cam.cfg["trackType"]["people"] == 0


def test_set_auto_track_animal_exact_and_off_modes():
    cam = FakeAiCam(animal_mode="exact")
    assert asyncio.run(cam.set_auto_track(True, {"animal"})) is True
    assert cam.cfg["trackType"] == {
        "people": 0,
        "vehicle": 0,
        "dog_cat": 1,
        "face": 0,
    }
    cam = FakeAiCam(animal_mode="off")
    assert asyncio.run(cam.set_auto_track(True, {"animal"})) is True
    assert cam.cfg["trackType"]["dog_cat"] == 0


def test_timeout_steps_are_configurable():
    cam = FakeAiCam(timeout_steps=(5, 15, 45))
    assert cam.snap_timeout(20) == 15
    assert asyncio.run(cam.set_auto_track_timeout(20)) is True
    assert cam.cfg["aiStopBackTime"] == 15
    # Default steps: 15 ties between 10 and 20 -> lower wins.
    assert FakeAiCam().snap_timeout(15) == 10


def test_set_auto_track_disable():
    cam = FakeAiCam()
    cam.cfg["aiTrack"] = cam.cfg["bSmartTrack"] = 1
    assert asyncio.run(cam.set_auto_track(False)) is True
    assert cam.cfg["aiTrack"] == 0
    assert cam.cfg["bSmartTrack"] == 0
    flat = [c["param"] for c in cam.sent("SetAiCfg") if "bSmartTrack" in c["param"]]
    assert flat == [{"channel": 0, "aiTrack": 0, "bSmartTrack": 0}]


def test_login_failure_raises_rspcode_not_keyerror():
    # Session cap on the camera: Login returns code 1 / rspCode -5 with
    # no Token. Callers must see that error, not a bare KeyError.
    cam = FakeAiCam(login_error=-5)
    try:
        asyncio.run(cam.get_ai_cfg())
    except RuntimeError as exc:
        assert "-5" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_set_auto_track_returns_false_on_rejection():
    cam = FakeAiCam(fail=True)
    assert asyncio.run(cam.set_auto_track(True, {"person"})) is False


class FakePtzClient:
    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.guard_calls = []
        self.guard = (False, 60)
        self.cfg = {
            "aiTrack": 1,
            "bSmartTrack": 1,
            "aiStopBackTime": 30,
            "trackType": {"people": 1, "vehicle": 1, "dog_cat": 0, "face": 0},
        }

    async def get_guard_return(self):
        return self.guard

    guard_fail = False
    ai_cfg_fail = False

    async def set_guard_return(self, enabled, timeout_s=None):
        self.guard_calls.append((enabled, timeout_s))
        if self.guard_fail:
            return False
        self.guard = (enabled, timeout_s if timeout_s is not None else self.guard[1])
        return True

    async def set_auto_track(self, enabled, classes=None):
        self.calls.append((enabled, classes))
        return True

    def snap_timeout(self, timeout_sec):
        return ReolinkPtz._snap_to(timeout_sec, (10, 20, 30, 60))

    async def set_auto_track_timeout(self, timeout_sec):
        self.timeouts.append(timeout_sec)
        return True

    async def get_ai_cfg(self):
        self.ai_cfg_calls = getattr(self, "ai_cfg_calls", 0) + 1
        if self.ai_cfg_fail:
            raise RuntimeError("login failed")
        return dict(self.cfg)


def make_cam():
    c = RTSPCam.__new__(RTSPCam)
    c.args = argparse.Namespace(
        ptz=True,
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
        protect_ring_user=None,
        protect_ring_password=None,
        host="nvr",
        mac="02:00:00:00:00:04",
        reolink_scheme="https",
    )
    c.logger = LOG
    c._ptz = FakePtzClient()
    return c


def test_handler_maps_object_types():
    c = make_cam()
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": ["person"]}))
    assert c._ptz.calls == [(True, {"person"})]


def test_handler_empty_object_types_disables():
    c = make_cam()
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": []}))
    assert c._ptz.calls == [(False, set())]


def test_handler_nested_object_types():
    c = make_cam()
    asyncio.run(
        c.ptz_auto_track_settings(
            {"smartDetectSettings": {"autoTrackingObjectTypes": ["person", "vehicle"]}}
        )
    )
    assert c._ptz.calls == [(True, {"person", "vehicle"})]


def test_handler_first_classes_push_applies_protect_wins():
    # Protect-wins at connect (like native cameras): the first push
    # after a restart applies Protect's stored classes to the camera.
    c = make_cam()
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": []}))
    assert c._ptz.calls == [(False, set())]
    # Identical repeat is deduped; a real change applies again.
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": []}))
    assert c._ptz.calls == [(False, set())]
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": ["person"]}))
    assert c._ptz.calls == [(False, set()), (True, {"person"})]


def test_handler_timeout_push_fetches_classes_from_protect():
    # Partial push (timeout only): classes come from Protect's DB.
    c = make_cam()
    c.args.protect_ring_user = "user"
    c.args.protect_ring_password = "pw"

    async def fetch():
        return {
            "smartDetectSettings": {
                "autoTrackingObjectTypes": ["person", "vehicle"],
                "autoTrackingTimeoutSec": 15,
            }
        }

    c._fetch_protect_camera = fetch
    asyncio.run(
        c.ptz_auto_track_settings(
            {"trackTimeoutSec": 20, "backToPresetPosition": False}
        )
    )
    assert c._ptz.calls == [(True, {"person", "vehicle"})]
    assert c._ptz.timeouts == [20]


def test_handler_classes_push_fetches_timeout_from_protect():
    # Partial push (classes only): timeout comes from Protect's DB.
    c = make_cam()
    c.args.protect_ring_user = "user"
    c.args.protect_ring_password = "pw"

    async def fetch():
        return {
            "smartDetectSettings": {
                "autoTrackingObjectTypes": ["person"],
                "autoTrackingTimeoutSec": 30,
            }
        }

    c._fetch_protect_camera = fetch
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": ["person"]}))
    assert c._ptz.calls == [(True, {"person"})]
    assert c._ptz.timeouts == [30]


def test_handler_unknown_shape_is_ignored():
    c = make_cam()
    asyncio.run(c.ptz_auto_track_settings({"somethingElse": 1}))
    assert c._ptz.calls == []


def test_handler_off_without_ptz():
    c = make_cam()
    c.args.ptz = False
    asyncio.run(c.ptz_auto_track_settings({"autoTrackingObjectTypes": ["person"]}))
    assert c._ptz.calls == []


def test_handler_timeout_only_payload():
    c = make_cam()
    asyncio.run(
        c.ptz_auto_track_settings(
            {"trackTimeoutSec": 20, "backToPresetPosition": False}
        )
    )
    assert c._ptz.calls == []
    assert c._ptz.timeouts == [20]


def test_set_auto_track_timeout_writes_aistopbacktime():
    cam = FakeAiCam()
    assert asyncio.run(cam.set_auto_track_timeout(45)) is True
    # Reolink only allows 10/20/30/60; 45 snaps to nearest (tie -> lower).
    assert cam.cfg["aiStopBackTime"] == 30
    # Flat form only; other fields untouched.
    assert all("AiCfg" not in c["param"] for c in cam.sent("SetAiCfg"))
    assert cam.cfg["aiTrack"] == AI_CFG["aiTrack"]


def test_set_auto_track_timeout_snaps_to_allowed_steps():
    cam = FakeAiCam()
    assert asyncio.run(cam.set_auto_track_timeout(3600)) is True
    assert cam.cfg["aiStopBackTime"] == 60


def test_handler_query_responds_with_camera_timeout():
    # Protect pulls defaults by sending {} and reading trackTimeoutSec
    # from the response; that is how Reolink-side Object Stops reaches
    # Protect's DB at connect.
    c = make_cam()
    result = asyncio.run(c.ptz_auto_track_settings({}))
    assert result == {"trackTimeoutSec": 30}
    assert c._ptz.calls == []
    assert c._ptz.timeouts == []


def test_handler_first_timeout_push_applies_protect_wins():
    c = make_cam()
    asyncio.run(c.ptz_auto_track_settings({"trackTimeoutSec": 20}))
    assert c._ptz.timeouts == [20]
    # Same snapped value again: deduped (45 snaps to 30, applied once).
    asyncio.run(c.ptz_auto_track_settings({"trackTimeoutSec": 20}))
    assert c._ptz.timeouts == [20]
    asyncio.run(c.ptz_auto_track_settings({"trackTimeoutSec": 45}))
    assert c._ptz.timeouts == [20, 45]


def test_state_sync_patches_protect_when_camera_diverges():
    # Person known in Protect; Reolink side added Vehicle -> patch back.
    c = make_cam()
    c.args.protect_ring_user = "user"
    c.args.protect_ring_password = "pw"
    c._autotrack_known_classes = frozenset({"person"})
    c._autotrack_known_timeout = 20
    patched = []

    async def patch(classes, timeout):
        patched.append((set(classes), timeout))
        return True

    c._patch_protect_tracking = patch
    asyncio.run(c._sync_state_once())
    assert patched == [({"person", "vehicle"}, 30)]


def test_state_sync_no_patch_without_credentials():
    c = make_cam()
    c.args.protect_ring_user = None
    c.args.protect_ring_password = None
    c._autotrack_known_classes = frozenset({"person"})
    c._autotrack_known_timeout = 20
    patched = []

    async def patch(classes, timeout):
        patched.append((set(classes), timeout))
        return True

    c._patch_protect_tracking = patch
    asyncio.run(c._sync_state_once())
    assert patched == []


def test_smart_motion_settings_forward_auto_tracking():
    c = make_cam()
    c._msg_id = 0
    msg = {
        "functionName": "ChangeSmartDetectSettings",
        "messageId": 7,
        "payload": {
            # Real Protect shape (observed live): the selection rides at
            # payload top level as enablePTZAutoTracking{objectTypes}.
            "enableSmartDetect": ["person"],
            "zones": {"1": {"objectTypes": ["person"]}},
            "enablePTZAutoTracking": {"objectTypes": ["person"], "allowZoom": False},
        },
    }
    asyncio.run(c.process_smart_motion_settings(msg))
    assert c._ptz.calls == [(True, {"person"})]


def test_set_auto_track_login_failure_returns_false():
    cam = FakeAiCam(login_error=-5)
    assert asyncio.run(cam.set_auto_track(True, {"person"})) is False


def test_ptz_client_wiring_from_options():
    # Parser options -> ReolinkPtz constructor (per-camera config).
    c = make_cam()
    del c._ptz
    c.args.ptz_tracking_timeout_steps = "5,15,bogus,45"
    c.args.ptz_tracking_animal_mode = "preserve"
    c.args.ptz_move_max_speed = 999  # clamped to Reolink's 1-64 range
    c.args.ptz_zoom_speed_far = 20
    c.args.ptz_zoom_speed_near = 3
    client = c._reolink_ptz_client()
    assert client.timeout_steps == (5, 15, 45)
    assert client.animal_mode == "preserve"
    assert client.move_max_speed == 64
    assert client.zoom_speed_far == 20
    assert client.zoom_speed_near == 3


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def json(self, content_type=None):
        return self._payload

    async def read(self):
        return b""


class _FakeCtx:
    def __init__(self, obj):
        self._obj = obj

    async def __aenter__(self):
        return self._obj

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, cams, patch_status=200):
        self.cams = cams
        self.patch_status = patch_status
        self.gets = 0
        self.patches = []
        self.patch_bodies = []

    def get(self, url, **kw):
        self.gets += 1
        return _FakeCtx(_FakeResp(self.cams))

    def patch(self, url, **kw):
        self.patches.append(url)
        self.patch_bodies.append(kw.get("json"))
        return _FakeCtx(_FakeResp({}, self.patch_status))


CAM = {"id": "abc", "mac": "02:00:00:00:00:04"}


def test_protect_cam_id_resolves_and_caches():
    c = make_cam()
    session = _FakeSession([CAM])
    assert asyncio.run(c._protect_cam_id(session, {})) == "abc"
    assert asyncio.run(c._protect_cam_id(session, {})) == "abc"
    assert session.gets == 1


def test_protect_cam_id_missing_backs_off():
    c = make_cam()
    session = _FakeSession([])
    assert asyncio.run(c._protect_cam_id(session, {})) is None
    assert asyncio.run(c._protect_cam_id(session, {})) is None
    assert session.gets == 1


def _protect_cam_with_fake_session(fake):
    c = make_cam()
    c.args.protect_ring_user = "user"
    c.args.protect_ring_password = "pw"

    async def login(session):
        return "csrf"

    c._protect_login = login
    return c, mock.patch.object(
        rtsp_module.aiohttp, "ClientSession", lambda *a, **k: _FakeCtx(fake)
    )


def test_fetch_protect_camera_uses_list_endpoint():
    cam = {**CAM, "smartDetectSettings": {"autoTrackingTimeoutSec": 30}}
    session = _FakeSession([cam])
    c, patcher = _protect_cam_with_fake_session(session)
    with patcher:
        fetched = asyncio.run(c._fetch_protect_camera())
    assert fetched["id"] == "abc"
    assert fetched["smartDetectSettings"]["autoTrackingTimeoutSec"] == 30


def test_patch_protect_tracking_404_backs_off_before_login():
    session = _FakeSession([CAM], patch_status=404)
    c, patcher = _protect_cam_with_fake_session(session)
    with patcher:
        assert asyncio.run(c._patch_protect_tracking({"person"}, 20)) is False
        assert c._protect_cam_id_cached is None
        assert c._protect_cam_id_missing_until > 0
        # Backoff hits before any new login/PATCH.
        session.patches.clear()
        assert asyncio.run(c._patch_protect_tracking({"person"}, 20)) is False
        assert session.patches == []


def test_state_sync_retries_unapplied_protect_state():
    # Connect-time apply failed (e.g. camera session cap): the poll
    # retries the known Protect state until it lands once.
    c = make_cam()
    c._autotrack_known_classes = frozenset({"person"})
    c._autotrack_known_timeout = 30
    c._autotrack_applied_timeout = 30  # isolate the classes retry
    asyncio.run(c._sync_state_once())
    assert c._ptz.calls == [(True, {"person"})]
    assert c._autotrack_applied == (True, frozenset({"person"}))


def test_close_logs_out_cgi_token():
    # Camera CGI sessions are capped; close() must Logout instead of
    # orphaning the session until lease expiry.
    class FakeHttpSession:
        closed = False

        def __init__(self):
            self.posts = []

        def post(self, url, **kw):
            self.posts.append((url, kw.get("json")))
            return _FakeCtx(_FakeResp({}))

        async def close(self):
            self.closed = True

    fake = FakeHttpSession()
    cam = FakeAiCam()
    cam._token = "tok123"
    with mock.patch.object(
        reolink_ptz_module.aiohttp, "ClientSession", lambda *a, **k: fake
    ):
        asyncio.run(cam.close())
    assert cam._token is None
    assert fake.posts[0][1] == [{"cmd": "Logout", "action": 0}]
    assert "token=tok123" in fake.posts[0][0]


def _guard_cam(fetch_ms=45000):
    c = make_cam()
    fetches = []

    async def fake_fetch():
        fetches.append(1)
        ptz = {"returnHomeAfterInactivityMs": fetch_ms} if fetch_ms else {}
        return {"ptz": ptz, "smartDetectSettings": {}}

    c._fetch_protect_camera = fake_fetch
    c._guard_fetches = fetches
    return c


def test_handler_back_to_preset_applies_guard_with_fetched_interval():
    # Protect pushes only the bool; the interval comes from its stored
    # camera state (ptz.returnHomeAfterInactivityMs), like the tracking
    # timeout merge.
    c = _guard_cam(fetch_ms=45000)
    asyncio.run(
        c.ptz_auto_track_settings({"trackTimeoutSec": 20, "backToPresetPosition": True})
    )
    assert c._ptz.guard_calls == [(True, 45)]
    assert c._guard_return_known == (True, 45)
    assert c._guard_return_applied == (True, 45)


def test_handler_back_false_disables_guard():
    c = _guard_cam(fetch_ms=30000)
    asyncio.run(
        c.ptz_auto_track_settings(
            {"trackTimeoutSec": 20, "backToPresetPosition": False}
        )
    )
    assert c._ptz.guard_calls == [(False, 30)]
    assert c._guard_return_known == (False, 30)


def test_handler_guard_not_refetched_or_rewritten_when_unchanged():
    # The interval is re-fetched on every back-bearing push (Protect
    # re-pushes the bool on slider moves without the interval), but an
    # unchanged desired state is not rewritten to the camera.
    c = _guard_cam(fetch_ms=30000)
    payload = {
        "autoTrackingObjectTypes": ["person"],
        "trackTimeoutSec": 30,
        "backToPresetPosition": True,
    }
    asyncio.run(c.ptz_auto_track_settings(payload))
    asyncio.run(c.ptz_auto_track_settings(payload))
    assert c._ptz.guard_calls == [(True, 30)]
    assert len(c._guard_fetches) == 2


def test_handler_guard_bool_only_when_interval_unavailable():
    # No Protect API access (fetch returns nothing): apply the bool with
    # the camera's current interval (None = keep), still record known.
    c = make_cam()

    async def no_fetch():
        return None

    c._fetch_protect_camera = no_fetch
    asyncio.run(c.ptz_auto_track_settings({"backToPresetPosition": True}))
    assert c._ptz.guard_calls == [(True, None)]
    assert c._guard_return_known == (True, None)
    assert c._guard_return_applied == (True, None)


class _FakeLightClient:
    def __init__(self, led=None):
        self.led = led or {
            "mode": 0,
            "wlAiDetectType": {"people": 1, "vehicle": 1, "dog_cat": 1},
        }
        self.auto_calls = []

    async def get_whiteled(self):
        return copy.deepcopy(self.led)

    async def set_auto_mode(self, enabled):
        self.auto_calls.append(enabled)
        self.led["mode"] = 1 if enabled else 0
        if enabled:
            self.led["wlAiDetectType"] = {"people": 1, "vehicle": 1, "dog_cat": 1}
        return True

    async def close(self):
        pass


class _FakeIspClient:
    def __init__(self, osd=None, flicker="60HZ"):
        self.osd = osd or {
            "bgcolor": 0,
            "channel": 0,
            "osdChannel": {"enable": 0, "name": "Cam", "pos": ""},
            "osdTime": {"enable": 1, "pos": "Top Center"},
            "watermark": 0,
        }
        self.flicker = flicker
        self._applied = {}
        self.applied_options = []

    async def get_osd(self):
        return copy.deepcopy(self.osd)

    async def set_osd(self, osd):
        self.osd = copy.deepcopy(osd)
        return True

    async def get_anti_flicker(self):
        return self.flicker

    async def apply(self, options):
        self.applied_options.append(dict(options))
        if "aeMode" in options:
            self._applied["aeMode"] = options["aeMode"]
            self.flicker = {
                "auto": "Other",
                "flick50": "50HZ",
                "flick60": "60HZ",
            }[options["aeMode"]]


def _sync_cam(fake_isp=None, fake_light=None):
    session = _FakeSession([CAM])
    c, patcher = _protect_cam_with_fake_session(session)
    c.args.reolink_isp = True
    c.args.spotlight = True
    c.args.name = "Cam"
    if fake_isp is not None:
        c._isp = fake_isp
        c._isp_state = {}
    if fake_light is not None:
        c._light = fake_light
    return c, patcher, session


def test_poll_patches_flicker_adoption_to_protect():
    # Adopted auto + camera at 60HZ: the poll patches Protect to flick60.
    fake = _FakeIspClient(flicker="60HZ")
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._flicker_known = "auto"
    c._flicker_applied = "auto"
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == [{"ispSettings": {"aeMode": "flick60"}}]
    assert c._flicker_known == "flick60"
    assert c._flicker_applied == "flick60"


def test_poll_flicker_own_state_no_patch():
    fake = _FakeIspClient(flicker="60HZ")
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._flicker_known = "flick60"
    c._flicker_applied = "flick60"
    # OSD known matches the fake camera so only flicker is exercised.
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == []


def test_poll_retries_unapplied_flicker():
    fake = _FakeIspClient(flicker="60HZ")
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._flicker_known = "flick50"
    c._flicker_applied = None
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert fake.applied_options == [{"aeMode": "flick50"}]
    assert c._flicker_applied == "flick50"
    assert session.patch_bodies == []


def test_poll_patches_osd_back():
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._osd_known = {
        "isDateEnabled": False,
        "isNameEnabled": False,
        "isLogoEnabled": False,
        "overlayLocation": "topLeft",
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert len(session.patch_bodies) == 1
    patched = session.patch_bodies[0]["osdSettings"]
    assert patched["isDateEnabled"] is True
    assert "overlayLocation" not in patched  # Top Center unrepresentable
    assert c._osd_known == patched


def test_poll_osd_center_position_alone_does_not_patch():
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
        "overlayLocation": "topLeft",
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == []


def test_poll_patches_guard_off_to_protect():
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    c._guard_return_known = (True, 30)
    c._guard_return_applied = (True, 30)
    c._ptz.guard = (False, 30)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == [{"ptz": {"returnHomeAfterInactivityMs": None}}]
    assert c._guard_return_known == (False, 30)


def test_poll_guard_over_60_logs_without_patch():
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    c._guard_return_known = (True, 30)
    c._guard_return_applied = (True, 30)
    c._ptz.guard = (True, 120)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == []
    assert c._guard_return_known == (True, 30)


def test_poll_retries_unapplied_guard():
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    c._guard_return_known = (True, 45)
    c._guard_return_applied = None
    c._ptz.guard = (False, 60)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert c._ptz.guard_calls == [(True, 45)]
    assert c._guard_return_applied == (True, 45)
    assert session.patch_bodies == []


def test_poll_patches_cnv_back():
    fake_light = _FakeLightClient(
        led={"mode": 1, "wlAiDetectType": {"people": 1, "vehicle": 1, "dog_cat": 1}}
    )
    c, patcher, session = _sync_cam(fake_light=fake_light)
    c._cnv_known = False
    c._cnv_applied = False
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == [
        {"ispSettings": {"isColorNightVisionEnabled": True}}
    ]
    assert c._cnv_known is True
    assert c._cnv_applied is True


def test_handler_guard_failure_leaves_known_for_poll_retry():
    c = _guard_cam(fetch_ms=45000)
    c._ptz.guard_fail = True
    asyncio.run(
        c.ptz_auto_track_settings({"trackTimeoutSec": 20, "backToPresetPosition": True})
    )
    assert c._guard_return_known == (True, 45)
    assert getattr(c, "_guard_return_applied", None) != (True, 45)
    c._ptz.guard_fail = False
    asyncio.run(c._sync_guard_once())
    assert c._guard_return_applied == (True, 45)


def test_handler_guard_slider_move_refetches_interval():
    # Protect re-pushes only the bool when the slider moves; the handler
    # must re-fetch the interval instead of latching the first one.
    c = _guard_cam(fetch_ms=30000)
    payload = {"trackTimeoutSec": 20, "backToPresetPosition": True}
    asyncio.run(c.ptz_auto_track_settings(payload))
    assert c._ptz.guard_calls == [(True, 30)]

    async def fetch45():
        return {
            "ptz": {"returnHomeAfterInactivityMs": 45000},
            "smartDetectSettings": {},
        }

    c._fetch_protect_camera = fetch45
    asyncio.run(c.ptz_auto_track_settings(payload))
    assert c._ptz.guard_calls == [(True, 30), (True, 45)]
    assert c._guard_return_known == (True, 45)


def test_poll_guard_interval_applies_db_value_when_known_unknown():
    # Bool applied while the API was unreachable (known interval None):
    # once access lands, the DB interval is applied TO the camera —
    # Protect is not overwritten with the camera's stale interval.
    fake = _FakeIspClient()
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._guard_return_known = (True, None)
    c._guard_return_applied = (True, None)
    c._ptz.guard = (True, 60)

    async def fetch():
        return {
            "ptz": {"returnHomeAfterInactivityMs": 30000},
            "smartDetectSettings": {},
        }

    c._fetch_protect_camera = fetch
    with patcher:
        asyncio.run(c._sync_guard_once())
    assert c._ptz.guard_calls == [(True, 30)]
    assert c._guard_return_known == (True, 30)
    assert session.patch_bodies == []


def test_poll_non_ptz_camera_skips_ai_cfg_and_still_syncs_isp():
    fake = _FakeIspClient(flicker="60HZ")
    c, patcher, session = _sync_cam(fake_isp=fake)
    c.args.ptz = False
    c._flicker_known = "auto"
    c._flicker_applied = "auto"
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert getattr(c._ptz, "ai_cfg_calls", 0) == 0
    assert session.patch_bodies == [{"ispSettings": {"aeMode": "flick60"}}]


def test_poll_ai_cfg_failure_does_not_block_isp_sync():
    fake = _FakeIspClient(flicker="60HZ")
    c, patcher, session = _sync_cam(fake_isp=fake)
    c._ptz.ai_cfg_fail = True
    c._flicker_known = "auto"
    c._flicker_applied = "auto"
    c._osd_known = {
        "isDateEnabled": True,
        "isNameEnabled": False,
        "isLogoEnabled": False,
    }
    c._osd_applied = dict(c._osd_known)
    with patcher:
        asyncio.run(c._sync_state_once())
    assert session.patch_bodies == [{"ispSettings": {"aeMode": "flick60"}}]
