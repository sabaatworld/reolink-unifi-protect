# AGENTS.md — UniFi-Cam-Proxy (Reolink → UniFi Protect Bridge)

Bridges Reolink cameras into UniFi Protect as native cameras: RTSP/media
workers, a Protect websocket bridge client (`unifi/cams/`), per-vendor
device drivers (`unifi/reolink_*.py`), an AI-box fan-out service
(`deploy/ai-fanout/`), and native-host deployment (`deploy/native/`).

## What's What

- **Current product:** the native bridge in `unifi/` — Reolink cameras
  adopted by Protect as first-class cameras (streaming, AI events/boxes,
  doorbell/talk, PTZ, settings sync). The `rtsp` source is the developed
  path; other vendored sources remain from upstream.

General layout: `unifi/` bridge code · `deploy/native/` systemd
per-camera instances + release tooling · `deploy/ai-fanout/` Node
Baichuan fan-out service · `deploy/docker-compose.yml` Docker deployment ·
`docs/` shipped product docs · `tests/`.

This repo must stay portable: **no PII** — no real IPs, MACs, hostnames,
names, serials, SSIDs, or credentials. Placeholders only; scan every
diff before committing. Design specs, implementation plans, research
reports, session handoffs, instance inventories, and legacy archives do
not belong in this repo — keep them in the owner's private workspace
only.

## Commits

- **Never commit automatically.** Leave changes in the working tree for
  the owner to review and commit. (Applies regardless of plugin/skill
  workflows that suggest committing.)
- Keep commits focused and explain the root cause, not just the change.

## Releases

