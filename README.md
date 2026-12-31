<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/brand/dark_logo@3x.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/brand/logo@3x.png">
    <img src="docs/images/brand/logo@3x.png" width="100%" alt="Reolink → UniFi Protect Bridge">
  </picture>
</h1>

I built and maintain this fork so Reolink cameras work in UniFi Protect
as first-class cameras — native adoption, recording and playback, typed
smart detections with real moving boxes, doorbell rings and two-way
audio, and full PTZ — without an AI Port, workarounds, or giving up the
camera's own high-quality stream.

This project started from
[keshavdv/unifi-cam-proxy](https://github.com/keshavdv/unifi-cam-proxy)
and grew through
[woutersteegers/reolink-unifi-protect](https://github.com/woutersteegers/reolink-unifi-protect).
It is now an independent project, owned and maintained here
([@sabaatworld](https://github.com/sabaatworld/reolink-unifi-protect));
it no longer tracks or merges back into its parents. The people who
built the groundwork are credited in [Credits](#credits).

> **Disclaimer:** not affiliated with Ubiquiti or Reolink. The bridge
> emulates a UniFi camera toward your own NVR. Protect updates may
> change the ingest protocol at any time.

## Highlights

- **Native H.265 passthrough** — the camera's HEVC main stream is fed
  to Protect untouched (`-c:v copy`), rewritten on the fly into UniFi's
  proprietary HEVC-in-FLV framing. To our knowledge this is the first
  working H.265 passthrough over the `ubnt_avclient` protocol; earlier
  forks/attempts end in transcode-to-H.264.
- **Full camera identity emulation** — Protect ≥ 3.x recognizes the
  proxy as a real camera model (sysid/platform/firmware), which is
  what unlocks the H.265 "enhanced encoding" capability gate.
- **Typed smart detections & parallel motion events without an AI Port** —
  Person / Vehicle / Animal (`EventSmartDetect`) and general motion
  (`EventAnalytics`) run as independent lifecycles matching native UniFi
  cameras: pixel motion (`MD`) arrives over the same Baichuan push channel
  (port 9000, zero extra camera sessions) and confirmed AI detections also
  maintain an active motion window, with per-object crops and full-frame
  thumbnails valid under Protect 7.3's strict `ds` event schema.
- **Real, frame-aligned detection boxes** — the Baichuan fan-out
  service decodes the camera's own detection rectangles (the same boxes
  the Reolink app draws) and posts them at ~100 ms coalesced cadence
  with frame-aligned `onClockSync` timestamps, non-blocking motion-start
  snapshots, and sustained-evidence movement gating
  (`--ai-movement-confirm-ms`). Events start with real boxes instead of
  a synthetic centred placeholder, with a push-fallback grace period and
  liveness supervision that recovers from upstream drops in-session.
  Native deployments run standalone fan-out units where one Baichuan
  pull carries both a video profile and the boxes (see
  `deploy/native/`); Docker runs the same service supervised in
  boxes-only mode.
- **Doorbells as first-class doorbells** — real rings, call screen and
  thumbnail from the button press (Baichuan push, with a GetEvents
  poll as safety net), plus two-way talk audio in both directions.
- **PTZ with real state** — joystick, zoom (motor steps), tracking
  classes/timeout and Home all sync both ways: Protect-wins on
  connect, camera-wins while connected. Protect reports the camera's
  actual position, preset saves are captured on the camera at the
  saved view (with durable percentage-of-range records), Home syncs
  to the camera's guard point, and unverifiable recalls are logged
  no-ops rather than guesses.
- **Settings that stay in sync** — image settings, Color Night
  Vision/smart spotlight classes, OSD overlay (time/name/logo and
  position), anti-flicker frequency and auto-return (Monitor Point)
  are written to the camera (readback-verified) and patched back into
  Protect when changed on the camera side.
- **Clean audio, fast live view and recovery** — 16 kHz mono AAC audio
  with repaired timestamps (re-encoded to avoid FFmpeg 7's FLV audio
  copy drop), ~1–2 s live-view startup, a 15 s stream silence watchdog
  (checked every 5 s) for fast stall recovery, and snapshots fetched
  without burning an extra RTSP session.
- **Low-latency live view with sound** — `--opus-audio` sends an Opus
  track beside AAC the way UniFi cameras do, so Protect's web viewer plays
  the camera over WebRTC instead of buffered video.
- **Deployment that survives restarts** — Docker reference deployment,
  plus the production native/systemd deployment (below): per-camera
  instances, supervised workers and fan-out units with in-session
  socket/pipe recovery, multi-instance talkback IP binding, durable
  bridge state, automatic log caps and release pruning. Camera, Protect
  and host restarts recover without manual intervention — that is a
  design requirement here, not a hope (see `AGENTS.md`).

Everything is opt-in by flag, and per-camera differences are
configuration (unit flags / env file), never code branches: the same
code serves doorbells, plain cameras and PTZ cameras. The complete
flag reference is in [docs/FLAGS.md](docs/FLAGS.md).

## Tested With

Every camera below has been run against this bridge on real hardware.
"Verified here" rows are from the production deployment maintained in
this repo; the rest are from the parent projects this code descends
from (same code paths, still supported).

| Camera | Used as | Verified end-to-end | Notes |
|---|---|---|---|
| **Reolink E1 Outdoor Pro** (pan/tilt/zoom) | PTZ camera | Adoption as a UniFi AI PTZ model; joystick pan/tilt, zoom (motor steps + percentage), real position reporting in Protect; preset save→camera-preset capture→recall, Home↔guard sync, recalibration + reboot persistence; auto-tracking (person/vehicle, Animal follows People) and Object Stops timeout both directions; spotlight + smart-class sync; OSD, anti-flicker and auto-return sync; talkback both ways; snapshots; reboot forwarding; fan-out boxes on the sub stream (native publisher / Docker boxes-only); bridge/Protect/camera restart recovery | The reference PTZ camera for this fork. Measured geometry for the example config below: pan steps `0,7240` (355° travel), tilt steps `0,945` (50°), zoom 27 steps / 5× |
| **Reolink Video Doorbell WiFi** (current generation) | doorbell | Real rings with call screen + thumbnail, two-way audio both ways (Opus/AAC negotiation), Baichuan push AI events plus visitor-poll safety net, real boxes from the main-stream fan-out (native publisher / Docker boxes-only), per-object crops and full-frame thumbnails, snapshot without extra RTSP sessions, Protect + host (LXC) restart recovery | The reference doorbell for this fork. Boxes are on the **main** stream only on this model (`main` profile) |
| **Reolink Video Doorbell** ×2 (upstream) | front + rear doorbells | Rings, call screen, two-way audio, push AI events, crops/thumbnails, main-stream detection boxes, active/standby failover | Verified in the parent project |
| **Reolink Elite Floodlight WiFi** (dual-lens 180°, 5120×1552 HEVC) | plain camera (upstream development camera) | Native H.265 passthrough (the original proof of the framing), typed detections, boxes via the fan-out's sub-stream mode | Where most of the core pipeline was developed |
| **Reolink E1 Zoom** (pan/tilt + optical zoom) | PTZ camera (upstream) | Joystick and zoom, Home View to preset, push AI events, thumbnails, image-settings writes; adoption as "UVC AI PTZ Industrial" (`--sysid 0xa604 --platform CV25Z`). Its Baichuan boxes were not probed, so no fan-out is used there | Predecessor of the E1 Outdoor Pro work |
| **Reolink RLC-510A** | plain camera (upstream) | Push AI events, thumbnails, H.264 passthrough | |

Controller: **UniFi Protect 7.1.87, 7.2.105 and 7.3.70** on a UDM Pro
(parent-project verification), plus current Protect on this fork's
production deployment. `--reolink-reboot` is confirmed on hardware:
Protect's "restart camera" reboots the real Reolink.

Don't have one of these exact models? The H.265 framing, identity
emulation and event pipeline are model-agnostic, and the AI fan-out
applies to any recent Reolink with on-board detection — probe the
camera first (streams, PTZ capabilities, which Baichuan stream
carries boxes) and configure per-camera differences with flags,
rather than expecting a new model to behave like the reference
cameras above.

Known limits, so nobody assumes more than was checked:

- Boxes travel on the **main** Baichuan stream on doorbells and the
  **sub** stream on some other models; per-camera profile is config
  (`--ai-fanout-profile`, or the fan-out unit's `PROFILE=`) and unverified models should be probed.
- OSD "Bitrate" overlay has no Reolink equivalent and is accepted but
  not applied.
- The smart-detection bridge is wired into the `rtsp` source; the
  other vendored sources (below) stream video/events only.

## Architecture

```
Reolink camera                        Bridge host                                  UniFi Protect NVR
──────────────                        ───────────                                  ─────────────────
RTSP (other profile) ──► ffmpeg worker ──────────► MediaMTX relay ──► bridge ──►  video1 (HQ, native H.265/H.264)
Baichuan :9000 video ──► AI fan-out (Node) ──┬───► (loopback; CFR/       └──────►  video2/3 (LQ)
                         (1 pull = video     │      aligned A/V)
                          + AI boxes)        └───► HTTP sink ──► bridge ────────►  EventSmartDetect (real boxes)
HTTPS/CGI API        ◄───────────────────────────► bridge (snapshots, PTZ, ISP/OSD, spotlight, reboot)
Baichuan :9000 push  ────────────────────────────► bridge (detection start/stop, doorbell button, rings)
Camera speaker       ◄───────────────────────────  bridge ◄──────────────────────  Protect talk audio (UDP/ONVIF)
```

In the native deployment the bridge never pulls the camera directly:
only **two** video-profile pulls hit each camera — one standalone
Baichuan fan-out unit pulls a video profile *plus* the AI boxes
(doorbell: main published directly to the loopback MediaMTX relay; E1:
sub published to a raw loopback path transcoded once by the VAAPI sub
worker), and one ffmpeg worker pulls the other profile over RTSP into
the relay. That fixes A/V alignment, GOP/CFR behaviour and Protect's
5 s stream-start window without extra camera sessions. The Docker
deployment streams straight from the camera and runs the same
`fanout.mjs` service supervised in boxes-only mode.

| Component | What it does |
|---|---|
| `unifi/` | The bridge: speaks `ubnt_avclient` to Protect (adoption, identity, streams, events, rings, talk). Includes the HEVC-in-FLV framing (`hevc_flv.py`), trailer-aligned clock sync (`clock_sync.py`), Reolink drivers (`reolink_ptz.py`, `reolink_isp.py`, `reolink_light.py`, `talkback.py`) and the `rtsp` source with per-camera configuration. |
| `deploy/ai-fanout/` | Small Node service (`fanout.mjs`, TLV decoder in `decode.mjs`, coalesced/deduplicated poster in `posting.mjs`) that subscribes to the camera's Baichuan stream over [nodelink-js](https://github.com/apocaliss92/nodelink-js). Runs standalone as a systemd unit in publisher mode (video + boxes) on native hosts, or supervised by the bridge in boxes-only mode (`--ai-fanout`) in Docker. |
| `deploy/native/` | Production systemd deployment: per-camera unit templates (bridge, MediaMTX relay, workers, and fan-out units) and env examples, MediaMTX configs, and `build-release.sh` / `prune-releases.sh` release tooling (also provisions the journald log cap). |
| `deploy/docker-compose.yml` | Reference Docker deployment wiring bridge + supervised boxes-only fan-out together. |

## Quickstart

### Docker

Requirements:

- `linux/amd64` Docker host on the same network as camera and NVR. For
  the LQ H.265 transcode you need a VA-API/QSV-capable Intel or AMD
  iGPU (`/dev/dri`, with `LIBVA_DRIVER_NAME=iHD` for Intel or
  `radeonsi` for AMD — see [`docs/AMD-VAAPI.md`](docs/AMD-VAAPI.md));
  once Protect's enhanced encoding is on it expects *every* channel
  in HEVC.
- Accurate NTP on the host — Protect silently drops frames if your
  clock drifts by more than ~1 s.
- Reolink camera with RTSP enabled.

The Docker install is two files from the latest GitHub Release plus
the published image. (For a specific release, replace `latest` in
the URLs with its tag, e.g. `v1.0.0`.)

```bash
mkdir -p ~/reolink-bridge && cd ~/reolink-bridge
curl -fsSLO https://github.com/sabaatworld/reolink-unifi-protect/releases/latest/download/docker-compose.yml
curl -fsSL -o .env.example https://github.com/sabaatworld/reolink-unifi-protect/releases/latest/download/default.env.example

# 1. Client certificate (the bridge authenticates to Protect with it)
openssl ecparam -out /tmp/pk.key -name prime256v1 -genkey -noout
openssl req -new -sha256 -key /tmp/pk.key -out /tmp/s.csr \
  -subj "/C=TW/L=Taipei/O=Ubiquiti Networks Inc./OU=devint/CN=camera.ubnt.dev/emailAddress=support@ubnt.com"
openssl x509 -req -sha256 -days 36500 -in /tmp/s.csr -signkey /tmp/pk.key -out /tmp/pub.key
cat /tmp/pk.key /tmp/pub.key > client.pem && rm /tmp/pk.key /tmp/pub.key /tmp/s.csr

# 2. Secrets — copy the template and fill it in (never commit .env):
#    cp .env.example .env
#    NVR_IP=            your Protect NVR
#    ADOPTION_TOKEN=    from https://<NVR_IP>/proxy/protect/api/cameras/manage-payload
#                       (log in first; tokens expire after ~60 minutes)
#    CAM_MAC=           a MAC for the virtual camera (e.g. AA:BB:CC:00:11:22)
#    CAM_IP=            the Reolink's IP
#    CAM_NAME=          display name in Protect
#    CAM_USER=          camera username (usually admin)
#    CAM_PASS=          camera password
#    IMAGE_REF=         optional: which bridge image to pull (see
#                       "Choosing an image tag" below; default 1.0.0)

# 3. Pull and run (public image from GHCR — no local build, no account)
docker compose pull && docker compose up -d
```

The image bundles the Node AI-box fan-out; the bridge spawns and
supervises it (boxes-only mode) inside the same container, so there is
one service to run. The reference `docker-compose.yml` is pre-configured
for a Reolink Elite Floodlight (`5120×1552` HEVC main, `sub` fan-out
profile, Intel `iHD` driver) — edit the identity, resolution, codec and
`--ai-fanout-profile` flags for your camera before adopting. Cloning the
repo is only needed for the native deployment, local builds, and
development — developers building from a checkout can layer the
override:
`docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.build.yml up -d --build`.

Then adopt the camera when it appears in Protect and enable
**enhanced encoding** (H.265) in its settings. Also give the camera a
smart detection zone and enable the detection types you want.

**Important:** Protect caches model/codec/resolution at *adoption*.
If you change any of those flags later, remove the camera in Protect,
put a fresh adoption token in `.env`, and
`docker compose up -d --force-recreate`.

#### Choosing an Image Tag

Set `IMAGE_REF` in `.env` (or the `image:` line) to pick a channel.
A moving tag only changes what a later `docker compose pull` would
download — nothing updates until you pull and recreate.

| Tag | Moves to | Who it's for |
|---|---|---|
| `:latest` | Newest **stable release** only | "Just give me the current release" |
| `:1` (major) | Newest minor/patch within `1.x` | Take non-breaking updates automatically |
| `:1.0` (series) | Newest patch within that series | Stay on 1.0, take fixes automatically |
| `:1.0.0` (exact) | Never — frozen | Cautious production pinning |
| `:edge` | Newest push to `main`, automatically | Testers following development (unsupported) |
| `:sha-<short>` | Never — frozen at that commit | Reproducing one specific snapshot |

`:latest` never follows snapshots — following development means
explicitly using `:edge`. To freeze the exact image bytes, pin by
digest instead of tag:
`IMAGE_REF=ghcr.io/sabaatworld/reolink-unifi-protect@sha256:<digest>`
(find digests with `docker compose images` or on the GitHub package
page). Check what you are actually running with
`docker compose exec <service> unifi-cam-proxy --version` — releases
print their exact version (`1.0.0`), snapshots a derived one
(`1.0.0+5.ga1b2c3d`).

### Native Systemd Deployment (Production)

For an always-on bridge host (my own deployment runs this way on a
small Proxmox LXC), use the templates and release tooling in
[`deploy/native/`](deploy/native/README.md): one isolated instance
per camera (doorbell: 4 active units `media`/`worker-sub`/`fanout`/`bridge`;
E1 PTZ: 5 active units `media`/`worker-main`/`worker-sub`/`fanout`/`bridge`),
a loopback MediaMTX relay, secrets only in a root-owned `0640` env file
(`UNIFI_CAM_PROXY_TOKEN`, `REOLINK_AI_PASSWORD`, `PROTECT_RING_PASSWORD`
read from environment rather than argv), durable preset state under
`StateDirectory=`, automatic journald caps, and releases built/pruned
by `build-release.sh` (never hand-built). Start from
`reolink-doorbell-bridge.service` / `reolink-e1-bridge.service` and
the matching `*.env.example` files, and follow the native README —
identity (model/sysid/platform/firmware) must match verified Protect
evidence before adoption, and capabilities are only advertised after
being exercised end-to-end.

**Multi-camera hosts:** Protect assigns UDP port `7004` for talkback to
every camera, so give each camera instance its own local host IP (e.g. a
second NIC or alias — the bridge binds its advertised `--ip` or the
local route IP rather than `0.0.0.0`). If two NICs share the same
subnet, persist `/etc/sysctl.d/99-dual-nic-arp.conf` with
`arp_ignore = 1` and `arp_announce = 2` on `all`, `eth0`, and `eth1` to
prevent Linux ARP flux from stalling routed camera streams across
instances simultaneously.

## Configuration

Identity flags (`--name`, `--mac`, `--ip`, `--sysid`, `--platform`,
`--fw-version`, `--fw-build`, `--cert`, `--token`, `--host`) come
before the source subcommand; camera behaviour flags follow it:

```
unifi-cam-proxy --host … --mac … --cert … --token … rtsp -s <url> [options]
```

Per-camera values (identity, PTZ ranges/travel, zoom steps/ratio,
tracking steps and animal mode, speeds, home preset vs guard, flicker
auto value, fan-out profile) are **configuration, never code
constants**: they live in that instance's unit flags/env, code
defaults stay neutral, and model-specific measurements live in
[`docs/PROTOCOL-NOTES.md`](docs/PROTOCOL-NOTES.md). The full option
list is in [docs/FLAGS.md](docs/FLAGS.md); the areas below are the
ones worth understanding before enabling flags.

### Doorbells, Push Events and Two-Way Audio

Reolink doorbells work as first-class Protect doorbells: a press
raises a real ring (notification, call screen, thumbnail), talk audio
plays on the doorbell, and AI events arrive over the camera's push
channel rather than by polling its web server. Rings need a local
Protect user scoped to the camera (`--protect-ring-user/-password`);
the visitor poll is a safety net, not the primary path. Details and
the Protect internals they rest on are in
[`docs/DOORBELL.md`](docs/DOORBELL.md).

### Real Detection Boxes, Latency and Why Events Start with Real Boxes

The fan-out (`deploy/ai-fanout/fanout.mjs`) opens the camera's
Baichuan video stream and decodes the per-object class + rectangle TLVs
the camera already computes (on YOLO-World-generation firmware the
`type1`/`type2` semantics are reversed — `type2` is the class; see
PROTOCOL-NOTES §4). It runs always-on so events *start* with real boxes;
a short push-fallback grace (`--ai-push-grace-s`, default 1.5 s) still
starts the event synthetically if boxes don't arrive in time, so a dead
fan-out degrades to events-without-boxes instead of no events.

Key pipeline behaviours:

- **Frame-aligned boxes** — `onClockSync` sends `streamClock` on the
  same trailer-clock timeline as the 16-byte FLV inter-tag trailers
  (`unifi/clock_sync.py`), eliminating the 1–2.5 s wall-clock offset
  caused by relay startup GOP bursts.
- **Low-latency updates without jitter** — boxes are coalesced and
  posted every ~100 ms (`--ai-post-fast-ms` / `AI_POST_FAST_MS`),
  deduplicated by `frameKey` so unchanged frames do not emit duplicate
  `dt=0` track samples, with 400 ms empty/keepalive heartbeats
  (`--ai-post-heartbeat-ms` / `AI_POST_HEARTBEAT_MS`). Motion-start
  snapshots run in a background task so they never block early box
  updates.
- **Sustained-evidence movement gate** — stationary false positives
  (parked cars, scenery) are suppressed until movement crosses
  `--ai-min-movement` and `--ai-movement-box-ratio` and holds for
  `--ai-movement-confirm-ms` (default 200 ms).
- **Resilience & cost** — measured cost is small and CPU-only (~3–7% of
  one core, ~110 MB per camera; the fan-out parses headers, never
  video). Pipe/socket resets (`ECONNRESET`) are caught in-session with
  bounded teardown and 5 s → 60 s backoff; a 30 s frameless session
  ends and retries, and 120 s without progress self-exits for
  supervision (systemd natively; the bridge's supervisor in Docker).
- **Two shapes, one sink** — native deployments run standalone
  `reolink-*-fanout` units (one Baichuan pull publishes a video profile
  to the relay *and* posts boxes to `--ai-sink-port`; doorbell: `main`,
  E1: `sub`). Docker runs `fanout.mjs` supervised in boxes-only mode
  (`--ai-fanout --ai-fanout-profile <main|sub>`). See
  [`deploy/native/README.md`](deploy/native/README.md).

### PTZ: Position, Presets, Home and Tracking

With `--ptz`, Protect's joystick/zoom/tracking/Home drive the camera
and the camera's real motor position is reported back
(`GetPtzCurPos` + zoom steps; degrees use the configured
travel ÷ range gear ratio). The sync rules mirror native cameras:

- **Protect-wins at connect, camera-wins while connected** — stored
  Protect settings are applied on (re)connect; a periodic poll then
  derives camera state (tracking classes incl. the Animal bit's
  per-camera mode, timeout snapped to the camera's discrete steps,
  zoom) and patches Protect back.
- **Presets** — saving a preset in Protect is detected (wire payload
  and/or presets-API poll), the camera captures its own preset at
  exactly that view (with a preview thumbnail stored on the camera,
  as in the Reolink UI; Home saves likewise refresh the guard
  preview), and a durable record (steps + percentage of the
  configured range, 2 dp) is kept under `StateDirectory=`. Renames in
  Protect are synced to the camera preset's name (the camera has no
  rename-only operation, so this happens with the camera provably at
  that preset — in place if it is already there, after a recall
  lands there, or via a settle-verified there-and-back tour: you
  will see the camera jog to the preset, rename it, and return; this
  can also happen at startup for renames made while the bridge was
  down). Deleting a preset in Protect deletes its bridge-captured
  camera preset (manual Reolink presets are kept); deleting a middle
  preset renumbers later ones in Protect, but they keep their camera
  presets and still recall. If a save was missed because you jogged
  away too fast, jog back to the exact view and a later poll captures
  it. Recall acts only through readback-verified camera presets,
  mapping the saved percentage into the camera's *current* range —
  no pulse jogging, no guessing: unverifiable means logged no-op.
- **Home** — with `--ptz-home-guard`, Home recall goes to the
  camera's guard point and Protect Home saves capture the current
  view as that guard point, so the two never drift apart.

The full both-sides protocol record (payloads, calibration
measurements, detector behaviour) is in
[`docs/PROTOCOL-NOTES.md`](docs/PROTOCOL-NOTES.md) §6.

### Image, Spotlight, OSD and Auto-Return Sync

`--reolink-isp` writes Protect's image settings to the camera
(readback-verified). On top of that: Color Night Vision selects
Reolink Night Smart Mode and forces its smart-trigger classes on;
Overlay Information maps to the camera OSD (time/name/logo + corner);
Frequency maps Auto/50/60 to the camera's anti-flicker values
(per-camera `--flicker-auto-value`); Auto Return maps to the
camera's Monitor Point timer, which stays the operative return-home
authority. Camera-side changes patch back into Protect within one
poll cycle.

### Protect 7.3.x Compatibility

Protect 7.3 moved smart-detect handling into a native `ds` daemon
with a strict event schema. Frames that do not match are dropped
with a misleading "not expected over avclient" error. This bridge is
compatible with it; what changed, how to debug it from `ds`'s own
log, and the PTZ findings are in
[`docs/PROTECT-7.3.md`](docs/PROTECT-7.3.md).

## Using the Bridge, Step by Step

**Pick a deployment.** Docker (above) is the fastest way to evaluate
or run one camera. The native systemd deployment is what I run in
production: use it when the bridge must survive host reboots
unattended, when you run several cameras (one independent instance
per camera — a doorbell and a PTZ camera never share fate), or when
the camera needs worker-side stream fixing (CFR/GOP alignment,
audio normalisation) that Docker passthrough cannot do.

**Before adopting, check:**

- RTSP is enabled on the camera, and its two stream profiles are set
  the way you want Protect to record them (the bridge advertises
  what it is actually fed — main = High, sub = Medium/Low).
- NTP is accurate on the bridge host *and* the camera's clock is
  sane; Protect drops frames from drifting clocks.
- For HEVC low channels, the host iGPU is passed through
  (`/dev/dri`) and usable from the container/service.
- You have a *fresh* adoption token (they expire after ~60 minutes)
  and the identity tuple (model/sysid/platform/firmware) matches a
  real Protect camera model — copy it from a genuine camera's
  evidence, don't guess it. Protect caches identity/codec/resolution
  at adoption; changing flags later means removing and re-adopting
  the camera in Protect.

**In Protect, after adoption:**

1. Enable **Enhanced Encoding** (H.265) — the bridge is built for it.
2. Create a smart detection zone and enable the detection types you
   want (Person/Vehicle/Animal); events with boxes need the zone
   semantics Protect already provides. Walk-test and verify boxes start
   on-frame (not lagging 1–2 s behind motion or starting as a centred
   placeholder).
3. Doorbells: create the scoped local Protect user for rings, then
   test a real press (call screen + thumbnail, not just a log line)
   and talk in both directions. If talk is silent one way, check
   that only the negotiated UDP port from the NVR is allowed through
   the host firewall. On multi-camera hosts, verify each instance has
   its own local host IP and (if two NICs share a subnet) `arp_ignore=1`
   / `arp_announce=2` is set.
4. PTZ cameras: jog to your Home view and save it as Home once;
   save each preset *at* its exact view (the bridge captures the
   camera preset then — moving afterwards within the capture window
   is detected and skipped); test auto-tracking toggles and the
   timeout slider in both directions; remember Animal tracking has
   no Protect toggle — it follows People by default
   (`--ptz-tracking-animal-mode link-person`).
5. Restart things on purpose once — bridge service, fan-out unit,
   Protect, camera — and confirm streams, boxes, rings, PTZ and
   settings recover in sync with no manual fixing. That restart proof
   is the acceptance test this project is held to.

**Example: E1 Outdoor Pro instance (native/systemd).** Illustrative
flag values for the reference PTZ camera; identity and secrets
(`UNIFI_CAM_PROXY_TOKEN`, `REOLINK_AI_PASSWORD`, `PROTECT_RING_PASSWORD`)
come from the protected env file, never from CLI argv or the repo:

```
--reolink-scheme http --ptz --ptz-home-guard --spotlight --speaker --talkback-bridge
--ptz-zoom-steps 27 --ptz-zoom-ratio 5
--ptz-range-pan 0,7240 --ptz-range-tilt 0,945
--ptz-pan-travel-deg 355 --ptz-tilt-travel-deg 50
--ptz-tracking-timeout-steps 10,20,30,60 --ptz-tracking-animal-mode link-person
--ptz-auto-track-vehicle --ptz-move-max-speed 18
--ptz-zoom-speed-far 14 --ptz-zoom-speed-near 8 --flicker-auto-value Other
--reolink-push-ai --reolink-snapshot --reolink-isp --reolink-reboot
--protect-ring-user <local-protect-user>
--ai-classes person,vehicle,animal --ai-min-confidence 0.75
--ai-min-movement 10 --ai-movement-box-ratio 0.25
--ai-sink-port <port> --http-bind-address 127.0.0.1
# native: fed by reolink-e1-fanout.service (Docker: --ai-fanout --ai-fanout-profile sub)
```

Doorbell instances instead use `--doorbell --speaker --talkback-bridge
--flicker-auto-value Other --reolink-push-button --reolink-push-ai
--reolink-visitor-poll --reolink-snapshot --reolink-isp --reolink-reboot
--protect-ring-user <local-protect-user>` (with `PROTECT_RING_PASSWORD`
in the env file) and a `main`-profile fan-out, per
[`deploy/native/README.md`](deploy/native/README.md).

## Troubleshooting

| Symptom | Likely cause / first check |
|---|---|
| Protect shows the camera but no video, or `VUNK`/unknown codec in Protect's log | Codec framing or identity mismatch — re-check `--hi-codec`/identity flags against what the camera actually sends, and re-adopt after changing them (Protect caches at adoption) |
| Live view starts, then stalls/reconnects every few seconds; recordings fine | Sub-stream GOP/CFR mismatch — the worker must re-encode sub to constant frame rate with a ~1 s GOP (see native README); check `--lo-fps` matches the worker |
| Bottom half of live video flat grey/green, recordings clean | Multi-slice frames from the sub encoder — keep exactly one slice per frame (`sliced-threads=0` in the worker) |
| Audio crackle, silence, or A/V offset by seconds | FFmpeg 7 drops copied Reolink AAC in FLV — re-encode audio (`-ar 16000 -ac 1 -c:a aac -b:a 32k` in `--ffmpeg-args` / `--lo-audio-args`), keep workers/relay in front of the bridge on native hosts, and check NTP |
| Simultaneous 15–30 s stream stalls across multiple cameras on one host | Dual-NIC ARP flux on a shared subnet — persist `/etc/sysctl.d/99-dual-nic-arp.conf` with `arp_ignore=1` and `arp_announce=2` on `all`, `eth0`, `eth1` (see [`deploy/native/README.md`](deploy/native/README.md)) |
| Events recorded but no Person/Animal/Vehicle filter hits, or `ds` logs schema rejections | Protect 7.3 event-schema issue — work through [`docs/PROTECT-7.3.md`](docs/PROTECT-7.3.md) (descriptor/crop schema) |
| Boxes are a synthetic centred rectangle, lag behind video, or never arrive | Check fan-out status and profile (doorbells: `main`; many others: `sub`), confirm NTP and trailer-aligned `clock_sync.py` (fixes 1–2.5 s GOP-burst offset), and tune `--ai-movement-confirm-ms` / `--ai-min-movement` if brief entries are filtered out |
| Doorbell press doesn't ring | Push session down *and* visitor poll unset, missing/wrong ring user, or the 10 s dedup eating a real second press — check journal for push/visitor lines |
| Talk works one way only, or UDP 7004 `Address already in use` | Allow only Protect's negotiated UDP talk port from the NVR in the host firewall, and confirm `--speaker --talkback-bridge`. On multi-camera hosts, give each instance its own local host IP (`--ip`) so two bridges do not collide on UDP 7004 |
| PTZ preset recall doesn't move | By design unless a camera preset was captured/verified for that slot — save the preset at the exact view first; the journal logs why a recall was skipped |
| PTZ moves but Protect's reported position/degrees look wrong | Per-camera geometry unset or wrong — set `--ptz-range-*` / `--ptz-*-travel-deg` for that model (recall acts on steps regardless) |
| Streams respawn-loop right after adoption | Camera RTSP session cap (WiFi models allow very few) — use the snapshot URL/API instead of extra RTSP pulls, and remove duplicate bridge instances pulling the same camera |
| CGI writes "succeed" but the camera ignores them | Known firmware behaviour for nested `SetAiCfg` writes — this bridge uses verified flat writes with readback; if you probe by hand, always read back |

Logs: the bridge and fan-out log only to the journal (native) or
container logs (Docker). Journald is capped automatically on native
hosts (100M/14 days by default, env-tunable — see
[`deploy/native/README.md`](deploy/native/README.md)).

## Updating and Rollback

- **Docker:** `docker compose pull && docker compose up -d` moves
  you to whatever your `IMAGE_REF` tag currently points at — a
  floating series tag (`:1.0`) takes new patches automatically, an
  exact tag (`:1.0.0`) or digest pin never moves until you change
  it. Switching channels (e.g. from `:latest` to `:edge`) is just
  editing `IMAGE_REF` and pulling again. Roll back by setting
  `IMAGE_REF` to the previous exact version/digest and pulling;
  published tags are never moved, so the previous release is always
  still there. Snapshots (`:edge`/`:sha-…`) are unsupported test
  builds — run a stable release in production. If you changed
  identity/codec flags, remove + re-adopt in Protect as above.
  Releases and their changes are listed in
  [`CHANGELOG.md`](CHANGELOG.md) and on the GitHub Releases page.
- **Native:** there are no downloadable native bundles by design —
  check out the release tag you want, stage that source tree, and
  follow `deploy/native/README.md`'s rsync +
  `build-release.sh <instance> <release> <source-dir>` flow on the
  host (it tests, builds, switches `current`, restarts, prunes old
  releases — newest 2 + current are kept, weekly timer included).
  Roll back by re-running it for the previous release or pointing
  `current` back before pruning removes it. Bridge-local state
  (preset records) lives under `StateDirectory=` and survives
  releases and restarts.
- **Protect/camera firmware changes** are the main external risk:
  re-run the restart + feature checks above after upgrading either.

## Other Camera Sources

The upstream sources (Amcrest, Dahua, Hikvision, Frigate, Reolink
NVR, generic RTSP) are still present and benefit from the
identity/codec work — see [`docs/sources/`](docs/sources) for their
per-source options. The Reolink smart-detection/PTZ bridge is wired
into the `rtsp` source.

## Repository Layout

| Path | What it is |
|---|---|
| `unifi/` | Bridge code (Protect client, streamers, Reolink drivers) |
| `deploy/ai-fanout/` | Node Baichuan AI-box fan-out service (publisher + boxes-only modes) |
| `deploy/native/` | systemd deployment templates + release/prune tooling |
| `deploy/docker-compose.yml` | Reference Docker deployment (pulls the GHCR image; `docker-compose.build.yml` builds locally) |
| `CHANGELOG.md` / `RELEASING.md` | Release history / how releases are cut |
| `tests/` | Unit tests (firmware-simulating tests encode real camera write semantics) |
| `docs/*.md` | Product docs: flags, protocol notes, doorbell, Protect 7.3, AMD VA-API |
| `docs/images/` | SVG branding sources and rendered PNG variants in `docs/images/brand/` |
| `scripts/` | Helper scripts (`cut-release.sh`, `extract_changelog.py`, `generate_branding.sh`, `vaapi-smoke-test.sh`) |

## Development

```bash
black --check unifi tests
python -m pytest
node --test deploy/ai-fanout/*.test.mjs
```

Regenerate README/branding PNG variants from `docs/images/*.svg` with
`scripts/generate_branding.sh` (requires `rsvg-convert` from `librsvg`).

Deployments go through `deploy/native/build-release.sh` on the host
—it runs the suite, builds the release, switches `current`, restarts
and prunes. Tagged GitHub releases (Docker image + changelog) are cut
with `scripts/cut-release.sh`; the process is documented in
[`RELEASING.md`](RELEASING.md). Never hand-build releases, and never edit Protect's
on-device state to fake a result: verify at every boundary (Protect
API/DB ↔ bridge journal ↔ camera readback ↔ camera UI). The working
rules agents and contributors follow are in [`AGENTS.md`](AGENTS.md).

## Credits

This project is owned and maintained by **Sabaat Ahmad**
([@sabaatworld](https://github.com/sabaatworld)). My work on it
includes the production native deployments (doorbell and E1 PTZ
instances on their own stacks), E1 enrollment and qualification,
two-way settings sync (spotlight classes, OSD, anti-flicker,
auto-return), the PTZ presets/position/Home rework (real position
reporting, save-time camera-preset capture, durable percentage
records, guard sync), always-on AI fan-out boxes with push-fallback grace
and liveness supervision, per-camera configuration for PTZ geometry
and tracking, deployment hygiene (release pruning, automatic journald
caps, durable state), and assembling this repo's documentation history.

It stands on the parents it forked from, whose authors I credit here:

- [Keshav Varma](https://github.com/keshavdv) —
  [keshavdv/unifi-cam-proxy](https://github.com/keshavdv/unifi-cam-proxy),
  the original proxy this project started from (MIT).
- [Wouter Steegers (@woutersteegers)](https://github.com/woutersteegers) —
  maintainer of the parent reolink-unifi-protect project; the H.265
  passthrough, camera identity emulation, Baichuan AI detections,
  Intel QSV transcoding and stream watchdog.
- [Andy Drag (@andy83-projects)](https://github.com/andy83-projects) —
  doorbell, two-way audio, PTZ, spotlight, the Protect 7.3 event
  schema fixes and AMD VA-API support, merged into the parent project
  in [#9](https://github.com/woutersteegers/reolink-unifi-protect/pull/9).
- [@jikdoc](https://github.com/jikdoc) — snapshot, push-event and
  credential fixes, the Debian runtime upgrade, and audio/scaling
  controls.

Also acknowledged: [apocaliss92/nodelink-js](https://github.com/apocaliss92/nodelink-js)
for Baichuan protocol transport and the detection-TLV walker our
decoder is derived from; the redalert unifi-cam-proxy fork's
wire-format captures; and
[unifi-rtsp-converter](https://github.com/MicahZoltu/unifi-rtsp-converter)'s
decompiled-Protect research, which informed the ingest analysis.

The full commit-based contributor list is in
[GitHub Contributors](https://github.com/sabaatworld/reolink-unifi-protect/graphs/contributors).

## License

MIT — see [LICENSE](LICENSE).

- Original work © 2023 Keshav Varma
- Modifications © 2026 Wouter Steegers
- Further modifications © 2026 andy83-projects
- Modifications in this fork © 2026 Sabaat Ahmad
