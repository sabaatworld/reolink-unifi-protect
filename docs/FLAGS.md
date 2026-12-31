# Flag Reference

Every option of the `rtsp` source, generated from the argument parser. **New** marks options that are not in the upstream project
([woutersteegers/reolink-unifi-protect](https://github.com/woutersteegers/reolink-unifi-protect)). Pass them after the `rtsp` subcommand:
`unifi-cam-proxy --host … --mac … --cert … --token … rtsp -s <url> [options]`. Identity flags (`--sysid`, `--platform`,
`--fw-version`, `--fw-build`, `--name`, `--ip`) are top-level and come before `rtsp`; see the README quickstart.

## Streams, Codecs and Transcoding

| Flag | Default | New | What it does |
|---|---|---|---|
| `--ffmpeg-args`, `-f` | `-c:v copy -ar 32000 -ac 1 -codec:a aac -b:a 32k` |  | Transcoding args for `ffmpeg -i <src> <args> <dst>` |
| `--rtsp-transport` | `tcp` |  | RTSP transport protocol used by stream |
| `--hw-transcode` | off |  | Hardware-transcode the high stream to H.264 using --hw-backend |
| `--hw-backend` | `qsv` | **New** | `qsv` for Intel, `vaapi` for AMD/Mesa; selecting a backend alone does not enable encoding. See [AMD GPU setup](AMD-VAAPI.md) |
| `--hw-device` | `/dev/dri/renderD128` |  | DRM render node for hardware transcoding |
| `--transcode-width` | `2560` |  | Output width for --hw-transcode (height from --transcode-height) |
| `--transcode-height` | `776` |  | Output height for --hw-transcode |
| `--transcode-bitrate` | `6M` |  | Target bitrate for the hardware H.264 encode |
| `--hi-codec` | `h264` |  | Codec ACTUALLY carried by the high-quality stream (video1) |
| `--hi-width` | `1920` |  |  |
| `--hi-height` | `1080` |  |  |
| `--hi-fps` | `15` |  |  |
| `--lo-codec` | `h264` |  | Codec actually carried by the medium/low streams (video2/3) |
| `--lo-width` | `1280` |  |  |
| `--lo-height` | `720` |  |  |
| `--lo-fps` | `15` |  |  |
| `--lo-h265-transcode` | off |  | Hardware-transcode the medium/low channels to H.265 using --hw-backend |
| `--lo-transcode-bitrate` | `1M` |  | Bitrate for --lo-h265-transcode |
| `--lo-scale` | off | **New** | Scale lower hardware-transcoded channels with Intel QSV or VA-API. Requires `--lo-h265-transcode`; a shared relay provides one upstream connection. |
| `--lo-audio-args` | backend default | **New** | Audio override for lower H.265 transcodes only; QSV defaults to copy, VA-API to AAC 16k mono. See runtime migration guide for FFmpeg 7. |
| `--vaapi-driver` | auto | **New** | Optional libva driver override, e.g. `iHD` or `radeonsi`; does not enable encoding. |
| `--opus-audio` | off | **New** | Send an Opus track beside AAC on every channel and advertise it, so Protect's web viewer uses its low-latency WebRTC player. The AAC audio, and so what is recorded, is the same; live sound takes the same audio filter and track. Needs an ffmpeg with libopus; ignored with a warning under `--no-audio` or `-an`. |
| `--no-audio` | off | **New** | Send video only on every channel (for cameras whose audio timestamps stall the FLV muxer) |
| `--source`, `-s` |  |  | Source(s) for up to three streams in order of descending quality |
| `--offline-timeout` | `30.0` | **New** | Seconds upstream camera sources must remain continuously unreachable before closing the Protect WSS connection so Protect marks the camera Offline (`0` disables) |
| `--offline-poll-interval` | `5.0` | **New** | Seconds between upstream camera health probes when streams are idle/stalled or while waiting for an offline camera to recover |
| `--http-api` | `0` |  | Specify a port number to enable the HTTP API (default: disabled) |
| `--snapshot-url`, `-i` |  |  | HTTP endpoint to fetch snapshot image from |

## AI Detections (Reolink)

| Flag | Default | New | What it does |
|---|---|---|---|
| `--reolink-ai-host` |  |  | Camera IP; enables polling GetAiState over HTTPS |
| `--reolink-ai-user` | `admin` |  |  |
| `--reolink-ai-password` |  |  |  |
| `--reolink-ai-interval` | `1.0` |  | Seconds between GetAiState polls |
| `--reolink-push-ai` | off | **New** | Drive AI detections (person/vehicle/animal) from Baichuan push instead of polling GetAiState; implies the push connection |
| `--reolink-push-motion` / `--no-reolink-push-motion` | auto (on with `--reolink-push-ai`) | **New** | Drive Protect motion events (`EventAnalytics`) from Reolink Baichuan pixel-motion (`MD`) push over the existing push connection; confirmed AI detections also maintain a parallel motion window |
| `--ai-min-confidence` | `0.75` |  | Ignore AI detections below this confidence (0-1) |
| `--ai-min-movement` | `10` |  | Suppress boxes until they move this far (0-1000 units; kills stationary false positives like buildings; 0 disables) |
| `--ai-movement-box-ratio` | `0.25` |  | Movement must also exceed this fraction of the box's smaller side, so box-size jitter on large static objects doesn't count as motion (0 = use --ai-min-movement only) |
| `--ai-movement-confirm-ms` | `200` (effective) | **New** | Milliseconds qualifying movement must be sustained (at the ~100 ms post rate) before a track counts as moving. Rollback combo: `--ai-post-fast-ms 400 --ai-movement-confirm-ms 800` approximates legacy behavior |
| `--ai-post-fast-ms` | `100` | **New** | Supervised fan-out post interval while boxes are present/changed |
| `--ai-post-heartbeat-ms` | `400` | **New** | Supervised fan-out heartbeat interval for unchanged/empty box reports |
| `--ai-classes` | `person,vehicle,animal` |  | Detection classes to forward, in priority order |
| `--ai-confidence-overrides` |  |  | Per-class minimum confidence, e.g. 'animal=0.9' — for classes the camera misfires on (a person read as dog_cat) |

## Real Detection Boxes (Fan-out)

| Flag | Default | New | What it does |
|---|---|---|---|
| `--ai-sink-port` | `0` |  | Port to receive AI box reports from a fan-out service (defaults to loopback 8099 with --ai-fanout) |
| `--ai-fanout` | off | **New** | Run the bundled Baichuan box fan-out in boxes-only mode (Node, in the image; the stream is always on) so events carry the camera's real moving detection boxes and per-object crops. Needs --reolink-ai-host; the standby replica never starts it |
| `--ai-fanout-profile` | `main` | **New** | Baichuan stream the boxes are read from. Doorbells carry them on the main stream only |
| `--ai-push-grace-s` | `1.5` | **New** | When a fan-out sink is configured: seconds a Baichuan push waits for real boxes to start the event before falling back to a synthetic start, so a dead/stale fan-out sink still yields events. `0` = immediate synthetic (pre-grace behaviour); clear-during-grace cancels |
| `--ai-fanout-path` | `/opt/ai-fanout/fanout.mjs` | **New** | Where the fan-out script lives in the image |

Two fan-out shapes feed the same sink and contract:
publisher units (`reolink-*-fanout`, native deployments: one pull
carries a video profile to MediaMTX plus the boxes; the bridge
passes only `--ai-sink-port`) and the supervised boxes-only fan-out
above (Docker: no relay to publish to, so the bridge spawns it,
always on, streaming only for headers). There is no on-demand
mode — boxes always may start/end events, and scene gates
(confidence/stationary movement) apply to every report. Caveat:
`--ai-post-fast-ms`/`--ai-post-heartbeat-ms` only
reach the *supervised* fan-out's environment — on publisher-unit
instances tune cadence via `AI_POST_FAST_MS` /
`AI_POST_HEARTBEAT_MS` in the unit's `Environment=` lines (the
rollback combo above therefore means editing the unit there, then
restarting the fan-out unit). Supervised wedge watchdog: 120 s
without a sink report (the fan-out posts only during an active
session, so a camera outage legitimately looks silent meanwhile).

## Doorbells, Rings and Two-Way Audio

| Flag | Default | New | What it does |
|---|---|---|---|
| `--doorbell` | off | **New** | Advertise the camera as a doorbell (featureFlags.doorbell) |
| `--reolink-push-button` | off | **New** | Detect the doorbell button from Baichuan push (port 9000, no HTTPS) instead of polling GetEvents |
| `--reolink-visitor-poll` | off | **New** | Poll GetEvents on --reolink-ai-host for doorbell button presses |
| `--reolink-ntp-sync-interval` | `0` (off) | **New** | Seconds between forced Reolink NTP syncs (`SetNtp` `synchronize=1`, preserving the camera's configured NTP server; needs `--reolink-ai-host`) |
| `--reolink-visitor-interval` | `1.0` | **New** | Seconds between GetEvents visitor polls |
| `--protect-ring-user` |  | **New** | Local Protect user used to log in and ring on a button press |
| `--protect-ring-password` |  | **New** |  |
| `--speaker` | off | **New** | Advertise hasSpeaker and log Protect's talkback audio (experiment) |
| `--talkback-bridge` | off | **New** | Play Protect's talkback audio on the camera speaker (needs --speaker) |

## PTZ, Image Settings and Reboot

| Flag | Default | New | What it does |
|---|---|---|---|
| `--ptz` | off | **New** | Advertise a pan/tilt/zoom camera so Protect shows its PTZ controls |
| `--ptz-home-preset` | `0` | **New** | Reolink preset id the camera returns to for Protect's Home View (0 is the camera's 'default' preset) |
| `--ptz-home-guard` | off | **New** | Protect's Home View drives the camera to its saved guard position (SetPtzGuard toPos) instead of a preset; for cameras with no saved presets. Protect Home saves also capture the current view as the camera guard point (`setPos`) so the two stay in sync |
| `--ptz-preset-map` | | **New** | Explicit Protect-index:camera-preset-id map (e.g. `1:0,2:1`); mapped slots recall via camera preset (`ToPos`, readback-verified first) and win over derived ids |
| `--ptz-preset-id-offset` | `0` | **New** | Camera preset id = Protect index + offset when capturing at save time (0-based ids here; 1-based models set 1) |
| `--ptz-preset-fast-window-s` | `20.0` | **New** | Seconds of 1 s-interval preset polling after each `GetCurrentPosition` prompt; 0 disables the fast window (slow 60 s poll still detects saves) |
| `--preset-state-file` | | **New** | Durable preset-records JSON path (default `$STATE_DIRECTORY/preset-records.json` under `StateDirectory=`; else in-memory only) |
| `--ptz-zoom-steps` | `0` | **New** | Advertise optical zoom with this many motor steps (Protect's slider range and zoomPosition pushes); 0 = do not advertise (slider shows 1x) |
| `--ptz-zoom-ratio` | `0` | **New** | Advertised maximum optical zoom ratio for Protect's slider labels (e.g. 5 for a 5x lens); 0 advertises 1 |
| `--ptz-range-pan` / `--ptz-range-tilt` | unset | **New** | Motor-step ranges (`min,max`) measured for this camera (operational endstops; E1 values in PROTOCOL-NOTES §6.4); used for per-preset percentage records and degree scales; unset/invalid disables that axis |
| `--ptz-pan-travel-deg` / `--ptz-tilt-travel-deg` | `0` | **New** | Total pan/tilt travel in degrees for this camera (manufacturer figure); degree scale = travel ÷ configured range; 0/unset uses the fallback scale (Protect degree display only — recall acts on steps) |
| `--ptz-tracking-timeout-steps` | `10,20,30,60` | **New** | Camera's allowed Object Stops values (comma-separated seconds); Protect's continuous timeout slider snaps to the nearest step, ties lower |
| `--ptz-tracking-animal-mode` | `link-person` | **New** | How the camera's Animal tracking bit is derived on Protect applies: `link-person` (follows the people bit — Protect has no Animal toggle), `preserve` (leave camera bit), `exact` (from applied classes), `off` (always clear) |
| `--ptz-auto-track-vehicle` / `--no-ptz-auto-track-vehicle` | on | **New** | Advertise PTZ vehicle auto-tracking to Protect; disable for cameras that cannot track vehicles |
| `--ptz-move-max-speed` | `18` | **New** | Joystick move speed cap (Reolink 1–64); lower avoids overshoot from HTTP latency |
| `--ptz-zoom-speed-far` / `--ptz-zoom-speed-near` | `14` / `8` | **New** | Zoom motor speeds far from / near the target step position |
| `--spotlight` | off | **New** | Advertise a spotlight so Protect's light action switches the Reolink's white LED on for the requested time; Protect's Color Night Vision toggle also selects the camera's Night Smart Mode and forces its smart-trigger classes (person/vehicle/animal) on, readback-verified (needs --reolink-ai-host) |
| `--spotlight-brightness` | none | **New** | Brightness 0-100 when Protect turns the spotlight on (default: keep the camera's own setting) |
| `--spotlight-default-seconds` | `15` | **New** | How long the spotlight stays on when neither the request nor Protect's 'turn off after no motion' slider gives a duration |
| `--reolink-isp` | off | **New** | Write Protect's image settings (brightness, contrast, WDR, ...) to the camera when they change, including Frequency Setting (aeMode → antiFlicker) and Overlay Information (→ camera OSD: date/name/watermark + position); Reolink-side changes patch back into Protect via the state-sync poll (needs --reolink-ai-host) |
| `--flicker-auto-value` | `Other` | **New** | Reolink antiFlicker value written when Protect's Frequency Setting is Auto (`aeMode` auto): `Other`, `50HZ` or `60HZ`; per-camera config (needs --reolink-isp) |
| `--reolink-reboot` | off | **New** | Reboot the Reolink camera when Protect's restart camera is used (needs --reolink-ai-host) |
| `--reolink-scheme` | `https` | **New** | Scheme for the camera's web API on --reolink-ai-host (use `http` when the camera's HTTPS is turned off) |
| `--reolink-snapshot` | off | **New** | Fetch snapshots from --reolink-ai-host with a token login instead of --snapshot-url; works with passwords that break user/password URLs |
