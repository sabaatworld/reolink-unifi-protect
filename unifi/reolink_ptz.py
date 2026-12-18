"""Drive a Reolink camera's pan/tilt/zoom motors from Protect's ``ContinuousMove``.

Protect sends one ``ContinuousMove`` per joystick/zoom-slider tick while held, each with a
``{x, y, z}`` vector on roughly a -1000..1000 "normalized" scale, and a final all-zero message on
release. Observed empirically against real Reolink PTZ cameras
(PROTOCOL-NOTES §6): pan/tilt and
zoom arrive as separate messages (a zoom tick has no x/y keys at all), ``x>0`` is right, ``y>0`` is
up. Reolink's own ``PtzCtrl`` (see the official HTTP API guide) takes a discrete, speed-scaled op
instead of a vector, and a single ``Stop`` halts whatever is moving. The guide lists diagonal pan/
tilt ops (LeftUp, RightDown, ...) and says ``ZoomDec``/``ZoomInc`` are zoom in/out, but on tested
cameras the diagonal ops return success (code 0) and never move it, and the zoom pair is the
opposite of the doc: confirmed by directly commanding the camera and watching it, not assumed.
So only the four cardinal pan/tilt ops are ever sent (picking whichever axis is dominant when a
drag is imprecisely diagonal), and ``z>0`` (what the UI treats as zoom in) maps to ``ZoomInc``.
"""

import asyncio
import logging
import subprocess
import uuid
from typing import Any, Optional

import aiohttp

# Below this (on the -1000..1000 scale) a tick counts as released, matching the all-zero
# message Protect sends on release rather than requiring an exact 0.
DEADZONE = 20
MIN_SPEED = 1
# Reolink's own ceiling is 64. A full-deflection push at that speed felt too coarse in
# testing (noticeable overshoot, since Stop only reaches the camera after an HTTP round
# trip): capped lower here, then lowered a little further after trying 24 live. Revisit
# if this turns out to be too slow instead.
MAX_SPEED = 18


def plan_move(
    x: int, y: int, z: int, max_speed: int = MAX_SPEED
) -> Optional[tuple[str, int]]:
    """Return (Reolink op, speed) for a ContinuousMove vector, or None to send Stop.

    Pan/tilt takes priority if both are present (Protect's own messages never mix them with
    zoom), and speed is the strongest axis scaled onto Reolink's 1-64 range.
    ``max_speed`` is per-camera configuration (see ReolinkPtz).
    """
    if abs(x) >= DEADZONE or abs(y) >= DEADZONE:
        # Tested firmware accepts diagonal ops but never actually moves for them
        # (confirmed by sending one directly and watching); only a true cardinal op does
        # anything, so pick whichever axis the drag leaned on harder.
        if abs(x) >= abs(y):
            op = "Right" if x > 0 else "Left"
        else:
            op = "Up" if y > 0 else "Down"
        return op, _scale_speed(max(abs(x), abs(y)), max_speed)
    if abs(z) >= DEADZONE:
        return ("ZoomInc" if z > 0 else "ZoomDec"), _scale_speed(abs(z), max_speed)
    return None


def _scale_speed(magnitude: int, max_speed: int = MAX_SPEED) -> int:
    return max(MIN_SPEED, min(max_speed, round(abs(magnitude) / 1000 * max_speed)))


# Preset/guard preview thumbnails: the camera stores image files by name
# (imgName on the preset/guard record); the file itself must be uploaded
# via ImportImg — the firmware never snapshots on imgName alone (live-
# documented in PROTOCOL-NOTES §6.2). The web UI resizes the current frame
# to fit 100x100 (aspect preserved) as a JPEG of at most 14,336 bytes;
# live exports measured 100x56 for this camera's frame.
THUMB_MAX_WIDTH = 100
THUMB_MAX_HEIGHT = 100
THUMB_MAX_BYTES = 14336
JPEG_MAGIC = b"\xff\xd8\xff"


def ffmpeg_thumbnail(jpeg_bytes: bytes) -> bytes:
    """Resize a JPEG to the preset/guard thumbnail limits via ffmpeg pipes.

    Quality steps down until the output fits THUMB_MAX_BYTES (starting
    from a high quality, like the web UI). Raises RuntimeError when
    ffmpeg cannot decode/resize the input. Sync; call via to_thread.
    """
    last = b""
    for quality in (3, 6, 10, 15, 22, 31):
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-i",
                "pipe:0",
                "-vf",
                f"scale={THUMB_MAX_WIDTH}:{THUMB_MAX_HEIGHT}:force_original_aspect_ratio=decrease",
                "-q:v",
                str(quality),
                "-f",
                "mjpeg",
                "pipe:1",
            ],
            input=jpeg_bytes,
            capture_output=True,
            timeout=15,
        )
        out = proc.stdout or b""
        if out[:3] == JPEG_MAGIC:
            last = out
            if len(out) <= THUMB_MAX_BYTES:
                return out
    if last:
        return last
    raise RuntimeError("ffmpeg could not thumbnail snapshot")


