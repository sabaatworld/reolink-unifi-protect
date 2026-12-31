# Native Doorbell Deployment

Runs the RTSP bridge and its standalone Node Baichuan fan-out unit without Docker
(the bridge-supervised boxes-only fan-out remains the Docker path).
Requires Python >=3.12.4, FFmpeg with AAC/PCMU, netcat (`nc`), Node.js 22
and a tested MediaMTX.
Keep application/Node releases read-only to the non-login service account.

The unit templates use `/opt/reolink-doorbell-bridge/current`, an isolated
venv, private `/etc/reolink-doorbell-bridge/doorbell.env` and a separate loopback
RTSP relay. The Baichuan fan-out unit pulls the camera's main profile once
(video + AI boxes) and an ffmpeg worker pulls the RTSP sub; both publish
aligned, audio-normalized streams into the relay; the bridge reads only
loopback. MediaMTX must not pull the camera as an RTSP source: on this
camera its per-track timestamp origins skew audio vs video by seconds
(measured ~3.4 s, both profiles), which the publishers avoid. The fan-out
is the explicit box source: no bridge-supervised process runs on native
instances (see the fan-out section below).
Populate model/sysid/platform/firmware from verified matching Protect evidence
before adoption; example identity fields deliberately do not guess this tuple.
Store real credentials/certificate outside the source tree, root-owned and
service-readable (directory 0750, files 0640). Never source the env file in a
shell, log its contents, or print live process command lines containing secrets.
The application reads `UNIFI_CAM_PROXY_TOKEN`, `REOLINK_AI_PASSWORD` and
`PROTECT_RING_PASSWORD` from the protected environment file. These secrets are
consumed after argument parsing so they do not enter unrelated child environments;
Node receives only its required camera password. Explicit legacy CLI flags still
override environment defaults, but the native unit does not pass secrets in argv.
Systemd expands each remaining `${NAME}` as a single argument. Encode camera credentials
in source URIs and serialize YAML safely. No shell evaluation is needed.

Install Node under a private versioned runtime path with verified official
release checksum. Use immutable Python and npm resolution; retain a wheelhouse,
artifact hashes, Python lock and npm lock for the tested deployment. Dependency
locks describe the platform/release that generated them, not all platforms.
Do not upgrade the existing camera proxy's environment or shared media binaries.

Use systemd-analyze verify before daemon-reload. Start the isolated relay first,
then the fan-out and the sub worker; verify only loopback 18554, the two
camera pulls (Baichuan main by the fan-out, RTSP sub by the worker; the
third camera connection is the Baichuan push login) and H.264/AAC
main/sub with aligned stream start times.
Start the bridge only with a fresh adoption token and final capability flags.
Note: when the bridge spawns a stream reader it must deliver FLV metadata to
Protect within 5 s (`waitForMetadata`); the bridge passes
`-analyzeduration 0` so FFmpeg starts emitting inside that window. Reading
the worker-fed loopback relay, a reader waits at most ~1 s for the sub
stream's 1 s-GOP IDR (main: 2 s GOP) and normally lands immediately.
Direct-from-camera reads missed the window reliably on sub (camera session
setup alone measures ~4–6 s, on top of its 4 s GOP), which is why the
bridge does not pull the camera directly.
Rings require a local Protect user with write access only to the adopted camera.
Talk UDP defaults to 7004 but Protect negotiates its bindPort; allow only that
actual port from the NVR and persist the narrow firewall addition. Box sink 18099
stays loopback. Existing camera units/configuration must not be restarted.

