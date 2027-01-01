# Protocol Notes

Reverse-engineering findings behind this fork, established empirically against
UniFi Protect 7.1.87 (UDM Pro) and a Reolink Elite Floodlight WiFi in August
2026. Everything here was a real blocker at some point; nothing is speculation
unless marked so.

## 1. UniFi's HEVC-in-FLV Framing

Protect ingests camera streams as FLV over TCP, but real UniFi cameras do not
use standard FLV for H.265. What actually works:

- **Video tags use FLV codec id 8** (the legacy "AVC" slot reused), not
  Enhanced-RTMP `hvc1` fourcc tags. ffmpeg ≥ 6.1 emits enhanced-FLV `hvc1`
  extended tags for HEVC; `unifi/hevc_flv.py` translates them to the UniFi
  framing on the fly. (Layout measured against a real G5 PTZ and proven
  to record on Protect 7.1.77, mirroring rjmotion/finch + pyunifiwire.)
- **The codec-config tag is NOT an hvcC record.** Sending a standard hvcC
  makes Protect log the stream's codec as `VUNK` (unknown) and discard it.
  The working layout is: `byte0 = 0x68`, `byte1 = 0x01`, followed by the bare
  VPS, SPS and PPS NALs, each prefixed with a 2-byte big-endian length —
  no arrays, no NAL-type headers, no profile/level preamble.
- **`onMetaData` must be an AMF0 OBJECT (0x03), not an ECMA array (0x08)**,
  containing the camera vocabulary — matched to a real G5's measured
  hello (nine keys incl. width/height/framerate)
  plus `extendedFormat: true`. ffmpeg's ECMA-array metadata is replaced
  wholesale. ffmpeg's `PacketTypeMetadata` (4) tags are dropped.
- **Every FLV tag carries a 16-byte wall-clock trailer** appended by the
  camera (`unifi/clock_sync.py` re-implements it): a zero byte, a 3-byte clock
  rate, 4 zero bytes, then a **64-bit** tick count. The count must be in the
  *stream's own clock*: 90000 ticks/s for video and script tags, the sample rate
  for AAC (16000 usually), 48000 for Opus. Getting this wrong doesn't always
  error: Protect's ingest (`ms`/`msr` services) can silently drop FeedData and
  live view spins forever. A real camera's video count passes 2^32 after 13.3 h
  and carries on into the upper bytes; sending only the low 32 bits made
  Protect see `Backward timestamp 47721832->49 on video track` and drop the
  connection every 13.3 h.
- Real cameras additionally prepend an 11-byte magic
  `DE 19 16 15 47 17 DE 19 16 75 50` before the FLV header. Protect 7.1.87
  ingests fine without it; newer versions may start validating it.
- **Host clock accuracy matters.** A proxy host whose clock is ~60 s off NTP
  produces streams Protect ingests but will not play/record. Symptoms look
  identical to framing bugs; check NTP first.

## 2. How Protect Decides a Camera May Do H.265

The codec is **controller-driven, not camera-declared** (confirmed via
bootstrap dumps and decompiled Protect `service.js`):

- Protect keeps a camera-level `videoCodec` field (default `h264`) that
  governs decode/playback. It *commands* the codec via
  `ChangeVideoSettings` per-channel `"type"` and treats the camera's response
  as a mere ack — declaring `h265` in your response changes nothing.
- The UI's "enhanced encoding" (H.265) toggle only appears when the camera's
  `featureFlags.videoCodecs` (plural key!) contains `"h265"`. Real
  H.265-capable models report `["h264", "h265", ...]`; upstream
  unifi-cam-proxy reported nothing.
- **Capabilities are cached at adoption** (model, resolution, codec), but
  `featureFlags` refresh on runtime reconnect. Changing advertised
  capabilities generally means: remove the camera in Protect → fresh adoption
  token → re-adopt.
- **Protect ≥ 3.0 ignores the hello's `model` string.** Model recognition
  keys on `sysid` + `platform` + `firmwareBuild` in the adoption payload
  *and* on WSS connection headers: `camera-model` (the sysid in hex),
  `camera-ip`, `camera-firmware`, a stable `device-id`. E.g. sysid `0xa598`,
  platform `sav837gw` = UVC G5 Pro. Without these you get a generic
  "Camera" with an H.264-only capability profile.