def preset_img_name(preset_id: int) -> str:
    """Camera image-file name for a preset slot (web UI naming scheme)."""
    return f"preset_{int(preset_id):02d}"


def _multipart_image_body(filename: str, blob: bytes, boundary: str) -> bytes:
    """One-part multipart body for ImportImg, encoded by hand.

    aiohttp's FormData percent-encodes '&' in the disposition filename
    (%26) — the camera splits the filename on literal '&' fields and
    rejects the upload (rspCode -4, live-verified). Generated filenames
    here are safe tokens (prefix&imgName&size&channel), no quoting risk.
    """
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="ptz-image"; filename="{filename}"\r\n'
        "Content-Type: image/jpeg\r\n\r\n"
    ).encode()
    return head + blob + f"\r\n--{boundary}--\r\n".encode()


# How the camera's Animal (dog_cat) tracking bit is derived when Protect
# classes are applied. Protect's UI has no Animal auto-tracking toggle,
# so the default links it to Person: the two Reolink checkboxes move
# together, driven by Protect's Person toggle.
ANIMAL_MODES = ("link-person", "preserve", "exact", "off")

# Default Object Stops steps for cameras whose dropdown offers these;
# per-camera instances override via --ptz-tracking-timeout-steps.
DEFAULT_TIMEOUT_STEPS = (10, 20, 30, 60)


