// Baichuan fan-out service (single Node box/publisher service):
//
// Publisher mode (PUBLISH_PATH set; native systemd units): one live
// pull carries both the published video profile and the AI boxes.
//   BaichuanVideoStream (profile) ─┬─ videoAccessUnit ─► ffmpeg ─► MediaMTX (loopback RTSP)
//                                  ├─ audioFrame (ADTS AAC) ────► ffmpeg input 2
//                                  └─ additionalHeader ─► decode.mjs ─► bridge AI sink (HTTP)
//
// Boxes-only mode (PUBLISH_PATH unset; bridge-supervised in Docker
// via --ai-fanout, or standalone rollback units): same pull, headers
// only — video/audio frames count for liveness but are not forwarded.
//
// The bridge sink contract is ({boxes, frameWallMs?, frameMicroseconds?}
// via posting.mjs) in both modes.
// Liveness: a session with no video/audio/header frames for 30 s is
// ended and retried with backoff; pings do not count as frame activity
// (a pingable-but-frozen stream must not zombify). The process exits
// nonzero only if it makes no progress at all (login attempts or
// frames) for 120 s, so systemd restarts it. Sink heartbeats are
// posted only while a session is active: posting empty reports during
// a Baichuan outage would keep the bridge's sink "fresh" and mask the
// push-fallback synthetic start.
import { spawn } from "node:child_process";
import { realpathSync } from "node:fs";
import { once } from "node:events";
import { pathToFileURL } from "node:url";
import { ReolinkBaichuanApi, BaichuanVideoStream } from "@apocaliss92/nodelink-js";
import { decodeCopies, createSizeLatch } from "./decode.mjs";
import { shouldPost, buildPostBody } from "./posting.mjs";

const HOST = process.env.CAM_IP;
const USER = process.env.CAM_USER || "admin";
const PASS = process.env.CAM_PASS || process.env.REOLINK_AI_PASSWORD;
const SINK = process.env.SINK_URL;
const PROFILE = process.env.PROFILE || "sub";
const PUBLISH_PATH = process.env.PUBLISH_PATH || null;
const VIDEO_FPS = Number(process.env.VIDEO_FPS || (PROFILE === "main" ? 20 : 15));

export function resolvePostIntervals(env) {
  return {
    fastMs: Number(env.AI_POST_FAST_MS || 100),
    heartbeatMs: Number(env.AI_POST_HEARTBEAT_MS || 400),
  };
}
const { fastMs: FAST_MS, heartbeatMs: HEARTBEAT_MS } = resolvePostIntervals(process.env);
const QUIET = { log() {}, error() {}, warn() {}, debug() {} };

export function publisherArgs({ videoFormat, publishPath, fps }) {
  return [
    "-nostdin", "-loglevel", "warning", "-y",
    "-fflags", "+genpts+discardcorrupt",
    // Pipe inputs carry no timestamps; stamp by arrival wallclock
    // (frames arrive realtime from Baichuan). Framerate-only input
    // produced non-monotonic DTS in the G2 spike. Short probe limits
    // are essential: with defaults ffmpeg probes for 5 MB per input,
    // which the ~35 kbit/s audio pipe takes many minutes to fill.
    "-use_wallclock_as_timestamps", "1",
    "-analyzeduration", "2000000", "-probesize", "1000000",
    "-f", videoFormat, "-framerate", String(fps), "-i", "pipe:0",
    "-analyzeduration", "2000000", "-probesize", "1000000",
    "-f", "aac", "-i", "pipe:3",
    "-map", "0:v:0", "-map", "1:a:0",
    "-c:v", "copy",
    "-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "32k",
    "-af", "aresample=async=1000:min_hard_comp=0.100:first_pts=0",
    "-avoid_negative_ts", "make_zero",
    "-rtsp_transport", "tcp", "-f", "rtsp", publishPath,
  ];
}

const LABELS = { person: "person", people: "person", vehicle: "vehicle", animal: "animal", dog_cat: "animal" };
const T2_CLASS = { 1: "people", 2: "vehicle", 3: "animal" };
const REMAP = Object.fromEntries(
  (process.env.LABEL_REMAP || "").split(",").filter((s) => s.includes("=")).map((s) => s.split("=").map((x) => x.trim())),
);
const frameSizeLatch = createSizeLatch();
let latest = [];
let latestFrame = null;

