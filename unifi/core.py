import asyncio
import ssl
import time
import uuid
from typing import Optional

import websockets


class RetryableError(Exception):
    pass


class CameraOfflineError(Exception):
    """Raised when the upstream camera stays unreachable past offline_timeout."""


class Core(object):
    ONLINE_CONFIRM_PROBES = 2
    MAX_BACKOFF_SEC = 10.0

    def __init__(self, args, camera, logger):
        self.host = args.host
        self.token = args.token
        self.mac = args.mac
        self.args = args
        self.logger = logger
        self.cam = camera
        self.guid = str(uuid.uuid4())

        # Set up ssl context for requests
        self.ssl_context = ssl.create_default_context()
        self.ssl_context.check_hostname = False
        self.ssl_context.verify_mode = ssl.CERT_NONE
        self.ssl_context.load_cert_chain(args.cert, args.cert)

    def _headers(self) -> dict:
        # Protect stores MACs as 12 uppercase hex digits, and ds looks the camera up by
        # exactly this header ("Camera <camera-mac>:... not found" with colons).
        headers = {"camera-mac": self.mac.replace(":", "").upper()}
        if getattr(self.args, "sysid", None):
            # Real cameras also identify on the WSS handshake. camera-model
            # must be the HEX SYSID (e.g. 0xa598) — sending the model NAME
            # here gets a 400 from Protect's internal proxy.
            headers.update(
                {
                    "camera-model": f"0x{int(self.args.sysid, 0):04x}",
                    "camera-ip": self.args.ip,
                    "camera-firmware": self.args.fw_version,
                    "device-id": str(
                        uuid.uuid5(uuid.NAMESPACE_DNS, f"unifi-cam-proxy-{self.mac}")
                    ),
                    "x-guid": self.guid,
                }
            )
        return headers

    def _offline_timeout(self) -> float:
        return max(0.0, float(getattr(self.args, "offline_timeout", 0.0) or 0.0))

    def _offline_poll_interval(self) -> float:
        return max(0.01, float(getattr(self.args, "offline_poll_interval", 5.0) or 5.0))

    def _backoff_delay(self, attempt: int) -> float:
        return min(self.MAX_BACKOFF_SEC, float(2 ** min(attempt, 10)))

    def _health_enabled(self) -> bool:
        return self._offline_timeout() > 0.0 and callable(
            getattr(self.cam, "is_upstream_healthy", None)
        )

    async def _wait_for_camera_online(self, require_confirm: bool = False) -> None:
        """Gate Protect WSS connect until the upstream camera is reachable."""
        if not self._health_enabled():
            return
        poll_interval = self._offline_poll_interval()
        confirm_gap = min(2.0, poll_interval)
        confirm_target = self.ONLINE_CONFIRM_PROBES

        if not require_confirm and await self.cam.is_upstream_healthy():
            return

        self.logger.warning(
            "Upstream camera is offline; waiting before connecting to Protect"
        )
        consecutive = 0
        while True:
            await asyncio.sleep(confirm_gap if consecutive > 0 else poll_interval)
            if await self.cam.is_upstream_healthy():
                consecutive += 1
                if consecutive >= confirm_target:
                    self.logger.info("Upstream camera is online; connecting to Protect")
                    return
            else:
                consecutive = 0

    async def _monitor_upstream_health(self) -> None:
        """Watch upstream health while connected; raise CameraOfflineError on sustained outage."""
        timeout = self._offline_timeout()
        poll_interval = self._offline_poll_interval()
        unhealthy_since: Optional[float] = None

        watchdog_interval = float(
            getattr(self.cam, "STREAM_WATCHDOG_INTERVAL_SEC", 5.0) or 5.0
        )
        stream_window = max(poll_interval * 2.0, watchdog_interval * 2.0)

        while True:
            await asyncio.sleep(poll_interval)
            recent_fn = getattr(self.cam, "has_recent_stream_progress", None)
            if callable(recent_fn) and recent_fn(stream_window):
                if unhealthy_since is not None:
                    self.logger.info("Upstream camera recovered before offline timeout")
                    unhealthy_since = None
                continue

            if await self.cam.is_upstream_healthy():
                if unhealthy_since is not None:
                    self.logger.info("Upstream camera recovered before offline timeout")
                    unhealthy_since = None
                continue

            now = time.monotonic()
            if unhealthy_since is None:
                unhealthy_since = now
                self.logger.warning(
                    f"Upstream camera unreachable; disconnecting from Protect if "
                    f"offline for {timeout:.0f}s"
                )
            elif now - unhealthy_since >= timeout:
                elapsed = now - unhealthy_since
                self.logger.warning(
                    f"Upstream camera offline for {elapsed:.0f}s; "
                    f"disconnecting from Protect until camera recovers"
                )
                raise CameraOfflineError()

    async def _run_session(self, ws) -> None:
        cam_ws = asyncio.create_task(self.cam._run(ws))
        cam_bg = asyncio.create_task(self.cam.run())
        try:
            await asyncio.gather(cam_ws, cam_bg)
        finally:
            for t in (cam_ws, cam_bg):
                if not t.done():
                    t.cancel()
            await asyncio.gather(cam_ws, cam_bg, return_exceptions=True)

    async def run(self) -> None:
        uri = "wss://{}:7442/camera/1.0/ws?token={}".format(self.host, self.token)
        backoff_attempt = 0
        after_offline = False

        while True:
            await self._wait_for_camera_online(require_confirm=after_offline)
            after_offline = False

            self.logger.info(
                "Creating ws connection to"
                f" wss://{self.host}:7442/camera/1.0/ws (adoption token omitted)"
            )
            try:
                # Rebuilt per attempt: camera-firmware must follow a
                # simulated upgrade (process_upgrade) across the reconnect.
                ws = await websockets.connect(
                    uri,
                    extra_headers=self._headers(),
                    ssl=self.ssl_context,
                    subprotocols=["secure_transfer"],
                )
                backoff_attempt = 0
            except websockets.exceptions.InvalidStatusCode as e:
                if e.status_code == 403:
                    self.logger.error(
                        "The adoption token is invalid. Please generate a new one and try again."
                    )
                    raise
                # Hitting rate-limiting
                if e.status_code == 429:
                    backoff_attempt += 1
                    delay = self._backoff_delay(backoff_attempt)
                    self.logger.info(
                        f"Rate-limited by {self.host}; retrying in {delay:.1f}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            except asyncio.exceptions.TimeoutError:
                backoff_attempt += 1
                delay = self._backoff_delay(backoff_attempt)
                self.logger.info(
                    f"Connection to {self.host} timed out; retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)
                continue
            except ConnectionRefusedError:
                backoff_attempt += 1
                delay = self._backoff_delay(backoff_attempt)
                self.logger.info(
                    f"Connection to {self.host} refused; retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)
                continue
            except OSError as e:
                # Boot race: routes may not be installed yet when the unit
                # starts ("Network is unreachable", Errno 101). Retry in
                # process instead of dying and waiting for systemd.
                backoff_attempt += 1
                delay = self._backoff_delay(backoff_attempt)
                self.logger.info(
                    f"Connection to {self.host} failed: {e}; retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)
                continue

            session_task = asyncio.create_task(self._run_session(ws))
            monitor_task: Optional[asyncio.Task] = (
                asyncio.create_task(self._monitor_upstream_health())
                if self._health_enabled()
                else None
            )
            watched = {session_task}
            if monitor_task is not None:
                watched.add(monitor_task)

            retry_delay: Optional[float] = None
            try:
                done, _ = await asyncio.wait(
                    watched, return_when=asyncio.FIRST_COMPLETED
                )
                if monitor_task is not None and monitor_task in done:
                    monitor_task.result()
                if session_task in done:
                    session_task.result()
                return
            except CameraOfflineError:
                after_offline = True
                backoff_attempt = 0
            except RetryableError:
                backoff_attempt += 1
                retry_delay = self._backoff_delay(backoff_attempt)
            finally:
                for task in watched:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*watched, return_exceptions=True)
                try:
                    close_ws = getattr(ws, "close", None)
                    if callable(close_ws):
                        try:
                            await asyncio.wait_for(close_ws(), timeout=2.0)
                        except Exception:
                            pass
                finally:
                    await self.cam.close()

            if retry_delay is not None:
                self.logger.info(f"Reconnecting to {self.host} in {retry_delay:.1f}s")
                await asyncio.sleep(retry_delay)
