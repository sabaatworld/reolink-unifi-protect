"""Drive a Reolink camera's built-in spotlight from Protect's "turn on the light".

A camera that advertises ``hasFlash`` gets Protect's light action (Alarm Manager "Turn
on light", the Spotlight toggle). Protect then sends an avclient ``TurnOnColorNightVision``
message with ``spotlightDuration`` in seconds and expects the light to go off by itself
afterwards. Reolink's ``SetWhiteLed`` takes a persistent ``state``, so the off is ours.

Only ``state`` (and optionally ``bright``) is written for a request. Protect's "Color Night
Vision" toggle (``colorNightVision`` in ``ChangeIspSettings``) maps to ``mode``: on is the
camera's own night mode, off disables the automatic light. Turning the mode on also forces
the smart triggers (``wlAiDetectType`` people/vehicle/dog_cat) on — verified live 2026-12-11:
partial nested writes apply, an all-zero class write is silently ignored by the firmware,
so the enable path readback-verifies mode + classes. The camera's schedule and brightness
are never touched.
"""

from typing import Optional

from unifi.reolink_ptz import ReolinkPtz

# Reolink WhiteLed.mode: 0 off, 1 night mode (the camera's own AI/schedule triggers)
OFF_MODE = 0
AUTO_MODE = 1


class ReolinkLight(ReolinkPtz):
    """Same session, login and token handling as the PTZ client, for ``SetWhiteLed``."""

    async def set_spotlight(self, on: bool, brightness: Optional[int] = None) -> bool:
        """Switch the white LED on or off. Never raises."""
        led: dict = {"channel": self.channel, "state": 1 if on else 0}
        if on and brightness is not None:
            led["bright"] = max(0, min(100, int(brightness)))
        async with self._lock:
            try:
                ok = await self._api("SetWhiteLed", {"WhiteLed": led})
                level = self.logger.info if ok else self.logger.warning
                level("Reolink spotlight %s: %s", "on" if on else "off", ok)
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not switch the spotlight: %s", exc)
                return False

    async def _get_whiteled_unlocked(self) -> Optional[dict]:
        try:
            value = await self._api_value("GetWhiteLed", {"channel": self.channel})
        except Exception as exc:  # noqa: BLE001
            self._token = None
            self.logger.warning("Could not read the spotlight state: %s", exc)
            return None
        if not value:
            return None
        led = value.get("WhiteLed")
        return led if isinstance(led, dict) else None

    async def get_whiteled(self) -> Optional[dict]:
        """The camera's current WhiteLed dict, or None when unreadable.

        Serialized with writes on the shared CGI session (the poll must
        not interleave with a locked write/token renewal).
        """
        async with self._lock:
            return await self._get_whiteled_unlocked()

    async def set_auto_mode(self, enabled: bool) -> bool:
        """Turn the camera's own automatic spotlight on (night mode) or off (never).

        Enabling also forces every smart trigger class on, so Protect's Color
        Night Vision means the light actually fires on people, vehicles and
        animals. Both writes are readback-verified (the firmware silently
        ignores some accepted writes). Disabling writes only ``mode``, leaving
        the trigger classes as they were. Never raises.
        """
        led = {"channel": self.channel, "mode": AUTO_MODE if enabled else OFF_MODE}
        async with self._lock:
            try:
                ok = await self._api("SetWhiteLed", {"WhiteLed": led})
                if ok and enabled:
                    classes = {
                        "channel": self.channel,
                        "wlAiDetectType": {"people": 1, "vehicle": 1, "dog_cat": 1},
                    }
                    ok = await self._api("SetWhiteLed", {"WhiteLed": classes})
                if ok:
                    after = await self._get_whiteled_unlocked()
                    seen = (after or {}).get("wlAiDetectType") or {}
                    want_mode = AUTO_MODE if enabled else OFF_MODE
                    ok = (
                        after is not None
                        and after.get("mode") == want_mode
                        and (
                            not enabled
                            or (
                                seen.get("people") == 1
                                and seen.get("vehicle") == 1
                                and seen.get("dog_cat") == 1
                            )
                        )
                    )
                    if not ok:
                        self.logger.warning(
                            "Reolink spotlight mode did not stick: %s", after
                        )
                level = self.logger.info if ok else self.logger.warning
                level("Reolink spotlight auto mode %s: %s", enabled, ok)
                return ok
            except Exception as exc:  # noqa: BLE001
                self._token = None
                self.logger.warning("Could not set the spotlight mode: %s", exc)
                return False