// Box mapping (incl. throttled copies diagnostics): group per-class wrapper copies by
// identical rectangle, label from type2, normalize with the latched
// frame size. The boxedTlv counter makes TLV-decode coverage on a new
// camera/firmware observable from the journal.
let lastCopyLog = 0;
let boxedFramesTotal = 0;
let boxedFramesWithTlv = 0;
function mapHeader(rawHeader) {
  const { copies, frameWidth, frameHeight } = decodeCopies(rawHeader);
  const prevLatch = frameSizeLatch.size;
  const latched = frameSizeLatch.see(frameWidth, frameHeight);
  if (latched.w !== prevLatch.w || latched.h !== prevLatch.h) {
    console.log(`frame size latch ${prevLatch.w}x${prevLatch.h} -> ${latched.w}x${latched.h}`);
  }
  if (!copies.length) return [];
  const groups = new Map();
  const odd = [];
  for (const c of copies) {
    if (c.odd) {
      odd.push(c);
      continue;
    }
    if (c.x2 > latched.w || c.y2 > latched.h || c.x2 <= c.x1 || c.y2 <= c.y1) continue;
    const key = `${c.x1}_${c.y1}_${c.x2}_${c.y2}`;
    (groups.get(key) ?? groups.set(key, []).get(key)).push(c);
  }
  if (Date.now() - lastCopyLog > 1000 && groups.size) {
    lastCopyLog = Date.now();
    for (const [key, g] of groups) {
      const detail = g
        .map(
          (c) =>
            `${c.label}/t2=${c.t2}@${c.conf}(len${c.len}${c.extras ? ",x=" + c.extras : ""})`,
        )
        .join(" ");
      console.log(`copies [${key}]: ${detail} (size=${latched.w}x${latched.h} boxedTlv=${boxedFramesWithTlv}/${boxedFramesTotal})`);
    }
    for (const o of odd.slice(0, 8)) {
      console.log(`odd-tlv t1=${o.t1} t2=${o.t2} t=${o.t} len=${o.len} ${o.hex}`);
    }
  }
  const boxes = [];
  for (const g of groups.values()) {
    const best = g.reduce((a, b) => (b.conf > a.conf ? b : a));
    const w = best.x2 - best.x1;
    const h = best.y2 - best.y1;
    let type = LABELS[T2_CLASS[best.t2]];
    if (!type) continue;
    type = REMAP[type] || type;
    boxes.push({
      type,
      confidence: Math.min(best.conf, 100) / 100,
      coord: [
        Math.round((best.x1 / latched.w) * 1000),
        Math.round((best.y1 / latched.h) * 1000),
        Math.round((w / latched.w) * 1000),
        Math.round((h / latched.h) * 1000),
      ],
    });
  }
  if (boxes.length) {
    boxedFramesTotal++;
    if (frameWidth && frameHeight) boxedFramesWithTlv++;
  }
  return boxes;
}

const RECOVERABLE_SOCKET_CODES = new Set([
  "ECONNRESET",
  "EPIPE",
  "ETIMEDOUT",
  "ECONNREFUSED",
  "EHOSTUNREACH",
  "ENETUNREACH",
  "ERR_STREAM_DESTROYED",
  "ERR_STREAM_WRITE_AFTER_END",
]);

export function isRecoverableSocketError(err) {
  return Boolean(err && typeof err === "object" && RECOVERABLE_SOCKET_CODES.has(err.code));
}

export function attachPipeErrorHandlers(proc, onError) {
  const streams = [
    [0, proc?.stdin ?? proc?.stdio?.[0]],
    [1, proc?.stdout ?? proc?.stdio?.[1]],
    [2, proc?.stderr ?? proc?.stdio?.[2]],
    [3, proc?.stdio?.[3]],
  ];
  for (const [fd, stream] of streams) {
    if (stream && typeof stream.on === "function") {
      stream.on("error", (err) => onError(fd, err));
    }
  }
}

function withTimeout(promise, ms) {
  if (!promise || typeof promise.then !== "function") return Promise.resolve();
  let timer;
  return Promise.race([
    promise.finally(() => clearTimeout(timer)),
    new Promise((resolve) => { timer = setTimeout(resolve, ms); }),
  ]);
}

function waitForExit(proc, ms) {
  if (proc.exitCode !== null || proc.signalCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    proc.once("exit", () => { clearTimeout(timer); resolve(); });
  });
}

