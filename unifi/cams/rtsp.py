import argparse
import asyncio
import json
import logging
import os
import shlex
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import aiohttp
from aiohttp import web

from unifi.cams.base import (
    AVClientRequest,
    AVClientResponse,
    SmartDetectObjectType,
    UnifiCamBase,
    jpeg_size,
)
from unifi.health import probe_any_source
from unifi.reolink_isp import (
    ReolinkIsp,
    flicker_to_ae_mode,
    osd_to_protect,
    plan_osd_write,
)
from unifi.reolink_light import ReolinkLight
from unifi.reolink_ptz import ReolinkPtz


class RTSPCam(UnifiCamBase):
    AI_CLEAR_AFTER_SEC = 2.5
    REBOOT_COOLDOWN_SEC = 300
    # Movement-gate tracker: boxes must displace before they count.
    AI_TRACK_MATCH_RADIUS = 60  # centre distance to join an existing track
    AI_TRACK_MATCH_CAP = 250  # dt-scaled match radius ceiling (fast subjects)
    AI_TRACK_EXPIRE_SEC = 3.0  # forget a moving track this long after loss
    AI_STATIC_EXPIRE_SEC = 60.0  # remember never-moved spots much longer
    # so an intermittently re-detected building stays suppressed

    def __init__(self, args: argparse.Namespace, logger: logging.Logger) -> None:
        super().__init__(args, logger)
        self.args = args
        self.event_id = 0
        self.snapshot_dir = tempfile.mkdtemp()
        self.snapshot_stream = None
        self.runner = None
        self.sink_runner = None
        self._sink_last_ts = 0.0
        self._sink_last_boxes_ts = 0.0
        self._ai_tracks: list = []
        self._ai_track_seq = 0
        self._ai_active_lead = None
        self._ai_class_state: dict = {}
        self._ai_active = None
        self._ai_generation = 0
        self._push_fallback_task = None
        self._analytics_reasons: set[str] = set()
        self._md_last_event_ts: float = 0.0
        self._snapshot_inflight: Optional[asyncio.Task] = None
        self._preset_coords: dict = {}
        # _preset_records is lazy-loaded from the durable state file by
        # _records() (absent here = not yet loaded).
        self._home_guard_captured_at = None
        self._home_capture_task = None
        self._ptz_move_generation = 0
        self._preset_cache: dict = {}
        self._preset_cache_primed = False
        self._preset_home_cache = None
        self._preset_fast_until = 0.0
        self._preset_poll_task = None
        self._preset_name_sync_task = None
        self._preset_session = None
        self._preset_csrf = None
        self._preset_api_backoff_until = 0.0
        self._ai_last_event_ts = 0.0
        self.stream_source = dict()
        for i, stream_index in enumerate(["video1", "video2", "video3"]):
            if not i < len(self.args.source):
                i = -1
            self.stream_source[stream_index] = self.args.source[i]
        if not self._http_snapshots():
            self.start_snapshot_stream()

    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser) -> None:
        super().add_parser(parser)
        parser.add_argument(
            "--source",
            "-s",
            nargs="+",
            required=True,
            help="Source(s) for up to three streams in order of descending quality",
        )
        parser.add_argument(
            "--http-bind-address",
            default=None,
            help="Bind address for RTSP motion and detection HTTP listeners",
        )
        parser.add_argument(
            "--http-api",
            default=0,
            type=int,
            help="Specify a port number to enable the HTTP API (default: disabled)",
        )
        parser.add_argument(
            "--snapshot-url",
            "-i",
            default=None,
            type=str,
            required=False,
            help="HTTP endpoint to fetch snapshot image from",
        )
        # --- House: bridge the Reolink's ON-CAMERA AI into Protect smart
        # detections. Polls the HTTPS api (GetAiState) and maps
        # people/vehicle/dog_cat alarms to EventSmartDetect
        # person/vehicle/animal — no AI Port needed.
        parser.add_argument(
            "--reolink-ai-host",
            default=None,
            help="Camera IP; enables polling GetAiState over HTTPS",
        )
        parser.add_argument("--reolink-ai-user", default="admin")
        parser.add_argument(
            "--reolink-ai-password", default=os.environ.get("REOLINK_AI_PASSWORD")
        )
        parser.add_argument(
            "--reolink-ai-interval",
            default=1.0,
            type=float,
            help="Seconds between GetAiState polls",
        )
        parser.add_argument(
            "--doorbell",
            action="store_true",
            help="Advertise the camera as a doorbell (featureFlags.doorbell)",
        )
        parser.add_argument(
            "--ptz",
            action="store_true",
            help="Advertise a pan/tilt/zoom camera so Protect shows its PTZ controls",
        )
        parser.add_argument(
            "--ptz-home-preset",
            type=int,
            default=0,
            help="Reolink preset id the camera returns to for Protect's Home View"
            " (0 is the camera's 'default' preset)",
        )
        parser.add_argument(
            "--ptz-home-guard",
            action="store_true",
            help="Protect's Home View drives the camera to its saved guard"
            " position (SetPtzGuard toPos) instead of --ptz-home-preset;"
            " for cameras with no saved presets",
        )
        parser.add_argument(
            "--ptz-zoom-steps",
            type=int,
            default=0,
            help="Advertise optical zoom to Protect with this many motor"
            " steps (0 = do not advertise zoom; Protect shows a 1x slider)",
        )
        parser.add_argument(
            "--ptz-zoom-ratio",
            type=int,
            default=0,
            help="Advertised maximum optical zoom ratio for the slider"
            " labels (e.g. 5 for a 5x lens); 0 advertises 1",
        )
        parser.add_argument(
            "--ptz-range-pan",
            default="",
            help="Pan motor-step range 'min,max' measured for this camera"
            " (operational endstops); unset/invalid disables pan"
            " percentages and degree scaling",
        )
        parser.add_argument(
            "--ptz-range-tilt",
            default="",
            help="Tilt motor-step range 'min,max' measured for this camera"
            " (operational endstops); unset/invalid disables tilt"
            " percentages and degree scaling",
        )
        parser.add_argument(
            "--ptz-pan-travel-deg",
            type=float,
            default=0.0,
            help="Total pan travel in degrees for this camera"
            " (manufacturer figure); degree scale = travel /"
            " configured pan range",
        )
        parser.add_argument(
            "--ptz-tilt-travel-deg",
            type=float,
            default=0.0,
            help="Total tilt travel in degrees for this camera"
            " (manufacturer figure); degree scale = travel /"
            " configured tilt range",
        )
        # Per-camera PTZ behavior is configuration, not hardcoded: the
        # same code serves multiple camera types, each instance's unit
        # sets what its hardware actually supports.
        parser.add_argument(
            "--ptz-tracking-timeout-steps",
            default="10,20,30,60",
            help="Camera's allowed Object Stops values (comma-separated"
            " seconds); Protect's continuous timeout slider snaps to"
            " the nearest step",
        )
        parser.add_argument(
            "--ptz-tracking-animal-mode",
            default="link-person",
            choices=["link-person", "preserve", "exact", "off"],
            help="How the camera's Animal tracking bit is derived when"
            " Protect classes are applied: link-person = follows the"
            " people bit (Protect has no Animal toggle), preserve ="
            " leave the camera's bit untouched, exact = from the"
            " classes, off = always clear",
        )
        parser.add_argument(
            "--ptz-auto-track-vehicle",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Advertise PTZ vehicle auto-tracking to Protect"
            " (use --no-ptz-auto-track-vehicle if the camera cannot"
            " track vehicles)",
        )
        parser.add_argument(
            "--ptz-move-max-speed",
            type=int,
            default=18,
            help="Per-camera cap for joystick move speed (Reolink range"
            " 1-64; lower avoids overshoot from HTTP round-trip latency)",
        )
        parser.add_argument(
            "--ptz-zoom-speed-far",
            type=int,
            default=14,
            help="Zoom motor speed when far from the target step position",
        )
        parser.add_argument(
            "--ptz-zoom-speed-near",
            type=int,
            default=8,
            help="Zoom motor speed when near the target step position",
        )
        parser.add_argument(
            "--ptz-preset-map",
            default="",
            help="Explicit Protect-index:camera-preset-id map, e.g."
            " '1:0,2:1'; mapped slots recall via the camera preset"
            " (ToPos) and win over auto-capture",
        )
        parser.add_argument(
            "--ptz-preset-id-offset",
            type=int,
            default=0,
            help="Camera preset id = Protect index + offset for"
            " auto-capture when no explicit map entry exists (0-based"
            " ids here; 1-based models set 1)",
        )
        parser.add_argument(
            "--ptz-preset-fast-window-s",
            type=float,
            default=20.0,
            help="Seconds of 1s-interval preset polling after each"
            " GetCurrentPosition prompt; 0 disables the fast window"
            " (the slow 60s poll still detects saves)",
        )
        parser.add_argument(
            "--preset-state-file",
            default="",
            help="Durable preset-records JSON path (default:"
            " $STATE_DIRECTORY/preset-records.json when the unit sets"
            " StateDirectory, else in-memory only)",
        )
        parser.add_argument(
            "--spotlight",
            action="store_true",
            help="Advertise a spotlight so Protect's light action switches the Reolink's"
            " white LED on for the requested time (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--spotlight-brightness",
            type=int,
            default=None,
            help="Brightness 0-100 when Protect turns the spotlight on"
            " (default: keep the camera's own setting)",
        )
        parser.add_argument(
            "--spotlight-default-seconds",
            type=int,
            default=15,
            help="How long the spotlight stays on when neither the request nor Protect's"
            " 'turn off after no motion' slider gives a duration",
        )
        parser.add_argument(
            "--speaker",
            action="store_true",
            help="Advertise hasSpeaker and log Protect's talkback audio (experiment)",
        )
        parser.add_argument(
            "--talkback-bridge",
            action="store_true",
            help="Play Protect's talkback audio on the camera speaker (needs --speaker)",
        )
        parser.add_argument(
            "--reolink-push-button",
            action="store_true",
            help="Detect the doorbell button from Baichuan push (port 9000, no HTTPS)"
            " instead of polling GetEvents",
        )
        parser.add_argument(
            "--reolink-push-ai",
            action="store_true",
            help="Drive AI detections (person/vehicle/animal) from Baichuan push"
            " instead of polling GetAiState; implies the push connection",
        )
        parser.add_argument(
            "--reolink-push-motion",
            default=None,
            action=argparse.BooleanOptionalAction,
            help="Drive Protect motion events (EventAnalytics) from Reolink"
            " Baichuan pixel-motion (MD) push; defaults to enabled when"
            " --reolink-push-ai is set",
        )
        parser.add_argument(
            "--reolink-isp",
            action="store_true",
            help="Write Protect's image settings (brightness, contrast, WDR, ...)"
            " to the camera when they change (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--flicker-auto-value",
            default="Other",
            choices=["Other", "50HZ", "60HZ"],
            help="Reolink antiFlicker value Protect's Frequency Setting 'Auto'"
            " (aeMode auto) writes; per-camera config (needs --reolink-isp)",
        )
        parser.add_argument(
            "--reolink-reboot",
            action="store_true",
            help="Reboot the Reolink camera when Protect's restart camera is used"
            " (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--reolink-scheme",
            default="https",
            choices=["https", "http"],
            help="Scheme for the camera's web API on --reolink-ai-host (use http when"
            " the camera's HTTPS is turned off)",
        )
        parser.add_argument(
            "--reolink-snapshot",
            action="store_true",
            help="Fetch snapshots from --reolink-ai-host with a token login instead of"
            " --snapshot-url; works with passwords that break user/password URLs",
        )
        parser.add_argument(
            "--reolink-visitor-poll",
            action="store_true",
            help="Poll GetEvents on --reolink-ai-host for doorbell button presses",
        )
        parser.add_argument(
            "--reolink-ntp-sync-interval",
            type=float,
            default=0.0,
            help="Seconds between forced Reolink NTP syncs (SetNtp synchronize=1,"
            " preserving the camera's configured NTP server; 0 = disabled,"
            " needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--protect-ring-user",
            default=None,
            help="Local Protect user used to log in and ring on a button press",
        )
        parser.add_argument(
            "--protect-ring-password", default=os.environ.get("PROTECT_RING_PASSWORD")
        )
        parser.add_argument(
            "--reolink-visitor-interval",
            default=1.0,
            type=float,
            help="Seconds between GetEvents visitor polls",
        )
        # Receives real detection BOXES from the fan-out service
        # (deploy/ai-fanout/fanout.mjs), which decodes the camera's own
        # AI rectangles off the Baichuan protocol. When box reports are
        # fresh, the coarse GetAiState poller stands down.
        parser.add_argument(
            "--ai-sink-port",
            default=0,
            type=int,
            help="Port to receive AI box reports from a fan-out service"
            " (defaults to loopback 8099 with --ai-fanout)",
        )
        parser.add_argument(
            "--ai-fanout",
            dest="ai_fanout",
            action="store_true",
            help="Run the bundled Baichuan box fan-out in boxes-only mode (Node,"
            " in the image) so events carry the camera's real moving detection"
            " boxes and per-object crops. The stream is always on. Needs"
            " --reolink-ai-host; the standby replica never starts it.",
        )
        parser.add_argument(
            "--ai-fanout-profile",
            dest="ai_fanout_profile",
            default="main",
            choices=["main", "sub"],
            help="Baichuan stream the boxes are read from. Doorbells carry them on"
            " the main stream only",
        )
        parser.add_argument(
            "--ai-fanout-path",
            dest="ai_fanout_path",
            default="/opt/ai-fanout/fanout.mjs",
            help="Where the fan-out script lives in the image",
        )
        parser.add_argument(
            "--ai-push-grace-s",
            default=1.5,
            type=float,
            help="Seconds a push waits for real boxes from a configured fan-out"
            " sink to start the event before falling back to a synthetic start"
            " (0 = immediate synthetic, the pre-grace behaviour). Covers a"
            " dead/stale fan-out so events still start.",
        )
        parser.add_argument(
            "--ai-min-confidence",
            default=0.75,
            type=float,
            help="Ignore AI detections below this confidence (0-1)",
        )
        parser.add_argument(
            "--ai-min-movement",
            default=10,
            type=int,
            help="Suppress boxes until they move this far (0-1000 units;"
            " kills stationary false positives like buildings; 0 disables)",
        )
        parser.add_argument(
            "--ai-movement-box-ratio",
            default=0.25,
            type=float,
            help="Movement must also exceed this fraction of the box's"
            " smaller side, so box-size jitter on large static objects"
            " doesn't count as motion (0 = use --ai-min-movement only)",
        )
        parser.add_argument(
            "--ai-movement-confirm-ms",
            default=None,
            type=int,
            help="Milliseconds a qualifying movement must be sustained"
            " (at the ~100ms box post rate) before a track counts as"
            " moving (default 200)",
        )
        parser.add_argument(
            "--ai-post-fast-ms",
            default=100,
            type=int,
            help="Supervised fan-out post interval while boxes are present/changed",
        )
        parser.add_argument(
            "--ai-post-heartbeat-ms",
            default=400,
            type=int,
            help="Supervised fan-out heartbeat interval for unchanged/empty box reports",
        )
        parser.add_argument(
            "--ai-classes",
            default="person,vehicle,animal",
            help="Detection classes to forward, in priority order",
        )
        parser.add_argument(
            "--ai-confidence-overrides",
            default="",
            help="Per-class minimum confidence, e.g. 'animal=0.9' — for"
            " classes the camera misfires on (a person read as dog_cat)",
        )

    def start_snapshot_stream(self) -> None:
        if not self.snapshot_stream or self.snapshot_stream.poll() is not None:
            self._stop_snapshot_stream()
            cmd = (
                f"ffmpeg -nostdin -y -re -rtsp_transport {self.args.rtsp_transport} "
                f"-i {shlex.quote(self.args.source[-1])} "
                "-r 1 "
                f"-update 1 {self.snapshot_dir}/screen.jpg"
            )
            # Keep credential-bearing shell commands out of startup logs.
            self.logger.info("Spawning stream for snapshots")
            self.snapshot_stream = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=True,
                start_new_session=True,
            )

    def _reolink_snapshots(self) -> bool:
        return bool(
            getattr(self.args, "reolink_snapshot", False)
            and getattr(self.args, "reolink_ai_host", None)
        )

    def _http_snapshots(self) -> bool:
        """Snapshots are fetched per request, not read from a 4th RTSP session."""
        return bool(
            getattr(self.args, "snapshot_url", None) or self._reolink_snapshots()
        )

    async def _fetch_snapshot(self, dst: Path) -> bool:
        if self._reolink_snapshots():
            return await self._reolink_client().snapshot(dst)
        return await self.fetch_to_file(self.args.snapshot_url, dst)

    def _reolink_scheme(self) -> str:
        return getattr(self.args, "reolink_scheme", None) or "https"

    def _reolink_push_motion_enabled(self) -> bool:
        explicit = getattr(self.args, "reolink_push_motion", None)
        if explicit is not None:
            return bool(explicit)
        return bool(getattr(self.args, "reolink_push_ai", False))

    async def get_snapshot(self) -> Path:
        img_file = Path(self.snapshot_dir, "screen.jpg")
        if self._http_snapshots():
            inflight = getattr(self, "_snapshot_inflight", None)
            if inflight is None or inflight.done():
                inflight = asyncio.create_task(self._fetch_snapshot(img_file))
                self._snapshot_inflight = inflight
            try:
                await asyncio.shield(inflight)
            finally:
                if (
                    getattr(self, "_snapshot_inflight", None) is inflight
                    and inflight.done()
                ):
                    self._snapshot_inflight = None
        else:
            self.start_snapshot_stream()
        return img_file

    async def run(self) -> None:
        if self.args.http_api:
            self.logger.info(f"Enabling HTTP API on port {self.args.http_api}")

            app = web.Application()

            async def start_motion(request):
                self.logger.debug("Starting motion")
                await self.trigger_motion_start()
                return web.Response(text="ok")

            async def stop_motion(request):
                self.logger.debug("Starting motion")
                await self.trigger_motion_stop()
                return web.Response(text="ok")

            app.add_routes([web.get("/start_motion", start_motion)])
            app.add_routes([web.get("/stop_motion", stop_motion)])

            self.runner = web.AppRunner(app)
            await self.runner.setup()
            site = web.TCPSite(
                self.runner,
                host=getattr(self.args, "http_bind_address", None),
                port=self.args.http_api,
            )
            await site.start()

        bundled_fanout = bool(
            getattr(self.args, "ai_fanout", False) and self.args.reolink_ai_host
        )
        if bundled_fanout and not self.args.ai_sink_port:
            self.args.ai_sink_port = self.FANOUT_SINK_PORT
        if self.args.ai_sink_port:
            self.logger.info(f"AI box sink listening on {self.args.ai_sink_port}")
            sink = web.Application()
            sink.add_routes([web.post("/detections", self._handle_detections)])
            self.sink_runner = web.AppRunner(sink)
            await self.sink_runner.setup()
            # The bundled fan-out is in this container: keep the sink off the pod network.
            host = (
                "127.0.0.1"
                if bundled_fanout
                else getattr(self.args, "http_bind_address", None)
            )
            await web.TCPSite(
                self.sink_runner, host=host, port=self.args.ai_sink_port
            ).start()
        if bundled_fanout:
            self._fanout_task = asyncio.create_task(self._supervise_fanout())

        if self.args.reolink_ai_host and self.args.reolink_visitor_poll:
            self._visitor_task = asyncio.create_task(self._poll_reolink_visitor())
        if self.args.reolink_ai_host and (
            self.args.reolink_push_button
            or self.args.reolink_push_ai
            or self._reolink_push_motion_enabled()
        ):
            self._push_task = asyncio.create_task(self._push_reolink())
        if (
            self.args.reolink_ai_host
            and float(getattr(self.args, "reolink_ntp_sync_interval", 0) or 0) > 0
        ):
            self._ntp_sync_task = asyncio.create_task(self._reolink_ntp_sync_loop())

        if self.args.reolink_ai_host and not self.args.reolink_push_ai:
            await self._poll_reolink_ai()
        elif getattr(self, "_push_task", None):
            await self._push_task
        elif getattr(self, "_visitor_task", None):
            await self._visitor_task
        elif getattr(self, "_ntp_sync_task", None):
            await self._ntp_sync_task

    async def _reolink_ntp_sync_loop(self) -> None:
        interval = float(getattr(self.args, "reolink_ntp_sync_interval", 0) or 0)
        if interval <= 0:
            return
        while True:
            try:
                await self._reolink_client().sync_ntp()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"Periodic Reolink NTP sync failed: {exc}")
            await asyncio.sleep(interval)

    # Loopback port the bundled fan-out reports to when --ai-sink-port is not given.
    FANOUT_SINK_PORT = 8099

    def _fanout_env(self) -> dict:
        env = dict(os.environ)
        # Supervised mode is boxes-only: never inherit publisher-mode or
        # legacy knobs from the surrounding environment.
        for stale in ("PUBLISH_PATH", "STATE_URL", "POST_INTERVAL_MS"):
            env.pop(stale, None)
        env.update(
            {
                "CAM_IP": str(self.args.reolink_ai_host),
                "CAM_USER": str(self.args.reolink_ai_user),
                "CAM_PASS": str(self.args.reolink_ai_password),
                "SINK_URL": f"http://127.0.0.1:{self.args.ai_sink_port}/detections",
                "PROFILE": self.args.ai_fanout_profile,
                "AI_POST_FAST_MS": str(int(getattr(self.args, "ai_post_fast_ms", 100))),
                "AI_POST_HEARTBEAT_MS": str(
                    int(getattr(self.args, "ai_post_heartbeat_ms", 400))
                ),
            }
        )
        return env

    def _log_fanout_line(self, line: str) -> None:
        if (
            line.startswith(("fanout:", "ffmpeg:"))
            or "sink post failed" in line
            or "session ended" in line
            or "stream error" in line
        ):
            self.logger.info(f"AI fanout: {line}")
        else:
            self.logger.debug(f"AI fanout: {line}")

    def _fanout_wedged(self) -> bool:
        """Supervised fan-out alive but silent: no sink report for the
        wedge timeout while its posting tick should be heartbeating
        during an active session, so the node event loop is frozen.
        The timeout (120 s) sits above the fan-out's own 60 s retry
        cap and 120 s no-progress self-exit: a camera outage makes it
        deliberately silent (no session, no posts) and must not trip
        this watchdog — push-grace covers events meanwhile."""
        last = getattr(self, "_sink_last_mono", None)
        if last is None:
            return False
        timeout = getattr(self, "_fanout_wedge_timeout_s", 120.0)
        return time.monotonic() - last > timeout

    async def _supervise_fanout(self) -> None:
        # Never takes the proxy down: if node is missing or the fan-out keeps dying, events
        # simply keep coming from the push channel. A wedged-but-alive
        # node (no heartbeat reports) is terminated and restarted too.
        delay = 5.0
        while True:
            started = time.monotonic()
            proc = None
            reader = None
            wedged = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    "node",
                    self.args.ai_fanout_path,
                    env=self._fanout_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                self.logger.info(f"AI fanout started (pid {proc.pid})")
                self._sink_last_mono = time.monotonic()

                async def consume_stdout():
                    async for raw in proc.stdout:
                        self._log_fanout_line(raw.decode(errors="replace").rstrip())

                reader = asyncio.create_task(consume_stdout())
                while proc.returncode is None:
                    await asyncio.sleep(
                        getattr(self, "_fanout_watchdog_interval_s", 5.0)
                    )
                    if self._fanout_wedged():
                        wedged = True
                        silent_for = time.monotonic() - getattr(
                            self, "_sink_last_mono", started
                        )
                        self.logger.warning(
                            f"AI fanout wedged (no sink report for "
                            f"{silent_for:.0f}s); terminating pid {proc.pid}"
                        )
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), 5)
                        except asyncio.TimeoutError:
                            proc.kill()
                        break
                if reader is not None:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                    reader = None
                rc = await proc.wait()
                if wedged:
                    self.logger.warning(f"AI fanout restarted after wedge (rc={rc})")
                else:
                    self.logger.warning(f"AI fanout exited (rc={rc})")
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    proc.terminate()
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"AI fanout could not run: {exc}")
            finally:
                if reader is not None and not reader.done():
                    reader.cancel()
            if time.monotonic() - started > 60:
                delay = 5.0
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    def _drop_placeholder_crop(self) -> None:
        """Real boxes supersede the centred placeholder crop the push start made."""
        tid = self.synthetic_tracker_id()
        kept = [e for e in self._smart_snapshots if e["trackerID"] != tid]
        if len(kept) == len(self._smart_snapshots):
            return
        self._smart_snapshots = kept
        path = self._smart_snapshot_files.pop(
            f"detect_{self._motion_event_id}_{tid}.jpg", None
        )
        if path is not None:
            path.unlink(missing_ok=True)

    async def _handle_detections(self, request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.Response(status=400, text="bad json")
        if not isinstance(data, dict):
            return web.Response(status=400, text="expected a JSON object")
        stamp = data.get("frameWallMs")
        if stamp is not None and (type(stamp) is not int or stamp <= 0):
            return web.Response(
                status=400, text="frameWallMs must be epoch milliseconds"
            )
        try:
            await self._on_ai_boxes(data.get("boxes") or [], frame_wall_ms=stamp)
        except Exception:
            self.logger.exception("Failed to process AI box report")
        return web.Response(text="ok")

    def _filter_stationary(self, boxes: list) -> list:
        """Drop boxes that have never moved.

        Scenery misclassified by the camera (a distant house read as a
        person, a parked car) produces a box that sits still; anything
        real displaces within a report or two. Tracks that never moved
        are remembered for a long time so intermittent re-detections of
        the same spot stay suppressed.
        """
        if not self.args.ai_min_movement:
            return boxes
        now = time.time()
        self._ai_tracks = [
            t
            for t in self._ai_tracks
            if now - t["last_ts"]
            < (self.AI_TRACK_EXPIRE_SEC if t["moving"] else self.AI_STATIC_EXPIRE_SEC)
        ]
        out = []
        for box in boxes:
            coord = box.get("coord") or []
            if len(coord) != 4:
                continue
            cx = coord[0] + coord[2] / 2
            cy = coord[1] + coord[3] / 2
            track = None
            best = float("inf")
            for t in self._ai_tracks:
                if t["type"] != box.get("type"):
                    continue
                dt = max(0.0, now - t.get("last_ts", now))
                radius_t = min(
                    self.AI_TRACK_MATCH_CAP,
                    self.AI_TRACK_MATCH_RADIUS + 600 * dt,
                )
                d = abs(t["cx"] - cx) + abs(t["cy"] - cy)
                if d < radius_t and d < best:
                    best, track = d, t
            if track is None:
                self._ai_track_seq += 1
                track = {
                    "id": self._ai_track_seq,
                    "type": box.get("type"),
                    "ox": cx,
                    "oy": cy,
                    "ow": coord[2],
                    "oh": coord[3],
                    "first_ts": now,
                    "moving": False,
                    "qual_since": None,
                    "qual_count": 0,
                }
                self._ai_tracks.append(track)
            # Stable per-object id: without it the Protect UI stacks a
            # fresh box per update instead of moving one.
            box["track_id"] = track["id"]
            track["cx"], track["cy"], track["last_ts"] = cx, cy, now
            # Latched: a person who walks in and then stands still keeps
            # their event. The latch is why the decision itself must be
            # robust — one jittery report used to flip a sprinkler to
            # "moving" for good (5k phantom animal boxes in 72h).
            if not track["moving"]:
                track["moving"] = self._track_has_moved(
                    track, cx, cy, coord[2], coord[3], now
                )
            if track["moving"]:
                out.append(box)
        return out

    def _track_has_moved(
        self, track: dict, cx: float, cy: float, w: float, h: float, now: float
    ) -> bool:
        """Does this report show a not-yet-moving track really moving?

        Sustained-evidence confirmation (design 2026-12-12): a report
        qualifies when the box centre has displaced from its origin
        by the threshold, OR the box has *grown* on an axis by that
        axis's own threshold (approaching subjects; shrinkage never
        qualifies, and cross-axis comparison would false-pass static
        non-square scenery whose long axis jitters). Qualifying
        reports must sustain across reports spanning
        `_ai_movement_confirm_s()` (default 200 ms at the 100 ms post
        rate); any non-qualifying report resets the sustain timer.

        Must ignore detector jitter on static scenery: the backyard
        sprinkler reports as [805, 923, 34, 74] but occasionally as
        75 wide or 148 tall, shifting its centre ~20 units for a
        report or two. Must still pass a person walking through the
        yard, a fast close subject, and a person approaching.
        """
        ratio = self.args.ai_movement_box_ratio
        displacement = abs(cx - track["ox"]) + abs(cy - track["oy"])
        thresh_disp = max(self.args.ai_min_movement, ratio * min(w, h))
        thresh_w = max(self.args.ai_min_movement, ratio * w)
        thresh_h = max(self.args.ai_min_movement, ratio * h)
        qualifying = (
            displacement >= thresh_disp
            or (w - track["ow"]) >= thresh_w
            or (h - track["oh"]) >= thresh_h
        )
        if not qualifying:
            track["qual_since"] = None
            track["qual_count"] = 0
            return False
        if track["qual_since"] is None:
            track["qual_since"] = now
            track["qual_count"] = 1
        else:
            track["qual_count"] += 1
        confirm_s = self._ai_movement_confirm_s()
        confirmed = (confirm_s == 0 and track["qual_count"] >= 1) or (
            track["qual_count"] >= 2 and now - track["qual_since"] >= confirm_s
        )
        if confirmed:
            self.logger.debug(
                "AI track confirmed moving type=%s in %.0fms",
                track["type"],
                (now - track["first_ts"]) * 1000,
            )
        return confirmed

    def _min_confidence(self, kind: str) -> float:
        overrides = getattr(self, "_conf_overrides", None)
        if overrides is None:
            overrides = {}
            for part in (self.args.ai_confidence_overrides or "").split(","):
                if "=" in part:
                    key, _, value = part.partition("=")
                    try:
                        overrides[key.strip()] = float(value)
                    except ValueError:
                        pass
            self._conf_overrides = overrides
        return overrides.get(kind, self.args.ai_min_confidence)

    async def _on_ai_boxes(
        self, boxes: list, *, frame_wall_ms: Optional[int] = None
    ) -> None:
        self._sink_last_ts = time.time()
        self._sink_last_mono = time.monotonic()
        # Raw view of everything the camera reports, before any filter —
        # the ground truth when diagnosing missed/misclassified subjects.
        if boxes and time.time() - getattr(self, "_ai_raw_log_ts", 0) > 1.0:
            self._ai_raw_log_ts = time.time()
            raw = ", ".join(
                f"{b.get('type')}@{int((b.get('confidence') or 0) * 100)}%"
                f"{b.get('coord')}"
                for b in boxes
            )
            self.logger.info(f"AI raw: {raw}")
        boxes = self._filter_stationary(boxes)
        priority = [c.strip() for c in self.args.ai_classes.split(",") if c.strip()]

        # Box classes come straight off the wire now (type2 = class on
        # this firmware, per-object, same source the app labels from) —
        # no relabeling needed.
        descriptors = []
        for i, box in enumerate(boxes):
            kind = box.get("type")
            coord = box.get("coord")
            if kind not in priority or not coord or len(coord) != 4:
                continue
            # Classes the user disabled in Protect's camera settings
            # (ChangeSmartMotionSettings) are dropped here — the camera
            # keeps classifying them on the wire regardless of any
            # Reolink-app toggle.
            if (
                self.smart_detect_enabled is not None
                and kind not in self.smart_detect_enabled
            ):
                continue
            confidence = float(box.get("confidence") or 0.8)
            if confidence < self._min_confidence(kind):
                continue
            # Honor the zones drawn in Protect: a detection whose box
            # center sits outside every smart-detect zone (or inside an
            # exclude zone) never becomes an event.
            zone_ids = self.smart_zones_containing(
                kind, coord[0] + coord[2] / 2, coord[1] + coord[3] / 2
            )
            if zone_ids is not None and not zone_ids:
                continue
            descriptors.append(
                self.build_smart_descriptor(
                    kind,
                    coord,
                    confidence,
                    box.get("track_id", 9000 + i),
                    zones=zone_ids,
                    stamp_ms=frame_wall_ms,
                )
            )
        if descriptors:
            # Real boxes supersede any pending synthetic push fallback.
            self._bump_ai_generation()
            self._sink_last_boxes_ts = time.time()
            present = {d["objectType"] for d in descriptors}
            lead = next(t for t in priority if t in present)
            detail = ", ".join(
                f"{d['objectType']}@{d['confidenceLevel']}%" for d in descriptors
            )
            if not self._motion_event_ts:
                self.logger.info(f"AI boxes: {detail} — starting smart event")
                self._ai_crops_made = set()
                await self._set_analytics_reason(
                    "ai", True, frame_wall_ms=frame_wall_ms
                )
                await self.trigger_motion_start(
                    SmartDetectObjectType(lead),
                    descriptors=descriptors,
                    frame_wall_ms=frame_wall_ms,
                )
                self._ai_active_lead = lead
            elif (
                self._ai_active_lead
                and lead in priority
                and priority.index(lead) < priority.index(self._ai_active_lead)
            ):
                # A higher-priority class appeared (e.g. the camera first
                # misread a person as an animal, then recognized them):
                # retype by restarting the event under the better class.
                self.logger.info(
                    f"AI class upgrade {self._ai_active_lead} -> {lead}"
                    f" ({detail}) — retyping event"
                )
                saved_crops = list(self._smart_snapshots)
                await self.trigger_motion_stop()
                await self.trigger_motion_start(
                    SmartDetectObjectType(lead),
                    descriptors=descriptors,
                    frame_wall_ms=frame_wall_ms,
                )
                # Carry the crops over to the retyped event.
                self._smart_snapshots = saved_crops
                self._ai_active_lead = lead
            else:
                await self.trigger_motion_update(
                    descriptors, frame_wall_ms=frame_wall_ms
                )
            # One square crop per tracked object, generated from a fresh
            # camera snapshot around its current box — the source of the
            # zoomed event thumbnail Protect shows (see base.py notes).
            made = getattr(self, "_ai_crops_made", None)
            if made is None:
                made = self._ai_crops_made = set()
            for d in descriptors:
                if d["trackerID"] not in made:
                    made.add(d["trackerID"])
                    asyncio.create_task(
                        self._make_object_crop(
                            d["trackerID"],
                            d["objectType"],
                            d["coord"],
                            event_id=self._motion_event_id,
                        )
                    )
        elif (
            self._motion_event_ts
            and time.time() - getattr(self, "_sink_last_boxes_ts", 0)
            > self.AI_CLEAR_AFTER_SEC
        ):
            self.logger.info("AI boxes clear — ending smart event")
            await self.trigger_motion_stop()
            await self._set_analytics_reason("ai", False)
            self._ai_active_lead = None

    async def _make_object_crop(
        self, tracker_id: int, kind: str, coord: list, *, event_id: Optional[int] = None
    ) -> None:
        """Square crop around one detection, from a fresh camera snapshot.

        Announced via smartDetectSnapshots at event stop; Protect fetches
        it by filename and shows it as the event's zoomed thumbnail. The
        crop is square (Protect's isRealCropped requires it) and padded
        around the box so the subject has context.
        """
        if event_id is None:
            event_id = self._motion_event_id
        fetched = Path(self.snapshot_dir, f"crop_src_{event_id}_{tracker_id}.jpg")
        try:
            if self._http_snapshots():
                if not await self._fetch_snapshot(fetched):
                    return
                src = fetched
            else:
                snap = await self.get_snapshot()
                if not snap.exists():
                    return
                src = snap
            ts_ms = int(round(time.time() * 1000))

            # Size the crop from the frame actually being cropped: the snapshot
            # can be the small sub-stream image, not the main stream's size.
            size = jpeg_size(src)
            if size:
                fw, fh = size
            else:
                fw = int(getattr(self.args, "hi_width", 0) or 1920)
                fh = int(getattr(self.args, "hi_height", 0) or 1080)
            x, y, w, h = (float(c) for c in coord)
            box_w, box_h = w * fw / 1000, h * fh / 1000
            cx, cy = (x + w / 2) * fw / 1000, (y + h / 2) * fh / 1000
            side = int(min(fw, fh, max(320, min(fh, max(box_w, box_h) * 2.2))))
            left = int(min(max(cx - side / 2, 0), fw - side))
            top = int(min(max(cy - side / 2, 0), fh - side))

            fname = f"detect_{event_id}_{tracker_id}.jpg"
            out = Path(self.snapshot_dir, fname)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vf",
                f"crop={side}:{side}:{left}:{top}",
                str(out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=15)
            if proc.returncode != 0 or not out.exists():
                self.logger.warning(f"Object crop failed for tracker {tracker_id}")
                return
            self._smart_snapshot_files[fname] = out
            self.prune_stale_crops()
            if not self._motion_event_ts or self._motion_event_id != event_id:
                # A slow fetch must not attach its crop to a later event.
                return
            if tracker_id != self.synthetic_tracker_id():
                self._drop_placeholder_crop()  # replace only when a real crop is ready
            self._smart_snapshots.append(
                {
                    "trackerID": int(tracker_id),
                    "clockBestMonotonic": int(self.get_uptime()),
                    "clockBestWall": ts_ms,
                    "confidenceLevel": 90,
                    "coord": [int(c) for c in coord],
                    "framingRect": [int(c) for c in coord],
                    "reVerifyEligible": False,
                    "smartDetectSnapshot": fname,
                    "smartDetectSnapshotHeight": side,
                    "smartDetectSnapshotType": kind,
                    "smartDetectSnapshotName": fname,
                    "smartDetectSnapshotWidth": side,
                }
            )
            self.logger.info(
                f"Object crop ready: {kind}#{tracker_id}"
                f" {side}x{side}@{left},{top} -> {fname}"
            )
        except Exception:
            self.logger.exception("Failed to build object crop")
        finally:
            # The fetched full frame is only an ffmpeg input; the crop is
            # what Protect asks for. Never touches screen.jpg, which the
            # snapshot-stream path uses as its source instead.
            fetched.unlink(missing_ok=True)

    async def get_video_settings(self) -> dict:
        # Protect owns these values: echo back what it last set, never the camera's.
        return dict(getattr(self, "_isp_state", {}))

    def _reolink_client(self) -> ReolinkIsp:
        if not hasattr(self, "_isp"):
            self._isp = ReolinkIsp(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
                flicker_auto_value=getattr(self.args, "flicker_auto_value", "Other"),
            )
            self._isp_state = {}
            self._ae_mode_seen = False
        return self._isp

    def _osd_reply(self, payload: dict) -> dict:
        # Reply shape mirrors a real camera's ChangeOsdSettings answer;
        # values come from what Protect asked for (stats/bitrate have no
        # Reolink equivalent and stay off).
        block = payload.get("_1") if isinstance(payload, dict) else None
        if not isinstance(block, dict):
            block = {}
        stream = {
            "enableDate": 1 if block.get("enableDate") else 0,
            "enableLogo": 1 if block.get("enableLogo") else 0,
            "enableReportdStatsLevel": 0,
            "enableStreamerStatsLevel": 0,
            "tag": str(block.get("tag") or ""),
        }
        reply = {f"_{n}": dict(stream) for n in (1, 2, 3, 4)}
        reply.update(
            {
                "enableOverlay": 1,
                "logoScale": 50,
                "overlayColorId": 0,
                "textScale": 50,
                "useCustomLogo": 0,
            }
        )
        location = payload.get("overlayLocation") if isinstance(payload, dict) else None
        if location:
            reply["overlayLocation"] = location
        return reply

    async def _apply_osd(self, payload: dict) -> None:
        client = self._reolink_client()
        current = await client.get_osd() or {}
        planned = plan_osd_write(payload, current, self.args.name)
        if await client.set_osd(planned):
            self._osd_applied = osd_to_protect(planned)
            self._osd_known = self._osd_applied
            self.logger.info("Applied OSD settings to Reolink: %s", self._osd_applied)
        else:
            self.logger.warning("Could not apply OSD settings to Reolink")

    async def _apply_osd_chained(self, payload: dict, prev) -> None:
        if prev is not None:
            await asyncio.gather(prev, return_exceptions=True)
        await self._apply_osd(payload)

    async def process_osd_settings(self, msg: AVClientRequest) -> AVClientResponse:
        payload = msg.get("payload") or {}
        self.logger.info(f"OSD settings payload: {json.dumps(payload)}")
        self._start_state_sync()
        if getattr(self.args, "reolink_isp", False) and self.args.reolink_ai_host:
            # Record the desired state before applying: if the write
            # fails, applied != known and the poll retries it.
            self._osd_known = osd_to_protect(
                plan_osd_write(payload, {}, self.args.name)
            )
            # Reply now; the camera read+write takes seconds. Chain onto
            # any in-flight apply so rapid pushes land in push order.
            prev = getattr(self, "_osd_task", None)
            self._osd_task = asyncio.create_task(self._apply_osd_chained(payload, prev))
        return self.gen_response(
            "ChangeOsdSettings", msg["messageId"], self._osd_reply(payload)
        )

    async def change_video_settings(self, options) -> None:
        # Protect's "Turn off spotlight after no motion for" slider (5-900 s)
        slider = options.get("spotlightDuration")
        if getattr(self.args, "spotlight", False) and isinstance(slider, int):
            self._spotlight_slider_s = slider
        cnv = options.get("colorNightVision")
        if (
            getattr(self.args, "spotlight", False)
            and self.args.reolink_ai_host
            and cnv in (0, 1, True, False)
        ):
            # Protect's Color Night Vision toggle is the on/off for the camera's own
            # automatic spotlight (applied on every settings push, so Protect wins)
            self._cnv_known = bool(cnv)
            if await self._spotlight_client().set_auto_mode(bool(cnv)):
                self._cnv_applied = bool(cnv)
                if cnv:
                    # Our own forcing of the classes is not a Reolink-side
                    # change; seed the poll's log baseline silently.
                    self._cnv_logged_classes = (1, 1, 1)
            self._start_state_sync()
        zoom_position = options.get("zoomPosition")
        if (
            self._ptz_enabled()
            and int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0
            and isinstance(zoom_position, int)
            and not isinstance(zoom_position, bool)
        ):
            # Protect-wins at connect, like native cameras: Protect
            # pushes its stored ispSettings.zoomPosition (percent of
            # the advertised steps) and the bridge drives the camera
            # to match, including the first push after a restart.
            # Repeats of the same percent (every isp push carries it)
            # are deduped; while connected, Reolink-side zoom changes
            # flow back via the state-sync poll's EventCommandStatus.
            self._start_state_sync()
            if zoom_position != getattr(self, "_zoom_last_pct", None):
                self._zoom_last_pct = zoom_position
                steps_max = int(getattr(self.args, "ptz_zoom_steps", 0) or 0)
                target = round(zoom_position / 100 * steps_max)
                target = max(0, min(steps_max, target))
                self.logger.info(
                    f"Zoom position push: {zoom_position}% -> {target} steps"
                )
                self._drive_zoom_to(target)
        if not (getattr(self.args, "reolink_isp", False) and self.args.reolink_ai_host):
            return
        client = self._reolink_client()
        self._start_state_sync()
        self._isp_state.update(options)
        apply_options = dict(options)
        ae_mode = options.get("aeMode")
        if isinstance(ae_mode, str) and ae_mode in ("auto", "flick50", "flick60"):
            self._flicker_known = ae_mode
            if ae_mode == "auto" and not getattr(self, "_ae_mode_seen", False):
                # Adoption default: aeMode=auto on the first push of a run
                # means Protect has no flicker preference yet — adopt the
                # camera's current anti-flicker instead of overwriting it
                # with the auto value (the poll patches Protect to match
                # when the camera holds a concrete 50HZ/60HZ). An explicit
                # Auto chosen while connected writes normally.
                self._ae_mode_seen = True
                self._flicker_applied = "auto"  # adopted-as-is marker
                apply_options.pop("aeMode", None)
            else:
                self._ae_mode_seen = True
        # Reply to Protect now; the camera writes can take seconds.
        self._isp_task = asyncio.create_task(self._apply_isp(client, apply_options))

    async def _apply_isp(self, client: ReolinkIsp, options: dict) -> None:
        await client.apply(options)
        # Only an aeMode-bearing push may move _flicker_applied; copying
        # the client's older _applied on unrelated pushes would regress
        # it after a poll patch-back (which doesn't go through apply()).
        if "aeMode" in options:
            applied_ae = client._applied.get("aeMode")
            if applied_ae is not None:
                self._flicker_applied = applied_ae

    def _reset_settings_sync_state(self) -> None:
        """Forget per-connection settings-sync state (Core reuses this
        instance across websocket reconnects, and adoption/semantics
        like flicker's first-auto-push must re-run per connection)."""
        self._ae_mode_seen = False
        self._flicker_known = None
        self._flicker_applied = None
        self._guard_return_known = None
        self._guard_return_applied = None
        self._osd_known = None
        self._osd_applied = None
        self._cnv_known = None
        self._cnv_applied = None

    async def reboot_camera(self) -> None:
        """Protect's "restart camera": reboot the Reolink too, if enabled."""
        if not (
            getattr(self.args, "reolink_reboot", False) and self.args.reolink_ai_host
        ):
            return
        now = time.monotonic()
        last = getattr(self, "_last_reboot", None)
        if last is not None and now - last < self.REBOOT_COOLDOWN_SEC:
            self.logger.info("Ignoring repeated reboot request from Protect")
            return
        self._last_reboot = now
        # Reply now; the camera takes a moment to answer and then goes away.
        self._reboot_task = asyncio.create_task(self._reolink_client().reboot())

    def _reolink_ptz_client(self) -> ReolinkPtz:
        if not hasattr(self, "_ptz"):
            # Tolerant parse: a typo'd option must not crash the message
            # loop; skip bad tokens (constructor sanitizes the rest and
            # falls back to defaults when nothing valid remains).
            steps = []
            for token in str(
                getattr(self.args, "ptz_tracking_timeout_steps", "") or ""
            ).split(","):
                token = token.strip()
                if not token:
                    continue
                try:
                    steps.append(int(token))
                except ValueError:
                    self.logger.warning(
                        f"Ignoring invalid --ptz-tracking-timeout-steps entry {token!r}"
                    )
            steps = tuple(steps)
            self._ptz = ReolinkPtz(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
                timeout_steps=steps,
                animal_mode=getattr(
                    self.args, "ptz_tracking_animal_mode", "link-person"
                ),
                move_max_speed=int(getattr(self.args, "ptz_move_max_speed", 18) or 18),
                zoom_speed_far=int(getattr(self.args, "ptz_zoom_speed_far", 14) or 14),
                zoom_speed_near=int(getattr(self.args, "ptz_zoom_speed_near", 8) or 8),
            )
        return self._ptz

    # Protect's reserved Home View preset slot (PTZ_PRESET_HOME_SLOT in its backend).
    PROTECT_HOME_SLOT = -1

    # Placeholder degree scale for cameras with no configured
    # travel/range: Protect's degree display only (recall always
    # acts on steps, never degrees).
    DEGREE_SCALE_FALLBACK = 0.1

    def _ptz_enabled(self) -> bool:
        return bool(getattr(self.args, "ptz", False) and self.args.reolink_ai_host)

    def _degree_scales(self) -> dict:
        """Degrees per motor step from this camera's configured
        travel/range (gear ratio); fallback placeholder when unset."""
        ranges = self._ptz_ranges()
        scales = {}
        for axis, attr in (
            ("pan", "ptz_pan_travel_deg"),
            ("tilt", "ptz_tilt_travel_deg"),
        ):
            travel = float(getattr(self.args, attr, 0.0) or 0.0)
            rng = ranges[axis]
            scales[axis] = (
                travel / (rng[1] - rng[0])
                if rng is not None and travel > 0
                else self.DEGREE_SCALE_FALLBACK
            )
        return scales

    async def ptz_position(self) -> Optional[dict]:
        # Protect creates its home preset at connect from this reply and
        # crashes ("reading 'pan'") without steps, so the reply shape never
        # changes. Steps are the camera's live motor readback
        # (GetPtzCurPos + GetZoomFocus); degrees are steps scaled by
        # this camera's configured gear ratios (recall acts on steps,
        # never degrees).
        # Any read failure degrades to the pre-fix fake origin
        # (with the zoom-only read still attempted, as before).
        if not self._ptz_enabled():
            return None
        # A position query marks a possible preset save: stamp the
        # fast-poll window (no fetch here — reply latency is sacred).
        try:
            self._note_position_query()
        except Exception as exc:  # noqa: BLE001
            self.logger.debug(f"Preset save prompt failed: {exc}")
        client = self._reolink_ptz_client()
        pos = None
        try:
            pos = await client.get_ptz_position()
        except Exception:  # noqa: BLE001 (camera rebooting/unreachable)
            pos = None
        if pos is not None:
            scales = self._degree_scales()
            return {
                "inDegree": True,
                "inSteps": True,
                "degrees": {
                    "pan": round(pos["ppos"] * scales["pan"]),
                    "tilt": round(pos["tpos"] * scales["tilt"]),
                    "zoom": 0,
                },
                "steps": {
                    "pan": pos["ppos"],
                    "tilt": pos["tpos"],
                    "zoom": pos["zoom_steps"],
                    "focus": pos["fpos"],
                },
            }
        origin = {"pan": 0, "tilt": 0, "zoom": 0}
        zoom = 0
        if int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0:
            try:
                zoom = await client.get_zoom_position() or 0
            except Exception:  # noqa: BLE001
                zoom = 0
        return {
            "inDegree": True,
            "inSteps": True,
            "degrees": dict(origin),
            "steps": {**origin, "zoom": zoom, "focus": 0},
        }

    @staticmethod
    def _parse_preset_map(raw) -> dict:
        """Parse ``--ptz-preset-map`` ("1:0,2:1"): {protectIdx: camId}.

        Camera ids must be 0-63 (this firmware's slot range); junk
        tokens are skipped and the first entry wins on a duplicate index.
        """
        out: dict = {}
        for token in str(raw or "").split(","):
            token = token.strip()
            if not token or ":" not in token:
                continue
            left, _, right = token.partition(":")
            try:
                idx = int(left.strip())
                cam_id = int(right.strip())
            except ValueError:
                continue
            if idx >= 0 and 0 <= cam_id <= 63 and idx not in out:
                out[idx] = cam_id
        return out

    def _preset_map(self) -> dict:
        return self._parse_preset_map(getattr(self.args, "ptz_preset_map", ""))

    def _preset_id_offset(self) -> int:
        try:
            offset = int(getattr(self.args, "ptz_preset_id_offset", 0) or 0)
        except (TypeError, ValueError):
            offset = 0
        return max(-64, min(64, offset))

    @staticmethod
    def _preset_int(value) -> Optional[int]:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def _valid_preset_coords(self, coords: Optional[dict]) -> bool:
        """Captured coords that are not the legacy fake origin.

        Slots saved before real position reporting carry pan/tilt 0/0
        (Protect stored the old fake origin) — those are never used to
        derive a camera preset; the owner re-saves the slot to heal it.
        A verified save-time record at genuine (0,0) is handled by the
        record path in recall, not by this check.
        """
        if not coords:
            return False
        pan, tilt = coords.get("pan"), coords.get("tilt")
        if pan is None or tilt is None:
            return False
        return bool(pan or tilt)

    @staticmethod
    def _parse_range(raw) -> Optional[tuple]:
        """Parse a "min,max" range flag; None when unset/invalid/inverted."""
        parts = str(raw or "").split(",")
        if len(parts) != 2:
            return None
        try:
            lo = int(parts[0].strip())
            hi = int(parts[1].strip())
        except ValueError:
            return None
        if hi <= lo:
            return None
        return (lo, hi)

    def _ptz_ranges(self) -> dict:
        """Operational step ranges for percentage records, from this
        camera's configured pan/tilt ranges and the advertised
        zoom-step range."""
        zoom_steps = int(getattr(self.args, "ptz_zoom_steps", 0) or 0)
        return {
            "pan": self._parse_range(getattr(self.args, "ptz_range_pan", "")),
            "tilt": self._parse_range(getattr(self.args, "ptz_range_tilt", "")),
            "zoom": (0, zoom_steps) if zoom_steps > 0 else None,
        }

    @staticmethod
    def _pct(value, rng) -> Optional[float]:
        """Percentage (2dp) of value within range; None without a range."""
        if value is None or rng is None:
            return None
        lo, hi = rng
        return round(100.0 * (value - lo) / (hi - lo), 2)

    def _camera_preset_id(self, index: int) -> Optional[int]:
        """Camera preset id for a Protect slot: explicit map wins, else
        index + offset, sanitised to the 0-63 slot range (single
        derivation site for capture and recall)."""
        preset_map = self._preset_map()
        if index in preset_map:
            return preset_map[index]
        cam_id = index + self._preset_id_offset()
        return cam_id if 0 <= cam_id <= 63 else None

    async def _alloc_camera_preset_id(self, slot, record=None) -> Optional[int]:
        """Camera preset id to capture into for a Protect slot.

        Explicit map wins. A record with a camera id reuses it (the
        record is the mapping source of truth — after a middle
        deletion renumbers later slots, migrated presets keep their
        ids). Otherwise the derived id, unless another record already
        references it, in which case the first available disabled,
        unreferenced slot (never clobber a live referenced preset).
        """
        preset_map = self._preset_map()
        if slot in preset_map:
            return preset_map[slot]
        if record is not None and record.get("camera_preset_id") is not None:
            return record["camera_preset_id"]
        derived = self._camera_preset_id(slot)
        if derived is None:
            return None
        referenced = set(preset_map.values())
        for other_slot, other in self._records().items():
            if other_slot != slot and other.get("camera_preset_id") is not None:
                referenced.add(other["camera_preset_id"])
        if derived not in referenced:
            return derived
        # Fallback allocation must also spare the Home preset slot.
        if not getattr(self.args, "ptz_home_guard", False):
            referenced.add(int(getattr(self.args, "ptz_home_preset", 0) or 0))
        client = self._reolink_ptz_client()
        try:
            entries = await client.preset_entries()
        except Exception:  # noqa: BLE001
            entries = None
        if not entries:
            return None  # cannot prove a free slot: refuse to clobber
        by_id = {e.get("id"): e for e in entries if isinstance(e, dict)}
        for candidate in range(64):
            if candidate in referenced or candidate == derived:
                continue
            entry = by_id.get(candidate)
            if entry is not None and entry.get("enable") != 1:
                return candidate
        return None

    def _preset_state_path(self) -> Optional[str]:
        explicit = str(getattr(self.args, "preset_state_file", "") or "").strip()
        if explicit:
            return explicit
        state_dir = os.environ.get("STATE_DIRECTORY", "").split(":")[0].strip()
        if state_dir:
            return os.path.join(state_dir, "preset-records.json")
        return None

    def _records(self) -> dict:
        """Durable preset records, lazy-loaded once from the state file."""
        records = self.__dict__.get("_preset_records")
        if records is not None:
            return records
        records = {}
        path = self._preset_state_path()
        if path:
            try:
                with open(path) as fh:
                    data = json.load(fh)
                for key, value in (data.get("records") or {}).items():
                    try:
                        slot = int(key)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(value, dict):
                        records[slot] = value
                if records:
                    self.logger.info(
                        f"Loaded {len(records)} durable preset record(s) from {path}"
                    )
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001 (corrupt state must not wedge PTZ)
                self.logger.warning(f"Could not load preset records from {path}: {exc}")
                records = {}
        self._preset_records = records
        return records

    def _save_preset_records(self) -> None:
        """Atomically persist preset records (best effort, logged)."""
        path = self._preset_state_path()
        if not path:
            return
        records = self.__dict__.get("_preset_records") or {}
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(
                    {"version": 1, "records": {str(k): v for k, v in records.items()}},
                    fh,
                )
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Could not save preset records to {path}: {exc}")

    def _make_record(self, slot, coords, camera_preset_id=None, captured_by=None):
        records = self._records()
        ranges = self._ptz_ranges()
        steps = {k: coords.get(k) for k in ("pan", "tilt", "zoom", "focus")}
        record = {
            "slot": slot,
            "name": coords.get("name") or f"Preset {slot + 1}",
            "steps": steps,
            "pct": {
                axis: self._pct(steps.get(axis), ranges.get(axis))
                for axis in ("pan", "tilt", "zoom")
            },
            "range_snapshot": {
                axis: (list(ranges[axis]) if ranges.get(axis) else None)
                for axis in ("pan", "tilt", "zoom")
            },
            "camera_preset_id": camera_preset_id,
            "captured_by": captured_by,
        }
        records[slot] = record
        self._save_preset_records()
        return record

    @staticmethod
    def _record_matches(record, coords) -> bool:
        steps = record.get("steps") or {}
        return all(
            steps.get(k) == coords.get(k) for k in ("pan", "tilt", "zoom", "focus")
        )

    async def _clear_verified_preset(self, slot, record, reason) -> None:
        """Drop a slot's verified marking after a skip/mismatch.

        The bridge-captured camera preset is deleted (it holds a stale
        view); a preset that may have been made manually in the
        Reolink app (captured_by None) is never deleted.
        """
        cam_id = record.get("camera_preset_id")
        if cam_id is None:
            return
        record["camera_preset_id"] = None
        self.logger.warning(
            f"Clearing verified camera preset {cam_id} for Protect preset "
            f"{slot}: {reason}"
        )
        if record.get("captured_by"):
            record["captured_by"] = None
            try:
                await self._reolink_ptz_client().delete_preset(cam_id)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(
                    f"Deleting stale camera preset {cam_id} failed: {exc}"
                )
        self._save_preset_records()

    async def _capture_home_guard(self, expected) -> None:
        """Capture current position as the camera guard point (Home sync).

        Deduped: a success <10 s ago wins. Equality-gated: with an
        expected (pan, tilt), the camera must still be there — a
        jogged-away camera must never become the guard point.
        """
        try:
            last = getattr(self, "_home_guard_captured_at", None)
            if last is not None and time.monotonic() - last < 10:
                self.logger.debug("Home guard capture skipped: recent success")
                return
            client = self._reolink_ptz_client()
            if expected is not None:
                try:
                    pos = await client.get_ptz_position()
                except Exception:  # noqa: BLE001 (camera rebooting)
                    pos = None
                if pos is None:
                    self.logger.warning(
                        "Home guard capture skipped: position read failed"
                    )
                    return
                here = (pos.get("ppos"), pos.get("tpos"))
                if here != expected:
                    self.logger.info(
                        f"Home guard capture skipped: camera at {here}, "
                        f"Home saved at {expected}"
                    )
                    return
            if await client.capture_guard():
                self._home_guard_captured_at = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Home guard capture failed: {exc}")

    def _log_pct_mapping(self, slot, record) -> None:
        if not record:
            return
        pct = record.get("pct") or {}
        if all(v is None for v in pct.values()):
            return
        ranges = self._ptz_ranges()
        target = {}
        for axis in ("pan", "tilt", "zoom"):
            if pct.get(axis) is not None and ranges.get(axis):
                lo, hi = ranges[axis]
                target[axis] = round(lo + pct[axis] / 100.0 * (hi - lo))
        snapshot = record.get("range_snapshot") or {}
        drift = any(
            ranges.get(axis) is not None
            and snapshot.get(axis) is not None
            and list(ranges[axis]) != list(snapshot[axis])
            for axis in ("pan", "tilt", "zoom")
        )
        if drift:
            self.logger.warning(
                f"Protect preset {slot} range drift: saved ranges {snapshot}, "
                f"current {ranges}; pct target {target} vs saved "
                f"{record.get('steps')} (best-effort camera preset recall)"
            )
        elif target:
            self.logger.info(
                f"Protect preset {slot} pct target {target} vs saved "
                f"{record.get('steps')}"
            )

    async def ptz_preset(self, payload: dict) -> None:
        if not self._ptz_enabled():
            return
        try:
            await self._ptz_preset_inner(payload)
        except Exception as exc:  # noqa: BLE001 (never stall Protect's loop)
            self.logger.warning("PTZ preset handling failed: %s", exc)

    async def _ptz_preset_inner(self, payload: dict) -> None:
        action = str(payload.get("action", "")).lower()
        item = payload.get("item") or (payload.get("items") or [{}])[0] or {}
        index = payload.get("index", item.get("index"))
        if action == "config":
            await self._preset_config(payload.get("items") or [item])
            return
        if action == "set" and index == self.PROTECT_HOME_SLOT:
            # Protect saved Home at the camera's current view: sync it
            # into the camera guard point (background task — the
            # verification drive must not stall the message loop).
            pan = self._preset_int(item.get("pan"))
            tilt = self._preset_int(item.get("tilt"))
            expected = (pan, tilt) if pan is not None and tilt is not None else None
            prev = getattr(self, "_home_capture_task", None)
            if prev is not None and not prev.done():
                prev.cancel()
            self._home_capture_task = asyncio.create_task(
                self._capture_home_guard(expected)
            )
            return
        is_home_go = (action == "go" and index == self.PROTECT_HOME_SLOT) or (
            payload.get("function") == "Home" and action != "set"
        )
        client = self._reolink_ptz_client()
        if is_home_go:
            if getattr(self.args, "ptz_home_guard", False):
                await client.goto_guard()
            else:
                await client.goto_preset(getattr(self.args, "ptz_home_preset", 0))
            return
        if action != "go":
            return  # "set" and friends: acknowledged by the dispatcher, never moves
        # Preset recall (spec R4 precedence): explicit map > verified
        # record > derived-id verified by readback. Anything else is a
        # logged no-op — never ToPos an unverified slot.
        if not isinstance(index, int) or isinstance(index, bool):
            self.logger.info(
                f"Ignoring goto of Protect preset {index}: no captured camera preset"
            )
            return
        coords_by_index = getattr(self, "_preset_coords", {})
        records = self._records()
        coords = coords_by_index.get(index)
        record = records.get(index)
        preset_map = self._preset_map()
        cam_id = None
        if index in preset_map:
            cam_id = preset_map[index]
        elif (
            record is not None
            and record.get("camera_preset_id") is not None
            and (coords is None or self._record_matches(record, coords))
        ):
            cam_id = record["camera_preset_id"]
        elif self._valid_preset_coords(coords) and (
            record is None or self._record_matches(record, coords)
        ):
            derived = self._camera_preset_id(index)
            # A derived id another slot's record now owns (renumbering
            # allocated around it) must never be borrowed for recall.
            other_refs = {
                r.get("camera_preset_id")
                for s, r in records.items()
                if s != index and r.get("camera_preset_id") is not None
            }
            if derived is not None and derived not in other_refs:
                cam_id = derived
        if cam_id is None:
            self.logger.info(
                f"Ignoring goto of Protect preset {index}: no captured camera preset"
            )
            return
        entry = None
        if hasattr(client, "preset_entry"):
            try:
                entry = await client.preset_entry(cam_id)
            except Exception:  # noqa: BLE001
                entry = None
        if entry is not None:
            enabled = entry.get("enable") == 1
        else:
            try:
                enabled = await client.preset_enabled(cam_id)
            except Exception:  # noqa: BLE001
                enabled = False
        if not enabled:
            self.logger.info(
                f"Ignoring goto of Protect preset {index}: camera preset "
                f"{cam_id} is not enabled"
            )
            return
        self._log_pct_mapping(index, record)
        went = await client.goto_preset(cam_id)
        if record is None and coords:
            self._make_record(index, coords, camera_preset_id=cam_id)
        elif record is not None and record.get("camera_preset_id") is None:
            record["camera_preset_id"] = cam_id
            self._save_preset_records()
        record = records.get(index) or record
        target_name = self._cached_preset_name(index) or (
            record.get("name") if record else None
        )
        if (
            went
            and entry is not None
            and target_name
            and entry.get("name") != str(target_name)[:31]
        ):
            # The camera is travelling to this preset anyway; sync a
            # stale camera-side name once it lands there.
            prev = getattr(self, "_preset_name_sync_task", None)
            if prev is not None and not prev.done():
                prev.cancel()
            self._preset_name_sync_task = asyncio.create_task(
                self._sync_preset_name_after_recall(index, cam_id)
            )

    async def _preset_config(self, items) -> None:
        coords_by_index = self.__dict__.setdefault("_preset_coords", {})
        records = self._records()
        pending = []
        for entry in items or []:
            if not isinstance(entry, dict):
                continue
            idx = self._preset_int(entry.get("index"))
            if idx is None:
                continue
            coords = {
                "pan": self._preset_int(entry.get("pan")),
                "tilt": self._preset_int(entry.get("tilt")),
                "zoom": self._preset_int(entry.get("zoom")) or 0,
                "focus": self._preset_int(entry.get("focus")) or 0,
                "name": str(entry.get("name") or ""),
            }
            coords_by_index[idx] = coords
            if idx < 0:
                continue
            record = records.get(idx)
            if (
                record is not None
                and record.get("camera_preset_id") is not None
                and not self._record_matches(record, coords)
            ):
                await self._clear_verified_preset(
                    idx, record, "Protect coords changed since capture"
                )
            if record is None:
                if self._valid_preset_coords(coords):
                    record = self._make_record(idx, coords)
            elif record.get("camera_preset_id") is None and not self._record_matches(
                record, coords
            ):
                if self._valid_preset_coords(coords):
                    record = self._make_record(idx, coords)
                elif coords.get("name"):
                    record["name"] = coords["name"]
            elif coords.get("name"):
                record["name"] = coords["name"]
            if self._valid_preset_coords(coords):
                pending.append((idx, coords))
        if not pending:
            self._save_preset_records()
            return
        # Fallback capture (equality-gated, cannot capture a wrong
        # view): if the camera is already at the config coords, store
        # them as a camera preset so recall is an exact ToPos. The
        # primary capture path is the save-time poll detector.
        try:
            pos = await self._reolink_ptz_client().get_ptz_position()
        except Exception:  # noqa: BLE001 (camera rebooting/unreachable)
            pos = None
        if pos is None:
            self._save_preset_records()
            return
        zoom_advertised = int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0
        for idx, coords in pending:
            record = records.get(idx)
            if record is not None and record.get("camera_preset_id") is not None:
                continue
            if pos.get("ppos") != coords["pan"] or pos.get("tpos") != coords["tilt"]:
                continue
            if zoom_advertised and pos.get("zoom_steps") != coords["zoom"]:
                continue
            cam_id = await self._alloc_camera_preset_id(idx, record)
            if cam_id is None:
                continue
            try:
                captured = await self._reolink_ptz_client().set_preset_from_current(
                    cam_id, coords["name"] or f"Preset {idx + 1}"
                )
            except Exception:  # noqa: BLE001
                captured = False
            if captured:
                if record is None:
                    self._make_record(
                        idx, coords, camera_preset_id=cam_id, captured_by="config"
                    )
                else:
                    record["camera_preset_id"] = cam_id
                    record["captured_by"] = "config"
                self.logger.info(
                    f"Captured camera preset {cam_id} for Protect preset {idx}"
                    f" at current view ({coords['pan']}, {coords['tilt']})"
                )
        self._save_preset_records()

    async def ptz_auto_track_settings(self, payload: dict):
        # Protect's per-class PTZ auto-tracking toggle maps onto the
        # Reolink camera's own aiTrack (the camera tracks on-device);
        # Protect sends the desired classes (possibly nested) and an
        # empty/absent selection means tracking off.
        self.logger.info(f"PTZ auto-track settings: {json.dumps(payload)}")
        if not self._ptz_enabled():
            return

        def find(x, key):
            if isinstance(x, dict):
                if key in x:
                    return x[key]
                for v in x.values():
                    found = find(v, key)
                    if found is not None:
                        return found
            elif isinstance(x, list):
                for v in x:
                    found = find(v, key)
                    if found is not None:
                        return found
            return None

        aliases = {"people": "person", "dog_cat": "animal", "dog": "animal"}
        found = find(payload, "autoTrackingObjectTypes")
        if isinstance(found, list):
            classes = {aliases.get(str(t), str(t)) for t in found}
            enabled = bool(classes)
        else:
            enabled = None
            classes = None
            for key in ("enabled", "enable", "isEnabled", "autoTrack"):
                value = find(payload, key)
                if isinstance(value, bool):
                    enabled = value
                    break
        timeout = find(payload, "trackTimeoutSec")
        if not (isinstance(timeout, int) and not isinstance(timeout, bool)):
            timeout = None
        # Protect's Auto Return Home toggle rides this same message as a
        # bare bool (verified live); its interval (10-60 s slider) is
        # never pushed and is merge-fetched below like the timeout.
        back = find(payload, "backToPresetPosition")
        if not isinstance(back, bool):
            back = None
        client = self._reolink_ptz_client()
        self._start_state_sync()
        if classes is None and enabled is None and timeout is None and back is None:
            # Protect's defaults pull: empty payload asks for the
            # camera's current timeout; answering it syncs Protect's DB
            # (including Reolink-side Object Stops changes) at connect.
            try:
                cfg = await client.get_ai_cfg() or {}
            except Exception:  # noqa: BLE001 (camera rebooting/unreachable)
                cfg = {}
            current = cfg.get("aiStopBackTime")
            if isinstance(current, int):
                self._autotrack_known_timeout = current
                return {"trackTimeoutSec": current}
            self.logger.info("Ignoring PTZ auto-track settings: unknown shape")
            return None
        # Partial pushes are the norm: Protect sends classes and timeout
        # on separate messages. Fill whichever field this message lacks
        # from Protect's stored camera state (payload wins where present,
        # since the DB commits around the push), then apply the merged
        # final state to the camera in one go. Protect-wins at connect
        # like native cameras: the first push after a restart applies
        # Protect's stored settings instead of preserving the camera's.
        fetched_classes = fetched_timeout = fetched_interval = None
        # Fetch only fields never APPLIED from Protect yet this run:
        # after the first merged apply every later push carries what it
        # changes, and re-fetching per slider tick would storm Protect
        # logins. Gating on applied (not known) matters: known_timeout
        # may hold the camera-derived value from the {} defaults pull,
        # which must not suppress applying Protect's stored timeout.
        need_classes = (
            classes is None
            and enabled is None
            and getattr(self, "_autotrack_applied", None) is None
        )
        need_timeout = (
            timeout is None
            and getattr(self, "_autotrack_applied_timeout", None) is None
        )
        # Fetch the interval on every back-bearing push: Protect re-pushes
        # the bool when the slider moves but never sends the interval, so
        # gating on "never applied" would latch the first interval forever.
        need_guard = back is not None
        if need_classes or need_timeout or need_guard:
            try:
                # Bounded: this runs on the websocket message loop, so a
                # hung Protect API must not stall all other messages.
                fetched = await asyncio.wait_for(
                    self._fetch_protect_camera(), timeout=3
                )
            except Exception:  # noqa: BLE001 (timeout/unreachable: payload-only)
                fetched = None
            settings = (fetched or {}).get("smartDetectSettings") or {}
            fetched_classes = settings.get("autoTrackingObjectTypes")
            if isinstance(fetched_classes, list):
                fetched_classes = {aliases.get(str(t), str(t)) for t in fetched_classes}
            else:
                fetched_classes = None
            fetched_timeout = settings.get("autoTrackingTimeoutSec")
            if not (
                isinstance(fetched_timeout, int)
                and not isinstance(fetched_timeout, bool)
            ):
                fetched_timeout = None
            guard_ms = ((fetched or {}).get("ptz") or {}).get(
                "returnHomeAfterInactivityMs"
            )
            if isinstance(guard_ms, int) and not isinstance(guard_ms, bool):
                fetched_interval = guard_ms // 1000
        if classes is None and enabled is None:
            classes = fetched_classes
            enabled = bool(classes) if classes is not None else None
        if timeout is None:
            timeout = fetched_timeout
        if classes is not None:
            applied = (bool(classes), frozenset(classes))
            if getattr(self, "_autotrack_applied", None) != applied:
                # Animal handling is per-camera config on the client
                # (--ptz-tracking-animal-mode; default links it to Person).
                if await client.set_auto_track(bool(classes), classes):
                    self._autotrack_applied = applied
                    self._autotrack_known_classes = frozenset(classes)
                    # Our own apply (incl. animal-link side effects) is
                    # not a Reolink-side change; re-seed the poll's
                    # animal-change log baseline silently.
                    self._autotrack_logged_full = None
        elif enabled is not None:
            await client.set_auto_track(enabled, None)
        if timeout is not None:
            snapped = client.snap_timeout(timeout)
            if getattr(self, "_autotrack_applied_timeout", None) != snapped:
                if await client.set_auto_track_timeout(timeout):
                    self._autotrack_applied_timeout = snapped
                    self._autotrack_known_timeout = snapped
        if back is not None:
            # Interval None means "keep the camera's" (fetch unavailable or
            # Protect currently stores no interval); the poll reconciles
            # the concrete camera value from there. When this push did not
            # fetch (already applied once), reuse the known interval so a
            # repeated bool push is not mistaken for a change.
            interval = fetched_interval
            if interval is None:
                known_guard = getattr(self, "_guard_return_known", None)
                if known_guard is not None:
                    interval = known_guard[1]
            desired = (back, interval)
            if (
                getattr(self, "_guard_return_known", None) != desired
                or getattr(self, "_guard_return_applied", None) != desired
            ):
                # Known before apply: a failed write leaves
                # applied != known so the poll retries the same state.
                self._guard_return_known = desired
                if await client.set_guard_return(back, interval):
                    self._guard_return_applied = desired
            else:
                self._guard_return_known = desired
        return None

    def _start_state_sync(self) -> None:
        task = getattr(self, "_sync_task", None)
        if task is None or task.done():
            self._sync_task = asyncio.create_task(self._state_sync_loop())

    async def _state_sync_loop(self) -> None:
        await asyncio.sleep(10)
        while True:
            try:
                await self._sync_state_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"State sync failed: {exc}")
            await asyncio.sleep(60)

    async def _sync_state_once(self) -> None:
        # Camera-wins while connected: Reolink-side changes (app/web UI)
        # are derived from GetAiCfg and patched back into Protect's DB
        # (person/vehicle + timeout; Animal has no Protect toggle, so
        # animal-only divergence is logged, never patched). At connect
        # the direction reverses: Protect's stored state is applied to
        # the camera by the push handlers (Protect-wins, like native).
        await self._sync_autotrack_once()
        await self._sync_whiteled_once()
        await self._sync_isp_once()
        await self._sync_guard_once()
        if self._ptz_enabled():
            await self._poll_preset_changes("slow")
        if int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0:
            await self._sync_zoom_status()

    async def _sync_autotrack_once(self) -> None:
        # Gated on PTZ: non-PTZ cameras must not
        # spend a CGI session on GetAiCfg every minute, and a failure
        # here must not abort the other families' sections.
        if not self._ptz_enabled():
            return
        try:
            client = self._reolink_ptz_client()
            # Recovery: if a connect-time apply failed (camera session cap,
            # camera rebooting, ...), retry it here until it lands once —
            # Protect does not re-push unchanged settings on its own.
            known_classes0 = getattr(self, "_autotrack_known_classes", None)
            if (
                known_classes0 is not None
                and getattr(self, "_autotrack_applied", None) is None
            ):
                if await client.set_auto_track(
                    bool(known_classes0), set(known_classes0)
                ):
                    self._autotrack_applied = (
                        bool(known_classes0),
                        frozenset(known_classes0),
                    )
                    self._autotrack_logged_full = None
            known_timeout0 = getattr(self, "_autotrack_known_timeout", None)
            if (
                known_timeout0 is not None
                and getattr(self, "_autotrack_applied_timeout", None) is None
            ):
                if await client.set_auto_track_timeout(known_timeout0):
                    self._autotrack_applied_timeout = client.snap_timeout(
                        known_timeout0
                    )
            cfg = await client.get_ai_cfg() or {}
            if cfg:
                flag = cfg.get("bSmartTrack", cfg.get("aiTrack"))
                track_type = cfg.get("trackType") or {}
                derived_full = (
                    {
                        name
                        for bit, name in (
                            ("people", "person"),
                            ("vehicle", "vehicle"),
                            ("dog_cat", "animal"),
                        )
                        if track_type.get(bit) == 1
                    }
                    if flag == 1
                    else set()
                )
                # Protect only manages person/vehicle tracking classes.
                derived = derived_full & {"person", "vehicle"}
                timeout = cfg.get("aiStopBackTime")
                if not isinstance(timeout, int) or isinstance(timeout, bool):
                    timeout = None
                known_classes = getattr(self, "_autotrack_known_classes", None)
                known_timeout = getattr(self, "_autotrack_known_timeout", None)
                if known_timeout is None and timeout is not None:
                    self._autotrack_known_timeout = known_timeout = timeout
                # Classes are "known" only once a Protect push established
                # them; never adopt the camera's classes as known (that
                # would hide Reolink-side changes made while the bridge was
                # down and block their patch-back).
                classes_diverged = (
                    known_classes is not None and frozenset(derived) != known_classes
                )
                timeout_diverged = (
                    timeout is not None
                    and known_timeout is not None
                    and timeout != known_timeout
                )
                if classes_diverged or timeout_diverged:
                    if getattr(self.args, "protect_ring_user", None) and getattr(
                        self.args, "protect_ring_password", None
                    ):
                        if await self._patch_protect_tracking(derived, timeout):
                            self._autotrack_known_classes = frozenset(derived)
                            self._autotrack_applied = (
                                bool(derived),
                                frozenset(derived),
                            )
                            if timeout is not None:
                                self._autotrack_known_timeout = timeout
                                self._autotrack_applied_timeout = timeout
                    else:
                        state = (frozenset(derived), timeout)
                        if getattr(self, "_autotrack_logged_state", None) != state:
                            self._autotrack_logged_state = state
                            self.logger.info(
                                "Camera auto-track state differs from Protect "
                                f"(camera classes={sorted(derived)} timeout={timeout}, "
                                "Protect classes=%s timeout=%s); no Protect "
                                "credentials configured to patch it back",
                                sorted(known_classes or []),
                                known_timeout,
                            )
                full_state = frozenset(derived_full)
                # Only an animal-only change (person/vehicle still matching
                # Protect's known state) is a Reolink-side change; PV changes
                # we applied from Protect pushes must not log as external.
                if frozenset(derived) == known_classes and getattr(
                    self, "_autotrack_logged_full", None
                ) not in (None, full_state):
                    self.logger.info(
                        "Camera auto-track classes changed Reolink-side: %s "
                        "(animal is Reolink-only; Protect manages person/vehicle)",
                        sorted(derived_full),
                    )
                self._autotrack_logged_full = full_state
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Auto-track state sync failed: {exc}")

    async def _sync_whiteled_once(self) -> None:
        # CNV: camera-wins patch-back of the WhiteLed mode; smart-class
        # divergence has no Protect equivalent and is only logged.
        if not (getattr(self.args, "spotlight", False) and self.args.reolink_ai_host):
            return
        try:
            light = self._spotlight_client()
            known = getattr(self, "_cnv_known", None)
            if known is not None and getattr(self, "_cnv_applied", None) != known:
                if await light.set_auto_mode(known):
                    self._cnv_applied = known
                    if known:
                        self._cnv_logged_classes = (1, 1, 1)
            led = await light.get_whiteled()
            if not led:
                return
            classes = led.get("wlAiDetectType") or {}
            class_state = (
                classes.get("people"),
                classes.get("vehicle"),
                classes.get("dog_cat"),
            )
            if (
                getattr(self, "_cnv_logged_classes", None) != class_state
                and getattr(self, "_cnv_logged_classes", None) is not None
            ):
                self.logger.info(
                    "Camera spotlight smart classes changed Reolink-side: %s "
                    "(Protect's Color Night Vision only forces them on)",
                    class_state,
                )
            self._cnv_logged_classes = class_state
            derived = bool(led.get("mode"))
            if known is None or derived == known:
                return
            if self._protect_creds_configured():
                if await self._patch_protect_camera(
                    {"ispSettings": {"isColorNightVisionEnabled": derived}}
                ):
                    self._cnv_known = derived
                    self._cnv_applied = derived
            elif getattr(self, "_cnv_logged_state", None) != derived:
                self._cnv_logged_state = derived
                self.logger.info(
                    "Camera spotlight mode differs from Protect "
                    f"(camera CNV={derived}, known={known}); no Protect "
                    "credentials configured to patch it back"
                )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Spotlight state sync failed: {exc}")

    async def _sync_isp_once(self) -> None:
        # Flicker + OSD: retry unapplied Protect state, then camera-wins
        # patch-back of Reolink-side changes.
        if not (getattr(self.args, "reolink_isp", False) and self.args.reolink_ai_host):
            return
        try:
            client = self._reolink_client()
            known_flicker = getattr(self, "_flicker_known", None)
            if (
                known_flicker is not None
                and getattr(self, "_flicker_applied", None) != known_flicker
            ):
                await client.apply({"aeMode": known_flicker})
                if client._applied.get("aeMode") == known_flicker:
                    self._flicker_applied = known_flicker
            raw_flicker = await client.get_anti_flicker()
            if raw_flicker:
                derived_flicker = flicker_to_ae_mode(raw_flicker)
                if derived_flicker is None:
                    if getattr(self, "_flicker_logged_raw", None) != raw_flicker:
                        self._flicker_logged_raw = raw_flicker
                        self.logger.info(
                            "Camera anti-flicker %r has no Protect equivalent; "
                            "not patching it back",
                            raw_flicker,
                        )
                elif known_flicker is not None and derived_flicker != known_flicker:
                    if self._protect_creds_configured():
                        if await self._patch_protect_camera(
                            {"ispSettings": {"aeMode": derived_flicker}}
                        ):
                            self._flicker_known = derived_flicker
                            self._flicker_applied = derived_flicker
                            # Keep the client's change-detection cache in
                            # step so a later apply() doesn't rewrite it.
                            client._applied["aeMode"] = derived_flicker
                    elif (
                        getattr(self, "_flicker_logged_state", None) != derived_flicker
                    ):
                        self._flicker_logged_state = derived_flicker
                        self.logger.info(
                            "Camera anti-flicker differs from Protect "
                            f"(camera aeMode={derived_flicker}, known={known_flicker}); "
                            "no Protect credentials configured to patch it back"
                        )
            known_osd = getattr(self, "_osd_known", None)
            if (
                known_osd is not None
                and getattr(self, "_osd_applied", None) != known_osd
            ):
                payload = {
                    "_1": {
                        "tag": self.args.name if known_osd.get("isNameEnabled") else "",
                        "enableDate": 1 if known_osd.get("isDateEnabled") else 0,
                        "enableLogo": 1 if known_osd.get("isLogoEnabled") else 0,
                    },
                    "overlayLocation": known_osd.get("overlayLocation", "topLeft"),
                }
                await self._apply_osd(payload)
                known_osd = getattr(self, "_osd_known", None)
            osd = await client.get_osd()
            if osd and known_osd is not None:
                derived_osd = osd_to_protect(osd)
                same = derived_osd == known_osd or (
                    "overlayLocation" not in derived_osd
                    and {k: v for k, v in known_osd.items() if k != "overlayLocation"}
                    == derived_osd
                )
                if (
                    same
                    and "overlayLocation" not in derived_osd
                    and known_osd.get("overlayLocation")
                ):
                    # Enables agree but the camera position is a center
                    # Protect cannot represent: log once, keep Protect's.
                    if getattr(self, "_osd_logged_center", None) != derived_osd:
                        self._osd_logged_center = derived_osd
                        self.logger.info(
                            "Camera OSD position has no Protect equivalent "
                            f"(camera={derived_osd}, known={known_osd}); "
                            "keeping Protect's overlay location"
                        )
                if not same:
                    if self._protect_creds_configured():
                        if await self._patch_protect_camera(
                            {"osdSettings": derived_osd}
                        ):
                            self._osd_known = derived_osd
                            self._osd_applied = derived_osd
                    elif getattr(self, "_osd_logged_state", None) != derived_osd:
                        self._osd_logged_state = derived_osd
                        self.logger.info(
                            "Camera OSD differs from Protect "
                            f"(camera={derived_osd}, known={known_osd}); "
                            "no Protect credentials configured to patch it back"
                        )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"ISP state sync failed: {exc}")

    async def _sync_guard_once(self) -> None:
        # Auto-return: retry unapplied Protect state, then camera-wins
        # patch-back (intervals over Protect's 60 s slider max are only
        # logged — Protect cannot represent them).
        if not self._ptz_enabled():
            return
        try:
            client = self._reolink_ptz_client()
            known = getattr(self, "_guard_return_known", None)
            if (
                known is not None
                and getattr(self, "_guard_return_applied", None) != known
            ):
                if await client.set_guard_return(known[0], known[1]):
                    self._guard_return_applied = known
            current = await client.get_guard_return()
            if current is None or known is None:
                return
            if known[1] is None and current[0] == known[0]:
                # Bool applied while the API was unreachable; the interval
                # was never learned. Apply Protect's stored interval to
                # the camera once readable — never the reverse (Protect's
                # slider is the standing user choice here).
                fetched = await self._fetch_protect_camera()
                db_ms = ((fetched or {}).get("ptz") or {}).get(
                    "returnHomeAfterInactivityMs"
                )
                if isinstance(db_ms, int) and not isinstance(db_ms, bool):
                    db_s = db_ms // 1000
                    if db_s != current[1]:
                        if await client.set_guard_return(current[0], db_s):
                            reconciled = (current[0], db_s)
                            self._guard_return_known = reconciled
                            self._guard_return_applied = reconciled
                    else:
                        self._guard_return_known = current
                        self._guard_return_applied = current
                return
            mismatch = (
                current[0] != known[0] or known[1] is None or current[1] != known[1]
            )
            if not mismatch:
                return
            if not current[0]:
                patch_ms = None
            elif current[1] <= 60:
                patch_ms = current[1] * 1000
            else:
                if getattr(self, "_guard_logged_state", None) != current:
                    self._guard_logged_state = current
                    self.logger.info(
                        "Camera auto-return interval %ss exceeds Protect's "
                        "60s slider; not patching it back (known=%s)",
                        current[1],
                        known,
                    )
                return
            if self._protect_creds_configured():
                if await self._patch_protect_camera(
                    {"ptz": {"returnHomeAfterInactivityMs": patch_ms}}
                ):
                    self._guard_return_known = current
                    self._guard_return_applied = current
            elif getattr(self, "_guard_logged_state", None) != current:
                self._guard_logged_state = current
                self.logger.info(
                    "Camera auto-return differs from Protect "
                    f"(camera={current}, known={known}); no Protect "
                    "credentials configured to patch it back"
                )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Guard return state sync failed: {exc}")

    async def _protect_cam_id(self, session, headers) -> Optional[str]:
        """Resolve (and cache) this camera's Protect id by MAC."""
        # NOTE: the cache attribute must not share the method's name —
        # self._protect_cam_id as an attribute would shadow this method
        # (and getattr would return the bound method as a truthy "id").
        cam_id = getattr(self, "_protect_cam_id_cached", None)
        if cam_id:
            return cam_id
        if time.monotonic() < getattr(self, "_protect_cam_id_missing_until", 0):
            # The bridge's Protect user cannot see this camera (e.g. a
            # user scoped to another camera): don't re-list and re-warn
            # on every poll/fetch; retry after the cooldown below.
            return None
        base = f"https://{self.args.host}"
        mac = self.args.mac.replace(":", "").upper()
        async with session.get(
            f"{base}/proxy/protect/api/cameras",
            headers=headers,
            ssl=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            cams = await resp.json(content_type=None)
        cam = next(
            (c for c in cams if str(c.get("mac", "")).replace(":", "").upper() == mac),
            None,
        )
        if not cam:
            self._protect_cam_id_missing_until = time.monotonic() + 600
            self.logger.warning(
                f"Camera {mac} not found in Protect for the bridge user; "
                "grant that user access to this camera to enable "
                "Protect-API state sync (retried in 10 min)"
            )
            return None
        self._protect_cam_id_cached = cam["id"]
        return cam["id"]

    def _protect_creds_configured(self) -> bool:
        return bool(
            getattr(self.args, "protect_ring_user", None)
            and getattr(self.args, "protect_ring_password", None)
        )

    def _preset_fast_window_s(self) -> float:
        try:
            window = float(getattr(self.args, "ptz_preset_fast_window_s", 20.0))
        except (TypeError, ValueError):
            return 20.0
        if window != window or window in (float("inf"), float("-inf")):
            return 20.0
        return max(0.0, min(300.0, window))

    def _note_position_query(self) -> None:
        """Stamp the fast-poll window (Protect save prompt). No fetch
        here: the position reply must never wait on Protect's API."""
        if not self._ptz_enabled():
            return
        self._preset_fast_until = time.monotonic() + self._preset_fast_window_s()
        task = getattr(self, "_preset_poll_task", None)
        if task is None or task.done():
            self._preset_poll_task = asyncio.create_task(self._preset_fast_poll_loop())

    async def _preset_fast_poll_loop(self) -> None:
        try:
            while time.monotonic() < getattr(self, "_preset_fast_until", 0.0):
                await self._poll_preset_changes("fast")
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Preset fast poll failed: {exc}")

    async def _close_preset_poll(self) -> None:
        sync_task = getattr(self, "_preset_name_sync_task", None)
        if sync_task is not None and not sync_task.done():
            sync_task.cancel()
            await asyncio.gather(sync_task, return_exceptions=True)
        self._preset_name_sync_task = None
        task = getattr(self, "_preset_poll_task", None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._preset_poll_task = None
        session = getattr(self, "_preset_session", None)
        self._preset_session = None
        self._preset_csrf = None
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    async def _preset_api_session(self):
        session = getattr(self, "_preset_session", None)
        if session is not None and not session.closed:
            return session, getattr(self, "_preset_csrf", None)
        jar = aiohttp.CookieJar(unsafe=True)
        session = aiohttp.ClientSession(cookie_jar=jar)
        try:
            csrf = await self._protect_login(session)
        except Exception:
            await session.close()
            raise
        self._preset_session = session
        self._preset_csrf = csrf
        return session, csrf

    async def _preset_drop_session(self) -> None:
        session = getattr(self, "_preset_session", None)
        self._preset_session = None
        self._preset_csrf = None
        if session is not None:
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    def _norm_preset_entry(self, entry, allow_negative_slot=False):
        if not isinstance(entry, dict):
            return None
        slot = self._preset_int(entry.get("slot"))
        if slot is None or (slot < 0 and not allow_negative_slot):
            return None
        ptz = entry.get("ptz")
        if not isinstance(ptz, dict):
            return None
        values = {
            k: self._preset_int(ptz.get(k)) for k in ("pan", "tilt", "zoom", "focus")
        }
        if any(v is None for v in values.values()):
            return None
        eid = entry.get("id")
        return {
            "id": str(eid) if eid else None,
            "slot": slot,
            "name": str(entry.get("name") or f"Preset {slot + 1}"),
            **values,
        }

    def _warn_preset_fetch(self, msg) -> None:
        """WARNING once per 60 s window for non-backoff fetch failures."""
        if time.monotonic() < getattr(self, "_preset_api_warn_until", 0.0):
            return
        self._preset_api_warn_until = time.monotonic() + 60
        self.logger.warning(msg)

    async def _fetch_protect_presets(self):
        """(presets, homeview) from Protect's API, or None.

        Persistent logged-in session (re-login once on 401). Failure
        classification: login failure and preset-list 403/404 set the
        600 s backoff; network errors and other statuses return None
        WITHOUT backoff (Protect restart must not blind the detector
        for 10 min); home-endpoint failure of any kind degrades to
        (list, None). Never raises.
        """
        if not self._protect_creds_configured():
            return None
        if time.monotonic() < getattr(self, "_preset_api_backoff_until", 0.0):
            return None
        if time.monotonic() < getattr(self, "_protect_cam_id_missing_until", 0):
            return None
        base = f"https://{self.args.host}"
        for attempt in (0, 1):
            # Stage 1: session + login (failure here backs off).
            try:
                session, csrf = await self._preset_api_session()
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    continue
                self.logger.warning(f"Protect preset login failed: {exc}")
                self._preset_api_backoff_until = time.monotonic() + 600
                return None
            headers = {"Origin": base, "Referer": base + "/"}
            if csrf:
                headers["X-CSRF-Token"] = csrf
            try:
                cam_id = await self._protect_cam_id(session, headers)
                if not cam_id:
                    return None
                # Stage 2: preset list (403/404 backs off; a 401 gets
                # one relogin retry; other failures do not back off).
                async with session.get(
                    f"{base}/proxy/protect/api/cameras/{cam_id}/ptz/preset",
                    headers=headers,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 401 and attempt == 0:
                        await self._preset_drop_session()
                        continue
                    if resp.status != 200:
                        if resp.status in (403, 404):
                            self.logger.warning(
                                f"Fetching Protect presets failed: HTTP {resp.status} (backing off)"
                            )
                            self._preset_api_backoff_until = time.monotonic() + 600
                        else:
                            self._warn_preset_fetch(
                                f"Fetching Protect presets failed: HTTP {resp.status}"
                            )
                        await resp.text()
                        return None
                    raw_presets = await resp.json(content_type=None)
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    await self._preset_drop_session()
                    continue
                self._warn_preset_fetch(f"Fetching Protect presets failed: {exc}")
                return None
            # Stage 3: home view (any failure → (list, None)).
            home = None
            try:
                async with session.get(
                    f"{base}/proxy/protect/api/cameras/{cam_id}/ptz/home",
                    headers=headers,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        home = self._norm_preset_entry(
                            await resp.json(content_type=None),
                            allow_negative_slot=True,
                        )
                    else:
                        await resp.text()
            except Exception:  # noqa: BLE001
                home = None
            presets = [
                e
                for e in (self._norm_preset_entry(x) for x in raw_presets or [])
                if e is not None
            ]
            return (presets, home)
        return None

    def _cached_preset_name(self, slot):
        """Protect API name for a slot from the poll cache (authoritative
        over the wire `config` name, which is Protect's auto-name)."""
        for entry in (getattr(self, "_preset_cache", {}) or {}).values():
            if entry.get("slot") == slot:
                return entry.get("name")
        return None

    def _pos_at_steps(self, pos, steps) -> bool:
        if pos is None or not steps:
            return False
        if pos.get("ppos") != steps.get("pan") or pos.get("tpos") != steps.get("tilt"):
            return False
        if (
            steps.get("zoom") is not None
            and int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0
        ):
            return pos.get("zoom_steps") == steps.get("zoom")
        return True

    async def _wait_for_settled_position(self, client, timeout_s=20.0):
        """Poll position until two consecutive reads agree (or timeout)."""
        prev = None
        last = None
        for _ in range(max(1, int(timeout_s / 0.5))):
            try:
                pos = await client.get_ptz_position()
            except Exception:  # noqa: BLE001 (camera rebooting/busy)
                pos = None
            if pos is None:
                prev = None
                await asyncio.sleep(0.5)
                continue
            last = pos
            cur = (pos.get("ppos"), pos.get("tpos"), pos.get("zoom_steps"))
            if cur == prev:
                return pos
            prev = cur
            await asyncio.sleep(0.5)
        return last

    async def _pick_scratch_preset(self, client, cam_id):
        """A disabled camera preset id for a rename tour's return anchor:
        referenced by no record, map entry, derived id, or Home preset."""
        exclude = {cam_id}
        for record in self._records().values():
            if record.get("camera_preset_id") is not None:
                exclude.add(record["camera_preset_id"])
            slot = record.get("slot")
            if isinstance(slot, int):
                derived = self._camera_preset_id(slot)
                if derived is not None:
                    exclude.add(derived)
        exclude.update(self._preset_map().values())
        for entry in (getattr(self, "_preset_cache", {}) or {}).values():
            derived = self._camera_preset_id(entry.get("slot"))
            if derived is not None:
                exclude.add(derived)
        if not getattr(self.args, "ptz_home_guard", False):
            exclude.add(int(getattr(self.args, "ptz_home_preset", 0) or 0))
        try:
            entries = await client.preset_entries()
        except Exception:  # noqa: BLE001
            return None
        if not entries:
            return None
        by_id = {e.get("id"): e for e in entries if isinstance(e, dict)}
        for candidate in range(63, -1, -1):
            if candidate in exclude:
                continue
            entry = by_id.get(candidate)
            if entry is not None and entry.get("enable") != 1:
                return candidate
        return None

    async def _rename_camera_preset(self, client, slot, cam_id, name, steps) -> bool:
        zoom = steps.get("zoom") if steps else None
        if int(getattr(self.args, "ptz_zoom_steps", 0) or 0) <= 0:
            zoom = None
        expected = ((steps or {}).get("pan"), (steps or {}).get("tilt"), zoom)
        try:
            renamed = await client.rename_preset_from_current(
                cam_id, name, expected=expected
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                f"Camera preset {cam_id} rename to {name!r} for slot {slot} "
                f"failed: {exc}"
            )
            renamed = False
        level = self.logger.info if renamed else self.logger.warning
        level(
            f"Camera preset {cam_id} renamed to {name!r} for Protect "
            f"preset {slot}: {renamed}"
        )
        return bool(renamed)

    async def _return_via_scratch(self, client, scratch_id, origin, slot) -> None:
        """Tour return leg: drive back to the scratch-captured origin
        view (exact ToPos replay), settle-verify, delete the scratch."""
        try:
            await client.goto_preset(scratch_id)
            back = await self._wait_for_settled_position(client)
            if self._pos_at_steps(back, origin):
                self.logger.info(f"Tour for slot {slot} restored camera to {origin}")
            else:
                self.logger.warning(
                    f"Tour for slot {slot} could not restore camera to "
                    f"{origin} (at {back})"
                )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                f"Tour return to scratch {scratch_id} failed for slot " f"{slot}: {exc}"
            )
        try:
            await client.delete_preset(scratch_id)
        except Exception:  # noqa: BLE001
            pass

    async def _sync_preset_name(self, slot, record, name, tour=True) -> bool:
        """Sync a Protect preset rename onto its camera preset.

        ``SetPtzPreset`` always recaptures the current view, so the
        rename is only applied when the camera is provably at the
        preset's view (same equality + generation gates as the save
        capture). Elsewhere, when ``tour`` is allowed, the current
        view is scratch-captured, the camera drives to the preset,
        renames it there, drives back to the scratch view, and the
        scratch slot is deleted.
        """
        if record is None or record.get("camera_preset_id") is None or not name:
            return False
        cam_id = record["camera_preset_id"]
        client = self._reolink_ptz_client()
        try:
            entry = await client.preset_entry(cam_id)
        except Exception:  # noqa: BLE001
            entry = None
        if entry is None:
            self.logger.warning(
                f"Camera preset name sync skipped for slot {slot}: could "
                f"not read camera preset {cam_id}"
            )
            return False
        if entry.get("enable") != 1:
            self.logger.info(
                f"Camera preset name sync skipped for slot {slot}: camera "
                f"preset {cam_id} is not enabled"
            )
            return False
        if entry.get("name") == str(name)[:31]:
            return True
        steps = record.get("steps") or {}
        generation = getattr(self, "_ptz_move_generation", 0)
        try:
            pos = await client.get_ptz_position()
        except Exception:  # noqa: BLE001 (camera rebooting)
            pos = None
        if self._pos_at_steps(pos, steps) and generation == getattr(
            self, "_ptz_move_generation", 0
        ):
            return await self._rename_camera_preset(client, slot, cam_id, name, steps)
        if not tour:
            self.logger.info(
                f"Camera preset {cam_id} rename to {name!r} for slot {slot} "
                f"deferred: camera not at preset view"
            )
            return False
        if pos is None:
            self.logger.warning(
                f"Camera preset {cam_id} rename tour skipped for slot "
                f"{slot}: position read failed"
            )
            return False
        origin = {
            "pan": pos.get("ppos"),
            "tilt": pos.get("tpos"),
            "zoom": pos.get("zoom_steps"),
        }
        scratch_id = await self._pick_scratch_preset(client, cam_id)
        if scratch_id is None:
            self.logger.warning(
                f"Camera preset {cam_id} rename tour skipped for slot "
                f"{slot}: no scratch preset slot available"
            )
            return False
        self.logger.info(
            f"Renaming camera preset {cam_id} to {name!r} (slot {slot}) via "
            f"tour: scratch-capturing current view {origin} into preset "
            f"{scratch_id}"
        )
        try:
            captured = await client.set_preset_from_current(
                scratch_id, "bridge-scratch", thumbnail=False
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Scratch capture {scratch_id} failed: {exc}")
            captured = False
        if not captured:
            self.logger.warning(
                f"Camera preset {cam_id} rename tour aborted for slot "
                f"{slot}: scratch capture not verified"
            )
            return False
        renamed = False
        try:
            await client.goto_preset(cam_id)
            landed = await self._wait_for_settled_position(client)
            if generation != getattr(self, "_ptz_move_generation", 0):
                self.logger.info(
                    f"Camera preset {cam_id} rename tour aborted for slot "
                    f"{slot}: joystick tick during tour"
                )
            elif self._pos_at_steps(landed, steps):
                renamed = await self._rename_camera_preset(
                    client, slot, cam_id, name, steps
                )
            else:
                self.logger.warning(
                    f"Camera preset {cam_id} rename tour aborted for slot "
                    f"{slot}: settled at {landed}, expected steps {steps}"
                )
        finally:
            await self._return_via_scratch(client, scratch_id, origin, slot)
        return renamed

    async def _sync_preset_name_after_recall(self, slot, cam_id) -> None:
        """After a recall lands the camera on the preset view, sync a
        stale camera-side name (no tour: the camera is already there,
        and the at-view gate in _sync_preset_name rechecks)."""
        try:
            record = self._records().get(slot)
            if record is None or record.get("camera_preset_id") != cam_id:
                return
            api_name = self._cached_preset_name(slot)
            name = api_name or record.get("name")
            if not name:
                return
            if api_name and record.get("name") != api_name:
                record["name"] = api_name
                self._save_preset_records()
            client = self._reolink_ptz_client()
            await self._wait_for_settled_position(client)
            await self._sync_preset_name(slot, record, name, tour=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                f"Post-recall preset name sync failed for slot {slot}: {exc}"
            )

    async def _capture_preset_save(self, entry, record):
        """Capture a just-saved preset at the camera's current view.

        Equality + move-generation gated: the camera must still be at
        the saved coords with no joystick tick since the check read.
        On skip, any prior verified preset for the slot is stale and
        cleared. Returns the (possibly new) record.
        """
        slot = entry["slot"]
        client = self._reolink_ptz_client()
        generation = getattr(self, "_ptz_move_generation", 0)
        try:
            pos = await client.get_ptz_position()
        except Exception:  # noqa: BLE001 (camera rebooting)
            pos = None
        zoom_advertised = int(getattr(self.args, "ptz_zoom_steps", 0) or 0) > 0
        reason = None
        if pos is None:
            reason = "position read failed"
        elif (pos.get("ppos"), pos.get("tpos")) != (entry["pan"], entry["tilt"]):
            reason = "camera moved"
        elif zoom_advertised and pos.get("zoom_steps") != entry["zoom"]:
            reason = "zoom changed"
        elif generation != getattr(self, "_ptz_move_generation", 0):
            reason = "joystick tick during capture check"
        if reason is not None:
            self.logger.info(f"Preset save capture skipped for slot {slot}: {reason}")
            if record is not None and record.get("camera_preset_id") is not None:
                await self._clear_verified_preset(
                    slot, record, "re-save capture skipped"
                )
            return record
        cam_id = await self._alloc_camera_preset_id(slot, record)
        if cam_id is None:
            self.logger.info(
                f"Preset save capture skipped for slot {slot}: no camera preset id"
            )
            return record
        try:
            captured = await client.set_preset_from_current(cam_id, entry["name"])
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Preset save capture failed for slot {slot}: {exc}")
            captured = False
        if not captured:
            if record is not None and record.get("camera_preset_id") is not None:
                await self._clear_verified_preset(
                    slot, record, "re-save capture failed"
                )
            return record
        if (
            record is not None
            and record.get("captured_by")
            and record.get("camera_preset_id") not in (None, cam_id)
        ):
            try:
                await client.delete_preset(record["camera_preset_id"])
            except Exception:  # noqa: BLE001
                pass
        coords = {
            "pan": entry["pan"],
            "tilt": entry["tilt"],
            "zoom": entry["zoom"],
            "focus": entry["focus"],
            "name": entry["name"],
        }
        new_record = self._make_record(
            slot, coords, camera_preset_id=cam_id, captured_by="save"
        )
        self.logger.info(
            f"Captured saved preset slot {slot} as camera preset {cam_id} "
            f"pct={new_record['pct']}"
        )
        return new_record

    async def _poll_preset_changes(self, source) -> None:
        if not self._ptz_enabled():
            return
        lock = self.__dict__.setdefault("_preset_poll_lock", asyncio.Lock())
        async with lock:
            try:
                await self._poll_preset_changes_locked(source)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"Preset poll ({source}) failed: {exc}")

    async def _poll_preset_changes_locked(self, source) -> None:
        fetched = await self._fetch_protect_presets()
        if fetched is None:
            return
        presets, home = fetched
        records = self._records()

        def key_of(entry):
            return entry.get("id") or f"slot:{entry['slot']}"

        def cache_entry(entry):
            return {
                "slot": entry["slot"],
                "pan": entry["pan"],
                "tilt": entry["tilt"],
                "zoom": entry["zoom"],
                "focus": entry["focus"],
                "name": entry["name"],
            }

        new_cache = {key_of(e): cache_entry(e) for e in presets}
        cache = getattr(self, "_preset_cache", {}) or {}
        if not getattr(self, "_preset_cache_primed", False):
            self._preset_cache = new_cache
            self._preset_home_cache = (
                (home["pan"], home["tilt"], home["zoom"], home["focus"])
                if home
                else None
            )
            self._preset_cache_primed = True
            self.logger.info(
                f"Preset poll primed: {len(new_cache)} preset(s) (baseline only)"
            )
            # Reconcile deletions/migrations made while the bridge was
            # down: baseline priming would otherwise swallow them (no
            # diff ever fires for a preset absent from the primed
            # cache). Match records to entries by steps — slot alone
            # is ambiguous after a middle deletion renumbered entries.
            # Unmatched records are deletions: clear them and delete
            # their bridge-captured camera presets.
            primed_dirty = False
            original_slots = set(records)
            unmatched = dict(records)
            reconciled = {}
            for entry in presets:
                entry_steps = (entry["pan"], entry["tilt"], entry["zoom"])

                def _steps_match(rec, steps=entry_steps):
                    st = rec.get("steps") or {}
                    return (st.get("pan"), st.get("tilt"), st.get("zoom")) == steps

                pick = None
                same_slot = unmatched.get(entry["slot"])
                if same_slot is not None and _steps_match(same_slot):
                    pick = unmatched.pop(entry["slot"])
                else:
                    for other_slot, rec in list(unmatched.items()):
                        if _steps_match(rec):
                            pick = unmatched.pop(other_slot)
                            break
                    if pick is None:
                        pick = unmatched.pop(entry["slot"], None)
                if pick is not None:
                    if pick.get("slot") != entry["slot"]:
                        primed_dirty = True
                    pick["slot"] = entry["slot"]
                    reconciled[entry["slot"]] = pick
            for gone_slot, gone in list(unmatched.items()):
                await self._clear_verified_preset(
                    gone_slot,
                    gone,
                    "preset absent at poll priming (deleted in Protect)",
                )
                primed_dirty = True
            if set(reconciled) != original_slots:
                primed_dirty = True
            records.clear()
            records.update(reconciled)
            preset_map = self._preset_map()
            for entry in presets:
                mapped = preset_map.get(entry["slot"])
                rec = reconciled.get(entry["slot"])
                if (
                    mapped is not None
                    and rec is not None
                    and rec.get("camera_preset_id") is not None
                    and rec["camera_preset_id"] != mapped
                ):
                    await self._clear_verified_preset(
                        entry["slot"],
                        rec,
                        f"preset moved to mapped slot {entry['slot']} at priming",
                    )
                    primed_dirty = True
            # Reconcile names: a rename made while the bridge was down
            # never diffs (the primed cache already holds the new name),
            # so align records (and camera presets, at-view/tour) here.
            for entry in presets:
                record = records.get(entry["slot"])
                if record is not None and record.get("name") != entry["name"]:
                    record["name"] = entry["name"]
                    primed_dirty = True
                    await self._sync_preset_name(entry["slot"], record, entry["name"])
            if primed_dirty:
                self._save_preset_records()
            return

        dirty = False
        # Deletions: entity gone -> clear its slot's record.
        for key, old in list(cache.items()):
            if key not in new_cache:
                slot = old["slot"]
                record = records.get(slot)
                if record is not None:
                    await self._clear_verified_preset(
                        slot, record, "preset deleted in Protect"
                    )
                    records.pop(slot, None)
                    dirty = True
        # Detach records of surviving entities (their slot may move).
        detached = {}
        for entry in presets:
            key = key_of(entry)
            old = cache.get(key)
            if old is not None and old["slot"] != entry["slot"]:
                rec = records.pop(old["slot"], None)
                if rec is not None:
                    detached[key] = rec
        for entry in presets:
            key = key_of(entry)
            slot = entry["slot"]
            old = cache.get(key)
            record = detached.get(key) or records.get(slot)
            if old is not None:
                if old["slot"] != slot and record is not None:
                    # Renumbering (middle deletion) moves the record with
                    # its entity, keeping its camera preset id — the
                    # record is the mapping source of truth and the
                    # camera preset still holds the entity's exact view.
                    # Only an explicit map for the new slot overrides:
                    # recall follows the map, so a stale record id there
                    # is cleared (never deleted if manual).
                    preset_map = self._preset_map()
                    if (
                        slot in preset_map
                        and record.get("camera_preset_id") is not None
                        and record["camera_preset_id"] != preset_map[slot]
                    ):
                        await self._clear_verified_preset(
                            slot,
                            record,
                            f"preset moved slot {old['slot']} -> {slot}",
                        )
                        dirty = True
                coords_changed = (old["pan"], old["tilt"], old["zoom"]) != (
                    entry["pan"],
                    entry["tilt"],
                    entry["zoom"],
                )
                if not coords_changed:
                    if old["focus"] != entry["focus"] and record is not None:
                        record.setdefault("steps", {})["focus"] = entry["focus"]
                        dirty = True
                    if old["name"] != entry["name"] and record is not None:
                        record["name"] = entry["name"]
                        dirty = True
                    if record is not None and slot not in records:
                        record["slot"] = slot
                        records[slot] = record
                        dirty = True
                    if old["name"] != entry["name"] and record is not None:
                        await self._sync_preset_name(slot, record, entry["name"])
                    continue
            record = await self._capture_preset_save(entry, record)
            dirty = True
            if record is not None:
                records[slot] = record
        # Migrated records whose entity had no coords change were
        # reinserted above; ensure no detached record is lost.
        for key, rec in detached.items():
            slot = new_cache[key]["slot"]
            if slot not in records:
                rec["slot"] = slot
                records[slot] = rec
                dirty = True
        # Retry missed save captures (camera jogged away before the
        # save check), slow polls only: if the camera now sits
        # exactly at an unverified preset's coords, capture it via
        # the same gated save path. This never jogs the camera.
        # Legacy zero-coord slots are never commanded.
        if source == "slow":
            unverified = [
                e
                for e in presets
                if (records.get(e["slot"]) or {}).get("camera_preset_id") is None
                and not (e["pan"] == 0 and e["tilt"] == 0)
            ]
            if unverified:
                try:
                    pos_now = await self._reolink_ptz_client().get_ptz_position()
                except Exception:  # noqa: BLE001 (camera rebooting)
                    pos_now = None
                if pos_now is not None:
                    for entry in unverified:
                        if not self._pos_at_steps(
                            pos_now,
                            {
                                "pan": entry["pan"],
                                "tilt": entry["tilt"],
                                "zoom": entry["zoom"],
                            },
                        ):
                            continue
                        rec = await self._capture_preset_save(
                            entry, records.get(entry["slot"])
                        )
                        dirty = True
                        if rec is not None:
                            records[entry["slot"]] = rec
        self._preset_cache = new_cache
        if home is not None:
            home_tuple = (home["pan"], home["tilt"], home["zoom"], home["focus"])
            if getattr(self, "_preset_home_cache", None) != home_tuple:
                await self._capture_home_guard((home["pan"], home["tilt"]))
            self._preset_home_cache = home_tuple
        if dirty:
            self._save_preset_records()

    async def _fetch_protect_camera(self) -> Optional[dict]:
        """Full stored camera object from Protect's API (or None).

        Used to fill the gaps in partial auto-track pushes: Protect
        sends classes and timeout on separate messages, and the stored
        smartDetectSettings/ispSettings are the complete final state.
        """
        if not self._protect_creds_configured():
            return None
        if time.monotonic() < getattr(self, "_protect_cam_id_missing_until", 0):
            return None  # backed off: don't even log in (see _protect_cam_id)
        base = f"https://{self.args.host}"
        jar = aiohttp.CookieJar(unsafe=True)
        try:
            async with aiohttp.ClientSession(cookie_jar=jar) as session:
                csrf = await self._protect_login(session)
                headers = {"Origin": base, "Referer": base + "/"}
                if csrf:
                    headers["X-CSRF-Token"] = csrf
                cam_id = await self._protect_cam_id(session, headers)
                if not cam_id:
                    return None
                # The list endpoint, not GET /cameras/{id}: the bridge's
                # local user gets 404 on the single-camera GET (verified
                # live) while the list it was resolved from works.
                async with session.get(
                    f"{base}/proxy/protect/api/cameras",
                    headers=headers,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status != 200:
                        self.logger.warning(
                            f"Fetching Protect camera failed: HTTP {resp.status}"
                        )
                        return None
                    cams = await resp.json(content_type=None)
                return next((c for c in cams if c.get("id") == cam_id), None)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Fetching Protect camera failed: {exc}")
            return None

    FW_API_SYNC_COOLDOWN_SEC = 60.0

    async def _fetch_protect_firmware_candidates(self) -> list[str]:
        now = time.monotonic()
        last = getattr(self, "_fw_api_checked_at", None)
        if last is not None and (now - last) < self.FW_API_SYNC_COOLDOWN_SEC:
            return []
        self._fw_api_checked_at = now
        cam = await self._fetch_protect_camera()
        if not isinstance(cam, dict):
            return []
        return [
            str(v).strip()
            for v in (cam.get("latestFirmwareVersion"), cam.get("firmwareVersion"))
            if isinstance(v, str) and v.strip()
        ]

    async def _patch_protect_camera(self, patch: dict) -> bool:
        """PATCH stored camera settings (camera-wins state-sync patch-back)."""
        if time.monotonic() < getattr(self, "_protect_cam_id_missing_until", 0):
            return False  # backed off: don't even log in (see _protect_cam_id)
        base = f"https://{self.args.host}"
        jar = aiohttp.CookieJar(unsafe=True)
        try:
            async with aiohttp.ClientSession(cookie_jar=jar) as session:
                csrf = await self._protect_login(session)
                headers = {"Origin": base, "Referer": base + "/"}
                if csrf:
                    headers["X-CSRF-Token"] = csrf
                cam_id = await self._protect_cam_id(session, headers)
                if not cam_id:
                    return False
                async with session.patch(
                    f"{base}/proxy/protect/api/cameras/{cam_id}",
                    json=patch,
                    headers=headers,
                    ssl=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status != 200:
                        self.logger.warning(
                            f"Patching Protect camera failed: HTTP {resp.status}"
                        )
                        if resp.status in (403, 404):
                            # The bridge user cannot write this camera;
                            # back off instead of retrying every poll.
                            self._protect_cam_id_cached = None
                            self._protect_cam_id_missing_until = time.monotonic() + 600
                        return False
                self.logger.info(f"Patched Protect camera: {patch}")
                return True
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Patching Protect camera failed: {exc}")
            return False

    async def _patch_protect_tracking(self, classes, timeout) -> bool:
        settings = {
            "autoTrackingObjectTypes": [
                c for c in ("person", "vehicle", "animal") if c in classes
            ]
        }
        if timeout is not None:
            settings["autoTrackingTimeoutSec"] = timeout
        return await self._patch_protect_camera({"smartDetectSettings": settings})

    def _spotlight_client(self) -> ReolinkLight:
        light = getattr(self, "_light", None)
        if light is None:
            light = self._light = ReolinkLight(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
            )
        return light

    async def spotlight(self, duration_s: int) -> None:
        if not (getattr(self.args, "spotlight", False) and self.args.reolink_ai_host):
            return
        light = self._spotlight_client()
        seconds = duration_s
        if seconds <= 0:  # no duration in the request: Protect's slider, then the flag
            seconds = getattr(self, "_spotlight_slider_s", 0) or (
                self.args.spotlight_default_seconds
            )
        prev = getattr(self, "_light_task", None)
        if prev is not None:
            # A newer request replaces the pending switch-off; wait for the old one to
            # finish its own "off" so it cannot land after the new "on".
            prev.cancel()
            await asyncio.gather(prev, return_exceptions=True)
        self._light_task = asyncio.create_task(self._spotlight_for(light, seconds))

    async def _spotlight_for(self, light: ReolinkLight, seconds: int) -> None:
        try:
            await light.set_spotlight(True, self.args.spotlight_brightness)
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise
        finally:
            # Also on cancel (replaced or shutting down): never leave the light on
            await asyncio.shield(light.set_spotlight(False))

    def _drive_zoom_to(self, target: int) -> None:
        # Latest-target worker (mirrors _drain_ptz_moves): pushes only
        # update the desired steps; one worker drives without being
        # cancelled per push, so a drag cannot starve the drive.
        self._zoom_target = target
        task = getattr(self, "_zoom_task", None)
        if task is None or task.done():
            self._zoom_task = asyncio.create_task(self._zoom_worker())

    async def _send_zoom_status(self, steps: int) -> None:
        # Protect persists zoomPosition from completed EventCommandStatus
        # updates (and notifies viewers), so the slider reflects the
        # camera's actual position after drives and reconnects. Also
        # remember the percent so Protect's echoing ispSettings push
        # does not re-drive the motor to the same place.
        self._zoom_last_sent = steps
        steps_max = int(getattr(self.args, "ptz_zoom_steps", 0) or 0)
        if steps_max > 0:
            self._zoom_last_pct = round(steps / steps_max * 100)
        await self.send(
            self.gen_event(
                "EventCommandStatus",
                {"status": {"status": "Completed", "position": {"zoom": steps}}},
            )
        )

    async def _sync_zoom_status(self) -> None:
        try:
            pos = await self._reolink_ptz_client().get_zoom_position()
            if pos is not None and pos != getattr(self, "_zoom_last_sent", None):
                await self._send_zoom_status(pos)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Zoom status sync failed: %s", exc)

    async def _zoom_worker(self) -> None:
        client = self._reolink_ptz_client()
        while getattr(self, "_zoom_target", None) is not None:
            target = self._zoom_target
            reached = False
            # A failed drive (camera rebooting, CGI busy) retries a few
            # times before giving up; a changed/cleared target aborts.
            for _ in range(3):
                reached = await client.goto_zoom_position(lambda: self._zoom_target)
                if reached or getattr(self, "_zoom_target", None) != target:
                    break
                await asyncio.sleep(getattr(self, "_zoom_retry_s", 2.0))
            if getattr(self, "_zoom_target", None) == target:
                self._zoom_target = None
                if reached:
                    await self._send_zoom_status(target)
                else:
                    # Clear the percent dedup so the next Protect push
                    # re-drives instead of being suppressed forever.
                    steps_max = int(getattr(self.args, "ptz_zoom_steps", 0) or 0)
                    if steps_max > 0 and getattr(self, "_zoom_last_pct", None) == round(
                        target / steps_max * 100
                    ):
                        self.__dict__.pop("_zoom_last_pct", None)
                break

    async def ptz_zoom(self, payload: dict) -> None:
        # Protect's slider sends Zoom{position, speed, scale?}: position
        # is a percent (0-100) when scale is NORMALIZED (or beyond the
        # motor-step range), otherwise absolute motor steps.
        if not self._ptz_enabled():
            return
        steps_max = int(getattr(self.args, "ptz_zoom_steps", 0) or 0)
        if steps_max <= 0:
            return
        pos = payload.get("position")
        if pos is None:
            pos = payload.get("zoomPosition", payload.get("value"))
        if not isinstance(pos, (int, float)) or isinstance(pos, bool):
            self.logger.info(f"Ignoring Zoom message: unknown shape {payload}")
            return
        # Live payloads carry absolute motor steps (with
        # scale="normalized"); Protect persists round(pos/max*100) as
        # its percent zoomPosition, so position is never a percent here.
        target = int(round(pos))
        self._drive_zoom_to(max(0, min(steps_max, target)))

    async def continuous_move(self, x: int, y: int, z: int) -> None:
        if not (getattr(self.args, "ptz", False) and self.args.reolink_ai_host):
            return
        # Every joystick tick bumps the move generation the preset-save
        # capture protocol checks (a tick during capture invalidates it).
        self._ptz_move_generation = getattr(self, "_ptz_move_generation", 0) + 1
        if z:
            # Joystick zoom takes over: the worker's drive aborts on its
            # next poll when the target clears.
            self._zoom_target = None
        # Protect sends a ContinuousMove tick faster than an HTTP round trip to the
        # camera, so cancelling and replacing the in-flight request (the first cut of
        # this) meant no request ever survived long enough to reach the camera. Instead,
        # remember only the latest tick and let one worker drain it: finish the request
        # that's in flight, then immediately send whatever is now the latest tick
        # (including a release's all-zero Stop) rather than waiting for another message.
        self._ptz_pending = (x, y, z)
        prev = getattr(self, "_ptz_task", None)
        if prev is None or prev.done():
            self._ptz_task = asyncio.create_task(self._drain_ptz_moves())

    async def _drain_ptz_moves(self) -> None:
        client = self._reolink_ptz_client()
        while True:
            move = self._ptz_pending
            await client.continuous_move(*move)
            if self._ptz_pending == move:
                return

    async def _push_reolink(self) -> None:
        from reolink_aio.api import Host

        # Never gives up: retries with a doubling cool-off (min..max), reset only after
        # the connection has stayed up for `stable` seconds so a flapping camera is not
        # hammered. Knobs are attributes so tests can shrink them.
        min_delay = getattr(self, "_push_min_delay", 2.0)
        max_delay = getattr(self, "_push_max_delay", 120.0)
        stable = getattr(self, "_push_stable_after", 300.0)
        poll = getattr(self, "_push_watch_interval", 30.0)
        lost_limit = getattr(self, "_push_lost_limit", 120.0)
        loop = asyncio.get_running_loop()
        delay = min_delay
        while True:
            host = None
            connected_at = None
            reason = "connection ended"
            try:
                host = Host(
                    self.args.reolink_ai_host,
                    self.args.reolink_ai_user,
                    self.args.reolink_ai_password,
                    bc_only=True,
                )
                state = {"pressed": False}
                push_motion = self._reolink_push_motion_enabled()
                if self.args.reolink_push_ai:
                    # The library only tracks AI states for keys that already exist
                    # (normally created by its HTTP startup, which we skip on purpose).
                    # Pinned to reolink-aio 0.21.18: revisit if it is upgraded.
                    host._ai_detection_states[0] = {
                        "people": False,
                        "vehicle": False,
                        "dog_cat": False,
                    }
                if push_motion and hasattr(host, "_motion_detection_states"):
                    host._motion_detection_states[0] = False

                def on_event(host=host, state=state, push_motion=push_motion) -> None:
                    if self.args.reolink_push_button:
                        now_pressed = bool(host.visitor_detected(0))
                        if now_pressed and not state["pressed"]:
                            loop.call_soon_threadsafe(
                                lambda: asyncio.ensure_future(self.trigger_ring())
                            )
                        state["pressed"] = now_pressed
                    if push_motion and hasattr(host, "motion_detected"):
                        md = bool(host.motion_detected(0))
                        loop.call_soon_threadsafe(
                            lambda md=md: asyncio.ensure_future(
                                self._apply_md_state(md)
                            )
                        )
                    if self.args.reolink_push_ai:
                        states = {
                            k: bool(host.ai_detected(0, k))
                            for k in ("people", "vehicle", "dog_cat")
                        }
                        loop.call_soon_threadsafe(
                            lambda states=states: asyncio.ensure_future(
                                self._apply_ai_states(states)
                            )
                        )

                await host.baichuan.login()
                host.baichuan.register_callback(
                    "unifi-cam-proxy", on_event, cmd_id=33, channel=0
                )
                await host.baichuan.subscribe_events()
                connected_at = time.time()
                self.logger.info(
                    f"Baichuan push connected to {self.args.reolink_ai_host}"
                    f" (button={self.args.reolink_push_button},"
                    f" ai={self.args.reolink_push_ai},"
                    f" motion={push_motion})"
                )
                lost_since = None
                while True:
                    await asyncio.sleep(poll)
                    await self._expire_stale_ai()
                    await self._expire_stale_md()
                    if host.baichuan.session_active:
                        lost_since = None
                    else:
                        lost_since = lost_since or time.time()
                        if time.time() - lost_since > lost_limit:
                            raise RuntimeError(f"session lost for >{lost_limit:.0f}s")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reason = repr(e)
            finally:
                try:
                    if host is not None:
                        await host.baichuan.logout()
                except Exception:
                    pass
            await self._apply_md_state(False, force_clear=True)
            await self._apply_ai_states({}, force_clear=True)
            if connected_at is not None and time.time() - connected_at >= stable:
                delay = min_delay
            self.logger.warning(
                f"Baichuan push down ({reason}); retrying in {delay:.0f}s"
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)

    def _ai_movement_confirm_s(self) -> float:
        """Sustained-evidence window in seconds (bad values degrade to 0.2)."""
        confirm_ms = getattr(self.args, "ai_movement_confirm_ms", None)
        if confirm_ms is None:
            return 0.2
        try:
            value = float(confirm_ms) / 1000.0
        except (TypeError, ValueError):
            return 0.2
        if value != value or value in (float("inf"), float("-inf")):
            return 0.2
        return max(0.0, min(value, 5.0))

    def _ai_push_grace(self) -> float:
        """Sanitised --ai-push-grace-s (bad/NaN/inf values degrade to 1.5)."""
        try:
            grace = float(getattr(self.args, "ai_push_grace_s", 1.5))
        except (TypeError, ValueError):
            return 1.5
        if grace != grace or grace in (float("inf"), float("-inf")):
            return 1.5
        return max(0.0, min(grace, 30.0))

    def _bump_ai_generation(self) -> int:
        self._ai_generation = getattr(self, "_ai_generation", 0) + 1
        return self._ai_generation

    def _cancel_push_fallback(self) -> None:
        task = getattr(self, "_push_fallback_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._push_fallback_task = None

    async def _reconcile_analytics_locked(
        self, *, frame_wall_ms: Optional[int] = None
    ) -> None:
        reasons = self.__dict__.setdefault("_analytics_reasons", set())
        active_ts = getattr(self, "_analytics_event_ts", None)
        if reasons and not active_ts:
            await self.trigger_analytics_start(frame_wall_ms=frame_wall_ms)
        elif not reasons and active_ts:
            await self.trigger_analytics_stop()

    async def _set_analytics_reason(
        self,
        reason: str,
        active: bool,
        *,
        frame_wall_ms: Optional[int] = None,
    ) -> None:
        lock = self.__dict__.setdefault("_analytics_lock", asyncio.Lock())
        async with lock:
            reasons = self.__dict__.setdefault("_analytics_reasons", set())
            if active:
                reasons.add(reason)
            else:
                reasons.discard(reason)
            await self._reconcile_analytics_locked(frame_wall_ms=frame_wall_ms)

    async def _on_motion_detect_enabled_changed(self, enabled: bool) -> None:
        lock = self.__dict__.setdefault("_analytics_lock", asyncio.Lock())
        async with lock:
            if not enabled:
                await self.trigger_analytics_stop()
            else:
                await self._reconcile_analytics_locked()

    async def _apply_md_state(self, active: bool, *, force_clear: bool = False) -> None:
        lock = self.__dict__.setdefault("_analytics_lock", asyncio.Lock())
        async with lock:
            reasons = self.__dict__.setdefault("_analytics_reasons", set())
            if active and not force_clear:
                self._md_last_event_ts = time.time()
                reasons.add("md")
            else:
                reasons.discard("md")
            await self._reconcile_analytics_locked()

    async def _expire_stale_md(self) -> None:
        lock = self.__dict__.setdefault("_analytics_lock", asyncio.Lock())
        async with lock:
            reasons = self.__dict__.setdefault("_analytics_reasons", set())
            if (
                "md" in reasons
                and time.time() - getattr(self, "_md_last_event_ts", 0.0) > 90
            ):
                self.logger.warning(
                    "Reolink MD (push): no motion update for 90s, clearing"
                )
                reasons.discard("md")
                await self._reconcile_analytics_locked()

    async def _start_synthetic_event(self, desired) -> None:
        self.logger.info(f"Reolink AI (push): {desired.value} detected")
        self._ai_crops_made = set()  # per-event crop bookkeeping starts fresh
        await self._set_analytics_reason("ai", True)
        await self.trigger_motion_start(desired)
        self._ai_active = desired
        # Push events carry no coordinates, so crop the same centred box
        # trigger_motion_start announced. Without a per-object crop ds
        # stores no detectedThumbnails and Protect's Person/Animal/Vehicle
        # filters never list the event.
        await self._make_object_crop(
            self.synthetic_tracker_id(), desired.value, self.SYNTHETIC_BOX
        )

    def _schedule_push_fallback(self, desired, generation: int) -> None:
        self._cancel_push_fallback()
        self._push_fallback_task = asyncio.create_task(
            self._push_fallback(desired, generation)
        )

    async def _push_fallback(self, desired, generation: int) -> None:
        # Fan-out sink stale when the push landed: give real
        # boxes a grace window to start the event (they bump the
        # generation and refresh the sink), only then start synthetically.
        # A clear or a box-started event inside the window cancels this by
        # generation mismatch; the rechecks below are the second lock.
        await asyncio.sleep(self._ai_push_grace())
        lock = self.__dict__.setdefault("_ai_states_lock", asyncio.Lock())
        async with lock:
            if generation != getattr(self, "_ai_generation", 0):
                return
            if self._ai_active is not None or self._motion_event_ts:
                return
            if time.time() - self._sink_last_ts < 10:
                return
            await self._start_synthetic_event(desired)

    async def _apply_ai_states(self, states: dict, force_clear: bool = False) -> None:
        # Every push event runs this in its own task, and starting an event awaits a
        # camera snapshot and a crop. Without the lock a "clear" arriving during that
        # wait saw no active detection and was dropped, leaving the event open until
        # the 90 s expiry. Serialised, events apply in arrival order.
        lock = self.__dict__.setdefault("_ai_states_lock", asyncio.Lock())
        async with lock:
            await self._apply_ai_states_locked(states, force_clear)

    async def _apply_ai_states_locked(
        self, states: dict, force_clear: bool = False
    ) -> None:
        # Same decision as _poll_reolink_ai, fed by Baichuan push instead of GetAiState.
        generation = self._bump_ai_generation()
        classes = [
            ("people", SmartDetectObjectType.PERSON),
            ("vehicle", SmartDetectObjectType.VEHICLE),
            ("dog_cat", SmartDetectObjectType.ANIMAL),
        ]
        now = time.time()
        self._ai_last_event_ts = now
        desired = None
        if not force_clear:
            for key, object_type in classes:
                if (
                    self.smart_detect_enabled is not None
                    and object_type.value not in self.smart_detect_enabled
                ):
                    continue
                if states.get(key):
                    self._ai_class_state[object_type.value] = now
                    if desired is None:
                        desired = object_type
        if desired is None or force_clear:
            self._cancel_push_fallback()
        if time.time() - self._sink_last_ts < 10:
            self._ai_active = None  # the box fan-out drives events while it is alive
        elif desired and self._ai_active is None:
            # The grace only makes sense when a fan-out box source is
            # configured (boxes are expected to start the event). With no
            # --ai-sink-port there is nothing to wait for; start at once.
            _source_always_on = bool(getattr(self.args, "ai_sink_port", 0))
            if _source_always_on and self._ai_push_grace() > 0:
                self._schedule_push_fallback(desired, generation)
            else:
                await self._start_synthetic_event(desired)
        elif desired is None and self._ai_active is not None:
            self.logger.info("Reolink AI (push): clear")
            await self.trigger_motion_stop()
            await self._set_analytics_reason("ai", False)
            self._ai_active = None

    async def _expire_stale_ai(self) -> None:
        # Safety net: if the push goes quiet mid-event, never leave motion stuck on.
        if self._ai_active is not None and time.time() - self._ai_last_event_ts > 90:
            self.logger.warning("Reolink AI (push): no events for 90s, clearing")
            await self._apply_ai_states({}, force_clear=True)
        # Same safety net for box-started smart events if the fan-out wedges mid-event.
        if (
            getattr(self, "_motion_event_ts", None)
            and self._ai_active is None
            and getattr(self, "_sink_last_ts", 0.0) > 0
            and time.time() - self._sink_last_ts > 30
        ):
            self.logger.warning(
                "AI box sink silent for >30s mid-event — ending smart event"
            )
            await self.trigger_motion_stop()
            await self._set_analytics_reason("ai", False)
            self._ai_active_lead = None

    def _reolink_api_url(self, cmd: str) -> str:
        # Credentials are percent-encoded: a password containing &, #, + or %
        # otherwise corrupts the query string and every poll fails to log in.
        query = urllib.parse.urlencode(
            {
                "cmd": cmd,
                "channel": 0,
                "user": self.args.reolink_ai_user,
                "password": self.args.reolink_ai_password,
            }
        )
        host = self.args.reolink_ai_host
        return f"{self._reolink_scheme()}://{host}/cgi-bin/api.cgi?{query}"

    async def _poll_reolink_visitor(self) -> None:
        url = self._reolink_api_url("GetEvents")
        self.logger.info(
            f"Polling Reolink doorbell button on {self.args.reolink_ai_host}"
            f" every {self.args.reolink_visitor_interval}s"
        )
        pressed = False
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    async with session.get(
                        url, ssl=False, timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        data = await resp.json(content_type=None)
                    entry = (data[0].get("value", {}) or {}).get("visitor") or {}
                    now_pressed = bool(entry.get("alarm_state"))
                    if now_pressed and not pressed:
                        await self.trigger_ring()
                    pressed = now_pressed
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.warning(
                        f"Reolink visitor poll failed: {self.redact_secrets(str(e))}"
                    )
                await asyncio.sleep(self.args.reolink_visitor_interval)

    async def _poll_reolink_ai(self) -> None:
        url = self._reolink_api_url("GetAiState")
        self.logger.info(
            f"Polling Reolink AI state on {self.args.reolink_ai_host}"
            f" every {self.args.reolink_ai_interval}s"
        )
        # Priority when several classes fire at once; Protect models one
        # active event at a time.
        classes = [
            ("people", SmartDetectObjectType.PERSON),
            ("vehicle", SmartDetectObjectType.VEHICLE),
            ("dog_cat", SmartDetectObjectType.ANIMAL),
        ]
        active: Optional[SmartDetectObjectType] = None
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    async with session.get(
                        url, ssl=False, timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        data = await resp.json(content_type=None)
                    value = data[0].get("value", {})
                    desired = None
                    now = time.time()
                    for key, object_type in classes:
                        entry = value.get(key) or {}
                        if (
                            self.smart_detect_enabled is not None
                            and object_type.value not in self.smart_detect_enabled
                        ):
                            continue
                        if entry.get("support") and entry.get("alarm_state"):
                            # CLASS AUTHORITY for the box sink: GetAiState
                            # is the same detector state the Reolink app
                            # labels from (always right in practice); the
                            # Baichuan box wrappers carry no class at all
                            # on this firmware (identical confidence under
                            # every wrapper).
                            self._ai_class_state[object_type.value] = now
                            if desired is None:
                                desired = object_type
                    # While the box fan-out is alive it drives the events;
                    # the poller then only maintains the class states.
                    if time.time() - self._sink_last_ts < 10:
                        active = None
                    elif desired and active is None:
                        self.logger.info(f"Reolink AI: {desired.value} detected")
                        await self._set_analytics_reason("ai", True)
                        await self.trigger_motion_start(desired)
                        active = desired
                    elif desired is None and active is not None:
                        self.logger.info("Reolink AI: clear")
                        await self.trigger_motion_stop()
                        await self._set_analytics_reason("ai", False)
                        active = None
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.warning(
                        f"Reolink AI poll failed: {self.redact_secrets(str(e))}"
                    )
                await asyncio.sleep(self.args.reolink_ai_interval)

    def _stop_snapshot_stream(self):
        if self.snapshot_stream:
            self.stop_process_group(self.snapshot_stream)
            self.snapshot_stream = None

    async def close(self) -> None:
        self._stop_snapshot_stream()
        # Cancel push-fallback grace timer and push/visitor/sink before
        # clearing analytics & AI state so no in-flight callback re-populates
        # _analytics_reasons after reset, and Baichuan logout runs cleanly.
        self._cancel_push_fallback()
        for task_attr in ("_push_task", "_visitor_task"):
            task = getattr(self, task_attr, None)
            if task is not None:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                setattr(self, task_attr, None)
        snap_inflight = getattr(self, "_snapshot_inflight", None)
        if snap_inflight is not None and not snap_inflight.done():
            snap_inflight.cancel()
        self._snapshot_inflight = None
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        if self.sink_runner:
            await self.sink_runner.cleanup()
            self.sink_runner = None
        self.__dict__.setdefault("_analytics_reasons", set()).clear()
        self._md_last_event_ts = 0.0
        self._ai_active = None
        self._ai_active_lead = None
        await super().close()
        fanout = getattr(self, "_fanout_task", None)
        if fanout is not None:
            fanout.cancel()  # the supervisor terminates the node process
        ntp_task = getattr(self, "_ntp_sync_task", None)
        if ntp_task is not None and not ntp_task.done():
            ntp_task.cancel()
        self._cancel_push_fallback()
        home_task = getattr(self, "_home_capture_task", None)
        if home_task is not None and not home_task.done():
            home_task.cancel()
        await self._close_preset_poll()
        ptz = getattr(self, "_ptz", None)
        if ptz is not None:
            await ptz.close()  # reopened lazily if this instance is reused
        light_task = getattr(self, "_light_task", None)
        if light_task is not None:
            light_task.cancel()
            await asyncio.gather(light_task, return_exceptions=True)  # light off first
        light = getattr(self, "_light", None)
        if light is not None:
            await light.close()
            self._light = None
        isp = getattr(self, "_isp", None)
        if isp is not None:
            await isp.close()  # CGI logout (sessions are capped)
        self._reset_settings_sync_state()

        # Empty (not remove) the scratch dir: Core reuses this instance
        # across websocket reconnects and run() writes here again.
        for path in Path(self.snapshot_dir).iterdir():
            if path.is_file():
                path.unlink(missing_ok=True)

    async def get_stream_source(self, stream_index: str) -> str:
        return self.stream_source[stream_index]

    async def is_upstream_healthy(self) -> bool:
        urls = list(dict.fromkeys(self.stream_source.values()))
        return await probe_any_source(urls)