- Once enhanced encoding is on, Protect expects **every** channel in HEVC —
  including the low-quality ones. If your camera's sub stream is H.264,
  transcode it (this fork's `--lo-h265-transcode` uses Intel QSV).
- Advertising a current firmware version (`--fw-version`/`--fw-build`)
  prevents Protect from nagging about (or scheduling) an update the virtual
  camera cannot take.

## 3. Protect 7.x Smart-Detection Payload Schema

`EventSmartDetect` payloads are validated against
`smartDetectObjectsTransformMessage` (AJV/zod, in the decompiled service).
Violations are silently fatal — the event degrades to generic Motion or is
dropped with `AJV_PARSE_ERROR` in the service logs. Requirements:

- `displayTimeoutMSec` is **required**. It also controls how long a drawn box
  persists; large values (5000) paint a "trail" of stale boxes behind a
  moving subject. ~600 ms tracks smoothly.
- `descriptors[]` per object, each with: `trackerID` (**number**; keep it
  stable across updates of the same physical object or Protect draws each
  update as a new box), `name`, `objectType`, `confidenceLevel`,
  `coord` (`[x, y, w, h]` normalized to **0–1000** ints), `zones[]`,
  `lines[]`, `stationary: false`, `coord3d[]`. Event types are filled only
  from non-stationary descriptors.
- `zonesStatus` values are **objects** `{"status": "enter"|"leave"|"moving"}`
  — not bare numbers/strings.
- Use `edgeType: "moving"` updates between start and stop so the box follows
  the subject.
- The camera must advertise `smartDetectTypes` in featureFlags
  (`smartDetect` alone is ignored) and have at least one smart-detection
  zone configured.
- **Answer every `responseExpected` request**, including ones you don't
  implement (`ChangeSmartMotionSettings`, `SmartMotionTest`, …). Protect 7.x
  blocks ~5 s per unanswered settings request — it's a major source of slow
  live-view startup. A generic ack is sufficient.
- Camera-side, a short GOP (this deployment uses gop = 1 via Reolink's
  `SetEnc`) minimizes viewer-join latency.
- **`EventAnalytics` (motion) vs `EventSmartDetect` (smart detection) are
  independent streams:** real UniFi cameras emit *both* `EventAnalytics`
  (`edgeType: "start"|"stop"`, which creates a Protect `motion` event and sets
  `isMotionDetected = true`) and `EventSmartDetect` (`edgeType: "enter"|
  "moving"|"leave"`, which creates a `smartDetectZone` event). Sending only
  `EventSmartDetect` leaves `isMotionDetected` permanently `false`, breaking
  Protect motion timelines and downstream motion consumers (Home Assistant
  `binary_sensor.*_motion`, Scrypted HKSV). `UnifiCamBase` allocates distinct
  monotonic `eventId`s for both lifecycles, captures snapshots into separate
  scratch files (`analyticsnap-*.jpg` vs `motionsnap-*.jpg`) using unique
  per-call `.part` files and single-flight `get_snapshot()` coalescing, sends
  `motionHeatmap: ""` on stop (skipping `motionHeatmap` upload requests), and
  honors `ChangeSmartMotionSettings.enable`. `RTSPCam` drives `EventAnalytics`
  from a lock-serialized union of Reolink Baichuan `MD` push
  (`host.motion_detected(0)` on `cmd_id=33`) and active confirmed AI events.

## 4. Reolink Baichuan AI Boxes: the type1/type2 Swap

Recent Reolink cameras stream their on-board AI detection rectangles (the
boxes the Reolink app draws) in the `additionalHeader` of BcMedia frames on
port 9000, as nested TLVs (sometimes LZ4-frame-compressed). nodelink-js can
decode these — but its class mapping was derived from an E1 Zoom, and on
**YOLO-World-generation firmware (2025+) the semantics are reversed**:

- nodelink assumes `type1` = object class, `type2` = view. On this firmware
  **`type2` IS the per-object class** — `1` = people, `2` = vehicle,
  `3` = animal (matching Reolink SDK enums) — and `type1` is the **view
  index** of the SDK's 3-view layout.
- Each physical box is emitted as *multiple copies*, one per view wrapper.
  All copies of one box share the same `type2` (class). Per-view box-record
  lengths are 10 / 14 / 13 bytes — which is what created nodelink's
  "record length varies by class" illusion.
- Views 2/3 carry extra bytes beginning with a **u16 LE stable track id** —
  useful for cross-frame object identity (this fork uses it for Protect's
  `trackerID` and for its static-object movement gate).
- Box leaves are TLV type 4 (lengths 10/13/14) or type 2 (length 10):
  `x1, y1, x2, y2, confidence` as u16 LE, in a coordinate space given by a
  frame-size TLV (`03 04 00`, default 896×480).
- Deduping copies by "class specificity" (nodelink's approach, where animal
  outranks people) mislabels humans as animals here. Correct approach: group
  copies by identical rectangle, take the class from `type2`.
- Per-model correction exists for cameras that still deliver PERSON boxes
  on the slot nodelink labels `animal` (observed live on an Elite Floodlight
  WiFi: a walking human logged as animal@94% in a 1:4.5 tall box while the
  Reolink app said person) — set `LABEL_REMAP=animal=person` in that
  instance's fan-out env (`LABEL_REMAP` in `deploy/ai-fanout/fanout.mjs`).

Verified live with a dog, a person, and a static distant building
simultaneously in frame. This is worth upstreaming to
[nodelink-js](https://github.com/apocaliss92/nodelink-js) as a
firmware-generation switch.

`deploy/ai-fanout/decode.mjs` implements the copy-preserving decoder;
`deploy/ai-fanout/fanout.mjs` maps groups to typed, normalized boxes and
heartbeats them to the proxy (including empty reports, so the proxy can time
events out without polling).

## 5. Assorted Operational Findings

- **Reolink WiFi cameras limit concurrent RTSP sessions.** Passthrough needs
  three (main + sub ×2). Use the HTTP(S) API for snapshots
  (`--snapshot-url`) instead of a fourth session; if streams respawn-loop
  right after adoption, suspect the session cap first.
- The Reolink HTTP API on some models is **HTTPS-only** (HTTP 302s), which
  breaks libraries that assume HTTP — hence this fork's `rtsp` source +
  HTTPS snapshot URL with TLS verification off (self-signed cert).
- `ffmpeg -use_wallclock_as_timestamps` on an RTSP input stamps *arrival*
  times as PTS — audible as crackle on audio passthrough. Trust the RTP
  clock instead. `aresample=async=1` makes it worse (hard fill/trim).
  Related (observed on a Reolink doorbell): audio RTP packets stamped
  with jittery times (64 ms AAC frames stamped 3–200 ms apart) break
  Protect's browser player (overlapping/missing audio);
  `aresample=async=100:min_hard_comp=1.0` in the bridge rebuilds a
  continuous timeline (see `unifi/cams/base.py`).
- Intel iGPU (tested: i5-1235U / Iris Xe): use **QSV, not VAAPI** in
  containers (VAAPI hit `Cannot allocate memory`); the scaler must be
  `vpp_qsv` (`scale_qsv` fails to configure its input pad); do **not** pin
  `-c:v hevc_qsv` as decoder (breaks H.264 inputs — let `-hwaccel qsv`
  auto-pick). H.264 encode caps at 4096 px width; one 2560-px transcode runs
  ~1.0× realtime, two don't fit — gate transcoding to the channels that
  need it.
- **AI fan-out supervision:** the Node fan-out retries sessions
  in-process (5 s→60 s backoff on login failure; a session with no
  frames for 30 s ends and retries; the process exits only after
  120 s without any login/frame progress) and heartbeats box reports
  every ~400 ms while a session is active. The bridge-supervised
  boxes-only instance (Docker) uses a 120 s wedge watchdog — above
  the fan-out's own retry/self-exit bounds, so a camera outage's
  deliberate silence never trips it. Logs are journal-only and
  capped by the journald drop-in provisioned by `build-release.sh`
  (100M/14day defaults).
- **Firmware version sync and caching:** Protect's camera list endpoint
  (`GET /proxy/protect/api/cameras`, readable by the camera-scoped local
  user) retains `latestFirmwareVersion` and `firmwareVersion` even while
  the camera is `DISCONNECTED` (verified live on a stopped bridge). In
  `--sysid` short-version mode, `init_adoption()` takes the highest valid
  `X.Y.Z` across `--fw-version`, `${STATE_DIRECTORY}/firmware.json`
  (scoped by `sysid`), and Protect's API (with a 60 s cooldown), and
  `process_upgrade()` also persists versions pushed via
  `UpdateFirmwareRequest`. Protect marks cameras `upToDate` with
  `firmwareBuild: null` once `firmwareVersion == latestFirmwareVersion`.
- **Reolink NTP sync (`GetNtp` / `SetNtp`):** Tested Reolink firmware
  enforces a minimum built-in NTP `interval` of 60 minutes. Sending
  `SetNtp` with `"synchronize": 1` (preserving the camera's existing
  `enable`, `server`, `port`, and `interval`) triggers an immediate NTP
  query against the camera's configured server; `--reolink-ntp-sync-interval`
  automates this at shorter intervals (e.g. 900 s) using the shared
  `ReolinkIsp` token session.

## 6. PTZ Position, Presets and Home: UniFi Side vs Reolink Side

The two systems store PTZ positions in mirror-image ways. **Protect
stores visible coordinates** per preset slot and syncs them to the
camera before every recall; **Reolink stores hidden coordinates** per
preset/guard slot and only replays them. The bridge translates between
the two. All payloads below were captured live (bridge journal logs
every `Preset`/`Home` payload verbatim as `PTZ Preset message: …`).

### 6.1 UniFi (Protect) Side

Protect's camera object carries, per camera, a `ptz` sub-object with
`returnHomeAfterInactivityMs` (the Auto Return interval, or null),
`recentAutoHomeReturnAt`, `pauseAutoTrackingUntilTs`. Preset
coordinates themselves live in Protect's backend store, opaque to the
API except through the wire messages below. Slots: Home is the
reserved index **-1** (`HomeView`); user presets are indexes 0, 1, 2,
… (the panel binds keys 1–9, 0 to the first ten; saving appends slots
beyond that, e.g. a saved "Preset 11" at index 10).

**`GetCurrentPosition`** — Protect asks; the bridge must reply with
steps or Protect crashes building its home preset ("reading 'pan'").
Request payload is not journal-logged (only `Processing
[GetCurrentPosition] message`); the reply shape is:

```json
{"inDegree": true, "inSteps": true,
 "degrees": {"pan": 248, "tilt": 11, "zoom": 0},
 "steps":   {"pan": 5059, "tilt": 206, "zoom": 0, "focus": 82}}
```

`steps.pan/tilt` are Reolink `Ppos/Tpos`, `steps.zoom` is zoom motor
steps, `steps.focus` is `Fpos` (see §6.2). `degrees` is steps × the
per-camera configured gear ratios (travel ÷ range flags, §6.4 — recall acts
on steps, so the scale affects only Protect's degree display).

**Clicking a preset (or Home)** always sends a `config` sync first,
then `go`. `go` carries **no coordinates**, only the index:

```json
{"action": "config", "items": [{"index": 10, "name": "Preset 11", "pan": 5059, "tilt": 206, "zoom": 0, "focus": 82}]}
{"action": "go", "index": 10, "speed": 1000, "notifyCommandStatus": {}}
{"action": "config", "items": [{"index": -1, "name": "HomeView", "pan": 6066, "tilt": 388, "zoom": 27, "focus": 479}]}
{"action": "go", "index": -1, "speed": 1000, "notifyCommandStatus": {}}
```

**Saving a preset** (panel header `+` button, appends a slot): Protect
queries `GetCurrentPosition` and stores the reply internally. **No
`Preset` message is sent to the camera at save time** — coords reach
the bridge only via the `config` at recall.

**Saving/updating Home** (Home row pencil → "Set Home View" → Save):
Protect queries `GetCurrentPosition`, then sends the definition:

```json
{"action": "set", "item": {"name": "HomeView", "index": -1, "pan": 5832, "tilt": 389, "zoom": 0, "focus": 82}}
```

`action: "set"` never moves the camera; the bridge acks it. Slots
saved before real position reporting carry `pan: 0, tilt: 0` (the old
fake origin) — recalling one must be a no-op, never a drive to origin.
Re-saving the slot after the fix heals its coordinates.

**Auto Return Home After Inactivity:** the toggle rides
`ChangePTZAutoTrackSettings` as `backToPresetPosition: true/false`;
the interval (10–60 s slider) is **never pushed to the camera** — it
only PATCHes Protect's DB (`returnHomeAfterInactivityMs`, seconds
×1000). Verified live post-fix: with the interval armed at 10 s, real
position reporting, a healed Home, and a successful Protect-issued
move away from Home, Protect sent **no** inactivity `go -1` in a clean
30 s+ window (`recentAutoHomeReturnAt` stayed null). The bridge
therefore keeps camera-side Monitor Point activation (§6.2) as the
operative return timer, synced from Protect's toggle/interval;
dropping it requires proof Protect's scheduler engages (e.g. it keys
off joystick drags, which the bridge cannot synthesise).

### 6.2 Reolink Side (Camera CGI)

Session rules as elsewhere: one token per client, Logout on close,
success code ≠ applied — always read back. Plain-param `GetPtzCurPos`
is refused (rspCode -1); there is no `GetPtzPos` (-9) and no
absolute-coordinate goto; ONVIF `GetStatus` returns no `Position`.

**Live position (not stored):**
```
→ {"cmd":"GetPtzCurPos","param":{"PtzCurPos":{"channel":0}}}     (nested required)
← {"PtzCurPos":{"channel":0,"Ppos":5059,"Tpos":206,"Zpos":20,"Fpos":82}}
→ {"cmd":"GetZoomFocus","param":{"channel":0}}
← {"ZoomFocus":{"zoom":{"pos":0},"focus":{"pos":81}}}
```
`Ppos`/`Tpos`/`Fpos`/`Zpos` are opaque motor units with no documented
range (calibration-measured ranges: §6.4; incidental observations
across sessions span Ppos 2020–6066, Tpos 165–838, Fpos 82–479). The
bridge reports `zoom` from `GetZoomFocus` (0–27 steps on the E1), not
`Zpos`.

**Home = guard position (Monitor Point).** Stored server-side; the
coordinates are never returned:
```
→ {"cmd":"GetPtzGuard","param":{"channel":0}}
← {"PtzGuard":{"channel":0,"benable":1,"bexistPos":1,"imgName":"guard","timeout":10}}
```
`benable` = auto-return enabled, `timeout` = its interval (camera
accepts 10–300 s), `bexistPos` = a guard point exists. Writes are the
nested `SetPtzGuard` form: `{"cmdStr":"toPos"}` drives to the guard
point; `{"benable":0|1,"timeout":N}` sets the Monitor Point;
`{"cmdStr":"setPos","bSaveCurrentPos":1}` captures the current
position as the guard point (live-verified bit-identical recall;
the bridge verifies by `toPos` settle-compare on pan/tilt, and
uploads a fresh `guard` thumbnail first — see Presets below).
With `benable:1` the camera returns to the guard point by itself
after `timeout` seconds of no activity — observed repeatedly.

**Presets — 64 slots, ids 0–63.** `GetPtzPreset` returns all slots
with only `{channel, id, enable, name, imgName}` — no coordinates:
```
→ {"cmd":"GetPtzPreset","param":{"channel":0}}
← {"PtzPreset":[{"channel":0,"id":10,"enable":1,"name":"pos11","imgName":""}, …]}
```
Capture current view (nested; camera snapshots its current
pan/tilt/zoom internally — no coordinates are sent):
```json
{"cmd":"SetPtzPreset","param":{"PtzPreset":{"channel":0,"enable":1,"id":10,"name":"Preset 11"}}}
```
**Preview thumbnails are separate image files.** The preset/guard
`imgName` only *references* a file stored on the camera (`preset_<NN>`
zero-padded for presets, `guard` for the guard point); the firmware
never captures one itself — an `imgName`-only `SetPtzPreset` stores the
name but `ExportImg {channel, FileName}` then fails rspCode −13 and no
preview shows. The web UI uploads the file explicitly: resize the
current frame to fit 100×100 (aspect preserved; this camera → 100×56)
as a JPEG ≤14,336 bytes, multipartPOST `ImportImg` (field `ptz-image`,
filename `<prefix>&<imgName>&<size>&<channel>` — prefix any non-empty
string, empty is param-error −4), then set the preset/guard with that
`imgName`. `ExportImg` retrieves and `DeleteImg` removes a file by
name (nested JSON `ExportImg` is an existence ack only: code 0
present, −13 absent; deleting an absent file likewise answers −13,
which the bridge treats as already-gone). The bridge replicates the upload on Protect-flow captures
(`Snap` → ffmpeg resize → `ImportImg` → `imgName`), best-effort so a
thumbnail failure never blocks the position capture; without it,
bridge-captured presets read `imgName=''` and the guard image stays
stale. Delete is `enable: 0` (name is retained server-side). Recall:
`PtzCtrl {"op":"ToPos","id":10,"speed":32}` — verified bit-identical
replay. Trap: `ToPos` to a disabled slot returns success **without
moving**; verify by `GetPtzCurPos` readback. **There is no
rename-only operation:** every `SetPtzPreset` form (with/without
`enable`, with/without `imgName` — live-probed on a spare slot)
recaptures the *current* view into the slot and clears `imgName` when
omitted, so renaming a preset at any other camera position silently
overwrites its stored view. A rename is therefore only safe while the
camera sits at that preset's view (see §6.3 name sync); the existing
`imgName` reference is carried through unchanged.

Joystick-drive observations (tested on an E1 Zoom; the bridge only
ever sends the four cardinal ops and `Stop`): the guide's diagonal
pan/tilt ops (`LeftUp`, `RightDown`, …) return success (code 0) but
never move the camera, and `ZoomInc`/`ZoomDec` act opposite to the
guide — `z>0` (Protect's zoom-in) maps to `ZoomInc`.

### 6.3 Bridge Translation (Summary)

- `GetCurrentPosition` → live `GetPtzCurPos` + zoom steps; any read
  failure degrades to the fake-origin reply (Protect must never
  crash). The call also stamps the preset-save detector's fast
  window (no fetch in the reply path).
- **Save detection:** the bridge polls Protect's REST presets API —
  `GET /proxy/protect/api/cameras/{id}/ptz/preset` (saved user
  presets: `{id, camera, name, slot, ptz:{pan,tilt,zoom,focus},
  snapshot}`; no timestamps) and `GET …/ptz/home` (HomeView,
  slot −1) — on one persistent logged-in session (re-login on 401,
  600 s backoff on 403/404/login failure). Slow poll piggybacks the
  60 s state-sync loop; each `GetCurrentPosition` opens a 20 s fast
  window of 1 s polls. Diffs are keyed by preset entity `id` (slot
  is only the recall index; renumbering after a middle delete migrates
  the record *keeping its camera preset id* — the record is the
  mapping source of truth — and deletions clear it; priming after a
  restart reconciles records to the API by steps so deletions made
  while the bridge was down are cleaned up instead of swallowed by
  the baseline. New captures prefer the derived camera id but
  allocate the first available disabled, unreferenced slot rather
  than clobber a referenced preset; explicit maps still win.) A changed slot is captured into a
  camera preset (`SetPtzPreset`, readback-verified) **only if** the
  camera is still exactly at the saved coords with no joystick tick
  since the check; skips clear any stale verified marking (and
  delete the bridge-captured preset, never a manual one). Every
  `config` item is also recorded per index, with the same
  equality-gated capture as a fallback. A save missed because the
  user jogged away before the check (`camera moved`) is retried on
  later slow polls **only if** the camera is by then sitting exactly
  at the preset's coords — the retry never jogs the camera (no
  absolute goto exists to recreate a missed view exactly; pulse
  jogging does not work properly on this hardware and must not be
  implemented — see AGENTS.md). Legacy zero-coordinate slots are
  never commanded.
- **Name sync:** Protect renames reach the camera preset (the API name
  is authoritative; the wire `config` name is Protect's auto-name and
  never drives a rename), but only when the camera is provably at the
  preset's view — the same equality/generation gates as save capture,
  rechecked under the driver lock at write time, with the existing
  `imgName` preserved and the new name readback-verified. Sync points:
  poll name-only diffs, poll priming (renames made while the bridge
  was down), and a background task after a recall lands on the preset.
  From the poll paths, an elsewhere rename takes a scratch tour: the
  current view is captured into a dynamically picked unreferenced
  disabled slot (no thumbnail upload — nothing to clean up beyond the
  disable), the camera drives to the preset (`ToPos`, settle-verified),
  renames, drives back to the scratch view (settle-verified), and the
  scratch slot is deleted; any mismatch aborts the rename leg, never
  a wrong-view recapture.
- **Records:** per slot `{steps, pct{pan,tilt,zoom} (2dp vs the
  per-camera configured operational ranges), range_snapshot, camera_preset_id,
  captured_by}`, persisted as JSON under systemd `StateDirectory`
  (`preset-records.json`, atomic replace). Recall logs the
  pct-mapped target vs saved steps and warns on range drift.
- **Recall (`go`):** explicit `--ptz-preset-map` > verified record >
  derived id — every candidate is verified with `GetPtzPreset`
  readback before `ToPos` (an empty slot returns success without
  moving); anything unverified, including legacy zero-coordinate
  slots, is a logged no-op with no motion. Home (`-1`): guard
  `toPos` under `--ptz-home-guard`, else `--ptz-home-preset`.
  **Home saves sync to the guard point:** Protect's `set -1` (and
  HomeView diffs) trigger a verified guard capture
  (`setPos`+`bSaveCurrentPos`, settle-compare) in a background task.
