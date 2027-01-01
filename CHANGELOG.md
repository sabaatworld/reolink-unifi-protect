# Changelog

All notable changes to this project are documented here, following
[Keep a Changelog](https://keepachangelog.com/). Sections: Added,
Changed, Deprecated, Removed, Fixed, Security. Empty ones are omitted.

## [Unreleased]

- _Nothing yet._

## [1.1.0] - 2027-01-01

1.1.0, not 1.0.1: adds Opus live audio, offline detection and motion events;
nothing you need to change.

### Added

- `--opus-audio` sends an Opus track beside AAC, so UniFi Protect's web viewer
  plays the camera over WebRTC instead of buffered video, with less delay.
  Recordings keep the same AAC audio. Off by default; the native bridge units
  now set it. It needs an ffmpeg with libopus.
- A camera that stops answering is shown as Offline in Protect and comes back
  on its own. `--offline-timeout` (default 30 s, `0` turns it off) and
  `--offline-poll-interval` tune it.
- General motion events from the camera's pixel motion, beside person, vehicle
  and animal detections, so Protect's motion timeline and motion state work.
  On with `--reolink-push-ai`; `--no-reolink-push-motion` turns it off.

### Changed

- The native fan-out units no longer set `VIDEO_FPS`, and it is no longer
  read. A unit that still sets it keeps working.

### Fixed

- A fan-out stream no longer falls behind live after the camera's audio drops
  out, as it does when talking through the camera.
- Live view and recordings no longer get bunched or jumping audio, or lose
  frames that arrived late after a short stall.
- Video frames are kept at least 2 ms apart, so UniFi Protect's live view no
  longer loses frames that shared a timestamp.
- Streams no longer freeze or drop after about 13 hours of running.
- The camera's Protect setting for motion detection is now honoured.

When going back to a release without `--opus-audio`, remove that flag from the
bridge unit first, or the older release exits on it.

Tested with: Reolink Video Doorbell WiFi and E1 Outdoor Pro on a UDM Pro
(native systemd deployment; 711 Python and 36 Node tests); Opus live view with
Protect UI 7.4. Not tested: the Docker image on real cameras, that the 2 ms
frame spacing ends the frozen live tile, or a run past 13 hours since the
timestamp fixes.
## [1.0.0] - 2026-12-17

Initial `v1.0.0` release of this fork (first tagged release of the
native Reolink → UniFi Protect bridge; the inherited `0.3.0` was never
released here).

### Added

- **Native systemd deployment stack (`deploy/native/`):** isolated
  per-camera instances for Reolink Video Doorbell WiFi and Reolink E1
  Outdoor Pro PTZ with loopback MediaMTX relays, ffmpeg workers,
  environment-file secret loading, durable `StateDirectory` preset
  records, automatic journald caps, and `build-release.sh` /
  `prune-releases.sh` release tooling.
- **Baichuan AI fan-out service (`deploy/ai-fanout/fanout.mjs`):**
  single Baichuan pull per camera carrying a published video profile
  (doorbell main, E1 sub) plus decoded AI detection boxes on native
  deployments, and supervised boxes-only mode (`--ai-fanout`) in Docker.
  Includes 100 ms coalesced posting, `frameKey` deduplication, 400 ms
  heartbeats, observation timestamps, sticky frame-size latch, and
  sustained-evidence movement gating (`--ai-movement-confirm-ms`).
- **Two-way PTZ, presets, and settings sync:** real motor position and
  zoom reporting, save-time camera preset capture with preview
  thumbnails, preset rename sync, deletion reconciliation, Home ↔ guard
  point sync, auto-tracking classes/timeout sync, plus ISP, spotlight /
  Color Night Vision, OSD overlay, anti-flicker, and auto-return sync.
- **Boot-time firmware version sync and cache (`unifi/cams/base.py`,
  `unifi/cams/rtsp.py`):** in `--sysid` short-version mode, selects the
  highest valid `X.Y.Z` across `--fw-version`,
  `${STATE_DIRECTORY}/firmware.json`, and Protect's camera API (with a
  60 s cooldown), persisting updates atomically across restarts.
- **Opt-in periodic Reolink NTP sync (`--reolink-ntp-sync-interval`):**
  reuses the shared `ReolinkIsp` CGI session to trigger `SetNtp`
  (`synchronize: 1`) at a configured interval while preserving each
  camera's configured NTP server.
- **Gated release and versioning tooling:** `scripts/cut-release.sh`,
  `scripts/extract_changelog.py`, GHCR image publishing workflow
  (`image.yml`), and repo branding assets (`docs/images/`,
  `scripts/generate_branding.sh`).

### Fixed

- **Frame-aligned AI boxes (`unifi/clock_sync.py`):** `onClockSync`
  `streamClock` now shares the 16-byte inter-tag trailer clock,
  eliminating the 1–2.5 s wall-clock offset caused by relay startup GOP
  bursts.
- **Non-blocking motion-start snapshots (`unifi/cams/base.py`):**
  moved snapshot capture to a background task with bounded stop wait and
  cleanup cancellation, removing the ~850 ms stall between initial box
  updates.
- **Fan-out socket/pipe resilience (`deploy/ai-fanout/fanout.mjs`):**
  added error listeners on all ffmpeg stdio pipes and `api.client`,
  bounded teardown of `stream.stop()` and `api.close()`, and in-session
  `ECONNRESET` recovery without crash-looping.
- **Faster stream recovery and multi-camera talkback:** tightened stream
  silence watchdog (15 s limit, 5 s poll) and added local route-IP
  fallback for UDP 7004 talkback binding so multiple instances on one
  host do not collide.
- **`ChangeVideoSettings` scalar field guard (`unifi/cams/base.py`):**
  ignore non-dict entries in `payload["video"]` so resolution/mode
  changes from Protect do not crash-loop the bridge.

Tested with: UniFi Protect 7.3.x, Reolink Video Doorbell WiFi, and
Reolink E1 Outdoor Pro (native systemd deployment; GitHub Actions `ci`
Python 3.12/3.13 with 531 Python tests, 13 Node tests, and
`container-check`).
