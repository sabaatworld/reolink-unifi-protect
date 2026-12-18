"""Write Protect's image settings (brightness, WDR, ...) to a Reolink camera.

Protect is the source of truth: when it sends ``ChangeIspSettings`` the changed
values are written to the camera once. Nothing is polled or read back.

Mapping (Protect 0-100 sliders to Reolink 0-255, where 50 is the 128 midpoint):

* brightness/contrast/saturation/hue/sharpness -> ``SetImage``
* denoise -> ``nr3d`` (on above 0), mirror -> ``mirroring``, flip -> ``rotation``
* wdr -> ``hdr`` on cameras that have it: Protect low = Reolink Auto
  (2), middle and high = On (1), off = Off (0); otherwise ``backLight``
  ``DynamicRangeControl`` with ``drc`` set from the level, or ``Off`` at 0
"""

import asyncio
import json
import logging
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

import aiohttp

IMAGE_FIELDS = {
    "brightness": "bright",
    "contrast": "contrast",
    "saturation": "saturation",
    "hue": "hue",
    "sharpness": "sharpen",
}
HANDLED = {*IMAGE_FIELDS, "denoise", "mirror", "flip", "wdr", "aeMode"}
# Reolink antiFlicker values (verified live 2026-12-11): the auto-equivalent
# is literally "Other"; "AUTO"/"Auto"/"Outdoor" are silently ignored.
FLICKER_AUTO_VALUES = ("Other", "50HZ", "60HZ")


def sanitize_flicker_auto(value: Any) -> str:
    return value if value in FLICKER_AUTO_VALUES else "Other"


def plan_flicker(ae_mode: Any, auto_value: str = "Other") -> Optional[str]:
    """Protect Frequency Setting (``aeMode``) -> Reolink ``antiFlicker``."""
    if ae_mode == "flick50":
        return "50HZ"
    if ae_mode == "flick60":
        return "60HZ"
    if ae_mode == "auto":
        return sanitize_flicker_auto(auto_value)
    return None


def flicker_to_ae_mode(value: Any) -> Optional[str]:
    """Reolink ``antiFlicker`` -> Protect ``aeMode`` (None when unmappable)."""
    return {"Other": "auto", "50HZ": "flick50", "60HZ": "flick60"}.get(value)


# Reolink HDR is off/on/auto, so Protect's levels fold: low=auto, middle/high=on.
HDR_BY_WDR = {0: 0, 1: 2, 2: 1, 3: 1}
# Protect's WDR levels are 0 (off) to 3; spread them over the DRC range.
WDR_DRC_LEVELS = {1: 85, 2: 170, 3: 255}


def _auth_error(response: Any) -> bool:
    """Recognize the camera's explicit invalid/expired-session responses."""
    if isinstance(response, dict):
        response = [response]
    return isinstance(response, list) and any(
        isinstance(result, dict)
        and result.get("code") != 0
        and isinstance(result.get("error"), dict)
        and result["error"].get("rspCode") in (-6, -7)
        for result in response
    )


def scale(value: Any) -> int:
    return max(0, min(255, round(float(value) * 255 / 100)))


def plan_changes(
    options: dict[str, Any],
    isp: Optional[dict[str, Any]],
    flicker_auto_value: str = "Other",
) -> tuple[dict[str, int], dict[str, Any]]:
    """Return (Image fields, Isp fields) to write for Protect's changed options.

    ``isp`` is the camera's current Isp block; it decides how WDR maps.
    """
    image: dict[str, int] = {}
    for key, field in IMAGE_FIELDS.items():
        if key in options:
            image[field] = scale(options[key])

    out: dict[str, Any] = {}
    if "denoise" in options:
        out["nr3d"] = 1 if int(options["denoise"]) > 0 else 0
    if "mirror" in options:
        out["mirroring"] = 1 if int(options["mirror"]) else 0
    if "flip" in options:
        out["rotation"] = 1 if int(options["flip"]) else 0
    if "wdr" in options:
        level = max(0, min(3, int(options["wdr"])))
        if isp is not None and "hdr" in isp:
            out["hdr"] = HDR_BY_WDR[level]
        elif level:
            out["backLight"] = "DynamicRangeControl"
            out["drc"] = WDR_DRC_LEVELS[level]
        else:
            out["backLight"] = "Off"
    if "aeMode" in options:
        flicker = plan_flicker(options["aeMode"], flicker_auto_value)
        if flicker:
            out["antiFlicker"] = flicker
    return image, out