- Direction conventions: Protect `x>0` = right = `Ppos` increases;
  `y>0` = up = `Tpos` increases (both live-proven).

### 6.4 Range Calibration Experiments (Measured, Live)

Calibration is triggered by `PtzCheck` (`{"channel":0}`; the HTTP
request **blocks** until the sweep finishes, ~16 s) and reported by
`GetPtzCheckState` (0 = required, 1 = running, 2 = done). It sweeps
pan/tilt to their end positions. Two experiments of five runs each
were done, sampling `GetPtzCurPos` (+ `GetZoomFocus` in experiment 2)
every 0.5 s from a concurrent thread while the blocking `PtzCheck`
ran (sampling only after the call returns misses the whole sweep —
the first attempt proved that). Cells are `min - max = steps`.

Experiment 1 (pan/tilt):

| Run | Pan | Tilt |
|---|---|---|
| 1 | 519 - 7222 = 6703 | -133 - 820 = 953 |
| 2 | 378 - 7240 = 6862 | -135 - 970 = 1105 |
| 3 | 0 - 7076 = 7076 | -71 - 774 = 845 |
| 4 | 291 - 7240 = 6949 | -25 - 1019 = 1044 |
| 5 | 475 - 7239 = 6764 | 1 - 964 = 963 |
| Overall | 0 - 7240 = 7240 | -135 - 1019 = 1154 |