The main stream copies H.264; the sub stream is re-encoded in its worker to
CFR at the camera's configured rate (currently 15 fps, 384 kbit/s,
640×480; camera GOP 4 s) with a 1 s GOP (`-r 15 -g 15 -b:v 384k`) — the
camera's sub PTS stays VFR-bimodal (50/100 ms deltas averaging 15 fps)
despite the Constant frame-rate mode, which makes Protect's desktop
MSE player stall/reconnect every ~15 s. Keep the worker's `-r`/`-g`/`-b:v`
and the bridge's `--lo-fps` in sync with the camera's sub encoder settings.
The main profile is unchanged (2560×1920@20, 4096 kbit/s, GOP 2 s, copied
through; fan-out `VIDEO_FPS=20`).
The worker also sets `sliced-threads=0`: ultrafast's sliced threads emit two
slices per frame, and Protect's live path drops/misassembles the second
slice (bottom half renders flat gray on mobile, green on desktop, while
recordings stay clean). Keep exactly one slice per frame, like the
camera's own encoder.
Worker and fan-out publisher normalize AAC to mono 16 kHz/32 kbit/s on CPU
(first in the publishers with `first_pts=0`, again in the bridge; `-c:a copy`
from the relay into FLV silently drops this camera's AAC, so the bridge
re-encodes). With `--opus-audio` the bridge's ffmpeg also encodes the same
audio to Opus on a second output, which `unifi.opus_mux` adds to the FLV; it
opens no further input. GPU
encoding is intentionally off unless measured compatibility requires it.
Talkback: current Protect negotiates Opus (`serverudp-rtp`); the bridge
strips RTP headers, wraps Opus packets in Ogg framing, and decodes to
G.711 mu-law for the camera backchannel (legacy AAC negotiation still works). Button presses arrive via Baichuan
push, with `--reolink-visitor-poll` (1 s GetEvents edge poll) as a safety
net if the push session dies silently; the 10 s ring dedup prevents
double-rings. Enable the bridge at boot
(`systemctl enable reolink-doorbell-bridge`): its unit wants the relay, the
sub worker and the fan-out, so one start pulls up the whole stack in boot
order (readers may 404-respawn once while the publishers start, then
converge).
Feature flags enable doorbell/speaker/talk, button/AI push (with the
GetEvents visitor poll as safety net, above), native snapshots, image
controls, camera reboot and always-on main-stream boxes from the fan-out
(a push whose boxes fall under the confidence floor, or a dead fan-out
sink, still starts the event synthetically after `--ai-push-grace-s`).
No PTZ, spotlight or invented package/face capability. Test real
detections, object crops, rings/call UI, audio and controls; advertising
flags is not proof of operation. The fan-out's single Baichuan pull
carries main video + boxes; the push login is the only other Baichuan
connection (two video-profile pulls per camera in total).

Rollback: stop/disable only the new units (bridge, relay, sub worker,
fan-out; the retired main worker stays disabled for rollback) and
undo only the registered firewall delta; preserve existing E1 units and
source settings. Keep Protect
adoption/recordings and recorded rollback artifacts until owner confirmation.
Switch `current` to a prior qualified release when available. Remove task
scratch/reproduction environments only after confirmation; do not remove shared
packages or old camera records as routine cleanup.

## Reproduce a Tested Release Offline

The reference bridge-host runtime uses official Node.js v22.24.0 under
`/opt/reolink-doorbell-bridge/runtimes/node-v22.24.0-linux-x64`, selected by
`/opt/reolink-doorbell-bridge/node`. Verify its archive against the official
release SHASUMS256.txt before extraction. Keep application source, production
npm lock and resolved wheel hashes together with each release manifest.

Build wheels in an isolated builder environment from the recorded lock. The
source archive requirement for flvlib3 must first be pinned in the staged
release to the commit recorded by the lock. The native unit never runs pip.
Example commands, with `release`, `builder` and `artifacts` set to the intended
versioned directories:

```sh
"$builder/bin/pip" wheel --no-deps --wheel-dir "$artifacts/wheels" -r deploy/native/requirements.lock.txt
"$builder/bin/pip" wheel --no-deps --wheel-dir "$artifacts/wheels" "$release"
(cd "$artifacts/wheels" && sha256sum *.whl > SHA256SUMS)
# On the destination, compare with the retained trusted manifest before installing:
(cd "$artifacts/wheels" && sha256sum -c SHA256SUMS)
python3 -m venv "$release/venv"
"$release/venv/bin/pip" install --no-index --no-deps "$artifacts/wheels/"*.whl
"$release/venv/bin/pip" check
(cd "$release" && venv/bin/python -m pytest -q)
(cd "$release/deploy/ai-fanout" && npm ci --omit=dev --no-audit --no-fund)
```