- Follow [`RELEASING.md`](RELEASING.md): `scripts/cut-release.sh` is
  the only writer of `unifi/version.py`; tags are immutable (never
  move/delete — supersede with a patch); every release ships a
  `CHANGELOG.md` section (snapshots don't); an agent never cuts a
  major without the owner's go-ahead (`--confirm-major`).
- No native bundles are published to GitHub, ever. Native installs
  build from a tagged checkout on the host via
  `deploy/native/build-release.sh`.

## Documentation

- Only shipped product docs belong in this repo: `README.md`,
  `CHANGELOG.md`, `RELEASING.md`, `docs/*.md`, `docs/sources/`,
  `docs/images/`, and `deploy/native/README.md`.
- Do **not** commit design specs (`docs/specs/`), implementation plans
  (`docs/plans/`), research/verification notes (`docs/research/`),
  session handoffs (`docs/SESSION-STATUS.md`), instance inventories, or
  legacy archives (`legacy/`) here — those stay in the owner's private
  workspace.
- Markdown headings use Title Case.

## Consistency and Completeness

- Proper fixes only — no patch-workarounds that paper over a root cause.
  Find the root cause with evidence at every system boundary first
  (Protect DB/API ↔ bridge journal ↔ camera CGI readback ↔ camera UI).
- Finish the job: code + tests + deployment + live verification +
  docs in the same change. A fix that isn't verified on the real
  camera isn't done.
- Consistency beats speed: the same behavior for every camera instance
  (doorbell, PTZ, future cameras). Per-camera differences go in config
  (unit flags / env file), never in hardcoded branches.

## Camera-Specific Values Are Config, Not Code

- Anything that varies by camera model/unit (PTZ ranges/travel, zoom,
  tracking steps/modes, identity, speeds) lives in that instance's unit
  flags/env — never as code constants. Code defaults must be neutral
  (unset = feature absent) or genuinely protocol-generic.
- Code comments stay generic; model-specific measurements and
  provenance go in `docs/PROTOCOL-NOTES.md`, referenced briefly from
  code only where needed.

## Restart Resilience

Every feature must survive restart of camera, Protect, and proxy/CT
host without manual recovery. On-device state (camera/Protect) is the
source of truth; bridge-local state must be durable (`StateDirectory`)
or rebuildable — never in-memory-only critical mappings. After any
restart: re-login, re-read, re-verify (old success codes prove
nothing); supervise helpers by liveness (heartbeats), not only
crashes; degrade safely while a dependency is down (fallback paths,
no-op over guessing) and recover automatically. Qualify live by
restarting components and proving the feature end-to-end.

## Feature Policy

- **Enable every feature the camera supports.** Probe unknowns live
  (CGI `Get*` commands, web UI) instead of assuming or leaving features
  off. Advertise a capability to Protect only after exercising it
  end-to-end (toggle in Protect → readback on camera → visible effect).
- The only features left off are ones affirmatively shown harmful
  (e.g. busy-polling that fights push channels, always-on box streams).
  Record why in `docs/FLAGS.md`.

## Configuration

- The main code supports multiple camera types; **camera-specific
  behavior goes in options** (CLI flags in `unifi/cams/rtsp.py`, set
  per instance in its systemd unit/env), never hardcoded branches or
  constants. Examples already configured this way: zoom steps/ratio,
  tracking timeout steps, Animal-bit mode, vehicle-tracking
  advertisement, move/zoom speeds, home-guard vs preset.
- Driver modules (`unifi/reolink_*.py`) hold protocol mechanics only;
  anything that varies by model is a constructor parameter fed from
  those options, with a sane default for the common case.
- Adding camera-specific behavior means adding an option + a unit
  flag for instances that need a non-default value.

## Camera-Write Rules (Learned the Hard Way)

- A success status code is **not** proof a write applied. Always read
  back and verify; log the readback. (On tested Reolink firmware the
  nested `{"AiCfg": {...}}` `SetAiCfg` form returns success but silently
  ignores `aiTrack`/`trackType`/`aiStopBackTime`; flat writes apply.)
- Reuse one CGI token per client; cameras cap sessions and lock out
  after repeated failed logins. Never brute-force logins in probes.
- **No pulse jogging.** Short PTZ pulses do not work properly on
  these rolling cameras — they may appear to work but landing is
  unreliable. Never implement pulse-goto; move only via verified
  camera presets (`ToPos`) and the guard point.
- Env files are systemd `EnvironmentFile` syntax — do not shell-source
  them; strip surrounding quotes when parsing manually, and never print
  secret values (only key names).

## State Sync (Protect ⇄ Camera)

- Protect-wins at connect (like native cameras): stored Protect
  settings are applied to the camera on (re)connect.
- Camera-wins while connected: a periodic poll derives camera state
  (auto-track classes/timeout, zoom) and patches Protect back / sends
  `EventCommandStatus`. Partial Protect pushes are completed from
  Protect's stored camera state via its API when credentials allow.
- Units matter: Protect `[Zoom]` position and `EventCommandStatus` are
  motor steps; `ispSettings.zoomPosition` is percent. Object Stops is
  discrete on the camera (the configured steps, e.g. 10/20/30/60) — snap Protect's continuous
  slider to the nearest step (ties lower) and use the snapped value as
  the known state.
- Classes Protect's UI cannot represent (Animal tracking) follow a
  per-camera option (`--ptz-tracking-animal-mode`): `link-person`
  mirrors the people bit so both Reolink checkboxes move together,
  `preserve` leaves the camera bit untouched, `exact`/`off` derive it
  from the applied classes. Animal is never patched into Protect.

## Build, Test, Deploy

- Format with black; run the full suite (`pytest`) in a host venv
  before deploying. Tests that simulate camera firmware must encode
  the firmware's real write semantics, not the API's promises.
- Deploy only via `deploy/native/build-release.sh <instance>
  <release> <source-dir>` on the bridge host (wheelhouse reuse,
  tests, `npm ci`, switch `current`, restart, prune).
- Releases are ~350 MB: `deploy/native/prune-releases.sh` (newest 2 +
  `current`, run weekly by `reolink-prune.timer` and by every deploy)
  keeps the host disk from filling. Never hand-build releases.
- Secrets live only in the host env file (0640), never in this repo.

## Monitoring

Watch per instance, and investigate regressions before adding features:

- Bridge + worker CPU/RSS; VAAPI GPU utilization (`/dev/dri/renderD*`
  load from the encode workers) — a runaway worker shows up here first.
- Host disk: release directory growth and Protect ingest rate
  (bitrate × 86400 ≈ GB/day per camera on the NVR).
- Journal signals: CGI login failures (`rspCode`), rejected PTZ ops,
  state-sync divergence, fan-out exits, restart loops (`NRestarts`).

## Live Testing Method

1. Capture baselines before changing anything (camera CGI state,
   Protect camera object via API, relevant journal lines).
2. Change one variable at a time; after each step re-read **all three**
   sources: Protect DB/API, bridge journal, camera CGI readback (the
   web UIs do not auto-refresh — reload the page/panel before reading).
   Also eyeball UniFi Protect in a browser and the Reolink web
   interface — the UIs must agree with the API/journal/CGI readbacks.
3. Restore baselines when an experiment disturbs them, and say what
   final state you left behind.

## Enrolling a New Camera

1. Probe live first: CGI surface (`Login`, `GetAiCfg`, `GetZoomFocus`,
   `GetPtzGuard`, ISP/white-LED/snapshot commands), stream profiles and
   codecs, PTZ capabilities (presets? zoom motor range? guard point?),
   AI classes, talkback. Note session caps before probing hard.
2. Choose/create the Protect identity (model/sysid/platform/fw) and
   verify Protect recognizes it without flapping.
3. Add a per-camera unit + env (identity, zoom steps/ratio, worker
   encode mode, relay port, talk IP/port) from the templates in
   `deploy/native/`; feature differences belong here, not in code.
4. Reserve the talkback IP/port on the host (second NIC or alias,
   firewall: UDP talk port from the NVR only); never let two instances
   bind the same advertised IP:port.
5. Qualify end-to-end before calling it done: live + playback, PTZ
   directions/diagonals/home, zoom both ways, auto-track toggles +
   timeout both directions, talkback both ways, spotlight, snapshot,
   ISP settings, reboot forwarding, detection events with boxes,
   bridge/Protect/camera restart recovery, CPU/GPU/disk observation.
6. Record the enrollment (identity, flags, gotchas) in
   `deploy/native/README.md` and `docs/FLAGS.md` — placeholders only.