Experiment 2 (pan/tilt/focus/zoom):

| Run | Pan | Tilt | Focus (Fpos) | Zoom (steps) |
|---|---|---|---|---|
| 1 | 0 - 6954 = 6954 | -62 - 874 = 936 | 462 - 462 = 0 | 26 - 26 = 0 |
| 2 | 8 - 7224 = 7216 | -61 - 572 = 633 | 462 - 462 = 0 | 26 - 26 = 0 |
| 3 | 12 - 7021 = 7009 | 19 - 884 = 865 | 462 - 462 = 0 | 26 - 26 = 0 |
| 4 | 9 - 7212 = 7203 | -46 - 852 = 898 | 462 - 462 = 0 | 26 - 26 = 0 |
| 5 | 4 - 7172 = 7168 | -135 - 986 = 1121 | 462 - 462 = 0 | 26 - 26 = 0 |
| Overall | 0 - 7224 = 7224 | -135 - 986 = 1121 | 462 - 462 = 0 | 26 - 26 = 0 |

Interpretation:

- **Pan range is 0–~7240 steps.** Every run's sweep starts by homing
  the counter to ~0 (sampled 0–12 at sweep start), and the sampled
  maximum was 7222–7240 in 8 of 10 runs — the true endstop is
  ≈7240 (apex dwell is brief, so individual runs undersample it).