Build each package with `--no-deps` from the fully resolved lock, then install
the complete verified wheel set with `--no-deps`. This avoids pip treating the
same direct archive URL with and without a hash fragment as two conflicting
candidates. `pip check` and the full suite verify the resulting dependency set.
An ordinary combined install of the floating root requirements and pinned lock
is not the tested reproduction path. Do not mix two versions of the application
wheel in one release's wheel directory. Existing runtime wheels can be reused
only after verification against their original recorded hashes.

Keep ring secret empty in the example until a real camera-scoped local account
is configured. Never log protocol payloads containing adoption or auth tokens.
The talk listener follows Protect's negotiated port and closes its socket and
speaker session on disconnect; retain the NVR-only firewall prerequisite.

## Native E1 PTZ Deployment

A second, independent instance of the same stack for a Reolink E1 Outdoor
Pro-class PTZ camera: `reolink-e1-{bridge,media,worker-main,worker-sub,fanout}.service`,
user `e1-bridge`, `/opt/reolink-e1-bridge/current`, private
`/etc/reolink-e1-bridge/e1.env` (0640) and loopback relay 18555 (AI box sink
18100). The doorbell instance above is untouched; the two share only the
host binaries. Enable all five units at boot
(`systemctl enable reolink-e1-bridge` pulls the relay, workers and fan-out
in order via `Wants=`).

Topology mirrors the doorbell's proven shape: the main worker pulls the
camera's RTSP main, the Baichuan fan-out pulls the camera's sub (video +
boxes) into the raw loopback path, and the sub worker transcodes that
raw path; all publish ffmpeg-normalized streams into the publisher-fed
loopback relay; the bridge reads loopback only, never the
camera directly (direct reads miss Protect's 5 s `waitForMetadata` window
on this camera family, and MediaMTX-as-source skews A/V by seconds). The
main worker copies HEVC video and re-encodes AAC. The sub worker encodes
HEVC once on VAAPI (`hevc_vaapi`, CFR at the bridge's `--lo-fps`, 1 s GOP,
single B-frame-free GOP) because Protect opens video2+video3 concurrently:
encoding per reader in the bridge would duplicate the work. The bridge
then copies both channels (`--hi-codec h265 --lo-codec h265`); lo HEVC
still takes the `unifi.hevc_flv` rewrite (`_emits_h265` covers video2/3
when `lo_codec` is h265), since stock-FLV HEVC tags are undecodable by
Protect. VAAPI output must stay single-slice per frame — the doorbell
worker's x264 sliced-threads quirk does not apply to a hardware encoder,
but verify slice flags on your encoder before trusting it.

Identity is env-driven like the doorbell's (`CAM_NAME`, `CAM_MAC`,
`PROTECT_MODEL/SYSID/PLATFORM/FW_VERSION`): populate it from verified
matching Protect evidence for the exact model tuple you advertise (PTZ
controls are gated on the sysid+platform pair). There is deliberately no
`--fw-build` line in the E1 bridge unit until a matching build string has
been sourced; if Protect recognizes the camera only generically or flaps
a firmware update, source the build, add the flag, and re-adopt with a
fresh token (Protect caches the identity tuple at adoption). Example
identity values in `e1.env.example` are dummies, not a matching tuple.