class ReolinkPtz:
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        logger: logging.Logger,
        channel: int = 0,
        scheme: str = "https",
        timeout_steps: tuple = DEFAULT_TIMEOUT_STEPS,
        animal_mode: str = "link-person",
        move_max_speed: int = MAX_SPEED,
        zoom_speed_far: int = 14,
        zoom_speed_near: int = 8,
        thumbnailer=None,
    ) -> None:
        # Per-camera configuration (CLI options in rtsp.py, set per
        # instance in its unit): this driver supports multiple camera
        # types, so model-specific behavior arrives as parameters,
        # never as hardcoded branches.
        if animal_mode not in ANIMAL_MODES:
            raise ValueError(f"unknown animal_mode: {animal_mode!r}")
        # Sanitize config: a typo'd option must degrade to sane values,
        # never crash the message loop at runtime.
        clean_steps = []
        for step in timeout_steps or ():
            step = int(step)
            if step > 0 and step not in clean_steps:
                clean_steps.append(step)
        self.timeout_steps = tuple(clean_steps) or DEFAULT_TIMEOUT_STEPS
        self.animal_mode = animal_mode
        self.move_max_speed = max(1, min(64, int(move_max_speed)))
        self.zoom_speed_far = max(1, min(64, int(zoom_speed_far)))
        self.zoom_speed_near = max(1, min(64, int(zoom_speed_near)))
        # Sync callable resizing a snapshot JPEG to thumbnail limits
        # (run via to_thread); ffmpeg by default — present wherever the
        # bridge's workers run. Injectable for tests.
        self.thumbnailer = thumbnailer or ffmpeg_thumbnail
        self.host = host
        self.user = user
        self.password = password
        self.logger = logger
        self.channel = channel
        # Many installs turn the camera's HTTPS off (Reolink's TLS is flaky).
        self.scheme = scheme
        self._token: Optional[str] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._lock = asyncio.Lock()
        # (op, speed) of the last command actually sent. Speed is part of the key:
        # Reolink has no speed-only update, so a stronger/weaker push mid-hold in the
        # same direction must still issue a new PtzCtrl, not just a direction change.
        self._last_sent: tuple[Optional[str], Optional[int]] = (None, None)

    async def _post(self, query: str, body: list) -> list:
        # One kept-alive connection: a fresh TLS handshake per command made every
        # PtzCtrl take ~420 ms against ~100 ms reused, so a Stop landed 300+ ms late
        # and the camera kept moving (overshoot on quick taps and direction changes).
        url = f"{self.scheme}://{self.host}/cgi-bin/api.cgi?{query}"
        for attempt in (0, 1):
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            try:
                async with self._session.post(
                    url, json=body, ssl=False, timeout=aiohttp.ClientTimeout(total=10)
                ) as resp:
                    return await resp.json(content_type=None)
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError):
                # The camera drops idle connections: reconnect once.
                await self.close()
                if attempt:
                    raise
        raise RuntimeError("unreachable")

    async def _get_raw(self, query: str) -> bytes:
        # Raw-body GET on the same kept-alive session (snapshot fetches).
        url = f"{self.scheme}://{self.host}/cgi-bin/api.cgi?{query}"
        for attempt in (0, 1):
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            try:
                async with self._session.get(
                    url, ssl=False, timeout=aiohttp.ClientTimeout(total=10)
                ) as resp:
                    return await resp.read()
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError):
                await self.close()
                if attempt:
                    raise
        return b""

    async def _post_form(self, query: str, filename: str, blob: bytes) -> list:
        # Multipart POST on the same session (ImportImg thumbnail upload).
        # The upload filename encodes prefix&imgName&size&channel — the
        # camera parses those fields by position (empty prefix rejected).
        # Body is built by hand: aiohttp FormData percent-encodes the
        # '&' separators (see _multipart_image_body).
        url = f"{self.scheme}://{self.host}/cgi-bin/api.cgi?{query}"
        boundary = "----ReolinkThumb" + uuid.uuid4().hex
        body = _multipart_image_body(filename, blob, boundary)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        for attempt in (0, 1):
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            try:
                async with self._session.post(
                    url,
                    data=body,
                    headers=headers,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    return await resp.json(content_type=None)
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError):
                await self.close()
                if attempt:
                    raise
        return []

    async def close(self) -> None:
        # Log out first: camera CGI sessions are capped, and without an
        # explicit Logout every bridge restart orphans this client's
        # session until its lease expires (observed live: restarts +
        # probes saturated the cap, all logins failing rspCode -5).
        # Raw post with a short timeout — never _post, whose disconnect
        # retry calls close() itself.
        if self._token is not None:
            token, self._token = self._token, None
            session = self._session
            owns_session = session is None or session.closed
            if owns_session:
                session = aiohttp.ClientSession()
            try:
                url = f"{self.scheme}://{self.host}/cgi-bin/api.cgi?token={token}"
                async with asyncio.timeout(3):
                    async with session.post(
                        url,
                        json=[{"cmd": "Logout", "action": 0}],
                        ssl=False,
                        timeout=aiohttp.ClientTimeout(total=3),
                    ) as resp:
                        await resp.read()
            except Exception:  # noqa: BLE001 (best effort; lease expiry backstops)
                pass
            finally:
                if owns_session:
                    await session.close()
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()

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
            # A failed login (session cap rspCode -5, auth lockout -7, ...)
            # has no Token; surface the camera's own error instead of a
            # bare KeyError that hides why every caller then fails.
            self._token = None
            detail = first.get("error") if isinstance(first, dict) else None
            raise RuntimeError(f"Reolink login failed: {detail}") from exc

    async def _api(self, cmd: str, param: dict[str, Any]) -> bool:
        for attempt in (0, 1):
            if self._token is None:
                await self._login()
            res = await self._post(
                f"token={self._token}", [{"cmd": cmd, "param": param}]
            )
            r = res[0]
            # rspCode -6 / -7 mean the token is no longer valid; any other failure
            # (bad op, camera busy, ...) is reported as-is, not blindly retried.
            if (
                attempt == 0
                and r.get("code") != 0
                and r.get("error", {}).get("rspCode") in (-6, -7)
            ):
                self._token = None
                continue
            return r.get("code") == 0
        return False

    async def _ptz_ctrl(self, param: dict[str, Any]) -> bool:
        return await self._api("PtzCtrl", {"channel": self.channel, **param})

    async def _api_value(self, cmd: str, param: dict[str, Any]) -> Optional[dict]:
        for attempt in (0, 1):
            if self._token is None:
                await self._login()
            res = await self._post(
                f"token={self._token}", [{"cmd": cmd, "param": param}]
            )
            r = res[0]
            if (
                attempt == 0
                and r.get("code") != 0
                and r.get("error", {}).get("rspCode") in (-6, -7)
            ):
                self._token = None
                continue
            return r.get("value") if r.get("code") == 0 else None
        return None

    async def _snap_unlocked(self) -> Optional[bytes]:
        # Current frame as JPEG via the token session; an expired token
        # answers with a JSON error body instead — relogin once.
        for attempt in (0, 1):
            if self._token is None:
                await self._login()
            try:
                data = await self._get_raw(
                    f"token={self._token}&cmd=Snap&channel={self.channel}"
                )
            except Exception:  # noqa: BLE001
                self._token = None
                return None
            if data[:3] == JPEG_MAGIC:
                return data
            self._token = None
            if attempt:
                return None
        return None

    async def _import_image_unlocked(self, img_name: str, thumb: bytes) -> bool:
        # Upload one thumbnail file (ImportImg); the filename packs
        # prefix&imgName&size&channel (prefix merely must be non-empty).
        for attempt in (0, 1):
            if self._token is None:
                await self._login()
            try:
                res = await self._post_form(
                    f"token={self._token}&cmd=ImportImg&file=ptz-image",
                    f"bridge&{img_name}&{len(thumb)}&{self.channel}",
                    thumb,
                )
            except Exception:  # noqa: BLE001
                self._token = None
                return False
            r = res[0] if isinstance(res, list) and res else {}
            if r.get("code") == 0:
                return True
            if attempt == 0 and r.get("error", {}).get("rspCode") in (-6, -7):
                self._token = None
                continue
            return False
        return False

    async def _capture_thumbnail_unlocked(self, img_name: str) -> bool:
        # Snapshot -> thumbnail -> ImportImg upload, best-effort: the
        # preview must never block the position capture it annotates.
        try:
            snap = await self._snap_unlocked()
            if snap is None:
                self.logger.warning(
                    "Reolink thumbnail %s skipped: no snapshot", img_name
                )
                return False
            thumb = await asyncio.to_thread(self.thumbnailer, snap)
            if not thumb or len(thumb) > THUMB_MAX_BYTES or thumb[:3] != JPEG_MAGIC:
                self.logger.warning(
                    "Reolink thumbnail %s skipped: unusable resize (%d bytes)",
                    img_name,
                    len(thumb or b""),
                )
                return False
            ok = await self._import_image_unlocked(img_name, thumb)
            level = self.logger.info if ok else self.logger.warning
            level(
                "Reolink thumbnail %s %s (%d bytes)",
                img_name,
                "uploaded" if ok else "upload failed",
                len(thumb),
            )
            return ok
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Reolink thumbnail %s failed: %s", img_name, exc)
            return False

    async def set_auto_track(
        self,
        enabled: bool,
        classes: Optional[set] = None,
    ) -> bool:
        """Switch the camera's own AI auto-tracking on/off (GetAiCfg/SetAiCfg).

        Flat writes only: on this firmware family the nested
        ``{"AiCfg": {...}}`` form returns success but silently ignores
        aiTrack/trackType/aiStopBackTime (verified live 2026-12-11:
        nested writes left every field unchanged, flat writes applied).
        ``classes`` (Protect names: person/vehicle/animal) rewrites the
        per-class trackType flags. The dog_cat (Animal) bit follows this
        client's configured ``animal_mode``: ``link-person`` (default)
        mirrors the people bit — Protect has no Animal toggle, so its
        Person toggle drives both Reolink checkboxes together;
        ``preserve`` leaves dog_cat as-is; ``exact`` takes it from
        ``classes``; ``off`` always clears it. Success is verified by
        readback, not by the write's status code. Never raises.
        """
        async with self._lock:
            try:
                cfg = await self._api_value("GetAiCfg", {"channel": self.channel})
                if cfg is None:
                    self.logger.warning("Reolink PTZ could not read AiCfg")
                    return False
                flag = 1 if enabled else 0
                ok = True
                expected_type = None
                if classes is not None:
                    current = cfg.get("trackType") or {}
                    people = 1 if "person" in classes else 0
                    if self.animal_mode == "link-person":
                        dog_cat = people
                    elif self.animal_mode == "preserve":
                        dog_cat = current.get("dog_cat", 0)
                    elif self.animal_mode == "exact":
                        dog_cat = 1 if "animal" in classes else 0
                    else:  # "off"
                        dog_cat = 0
                    expected_type = {
                        "people": people,
                        "vehicle": 1 if "vehicle" in classes else 0,
                        "dog_cat": dog_cat,
                        "face": current.get("face", 0),
                    }
                    ok = await self._api(
                        "SetAiCfg",
                        {"channel": self.channel, "trackType": expected_type},
                    )
                # aiTrack + bSmartTrack together: bSmartTrack is what the
                # Reolink app's Auto Tracking toggle reads.
                ok = (
                    await self._api(
                        "SetAiCfg",
                        {
                            "channel": self.channel,
                            "aiTrack": flag,
                            "bSmartTrack": flag,
                        },
                    )
                ) and ok
                after = (
                    await self._api_value("GetAiCfg", {"channel": self.channel}) or {}
                )
                # Subset compare: other firmware may return extra
                # trackType keys; only the bits we wrote must match.
                after_type = after.get("trackType") or {}
                verified = (
                    after.get("aiTrack") == flag
                    and after.get("bSmartTrack") == flag
                    and (
                        expected_type is None
                        or all(after_type.get(k) == v for k, v in expected_type.items())
                    )
                )
                self._last_sent = (None, None)
                level = self.logger.info if (ok and verified) else self.logger.warning
                level(
                    "Reolink PTZ auto-track %s (classes %s; aiTrack=%s "
                    "bSmartTrack=%s trackType=%s stop=%s)",
                    "on" if enabled else "off",
                    sorted(classes) if classes is not None else "unchanged",
                    after.get("aiTrack"),
                    after.get("bSmartTrack"),
                    after.get("trackType"),
                    after.get("aiStopBackTime"),
                )
                return bool(ok and verified)
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not set auto-track: %s", exc)
                return False

    async def goto_preset(self, preset_id: int, speed: int = 32) -> bool:
        """Drive the camera to one of its own saved presets (Reolink ``ToPos``).

        Never raises. Resets the dedup state so the next joystick tick is always sent.
        """
        async with self._lock:
            try:
                ok = await self._ptz_ctrl(
                    {"op": "ToPos", "id": preset_id, "speed": speed}
                )
                self._last_sent = (None, None)
                if ok:
                    self.logger.info("Reolink PTZ to preset %s", preset_id)
                else:
                    self.logger.warning("Reolink PTZ rejected preset %s", preset_id)
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not go to preset %s: %s", preset_id, exc)
                return False

    async def goto_guard(self) -> bool:
        """Drive the camera to its saved guard position (``SetPtzGuard`` toPos).

        For cameras with no saved presets: the guard point is their only
        named position. Never raises. Resets the dedup state so the next
        joystick tick is always sent.
        """
        async with self._lock:
            try:
                ok = await self._api(
                    "SetPtzGuard",
                    {"PtzGuard": {"channel": self.channel, "cmdStr": "toPos"}},
                )
                self._last_sent = (None, None)
                if ok:
                    self.logger.info("Reolink PTZ to guard position")
                else:
                    self.logger.warning("Reolink PTZ rejected guard position")
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not go to guard position: %s", exc)
                return False

    async def capture_guard(self) -> bool:
        """Capture the current position as the guard point, verified.

        ``SetPtzGuard setPos`` + ``bSaveCurrentPos`` stores the current
        position server-side as the guard point (live-proven). A success
        code alone is not proof on this firmware, so verification drives
        ``toPos`` and compares the settled pan/tilt to the pre-capture
        read — at save time the camera is already there, so a correct
        capture settles in place; a silently ignored write instead
        drives to the *old* guard point and mismatches. Pan/tilt only:
        focus drifts legitimately under autofocus. The whole operation
        holds the lock and uses unlocked primitives inside (the public
        locked helpers would deadlock). Never raises (CancelledError
        propagates after a best-effort Stop).
        """
        async with self._lock:
            try:
                expected_pos = await self._get_ptz_position_unlocked()
                if expected_pos is None:
                    self.logger.warning(
                        "Reolink guard capture: could not read current position"
                    )
                    return False
                expected = (expected_pos["ppos"], expected_pos["tpos"])
                # Preview thumbnail first (web UI order): upload the
                # current frame as the guard image, then reference it.
                thumb_ok = await self._capture_thumbnail_unlocked("guard")
                guard_payload: dict[str, Any] = {
                    "channel": self.channel,
                    "cmdStr": "setPos",
                    "bSaveCurrentPos": 1,
                }
                if thumb_ok:
                    guard_payload["imgName"] = "guard"
                    guard_payload["bexistPos"] = 1
                ok = await self._api(
                    "SetPtzGuard",
                    {"PtzGuard": guard_payload},
                )
                if not ok:
                    self.logger.warning(
                        "Reolink guard capture rejected at %s", expected
                    )
                    return False
                await self._api(
                    "SetPtzGuard",
                    {"PtzGuard": {"channel": self.channel, "cmdStr": "toPos"}},
                )
                settled = None
                prev = None
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    pos = await self._get_ptz_position_unlocked()
                    if pos is None:
                        prev = None
                        continue
                    cur = (pos["ppos"], pos["tpos"])
                    if cur == prev:
                        settled = cur
                        break
                    prev = cur
                self._last_sent = (None, None)
                verified = settled == expected
                level = self.logger.info if verified else self.logger.warning
                level(
                    "Reolink guard captured at %s: %s (settled %s)",
                    expected,
                    verified,
                    settled,
                )
                return verified
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not capture guard: %s", exc)
                return False
            finally:
                try:
                    await self._ptz_ctrl({"op": "Stop"})
                except Exception:  # noqa: BLE001
                    pass

    async def _get_ptz_position_unlocked(self) -> Optional[dict[str, int]]:
        try:
            value = await self._api_value(
                "GetPtzCurPos", {"PtzCurPos": {"channel": self.channel}}
            )
            pos = (value or {}).get("PtzCurPos")
            if not isinstance(pos, dict):
                return None
            zoom_steps = await self.get_zoom_position()
            if zoom_steps is None:
                return None
            return {
                "ppos": int(pos["Ppos"]),
                "tpos": int(pos["Tpos"]),
                "fpos": int(pos.get("Fpos", 0)),
                "zpos": int(pos.get("Zpos", 0)),
                "zoom_steps": zoom_steps,
            }
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Could not read PTZ position: %s", exc)
            return None

    async def get_ptz_position(self) -> Optional[dict[str, int]]:
        """Live motor readback {ppos, tpos, fpos, zpos, zoom_steps} or None.

        ``GetPtzCurPos`` requires the nested param (plain ``{"channel": 0}``
        is refused with rspCode -1; ``GetPtzPos`` does not exist).
        Serialised on the shared lock like ``get_guard_return``.
        """
        async with self._lock:
            return await self._get_ptz_position_unlocked()

    async def _preset_entry_unlocked(self, preset_id: int) -> Optional[dict]:
        value = await self._api_value("GetPtzPreset", {"channel": self.channel})
        presets = (value or {}).get("PtzPreset") or []
        for entry in presets:
            if isinstance(entry, dict) and entry.get("id") == preset_id:
                return entry
        return None

    async def _preset_enabled_unlocked(self, preset_id: int) -> Optional[bool]:
        entry = await self._preset_entry_unlocked(preset_id)
        return entry.get("enable") == 1 if entry is not None else None

    async def preset_enabled(self, preset_id: int) -> bool:
        """Whether camera preset ``preset_id`` currently exists (enabled).

        Readback-only check used before any ``ToPos``: an empty slot
        returns success without moving, so enabled-ness must be proven
        first. False on any failure. Never raises.
        """
        async with self._lock:
            try:
                return bool(await self._preset_enabled_unlocked(int(preset_id)))
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning(
                    "Could not read preset %s state: %s", preset_id, exc
                )
                return False

    async def preset_entries(self) -> Optional[list]:
        """All camera preset slots ({id, enable, name, imgName}; the
        firmware exposes no coordinates). None on failure. Never raises."""
        async with self._lock:
            try:
                value = await self._api_value("GetPtzPreset", {"channel": self.channel})
                presets = (value or {}).get("PtzPreset")
                if not isinstance(presets, list):
                    return None
                return [p for p in presets if isinstance(p, dict)]
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not read presets: %s", exc)
                return None

    async def preset_entry(self, preset_id: int) -> Optional[dict]:
        """One camera preset slot by id, or None. Never raises."""
        entries = await self.preset_entries()
        for entry in entries or []:
            if entry.get("id") == int(preset_id):
                return entry
        return None

    async def set_preset_from_current(
        self, preset_id: int, name: str, thumbnail: bool = True
    ) -> bool:
        """Capture the current position into camera preset ``preset_id``.

        Nested ``SetPtzPreset`` write verified by ``GetPtzPreset``
        readback (a success code alone proves nothing on this firmware).
        ``thumbnail=False`` skips the preview upload (scratch slots).
        Never raises.
        """
        async with self._lock:
            try:
                img_name = preset_img_name(preset_id)
                # Preview thumbnail first (web UI order): upload, then
                # reference it by name. No upload -> no imgName (the
                # position capture below still proceeds).
                thumb_ok = (
                    await self._capture_thumbnail_unlocked(img_name)
                    if thumbnail
                    else False
                )
                payload: dict[str, Any] = {
                    "channel": self.channel,
                    "enable": 1,
                    "id": int(preset_id),
                    "name": str(name)[:31],
                }
                if thumb_ok:
                    payload["imgName"] = img_name
                ok = await self._api("SetPtzPreset", {"PtzPreset": payload})
                entry = (
                    await self._preset_entry_unlocked(int(preset_id)) if ok else None
                )
                enabled = entry.get("enable") == 1 if entry is not None else None
                img_ok = (entry or {}).get("imgName") == img_name
                name_ok = (entry or {}).get("name") == str(name)[:31]
                verified = bool(ok and enabled and name_ok and (img_ok or not thumb_ok))
                level = self.logger.info if verified else self.logger.warning
                level(
                    "Reolink PTZ preset %s captured as %r: %s "
                    "(readback %s, imgName %s, name %r, thumbnail %s)",
                    preset_id,
                    str(name)[:31],
                    verified,
                    enabled,
                    (entry or {}).get("imgName"),
                    (entry or {}).get("name"),
                    "uploaded" if thumb_ok else "none",
                )
                return verified
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not capture preset %s: %s", preset_id, exc)
                return False

    async def rename_preset_from_current(
        self, preset_id: int, name: str, expected=None
    ) -> bool:
        """Rename an enabled camera preset, preserving its position/image.

        This firmware has no rename-only operation: ``SetPtzPreset``
        always captures the *current* view into the slot (live-proven),
        so the caller must guarantee the camera is at the preset's view.
        ``expected=(pan, tilt, zoom_steps|None)`` rechecks that under
        the driver lock immediately before the write and aborts on
        mismatch. The existing ``imgName`` reference is preserved (no
        thumbnail upload). Verified by ``GetPtzPreset`` readback of
        enable/name/imgName. Never raises.
        """
        async with self._lock:
            try:
                target = str(name)[:31]
                entry = await self._preset_entry_unlocked(int(preset_id))
                if entry is None or entry.get("enable") != 1:
                    self.logger.warning(
                        "Reolink PTZ preset %s not renamed to %r: slot not enabled "
                        "(readback %s)",
                        preset_id,
                        target,
                        entry,
                    )
                    return False
                if expected is not None:
                    pos = await self._get_ptz_position_unlocked()
                    exp_zoom = expected[2] if len(expected) > 2 else None
                    if (
                        pos is None
                        or pos.get("ppos") != expected[0]
                        or pos.get("tpos") != expected[1]
                        or (exp_zoom is not None and pos.get("zoom_steps") != exp_zoom)
                    ):
                        self.logger.warning(
                            "Reolink PTZ preset %s not renamed to %r: camera not at "
                            "expected view %s (read %s)",
                            preset_id,
                            target,
                            expected,
                            pos,
                        )
                        return False
                existing_img = entry.get("imgName") or ""
                payload: dict[str, Any] = {
                    "channel": self.channel,
                    "enable": 1,
                    "id": int(preset_id),
                    "name": target,
                }
                if existing_img:
                    payload["imgName"] = existing_img
                ok = await self._api("SetPtzPreset", {"PtzPreset": payload})
                after = (
                    await self._preset_entry_unlocked(int(preset_id)) if ok else None
                )
                verified = bool(
                    ok
                    and after is not None
                    and after.get("enable") == 1
                    and after.get("name") == target
                    and (after.get("imgName") or "") == existing_img
                )
                level = self.logger.info if verified else self.logger.warning
                level(
                    "Reolink PTZ preset %s renamed as %r: %s "
                    "(readback %s, imgName %s)",
                    preset_id,
                    target,
                    verified,
                    (after or {}).get("name"),
                    (after or {}).get("imgName"),
                )
                return verified
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not rename preset %s: %s", preset_id, exc)
                return False

    async def delete_preset(self, preset_id: int) -> bool:
        """Disable camera preset ``preset_id``, readback-verified. Never raises."""
        async with self._lock:
            try:
                ok = await self._api(
                    "SetPtzPreset",
                    {
                        "PtzPreset": {
                            "channel": self.channel,
                            "enable": 0,
                            "id": int(preset_id),
                            "name": "",
                            "imgName": "",
                        }
                    },
                )
                enabled = (
                    await self._preset_enabled_unlocked(int(preset_id)) if ok else None
                )
                verified = bool(ok and enabled is not True)
                if ok:
                    # Best-effort thumbnail cleanup (the web UI deletes
                    # the image file with the preset); failure only orphans
                    # the file, never un-deletes the preset.
                    try:
                        deleted = await self._api(
                            "DeleteImg",
                            {
                                "DeleteImg": {
                                    "channel": self.channel,
                                    "FileName": preset_img_name(preset_id),
                                }
                            },
                        )
                        if not deleted:
                            # An absent file answers rspCode -13: already
                            # gone is the desired end state, not a failure.
                            # Warn only if the file is verifiably still there.
                            still_there = await self._api(
                                "ExportImg",
                                {
                                    "ExportImg": {
                                        "channel": self.channel,
                                        "FileName": preset_img_name(preset_id),
                                    }
                                },
                            )
                            if still_there:
                                self.logger.warning(
                                    "Reolink PTZ preset %s thumbnail file not deleted",
                                    preset_id,
                                )
                    except Exception:  # noqa: BLE001
                        self.logger.warning(
                            "Reolink PTZ preset %s thumbnail delete failed",
                            preset_id,
                            exc_info=True,
                        )
                level = self.logger.info if verified else self.logger.warning
                level(
                    "Reolink PTZ preset %s deleted: %s (readback %s)",
                    preset_id,
                    verified,
                    enabled,
                )
                return verified
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not delete preset %s: %s", preset_id, exc)
                return False

    # Monitor Point auto-return range on the camera (Protect's own slider
    # is 10-60 s, hardcoded in its frontend; the camera accepts 10-300 s).
    GUARD_TIMEOUT_MIN = 10
    GUARD_TIMEOUT_MAX = 300

    async def _get_guard_return_unlocked(self) -> Optional[tuple[bool, int]]:
        try:
            value = await self._api_value("GetPtzGuard", {"channel": self.channel})
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Could not read the guard return: %s", exc)
            return None
        guard = (value or {}).get("PtzGuard")
        if not isinstance(guard, dict) or guard.get("bexistPos") != 1:
            return None
        timeout = guard.get("timeout")
        if not isinstance(timeout, int) or isinstance(timeout, bool):
            timeout = 60
        return (bool(guard.get("benable")), timeout)

    async def get_guard_return(self) -> Optional[tuple[bool, int]]:
        """(auto-return enabled, interval seconds) or None without a guard point.

        Serialized with writes on the shared CGI session.
        """
        async with self._lock:
            return await self._get_guard_return_unlocked()

    async def set_guard_return(
        self, enabled: bool, timeout_s: Optional[int] = None
    ) -> bool:
        """Set Monitor Point auto-return on/off and (optionally) its interval.

        Nested ``SetPtzGuard`` write (verified live), readback-verified.
        ``timeout_s=None`` leaves the camera's current interval. Never raises.
        """
        guard: dict[str, Any] = {
            "channel": self.channel,
            "benable": 1 if enabled else 0,
        }
        if timeout_s is not None:
            guard["timeout"] = max(
                self.GUARD_TIMEOUT_MIN, min(self.GUARD_TIMEOUT_MAX, int(timeout_s))
            )
        async with self._lock:
            try:
                ok = await self._api("SetPtzGuard", {"PtzGuard": guard})
                if ok:
                    after = await self._get_guard_return_unlocked()
                    ok = (
                        after is not None
                        and after[0] == bool(enabled)
                        and (timeout_s is None or after[1] == guard["timeout"])
                    )
                    if not ok:
                        self.logger.warning(
                            "Reolink guard return did not stick: %s", after
                        )
                level = self.logger.info if ok else self.logger.warning
                level(
                    "Reolink guard auto-return %s (timeout %s): %s",
                    enabled,
                    guard.get("timeout"),
                    ok,
                )
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not set the guard return: %s", exc)
                return False

    async def get_zoom_position(self) -> Optional[int]:
        value = await self._api_value("GetZoomFocus", {"channel": self.channel})
        try:
            return int(value["ZoomFocus"]["zoom"]["pos"])
        except (KeyError, TypeError, ValueError):
            return None

    async def goto_zoom_position(self, target) -> bool:
        """Drive the zoom motor to an absolute step position (feedback loop).

        Reolink has no absolute zoom command (only ZoomInc/Dec until
        Stop), so poll GetZoomFocus and stop on target. ``target`` may be
        a callable returning the current desired steps (or None to abort),
        letting a slider drag redirect the drive without cancelling it.
        Never raises.
        """

        def want():
            return target() if callable(target) else target

        ok = False
        try:
            for _ in range(80):
                tgt = want()
                if tgt is None:
                    self.logger.info("Reolink PTZ zoom drive interrupted")
                    return False
                cur = await self.get_zoom_position()
                if cur is None:
                    self.logger.warning("Reolink PTZ zoom poll failed (target %s)", tgt)
                    return False
                if cur == tgt:
                    ok = True
                    break
                op = "ZoomInc" if tgt > cur else "ZoomDec"
                dist = abs(tgt - cur)
                speed = self.zoom_speed_far if dist > 6 else self.zoom_speed_near
                async with self._lock:
                    accepted = await self._ptz_ctrl({"op": op, "speed": speed})
                if not accepted:
                    # Camera rejects zoom ops while a previous move is
                    # still executing; wait and re-poll instead of failing.
                    self.logger.warning(
                        "Reolink PTZ zoom op %s speed %s rejected (at %s, target %s); retrying",
                        op,
                        speed,
                        cur,
                        tgt,
                    )
                    await asyncio.sleep(0.5)
                    continue
                await asyncio.sleep(0.25)
            else:
                cur = await self.get_zoom_position()
                final = want()
                ok = final is not None and cur == final
            self._last_sent = (None, None)
            self.logger.info("Reolink PTZ zoom to %s: %s", want(), ok)
            return ok
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Could not go to zoom %s: %s", want(), exc)
            return False
        finally:
            try:
                async with self._lock:
                    await self._ptz_ctrl({"op": "Stop"})
            except Exception:  # noqa: BLE001
                pass

    async def get_ai_cfg(self) -> Optional[dict]:
        async with self._lock:
            return await self._api_value("GetAiCfg", {"channel": self.channel})

    # Back-compat alias for the default steps; per-instance values live
    # in self.timeout_steps (from --ptz-tracking-timeout-steps).
    AUTO_TRACK_TIMEOUT_STEPS = DEFAULT_TIMEOUT_STEPS

    @staticmethod
    def _snap_to(timeout_sec: int, steps: tuple) -> int:
        """Nearest allowed Object Stops value (ties go to the lower step)."""
        return min(steps, key=lambda s: (abs(s - timeout_sec), s))

    def snap_timeout(self, timeout_sec: int) -> int:
        """Snap a continuous Protect timeout to this camera's steps."""
        return self._snap_to(timeout_sec, self.timeout_steps)

    async def set_auto_track_timeout(self, timeout_sec: int) -> bool:
        """Set the camera's tracking stop/return delay (AiCfg aiStopBackTime).

        Flat write + readback verification (nested AiCfg writes are
        silently ignored on this firmware and returned success anyway).
        """
        snapped = self.snap_timeout(timeout_sec)
        async with self._lock:
            try:
                ok = await self._api(
                    "SetAiCfg",
                    {"channel": self.channel, "aiStopBackTime": snapped},
                )
                after = (
                    await self._api_value("GetAiCfg", {"channel": self.channel}) or {}
                )
                verified = ok and after.get("aiStopBackTime") == snapped
                level = self.logger.info if verified else self.logger.warning
                level(
                    "Reolink PTZ auto-track timeout %ss (requested %ss, "
                    "readback %ss): %s",
                    snapped,
                    timeout_sec,
                    after.get("aiStopBackTime"),
                    verified,
                )
                return verified
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not set auto-track timeout: %s", exc)
                return False

    async def continuous_move(self, x: int, y: int, z: int) -> None:
        """Apply one ContinuousMove tick. Never raises; a failure just logs and stops."""
        move = plan_move(x, y, z, self.move_max_speed)
        op = move[0] if move else "Stop"
        speed = move[1] if move else None
        sent = (op, speed)
        if sent == self._last_sent:
            return  # identical op+speed already in effect, nothing to update
        async with self._lock:
            try:
                param = {"op": op}
                if move:
                    param["speed"] = speed
                ok = await self._ptz_ctrl(param)
                if ok:
                    self._last_sent = sent
                    self.logger.info("Reolink PTZ op %s (speed %s)", op, speed or "-")
                else:
                    self.logger.warning("Reolink PTZ rejected op %s", op)
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not send PTZ op %s: %s", op, exc)