- **Tilt true endstops lie beyond the sampled extremes** (≤−135,
  ≥1019): the tilt sweep is fast and 0.5 s polling undersamples the
  apexes, hence the run-to-run spread. True tilt travel exceeds the
  sampled 1154 steps; pinning it needs endstop-settle reads (drive
  until the counter stops changing), not sweep sampling.
- **Calibration never moves zoom or focus.** In experiment 2, zoom
  (26), `Fpos` (462), `Zpos` (540) and `GetZoomFocus` focus.pos (78)
  were identical in every sample of all five runs. Calibration
  therefore cannot measure zoom/focus ranges. Zoom range is known
  separately (0–27 steps, advertised and observed at both ends);
  focus (`Fpos`) true endstops remain unknown (incidental observed
  span 82–479) and would need manual zoom/focus endstop drives.
- Each run ends with the camera back at the guard point; state
  returns to 2 (done). Baseline state before any run was already 2.
- **Degree scales (calibrated 2026-12-16):** manufacturer travel
  (Reolink product page, owner-checked): pan 355°, tilt 50°.
  Scales = travel ÷ operational steps: pan 355/7240 =
  0.0490331492°/step (20.39 steps/°), tilt 50/945 =
  0.0529100529°/step (18.90 steps/°) — the near-equal steps/degree
  on both axes is a good cross-check. Configured per camera in unit
  flags (`--ptz-range-pan`, `--ptz-range-tilt`,
  `--ptz-pan-travel-deg`, `--ptz-tilt-travel-deg` with these E1
  values); scale = travel ÷ range computed in code. Recalibration does not change
  the scale (gear ratio; only the counter offset shifts).

**Endstop repeatability without recalibration (manual drives).** A
follow-up experiment drove the camera to its extremes with plain
`PtzCtrl` ops (speed 32, settle-detected by repeated identical
`GetPtzCurPos` reads, then `Stop`): 15 moves in randomised
axis/direction order (seeded shuffle of the four
`(pan±, tilt±)` extremes). Every hit was **bit-identical** —
spread 0 within each direction across the whole run:

| Direction | Hits (settled endstop) | Spread |
|---|---|---|
| pan+ (Right) | 7240, 7240, 7240, 7240 | 0 |
| pan− (Left) | 0, 0, 0, 0 | 0 |
| tilt+ (Up) | 945, 945, 945 | 0 |
| tilt− (Down) | 0, 0, 0, 0 | 0 |

Operational endstops are therefore **pan 0–7240 (7240 steps)** and
**tilt 0–945 (945 steps)**, and they do not drift between
calibrations in normal operation. Re-verified immediately after a
fresh `PtzCheck` calibration: settle drives reproduced exactly
pan− 0, pan+ 7240, tilt− 0, tilt+ 945 — recalibration re-zeros the
counter during the sweep but the settled operational endstops are
unchanged, so the range constants remain valid across calibrations
(and across camera reboots, also verified). Per-move record (seeded shuffle,
speed 32, settle = 3 identical reads):