Features: PTZ with `--ptz-home-guard` (Protect's Home View drives
`SetPtzGuard` toPos, for cameras whose only named position is the guard
point — presets stay the default via `--ptz-home-preset`), spotlight,
speaker/talkback, Baichuan push AI, snapshots, ISP controls and camera
reboot forwarding. Camera-specific PTZ parameters live in the unit/env,
not the code: `--ptz-zoom-steps`/`--ptz-zoom-ratio` advertise this
model's optical zoom range (Protect derives the slider range and "xx"
labels from them, and its `zoomPosition` pushes are driven to the motor
by feedback loop; connect is Protect-wins, so the stored percent is
driven on reconnect), and
Protect's PTZ Auto Tracking toggle maps onto the camera's native
`aiTrack`/`trackType`/`bSmartTrack` with flat `SetAiCfg` writes verified
by readback — the nested `{"AiCfg": {...}}` form returns success but
silently ignores those fields on this firmware, and the Reolink app's
Auto Tracking toggle reads `bSmartTrack`. The per-class selection arrives inside
`ChangeSmartDetectSettings` as `enablePTZAutoTracking{objectTypes}`,
while `ChangePTZAutoTrackSettings` carries only the timeout
(`aiStopBackTime`). Different PTZ models get their own units with their
own values. Two bridges on one host must not share a talk port: give
each camera its own host IP (e.g. a second NIC) — Protect assigns
`bindPort 7004` to every camera, and the bridge binds its advertised
`--ip` (or, when `--ip` is not local, the local source IP routing to
`--host` rather than `0.0.0.0`, so a second instance on another NIC is
not blocked) and retries in the background instead of crashing when the
port is taken. **Dual-NIC ARP flux on a shared subnet:** when two host
NICs (`eth0`, `eth1`) share the same `/24` subnet, Linux's default
`arp_ignore=0` / `arp_announce=0` causes both NICs to answer ARP for
both IPs, flipping the router's ARP cache between MACs and stalling
routed camera streams across all instances simultaneously. Persist
`/etc/sysctl.d/99-dual-nic-arp.conf` with `arp_ignore = 1` and
`arp_announce = 2` on `all`, `eth0`, and `eth1` (and apply via
`sysctl -p`). The zoom slider drives the motor through a latest-target
worker fed by both `[Zoom]` messages (absolute steps) and
`zoomPosition` percent pushes; Protect sends `Zoom` with
`responseExpected=false`, so it must stay exempt from the dispatcher's
response gate or every slider drag is silently dropped. Actual zoom
state syncs back to Protect via `EventCommandStatus` updates after
drives and from the 60 s state-sync poll. Connect is Protect-wins for
auto-tracking too: stored classes/timeout apply on reconnect (partial
pushes are completed from Protect's API when the bridge user can access
the camera). Camera-side PTZ behavior is per-model config in the unit:
`--ptz-tracking-timeout-steps` (allowed Object Stops values),
`--ptz-tracking-animal-mode` (Animal bit derivation; `link-person`
mirrors the people bit because Protect has no Animal toggle),
`--ptz-auto-track-vehicle`, and the move/zoom speed caps. AI boxes come from the Baichuan fan-out
unit on the **sub** stream (the bridge keeps `--ai-sink-port` and the push-fallback grace applies at
that sink): cameras of this family embed the AI headers in both streams, and sub is roughly ten times
cheaper than main Baichuan. If boxes are absent on sub, retry the fan-out with `PROFILE=main`; if
classes look swapped, remap them via `LABEL_REMAP` in the fan-out unit instead of guessing.
Advertising a flag is not proof of operation — exercise PTZ directions
(including diagonals and a disconnect mid-move), talk toggles, and a real
detection before calling the deployment done.

Four more settings sync in both directions under the same policy
(Protect-wins at connect, camera-wins patch-back from the 60 s poll,
readback-verified writes; API patch-back needs the bridge's Protect user
to be granted access to the camera): Color Night Vision selects Night
Smart Mode and forces its person/vehicle/animal smart triggers on;
Overlay Information (Time / Camera Name / Logo + position — Bitrate has
no Reolink equivalent) drives the camera OSD; Frequency Setting maps
`aeMode` auto/flick50/flick60 onto antiFlicker Other/50HZ/60HZ (the
auto target is per-camera config, `--flicker-auto-value`; an `auto`
seen on the first push of a run adopts the camera's current value
instead of overwriting it, so a camera sitting at 60HZ adopts as
flick60 in Protect); Auto Return Home After Inactivity maps its toggle
(`backToPresetPosition`) and interval onto Monitor Point auto-return —
Protect never pushes the interval, so it is merge-fetched from Protect's
API like the tracking timeout (Protect's slider is a hardcoded 10–60 s;
the camera accepts 10–300 s, and intervals over 60 s are logged rather
than patched back).