# Protect's single overlay location <-> Reolink's per-element positions.
# Protect offers only the four corners; Reolink also has Top/Bottom Center,
# which cannot be represented back in Protect (see osd_to_protect).
OSD_POS_TO_REOLINK = {
    "topLeft": "Upper Left",
    "topRight": "Upper Right",
    "bottomLeft": "Lower Left",
    "bottomRight": "Lower Right",
}
OSD_POS_TO_PROTECT = {value: key for key, value in OSD_POS_TO_REOLINK.items()}
# The firmware rejects SetOsd with both elements enabled at the same
# position (rspCode -4, verified live 2026-12-11). When Protect's single
# location would put both there, the name element takes the same-row
# opposite corner and the time element keeps Protect's location.
OSD_POS_FALLBACK = {
    "Upper Left": "Upper Right",
    "Upper Right": "Upper Left",
    "Lower Left": "Lower Right",
    "Lower Right": "Lower Left",
}


def _osd_block(payload: dict) -> dict:
    """The per-stream OSD block (``_1``) of a ChangeOsdSettings payload."""
    if not isinstance(payload, dict):
        return {}
    block = payload.get("_1")
    if isinstance(block, dict):
        return block
    for value in payload.values():
        if isinstance(value, dict) and ("enableDate" in value or "tag" in value):
            return value
    return {}


def plan_osd_write(payload: dict, current: dict, fallback_name: str) -> dict:
    """Full Reolink Osd dict to write for a Protect OSD payload.

    Captured live shape: per-stream ``tag`` (camera name on iff non-empty),
    ``enableDate``, ``enableLogo`` (the watermark), plus top-level
    ``overlayLocation``. Stats/bitrate levels have no Reolink equivalent
    and are ignored. Unknown locations keep each element's current pos.
    """
    block = _osd_block(payload)
    current = current if isinstance(current, dict) else {}
    cur_time = current.get("osdTime") or {}
    cur_channel = current.get("osdChannel") or {}
    mapped = OSD_POS_TO_REOLINK.get(str(payload.get("overlayLocation") or ""))
    tag = str(block.get("tag") or "")
    time_enable = 1 if block.get("enableDate") else 0
    channel_enable = 1 if tag.strip() else 0
    time_pos = mapped or cur_time.get("pos") or ""
    channel_pos = mapped or cur_channel.get("pos") or ""
    if time_enable and channel_enable and time_pos and time_pos == channel_pos:
        channel_pos = OSD_POS_FALLBACK.get(time_pos, channel_pos)
    return {
        "bgcolor": current.get("bgcolor", 0),
        "channel": current.get("channel", 0),
        "osdChannel": {
            "enable": channel_enable,
            "name": tag or cur_channel.get("name") or fallback_name,
            "pos": channel_pos,
        },
        "osdTime": {
            "enable": time_enable,
            "pos": time_pos,
        },
        "watermark": 1 if block.get("enableLogo") else 0,
    }


def osd_to_protect(osd: dict) -> dict:
    """Protect ``osdSettings`` values for a Reolink Osd dict.

    The single ``overlayLocation`` comes from the date element when it is
    on, else the name element; center positions omit the key entirely
    (they have no Protect equivalent).
    """
    osd = osd if isinstance(osd, dict) else {}
    time_el = osd.get("osdTime") or {}
    channel_el = osd.get("osdChannel") or {}
    out: dict[str, Any] = {
        "isDateEnabled": bool(time_el.get("enable")),
        "isNameEnabled": bool(channel_el.get("enable")),
        "isLogoEnabled": bool(osd.get("watermark")),
    }
    pos = None
    if time_el.get("enable"):
        pos = time_el.get("pos")
    elif channel_el.get("enable"):
        pos = channel_el.get("pos")
    location = OSD_POS_TO_PROTECT.get(str(pos or ""))
    if location:
        out["overlayLocation"] = location
    return out