| # | Move | Start | Endstop | Dur |
|---|---|---|---|---|
| 1 | pan+ | 3780 | 7240 | 6.0 s |
| 2 | tilt− | 443 | 0 | 4.2 s |
| 3 | pan− | 7240 | 0 | 9.9 s |
| 4 | tilt+ | 0 | 945 | 5.1 s |
| 5 | tilt+ | 945 | 945 | 2.8 s |
| 6 | pan− | 0 | 0 | 3.0 s |
| 7 | tilt− | 945 | 0 | 5.2 s |
| 8 | pan+ | 0 | 7240 | 9.2 s |
| 9 | pan− | 7240 | 0 | 9.5 s |
| 10 | tilt+ | 0 | 945 | 5.2 s |
| 11 | tilt− | 945 | 0 | 5.4 s |
| 12 | pan+ | 0 | 7240 | 9.5 s |
| 13 | pan+ | 7240 | 7240 | 3.0 s |
| 14 | pan− | 7240 | 0 | 9.1 s |
| 15 | tilt− | 0 | 0 | 2.9 s |

Note the discrepancy with
calibration sampling: tilt sampled −135…1019 *during* `PtzCheck`,
but settle-detected manual drives clamp at exactly 0 and 945 — the
counter reference apparently shifts while calibration runs (homing
resets it mid-sweep), so calibration-sampled extrema are **not** the
operational endstops. For range constants, trust the settle-detected
manual values.

**Can min/max be known without moving the camera (e.g. after a power
cycle)?** No read API exposes them: `GetAbility` was probed and
carries no ptz/range scalar fields; `GetPtzCurPos`, `GetPtzPreset`
and `GetPtzGuard` return no limit fields. The only no-motion source
is per-model constants measured once (the pattern already used for
`--ptz-zoom-steps`), valid only if the motor counters are absolute
across power cycles. Counter persistence across *bridge* restarts
was observed (positions and calibration state persisted all session).
Camera power-cycle persistence was tested 2026-12-16 (Reboot CGI):
counters retained the pre-reboot position, guard point and camera
presets survived, and post-reboot preset/Home recalls landed
bit-identical — stored per-model range constants remain valid
across camera reboots on this firmware.

### 6.5 How Often Protect Calls `GetCurrentPosition` (Observed)

From the full retained bridge journal (~24 h, 2026-12-16 22:00 →
2026-12-16 22:00): **20 calls** on the PTZ camera, 0 on the doorbell.
It is **not periodic and not called on (re)connect** — the longest
silence was 21 h 49 m spanning a host reboot recovery and multiple
bridge restarts/deploys, with zero calls. Triggers are event-driven:

- **Adoption / home creation:** once at first start (00:43:43) and at
  re-adoption (01:09:25).
- **Saves:** exactly one query per preset save and per Home save
  (each ~1 s before the resulting `set`).
- **Active PTZ sessions:** queries interleaved with
  `ContinuousMove`/`EnablePtzControl` traffic — one burst of 11
  calls in 37 s (gaps 2–7 s) during continuous dragging, and 3 calls
  (gaps 30 s, 35 s) during a sparser drag/zoom session.

So in steady state the answer is "effectively never"; during manual
PTZ use it is every few seconds while dragging. (Context for §6.1's
auto-return gate: in that same sparser session the camera was dragged
and zoomed with the interval armed at 10 s and the camera-side timer
disarmed at 300 s; the only subsequent Home `go -1` arrived 66 s
after the last joystick tick and 1 s after `DisablePtzControl` —
consistent with a manual Home click/session end, not a 10 s
scheduler, which would have fired ~10 s after the last activity.)

## 7. Native SmartDetect Cadence and Track Storage (Measured 2026-12-16)

Source: Protect's own Postgres (`smartDetectTracks` table in the
`unifi-protect` database; `payload` is a flat array of per-sample
objects with millisecond `timestamp` fields). Stored sample
intervals over 24 h:

| Camera class | Events | Median interval | IQR |
|---|---|---|---|
| Native UVC G5 Turret Ultra | 23 | 347 ms | 334–366 ms |
| Native (other) | 122 | 406 ms | 330–449 ms |
| Bridged E1 (this proxy) | 26 | 401 ms | 400–402 ms |
| Bridged doorbell (this proxy) | 22 | 401 ms | 400–749 ms |

Minimum native delta observed: 289 ms. ds therefore persists track
samples with a ~300 ms floor regardless of the camera's wire rate —
raising a camera-side post rate improves live view and first-box
latency, but stored playback samples stay at native-like cadence for
every camera.

The live wire rate is not observable through read-only surfaces:
the Protect updates websocket carries no descriptors/tracks to UI
clients (verified by raw-frame capture during real and synthetic
smart events — only event lifecycle and camera `isSmartDetected`
flags), REST event objects strip tracks, the avclient/ds logs record
lifecycle only, and `smartDetectRaws` retains only sparse lifecycle
packets. Native live smoothness therefore cannot be attributed to
stored cadence (which matches ours); it must come from the live
descriptor path and/or UI-side interpolation, neither of which is
visible without enabling ds debug logging.

## 8. Baichuan Fan-Out Stream Formats (Measured 2026-12-16, Gate G1)

One `BaichuanVideoStream` pull (nodelink-js 0.6.10) per profile,
60 s-class captures (45 s each), measured on the bridge host:

| Profile | Video AU | Rate | Keyframes | Audio frames | Audio format |
|---|---|---|---|---|---|
| Doorbell main | H.264 annex-B (first bytes `00000001 67…` SPS, in-band) | 899 AU/45 s (~20 fps) | 23 (~2 s GOP) | 701/45 s, median 252 B, ~57–64 ms cadence | ADTS AAC (sync `fff9…`) |
| E1 sub | H.264 annex-B (same SPS start) — **not HEVC** (HEVC is our worker's transcode output) | 673 AU/45 s (~15 fps) | 12 | 701/45 s, median 519 B, ~61 ms cadence | ADTS AAC (sync `fff1…`) |

`additionalHeader` fires once per video frame on the same pull
(median length 144–152 B idle). Consequences for fan-out publishing:
video is copied as raw annex-B (H.264 here: no access unit delimiters,
SPS/PPS before every IDR) and audio is ADTS AAC, one frame per event.
Assuming HEVC for E1-sub from the worker's output codec would be wrong.

**Audio is not continuous.** Audio frames carry no timestamp, and an E1
loses about 0.6–0.8 s of audio when its speaker channel opens and again
when it closes; video loses nothing. The publisher therefore stamps both
streams from one clock and hands ffmpeg a single MPEG-TS input.

The clock is the camera's, not arrival time. Every video frame carries a
32-bit microsecond counter (wraps every 71 minutes); audio interleaved with
it stayed within 80 ms of that counter on both cameras. Arrival time is
useless for audio on a congested link: a doorbell's main stream arrived in
bursts with pauses of 0.9 s many times a minute, and up to 8 s late for tens
of seconds, losing nothing. Under congestion the camera also discards whole
stretches (14 s of both streams seen), which the counter shows. With two
inputs (video stamped by arrival, audio timed by counting samples) ffmpeg
stops reading video to wait for the audio that is now behind, and never
recovers: it allows an input to run at most 100 ms ahead of the slowest
output stream, with no option to change that. Three settings matter on the
single input: `-dts_delta_threshold 3600` (a filled gap over 10 s would
otherwise be read as a broken MPEG-TS timeline and shift both streams),
`-max_interleave_delta 500000` (the default holds video up to 10 s for
absent audio), and a cap on the gap that is filled (ffmpeg allocates the
silence at once).

G2 publishing proof (2026-12-16, isolated temp MediaMTX on a spare
loopback port, production relays untouched): the fan-out publisher
(ffmpeg, wallclock pipe timestamps, short per-input probe limits,
independent per-input write chains — a shared chain deadlocks
against ffmpeg input probing on large doorbell keyframes) publishes
both profiles with A/V starts exactly aligned (E1 sub test capture:
video/audio start 3.776 s, audio duration 11.978 s of 12 s; doorbell
main test capture: starts 1.802 s, audio 11.951 s, zero
non-monotonic DTS). E1 showed ~3% of packets with +1-tick DTS bumps
(split-NAL packets sharing a timestamp; ffmpeg auto-corrects, no
drift). Note the doorbell camera rejects a second concurrent main
pull (Baichuan 400) while the sidecar holds one — fan-out switches
must stop the bridge/fan-out before starting the new fan-out.

Switch outcome (2026-12-16): E1 sub and doorbell main fan-outs are
live in production (units `reolink-e1-fanout` /
`reolink-doorbell-fanout`); both switches passed ffprobe A/V
alignment on the production relays (starts within ~0.1–0.25 s),
injection tests through the bridge sink, and rollback drills
(retained worker + boxes-only fan-out units restore the previous
topology unattended; see deploy/native/README). One publisher lesson from the spikes still
applies: default ffmpeg input probing (5 MB) stalls for minutes on a
low-bitrate input, so `-analyzeduration 2000000 -probesize 1000000` is
required. The G2 proof above used two pipe inputs; that design was replaced
by the single input described above.

Review fixes (2026-12-16, release `fanoutfix-20261216`): a post-ship
review found the publisher lifecycle defeated its own retry loop —
teardown reset the `stopping` flag synchronously after `kill()`, so
the old ffmpeg's late `exit` fired during the retry sleep and called
`process.exit(1)`, resetting backoff at systemd and risking login
churn; the 30 s watchdog also fired mid-backoff (resetting it again)
while successful pings masked a frozen video stream indefinitely.
The fan-out now scopes the publisher to its session (exit only flags
the session, teardown awaits exit before retry, queued writes carry
their publisher+generation), ends a session after 30 s without
*frames* (pings excluded; process exit only after 120 s without any
login/frame progress), and posts sink heartbeats only while a
session is active so a Baichuan outage goes stale at the bridge and
push-fallback engages. Verified live on both cameras by SIGKILLing
the publisher ffmpeg: same fan-out PID, `NRestarts=0`, re-login and
republish within ~6 s. The same review moved event-clock stamps in
`trigger_motion_start`/`trigger_motion_update` onto the descriptors'
validated stamp (30 s sanity window) — previously a stale/future
sink `frameWallMs` produced descriptor times ≈ now with event clocks
≈ the bad stamp in one batch.

Superseded (2026-12-16): the legacy `index.mjs` sidecar is deleted.
`fanout.mjs` is the only Node box service: `PUBLISH_PATH` set =
publisher mode (above), unset = boxes-only mode (bridge-supervised
under `--ai-fanout` in Docker, or the standalone rollback units).
The on-demand/enrich-only mode went with the sidecar — every
deployment was already always-on; boxes always start/end events
subject to the confidence/stationary gates. Floodlight boxes-only
equivalence (additionalHeader TLVs vs the old onObjectDetections
fallback) still wants a live NAS walk-test; the fan-out journal's
`boxedTlv` counters make it observable.

## 9. FLV `onClockSync` vs Inter-Tag Trailer Alignment (2026-12-16)

Protect's media server maps each FLV frame to wall-clock time using
`onClockSync.wallClock + (trailer_ms - onClockSync.streamClock)`, where
`trailer_ms` comes from the 16-byte inter-tag trailer (`TrailerClock`
elapsed seconds in ticks of each track's clock). When an RTSP relay
(MediaMTX) bursts a pre-buffered GOP on connect, `TrailerClock`'s
offset shifts negative by the burst length (`-0.9 s` to `-2.0 s`).
Writing raw FLV tag `timestamp` into `onClockSync.streamClock` while
writing `trailer_ts` into the 16-byte trailers leaves a permanent
`trailer_ms - streamClock == offset` error, stamping recorded and live
video 1–2.5 s in the past relative to real-time `EventSmartDetect`
boxes. `unifi/clock_sync.py` therefore sets
`onClockSync.streamClock = int(round(trailer_ts * 1000))` so both
clocks share one timeline (verified live within ±0.5 ms on the wire and
~0.25 s vs camera OSD in Protect exports).

## 10. Upstream Camera Offline Detection & Protect Presence (2026-12-23)

Protect's Device Service (`ds`, port `7442`) determines camera
`CONNECTED` vs `DISCONNECTED` (Offline) state from the camera's WSS
session (`/camera/1.0/ws`). Keeping the WSS open while the upstream
camera is powered off leaves `connectedSince` set in Protect, causing
continuous snapshot timeouts and `Recover stream camera FAILED!` loops.

`unifi/health.py` probes configured `--source` URLs with a short-lived
RTSP `DESCRIBE` (supporting Digest/Basic auth retry when credentials are
present, never `SETUP`/`PLAY` and never CGI login sessions) and
short-circuits on the first healthy source. While active `ffmpeg`
streams are advancing bytes (`BaseCam.has_recent_stream_progress`), no
active probes are sent. `Core.run()` gates initial connect until
upstream is healthy (preventing online→offline flapping when the proxy
restarts while a camera is down), disconnects cleanly (`await ws.close()`
+ `await cam.close()`) after `--offline-timeout` (default `30 s`) of
continuous upstream failure, and reconnects after 2 consecutive healthy
probes once the camera returns.

## 11. Opus Audio Track And The WebRTC Live View (2026-12-30)

Protect's web viewer (checked: Protect UI 7.4) picks its WebRTC player only if
`featureFlags.audioCodecs` contains `opus`, or the camera has no usable
microphone. Otherwise it plays buffered fMP4 over a WebSocket, which adds delay
and copes badly with uneven camera timestamps.

`ChangeVideoSettings` asks for `withOpus: true` and an `opusSampleRate`
(24000; 16000 for edge models). What a real camera (G5 Turret Ultra) puts on
port 7550, beside its ordinary AAC tags:

| Property | Observed |
|---|---|
| Carrier | FLV tag type **10** |
| Body | One raw Opus packet, no header; TOC `0xB8` (CELT wideband, mono, 20 ms) |
| Size | 161 bytes every 20 ms (constant, about 64 kbit/s) |
| Trailer clock | 48000 (AAC tags use 16000, video and script 90000) |
| Order | Each track increases; the real camera's AAC and Opus tags do not interleave in time order |

A one-time setup tag of type 10 precedes the packets. The bridge sends
`CF 00 03 00`, the value two open projects report from real cameras (another
reports `CF 00 03 02`); it was not captured here.

The recorder stores only the AAC track.

**The bridge's stream must not copy that interleaving.** Protect's media server
treated the bridge's AAC and Opus tags as one audio sequence and dropped the
connection on the first step back (`Backward timestamp ... on audio track of
stream. Terminate connection`), looping every channel. `clock_sync`'s
`AudioOrder` therefore holds Opus tags until the AAC tag that covers them,
stamps them between it and the previous one, and raises an AAC stamp that would
step back. Video is never touched.

The AAC frame must not overtake its Opus packets either, so `unifi/opus_mux.py`
holds an AAC frame, for at most 300 ms of media, until Opus has reached it.

AAC trailers use the sample rate, read from the AAC sequence header, as a real
camera does, and frames are counted in samples rather than in the whole
milliseconds FLV carries. With a fixed 11025 Hz clock the recorder stored the
track at 11025 and its RTSPS output counted those ticks as 16000 Hz samples:
64 ms frames came out 44 ms apart, with a jump of over 1 s at every
`onClockSync`. `onMetaData` and `ChangeVideoSettings` announce the same rate.
No track's trailer time ever steps back, and frame times come from the
monotonic clock, so a host clock step only moves the `onClockSync` mapping.

A broken Opus track that had been working ends the pipeline, so that the stream
restarts with live sound; one that never worked is left out.

`ffmpeg` cannot write the Opus track into FLV, so `unifi/opus_mux.py` takes Opus from a
second Ogg output of the same `ffmpeg` process. Two details matter:

- Both outputs need the same `-output_ts_offset 1 -avoid_negative_ts disabled`.
  Each muxer otherwise shifts its own timestamps and the tracks drift apart by
  the audio priming delay or the start offset.
- The Opus output needs `-vn -sn -dn`. Without it a source with no audio makes
  `ffmpeg` encode the video into the Ogg pipe.

## 12. Trailer Time Under Real Delivery (2026-12-30)

`TrailerClock` ties media time to wall-clock. What real cameras and `ffmpeg`
do to that, as measured on two bridged cameras:

- **Uneven delivery is normal.** A camera's main stream reached `clock_sync` in
  batches, some tags 1.2 s later than the best ones, with continuous media time.
  Re-anchoring on each late tag made the clock jump and snap back: 6 % of the
  recorded audio frames were bunched and one file had 73 jumps of up to 3.4 s.
  The clock now moves only after 3 s in which every tag is more than 0.8 s late,
  or at once when media time itself goes back.
- **Protect discards a frame stamped more than 1000 ms before it arrives**
  (`FeedData FAILED`, with a threshold of 1000 ms in the same line). So whatever the offset says,
  no trailer is more than 0.8 s older than its arrival: what a short stall held
  back is stamped closer together rather than thrown away.
- **The start of a stream is still bunched.** A relay hands over its buffered
  group of pictures at once (about 2 to 3 s of media), and those tags take their
  arrival time. Spacing them would mean stamping frames seconds in the past and
  holding the stream back at start. Bunched video frames are 2 ms apart.
- **Video frames must not share a millisecond.** The recorder can drop a video
  frame stamped in the same millisecond as the one before (seen as a frame that
  never reaches the browser), and Chrome's H.265 WebRTC view does not recover
  from the missing frame: the tile freezes until reloaded. `clock_sync` keeps
  video trailers at least 2 ms apart, so frames that arrive together can be
  stamped slightly after their arrival.
- **`ffmpeg` restarts FLV timestamps after 31 bits** (24.9 days); the Opus ones
  added by `opus_mux` count on. Both are unwrapped modulo 2^31.
- **Copied audio needs `-copyinkf:a`.** `ffmpeg` 7.1 otherwise drops every
  copied AAC packet of these cameras.
- **Camera audio that stops stalls the video**, for up to `ffmpeg`'s
  interleave limit of 10 s: audio and video share one output. Not changed.
- **Run `ffmpeg` with `-correct_ts_overflow 0` on RTSP inputs.** If a stream's
  first timestamp is slightly below zero (it can be, with audio and video),
  `ffmpeg` takes the stream to sit at the top of the 32-bit range and takes 2^32
  off every timestamp from 2^32 / 90000 - 60 s (13 h 14 min) on. The muxer then
  holds the last video timestamp while audio carries on. The RTSP demuxer
  already counts in 64 bits.
- **A stuck video track ends the pipeline.** Trailer times are clamped, so
  Protect would not notice. `clock_sync` exits when video falls 30 s of media
  behind audio for 5 s, and the stream watchdog starts again. Audio that stops
  does not end it.