Position and presets: `GetCurrentPosition` reports the camera's live
motor readback (`GetPtzCurPos` nested param + zoom steps; degrees are
steps × per-camera configured gear ratios), and also
prompts the preset-save detector. The bridge polls
Protect's presets API (slow 60 s piggyback + 1 s fast window after
each position query) and diffs by preset entity id: a saved/updated
preset is captured into a camera preset (readback-verified) only if
the camera is still at the saved view, with a durable
percentage-of-range record per slot (per-camera configured ranges;
file under `StateDirectory=`). Recall is `ToPos` to a verified camera
preset only (explicit map > save-time record > derived id verified
by readback); anything unverified — including legacy zero-coordinate
slots — is a logged no-op with no motion. Saving Home in Protect
captures the current view as the camera guard point (`setPos`,
verified by `toPos` settle-compare); Home recall is guard `toPos`
on guard-configured instances. Full wire shapes for both sides
(Protect payloads and presets API, Reolink CGI, worked examples,
range calibration): `docs/PROTOCOL-NOTES.md` §6.

Restart resilience: all units order after `network-online.target` and
the bridge's Protect connect loop retries in-process on unreachable
network (boot races must not kill the process). The fan-out's Baichuan
session retries back off 5 s → 60 s, resetting on a successful login.
Talkback binds the advertised IP with a background retry — pin that
address on the guest NIC (DHCP reservation or static config): if the
address drifts, talk stays down until it returns, then binds itself.

Talk UDP port is negotiated by Protect (`bindPort`); allow only the
assigned port from the NVR in the host firewall, as with the doorbell.
Never run a second stack pulling the same camera at the same time beyond
a timed probe (camera session caps). Rollback: stop/disable only the
`reolink-e1-*` units and undo only their firewall delta; the previous
proxy deployment, if any, is re-enabled separately.

## Deploying a New Release (and Disk Hygiene)

Each release is a full source copy plus venv and fan-out
`node_modules` (~350 MB), so old releases must be pruned or the host
disk fills — this happened once in practice. Logs are capped automatically: every `build-release.sh` run
provisions the journald drop-in (`journald-camera-proxy.conf` in
this directory is the documented default →
`/etc/systemd/journald.conf.d/camera-proxy.conf`, restarted only
when changed): `SystemMaxUse=100M`, `SystemKeepFree=500M`,
`RuntimeMaxUse=50M`, `MaxRetentionSec=14day`. Tune via
`JOURNAL_SYSTEM_MAX_USE`, `JOURNAL_RUNTIME_MAX_USE`,
`JOURNAL_SYSTEM_KEEP_FREE`, `JOURNAL_MAX_RETENTION_SEC` in the
deploy environment. The bridge logs only to the journal (no log
files), so this bounds all proxy/fan-out log growth. Two scripts
automate release pruning:

- `prune-releases.sh <instance-root> [keep=2] [--dry-run]` — deletes
  all but the newest `keep` releases (always keeping the one `current`
  points at). Installed as `/usr/local/bin/prune-releases.sh` and run
  weekly by `reolink-prune.timer` (Sun 04:00, persistent) for both
  instances. Manual run: `prune-releases.sh /opt/reolink-e1-bridge 2`.
- `build-release.sh <doorbell|e1> <release-name> <source-dir>` — the
  whole deploy in one step, run as root on the host: prunes first if
  disk is low, pins flvlib3, builds/reuses the verified wheelhouse
  (`<root>/artifacts/wheels`), creates the release venv, `pip check`,
  full test suite (unless `--skip-tests`), `npm ci`, switches
  `current`, restarts the bridge unit, then prunes to `--keep N`
  (default 2). Source it from a tree at the desired revision:

  ```sh
  rsync -az --exclude .git --exclude venv --exclude node_modules \
      ./ root@<host>:/root/<release>-src/
  ssh root@<host> "/usr/local/bin/build-release.sh e1 <release> /root/<release>-src"
  ```

  Dependency wheels are reused after hash verification against
  `<root>/artifacts/wheel-sha256.json` / `artifacts/wheels/SHA256SUMS`;
  if the wheelhouse is empty the script builds it from
  `requirements.lock.txt` (needs network for the flvlib3 archive).
  Rollback is re-running the script for the previous release name after
  re-staging its source (pruned releases keep only their wheel, not
  their tree), or pointing `current` back manually before pruning
  removes it — prune always spares the `current` target.
  A release older than a flag exits on it: before going back to one without
  `--opus-audio`, remove that flag from the bridge unit and run
  `systemctl daemon-reload`.