class ReolinkIsp:
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        logger: logging.Logger,
        channel: int = 0,
        scheme: str = "https",
        flicker_auto_value: str = "Other",
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.logger = logger
        self.channel = channel
        self.scheme = scheme
        self.flicker_auto_value = sanitize_flicker_auto(flicker_auto_value)
        self._token: Optional[str] = None
        self._lock = asyncio.Lock()
        self._applied: dict[str, Any] = {}

    def _url(self, query: str) -> str:
        return f"{self.scheme}://{self.host}/cgi-bin/api.cgi?{query}"

    async def _post(self, query: str, body: list) -> list:
        url = self._url(query)
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, json=body, ssl=False, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                return await resp.json(content_type=None)

    async def _login(self) -> None:
        res = await self._post(
            "cmd=Login",
            [
                {
                    "cmd": "Login",
                    "param": {
                        "User": {
                            "Version": "0",
                            "userName": self.user,
                            "password": self.password,
                        }
                    },
                }
            ],
        )
        first = res[0] if isinstance(res, list) and res else {}
        try:
            self._token = first["value"]["Token"]["name"]
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            self._token = None
            detail = first.get("error") if isinstance(first, dict) else None
            raise RuntimeError(f"Reolink login failed: {detail}") from exc

    async def close(self) -> None:
        """Log out the CGI token (sessions are capped; see ReolinkPtz.close)."""
        if self._token is None:
            return
        token, self._token = self._token, None
        try:
            await asyncio.wait_for(
                self._post(
                    f"token={token}",
                    [{"cmd": "Logout", "action": 0}],
                ),
                timeout=3,
            )
        except Exception:  # noqa: BLE001 (best effort)
            pass

    async def _call(self, cmds: list) -> list:
        for attempt in (0, 1):
            if self._token is None:
                await self._login()
            res = await self._post(f"token={self._token}", cmds)
            # rspCode -6 / -7 mean the token is no longer valid.
            if attempt == 0 and _auth_error(res):
                self._token = None
                continue
            return res
        return res

    async def apply(self, options: dict[str, Any]) -> None:
        """Write the options that changed since the last successful apply."""
        changed = {
            k: v
            for k, v in options.items()
            if k in HANDLED and self._applied.get(k) != v
        }
        if not changed:
            return
        async with self._lock:
            try:
                isp_res = await self._call(
                    [{"cmd": "GetIsp", "action": 0, "param": {"channel": self.channel}}]
                )
                isp = isp_res[0].get("value", {}).get("Isp")
                image, isp_fields = plan_changes(changed, isp, self.flicker_auto_value)
                cmds = []
                if image:
                    cmds.append(
                        {
                            "cmd": "SetImage",
                            "param": {"Image": {"channel": self.channel, **image}},
                        }
                    )
                if isp_fields and isp is not None:
                    cmds.append(
                        {
                            "cmd": "SetIsp",
                            "param": {"Isp": {**isp, **isp_fields}},
                        }
                    )
                if not cmds:
                    return
                res = await self._call(cmds)
                bad = [r for r in res if r.get("code") != 0]
                if bad:
                    self.logger.warning("Reolink rejected image settings: %s", bad)
                    return
                self._applied.update(changed)
                self.logger.info(
                    "Applied image settings to Reolink: %s", sorted(changed)
                )
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not apply image settings: %s", exc)

    async def get_anti_flicker(self) -> Optional[str]:
        """The camera's current antiFlicker string, or None when unreadable."""
        async with self._lock:
            try:
                res = await self._call(
                    [{"cmd": "GetIsp", "action": 0, "param": {"channel": self.channel}}]
                )
                isp = res[0].get("value", {}).get("Isp") if res else None
                value = isp.get("antiFlicker") if isinstance(isp, dict) else None
                return value if isinstance(value, str) else None
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not read anti-flicker: %s", exc)
                return None

    async def _get_osd_unlocked(self) -> Optional[dict]:
        try:
            res = await self._call(
                [{"cmd": "GetOsd", "action": 0, "param": {"channel": self.channel}}]
            )
            osd = res[0].get("value", {}).get("Osd") if res else None
            return osd if isinstance(osd, dict) else None
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Could not read Reolink OSD: %s", exc)
            return None

    async def get_osd(self) -> Optional[dict]:
        """The camera's current Osd dict, or None when unreadable."""
        async with self._lock:
            return await self._get_osd_unlocked()

    async def set_osd(self, osd: dict) -> bool:
        """Write the Osd dict (nested form) and verify by readback.

        Position is only compared for elements being enabled: the camera
        keeps a stale pos for disabled elements. Never raises.
        """
        async with self._lock:
            try:
                res = await self._call(
                    [{"cmd": "SetOsd", "action": 0, "param": {"Osd": osd}}]
                )
                bad = [r for r in res if r.get("code") != 0]
                if bad:
                    self.logger.warning("Reolink rejected OSD write: %s", bad)
                    return False
                after = await self._get_osd_unlocked()
                if after is None:
                    return False

                def element_ok(want: dict, got: dict) -> bool:
                    if want.get("enable") != got.get("enable"):
                        return False
                    if want.get("enable") and want.get("pos") != got.get("pos"):
                        return False
                    return True

                want_channel = osd.get("osdChannel") or {}
                got_channel = after.get("osdChannel") or {}
                ok = (
                    element_ok(want_channel, got_channel)
                    and want_channel.get("name", got_channel.get("name"))
                    == got_channel.get("name")
                    and element_ok(osd.get("osdTime") or {}, after.get("osdTime") or {})
                    and bool(osd.get("watermark")) == bool(after.get("watermark"))
                )
                if not ok:
                    self.logger.warning(
                        "Reolink OSD write did not stick: wanted %s, read %s",
                        osd,
                        after,
                    )
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not write Reolink OSD: %s", exc)
                return False

    async def get_ntp(self) -> Optional[dict[str, Any]]:
        """Read current Reolink NTP settings (enable, server, port, interval)."""
        async with self._lock:
            try:
                res = await self._call([{"cmd": "GetNtp", "action": 1, "param": {}}])
                if not res or res[0].get("code") != 0:
                    self.logger.warning("GetNtp failed: %s", res)
                    return None
                ntp = res[0].get("value", {}).get("Ntp")
                return dict(ntp) if isinstance(ntp, dict) else None
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not read Reolink NTP settings: %s", exc)
                return None

    async def sync_ntp(self) -> bool:
        """Trigger an immediate NTP sync preserving the camera's configured server.

        Skips without writing when NTP is disabled or no server is configured.
        """
        async with self._lock:
            try:
                res = await self._call([{"cmd": "GetNtp", "action": 1, "param": {}}])
                if not res or res[0].get("code") != 0:
                    self.logger.warning("Reolink NTP sync skipped (GetNtp): %s", res)
                    return False
                ntp = res[0].get("value", {}).get("Ntp")
                if not isinstance(ntp, dict):
                    return False
                if not ntp.get("enable") or not str(ntp.get("server") or "").strip():
                    self.logger.debug(
                        "Reolink NTP sync skipped: NTP disabled or server unset"
                    )
                    return False
                param = {
                    "Ntp": {
                        "enable": 1,
                        "server": str(ntp["server"]).strip(),
                        "port": int(ntp.get("port") or 123),
                        "interval": int(ntp.get("interval") or 1440),
                        "synchronize": 1,
                    }
                }
                set_res = await self._call(
                    [{"cmd": "SetNtp", "action": 0, "param": param}]
                )
                ok = bool(set_res) and all(r.get("code") == 0 for r in set_res)
                if ok:
                    self.logger.info(
                        "Triggered Reolink NTP sync (server=%s:%s)",
                        param["Ntp"]["server"],
                        param["Ntp"]["port"],
                    )
                else:
                    self.logger.warning("Reolink SetNtp failed: %s", set_res)
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Reolink NTP sync failed: %s", exc)
                return False

    async def reboot(self) -> bool:
        """Ask the camera to reboot. It stops answering for about a minute."""
        async with self._lock:
            try:
                res = await self._call([{"cmd": "Reboot", "action": 0, "param": {}}])
                ok = all(r.get("code") == 0 for r in res)
                if ok:
                    self.logger.info("Asked the Reolink camera to reboot")
                else:
                    self.logger.warning("Reolink refused the reboot: %s", res)
                return ok
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("Could not reboot the Reolink camera: %s", exc)
                return False
            finally:
                self._token = None

    SNAP_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)

    async def snapshot(self, dst: Path) -> bool:
        """Save a JPEG from the camera to dst, logged in with a token.

        A ``--snapshot-url`` with ``user=``/``password=`` in the query fails on recent
        firmware whenever the password has special characters, even percent-encoded;
        the token login takes the password in the request body and always works.
        """
        # Settings and reboot already hold this lock around _call(). Lock the
        # whole snapshot transaction here; locking _login() would deadlock those
        # callers, and a reboot must not invalidate a token during its Snap.
        async with self._lock:
            try:
                for attempt in (0, 1):
                    if self._token is None:
                        await self._login()
                    query = urllib.parse.urlencode(
                        {
                            "cmd": "Snap",
                            "channel": self.channel,
                            "rs": int(time.time() * 1000),
                            "token": self._token,
                        }
                    )
                    async with aiohttp.ClientSession() as session:
                        async with session.get(
                            self._url(query), ssl=False, timeout=self.SNAP_TIMEOUT
                        ) as resp:
                            status = resp.status
                            body = await resp.read()
                    if 200 <= status < 300 and body[:2] == b"\xff\xd8":
                        # Readers must never see a half-written JPEG.
                        tmp = dst.with_name(dst.name + ".part")
                        tmp.write_bytes(body)
                        os.replace(tmp, dst)
                        return True
                    try:
                        response = json.loads(body)
                    except ValueError:
                        response = None
                    expired = status == 401 or (
                        (200 <= status < 300 or status == 403) and _auth_error(response)
                    )
                    if expired:
                        self._token = None
                        if attempt == 0:
                            continue
                        self.logger.warning(
                            "Reolink snapshot failed: authentication rejected"
                        )
                    else:
                        # An outage, denied permission, or malformed image is
                        # not evidence that the shared login has expired.
                        self.logger.warning(
                            "Reolink snapshot failed: HTTP %s returned no JPEG",
                            status,
                        )
                    return False
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self.logger.warning("Reolink snapshot failed: %s", type(exc).__name__)
            except (KeyError, IndexError, TypeError, ValueError, RuntimeError):
                # RuntimeError: _login now surfaces the camera's rspCode
                # (session cap, bad password) instead of raising KeyError.
                self._token = None
                self.logger.warning("Reolink snapshot failed: login rejected")
            return False