async function main() {
  // Publisher lifecycle is session-scoped: the exit handler only flags
  // the current session (never process.exit), teardown awaits the old
  // publisher's exit before the retry sleep, and queued writes capture
  // their publisher+generation so a dead session's writes can never
  // land in the next session's ffmpeg. (Previously `stopping` was
  // reset synchronously after kill(), so the late exit event fired
  // during the retry sleep and killed the process, defeating the
  // in-process backoff and risking login churn.)
  let publisher = null; // {proc, gen} of the live publisher, if any
  let publisherStopping = false; // teardown is killing it on purpose
  let publisherFailed = false; // current session's publisher died
  let streamFailed = false; // current session's Baichuan stream errored
  let sessionActive = false; // a Baichuan session is streaming frames
  let sessionGen = 0;
  let lastFrameMs = Date.now();
  let lastProgressMs = Date.now();
  for (const sig of ["SIGTERM", "SIGINT"]) {
    process.on(sig, () => {
      try { publisher?.proc.kill("SIGTERM"); } catch {}
      process.exit(0);
    });
  }
  // Safety net: an unhandled socket/pipe error (e.g. ECONNRESET from an
  // upstream camera drop inside nodelink-js or a dying ffmpeg pipe) ends
  // the current session for in-process retry instead of crashing Node.
  process.on("uncaughtException", (err) => {
    if (isRecoverableSocketError(err)) {
      if (sessionActive && !streamFailed) {
        console.error(`fanout: caught socket error (${err.code}); ending session for retry`);
        streamFailed = true;
      }
      return;
    }
    console.error("fanout fatal uncaughtException:", err);
    process.exit(1);
  });
  if (!HOST || !PASS || !SINK) {
    console.error("fanout: CAM_IP, CAM_PASS/REOLINK_AI_PASSWORD, SINK_URL required (PUBLISH_PATH optional: unset = boxes-only)");
    process.exit(2);
  }
  const publisherMode = Boolean(PUBLISH_PATH);
  // Independent chains per input fd: a single shared chain deadlocks
  // against ffmpeg's input probing (a large video AU write blocks
  // awaiting drain while ffmpeg waits for audio packets queued
  // behind it). Verified live in the doorbell G2 spike.
  let videoChain = Promise.resolve();
  let audioChain = Promise.resolve();

  function ensurePublisher(videoType, gen) {
    if (!publisherMode || publisher) return;
    const videoFormat = videoType === "H265" ? "hevc" : "h264";
    const args = publisherArgs({ videoFormat, publishPath: PUBLISH_PATH, fps: VIDEO_FPS });
    console.log(`fanout: spawning publisher (${videoFormat} -> ${PUBLISH_PATH})`);
    const proc = spawn("ffmpeg", args, { stdio: ["pipe", "pipe", "pipe", "pipe"] });
    const handle = { proc, gen };
    publisher = handle;
    attachPipeErrorHandlers(proc, (fd, e) => {
      if (publisher === handle && !publisherStopping) {
        console.error(`fanout: publisher pipe ${fd} error (${e.code || e.message}); ending session for retry`);
        publisherFailed = true;
      }
    });
    proc.stderr.on("data", (d) => {
      for (const line of String(d).split(/\r?\n/)) if (line.trim()) console.error(`ffmpeg: ${line}`);
    });
    proc.stdout.on("data", () => {});
    proc.on("exit", (code, signal) => {
      if (publisher === handle && !publisherStopping) {
        console.error(`fanout: publisher exited (code=${code} signal=${signal}); ending session for retry`);
        publisherFailed = true;
      }
    });
    proc.on("error", (e) => {
      if (publisher === handle && !publisherStopping) {
        console.error(`fanout: publisher error: ${e.message}; ending session for retry`);
        publisherFailed = true;
      }
    });
  }

  function enqueueWrite(fd, data) {
    const handle = publisher;
    const gen = sessionGen;
    if (!handle) return Promise.resolve();
    const writeOne = async () => {
      if (publisher !== handle || gen !== sessionGen || handle.proc.killed) return;
      const stream = fd === 0 ? handle.proc.stdin : handle.proc.stdio[3];
      if (!stream || stream.destroyed || stream.writableEnded) return;
      if (!stream.write(data)) await once(stream, "drain");
    };
    if (fd === 0) {
      videoChain = videoChain.then(writeOne).catch(() => {});
      return videoChain;
    }
    audioChain = audioChain.then(writeOne).catch(() => {});
    return audioChain;
  }

  // Posting tick: identical contract in both modes.
  let postInFlight = false;
  let lastPostMs = 0;
  let lastSentJson = "";
  let lastSentFrameKey = null;
  setInterval(() => {
    if (postInFlight || !sessionActive) return;
    const boxesJson = JSON.stringify(latest);
    const frameKey = latestFrame ? `${latestFrame.receivedAtMs}:${latestFrame.microseconds}` : null;
    const nowMs = Date.now();
    if (
      !shouldPost({
        nowMs,
        boxesJson,
        lastPostMs,
        lastSentJson,
        fastMs: FAST_MS,
        heartbeatMs: HEARTBEAT_MS,
        posting: true,
        frameKey,
        lastSentFrameKey,
      })
    ) {
      return;
    }
    // Only stamp frameWallMs when a fresh camera header arrived; keepalive
    // heartbeats omit it so Protect doesn't record duplicate dt=0 points.
    const body = buildPostBody(latest, frameKey !== lastSentFrameKey ? latestFrame : null);
    lastPostMs = nowMs;
    lastSentJson = boxesJson;
    lastSentFrameKey = frameKey;
    postInFlight = true;
    void (async () => {
      try {
        await fetch(SINK, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
      } catch (e) {
        console.error("sink post failed:", e.message);
      } finally {
        postInFlight = false;
      }
    })();
  }, 25);

  // Process-level watchdog: no progress (login attempt or frame) for
  // 120 s => exit for systemd. The bound is generous so it never fires
  // during legitimate backoff sleeps (max 60 s); frame stalls inside a
  // session are handled by ending the session at 30 s below.
  setInterval(() => {
    if (Date.now() - lastProgressMs > 120000) {
      console.error("fanout: no progress for 120s; exiting for restart");
      process.exit(1);
    }
  }, 5000);

  let retryMs = 5000;
  for (;;) {
    let api = null;
    let stream = null;
    streamFailed = false;
    publisherFailed = false;
    const gen = ++sessionGen;
    lastProgressMs = Date.now(); // a login attempt is progress
    try {
      api = new ReolinkBaichuanApi({ host: HOST, username: USER, password: PASS, logger: QUIET });
      const onClientError = (e) => {
        console.error("fanout client error:", e?.message || e);
        if (gen === sessionGen) streamFailed = true;
      };
      const initialClient = api.client;
      initialClient?.on?.("error", onClientError);
      await api.login();
      if (api.client && api.client !== initialClient) {
        api.client.on?.("error", onClientError);
      }
      retryMs = 5000;
      lastProgressMs = Date.now();
      console.log(`fanout: baichuan login OK; profile=${PROFILE} mode=${publisherMode ? "publisher" : "boxes-only"} publish=${PUBLISH_PATH || "-"}`);
      stream = new BaichuanVideoStream({ client: api.client, api, channel: 0, profile: PROFILE, logger: QUIET });
      stream.on("videoAccessUnit", (au) => {
        if (gen !== sessionGen) return;
        lastFrameMs = Date.now();
        lastProgressMs = Date.now();
        ensurePublisher(au.videoType, gen);
        void enqueueWrite(0, au.data);
      });
      stream.on("audioFrame", (data) => {
        if (gen !== sessionGen) return;
        lastFrameMs = Date.now();
        lastProgressMs = Date.now();
        if (publisher) void enqueueWrite(3, data);
      });
      stream.on("additionalHeader", (h) => {
        if (gen !== sessionGen) return;
        lastFrameMs = Date.now();
        lastProgressMs = Date.now();
        latest = mapHeader(h.raw);
        latestFrame = { microseconds: h.microseconds, receivedAtMs: Date.now() };
      });
      stream.on("error", (e) => {
        console.error("fanout stream error:", e.message);
        if (gen === sessionGen) streamFailed = true;
      });
      await stream.start();
      sessionActive = true;
      lastFrameMs = Date.now();
      let lastPing = Date.now();
      for (;;) {
        if (streamFailed || publisherFailed) break;
        if (Date.now() - lastFrameMs > 30000) {
          console.error("fanout: no frames for 30s; ending session for retry");
          break;
        }
        if (Date.now() - lastPing > 30000) {
          await api.ping();
          lastProgressMs = Date.now();
          lastPing = Date.now();
        }
        await new Promise((r) => setTimeout(r, 1000));
      }
    } catch (e) {
      console.error("fanout session ended:", e.message);
    } finally {
      sessionActive = false;
      sessionGen++; // invalidate queued writes and stale stream handlers
      publisherStopping = true;
      try { await withTimeout(stream?.stop(), 3000); } catch {}
      try { await withTimeout(api?.close?.(), 3000); } catch {}
      if (publisher) {
        const proc = publisher.proc;
        publisher = null;
        try { proc.kill("SIGTERM"); } catch {}
        await waitForExit(proc, 3000);
        if (proc.exitCode === null && proc.signalCode === null) {
          try { proc.kill("SIGKILL"); } catch {}
          await waitForExit(proc, 2000);
        }
      }
      publisherFailed = false;
      streamFailed = false;
      publisherStopping = false;
      videoChain = Promise.resolve();
      audioChain = Promise.resolve();
      latest = [];
      latestFrame = null;
      lastSentFrameKey = null;
    }
    await new Promise((r) => setTimeout(r, retryMs));
    retryMs = Math.min(retryMs * 2, 60000);
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isMain) {
  main().catch((e) => {
    console.error("fanout fatal:", e);
    process.exit(1);
  });
}