## Baichuan Fan-Out Units (Pull Dedupe)

Since 2026-12-16 each camera's AI boxes and one video profile come
from a single Baichuan pull served by a standalone fan-out unit
(`deploy/ai-fanout/fanout.mjs`), replacing the RTSP worker for
that profile so only one Baichuan video pull runs per camera:

| Instance | Fan-out unit | Publishes | Retired (kept for rollback) |
|---|---|---|---|
| E1 | `reolink-e1-fanout.service` | `e1_sub_raw` (worker-sub transcodes loopback → `e1_sub`) | camera RTSP sub input; boxes via `reolink-e1-boxes` |
| Doorbell | `reolink-doorbell-fanout.service` | `doorbell_main` | worker-main (disabled); boxes via `reolink-doorbell-boxes` |

The fan-out posts boxes to the bridge sink (`--ai-sink-port`);
bridges pass no supervised box flag on fanned-out instances. `build-release.sh` restarts
the fan-out unit when it is enabled and active (a deliberately
stopped fan-out stays stopped). Rollback per camera (in-release,
no code change): stop the publisher fan-out, restore the retired
worker's camera input (doorbell: enable `reolink-doorbell-worker-main`
from its retained template; E1: point worker-sub back at the camera
RTSP sub via its host `.bak` unit), enable the boxes-only fan-out
(`reolink-<instance>-boxes.service` templates: same sink, no
publisher), `daemon-reload`, restart the worker + boxes unit +
bridge — restoring the separate worker + boxes-only fan-out topology.
Lessons baked into `fanout.mjs` (see PROTOCOL-NOTES §8): per-input
ffmpeg probe limits, independent per-input write chains (a shared
chain deadlocks against ffmpeg probing on large keyframes),
wallclock pipe timestamps, session-scoped publisher teardown (the old
ffmpeg is awaited before retry, so the in-process backoff actually
runs), a 30 s frame-stall session end (pings do not count as frame
activity), sink heartbeats only while a session is active (so a
Baichuan outage goes stale at the bridge and push-fallback engages),
and a 120 s no-progress process self-exit so systemd restarts a truly
wedged fan-out. Note the doorbell camera rejects a
second concurrent main pull (Baichuan 400) — always stop the
bridge and any other fan-out for that camera before starting its fan-out.

## Local NTP for Isolated Camera VLANs (Optional)

When the bridge host sits on an internet-isolated camera VLAN, it can
serve its host-synced clock locally to cameras via `chronyd -x`
(server-only mode for unprivileged LXCs that share the hypervisor's
NTP-synced kernel clock):

- `/etc/systemd/system/chrony.service.d/lxc-server-only.conf`: clear
  `ConditionCapability=` and set `ExecStart=!/usr/sbin/chronyd -x -F 1`
  (the `!` prefix keeps root for binding UDP 123 before dropping to `_chrony`).
- `/etc/chrony/chrony.conf`: `local stratum 3`, `bindaddress <bridge-vlan-ip>`,
  `allow <camera-vlan-cidr>`, `cmdport 0`.
- Host `nftables`: allow `ip saddr <camera-vlan-cidr> udp dport 123 accept`.
- Point each camera's NTP server to `<bridge-vlan-ip>:123` and enable
  `--reolink-ntp-sync-interval 900` (15 min) on bridge units to prevent
  camera clock drift without any cross-VLAN firewall rules or internet access.
