// The fan-out's publisher: camera frames in, one ffmpeg process out.
//
// Video and audio go to ffmpeg as one MPEG-TS input, stamped from one clock:
// the camera's. Arrival times cannot be used: a congested link delivers frames
// seconds late, in bursts, which looks the same as lost audio.
// Two separate inputs cannot work: ffmpeg stops reading an input whose stream
// is 100 ms ahead of the slowest one, so audio on its own clock that once
// loses a stretch (cameras do while their speaker opens or closes) holds
// video back for good.
import { createTsMuxer } from "./mpegts.mjs";

const SAMPLE_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350];

// Playing time of the ADTS frames in `buf`, or null if it is not ADTS.
export function adtsDurationMs(buf) {
  let ms = 0;
  let at = 0;
  while (at < buf.length) {
    if (at + 7 > buf.length || buf[at] !== 0xff || (buf[at + 1] & 0xf0) !== 0xf0) return null;
    const rate = SAMPLE_RATES[(buf[at + 2] >> 2) & 15];
    const length = ((buf[at + 3] & 3) << 11) | (buf[at + 4] << 3) | (buf[at + 5] >> 5);
    if (!rate || length < 7 || at + length > buf.length) return null;
    ms += (((buf[at + 6] & 3) + 1) * 1024 * 1000) / rate;
    at += length;
  }
  return ms || null;
}

// Stamps both streams on the camera's clock, in 90 kHz ticks from the first
// video frame. Frames are given in the order the camera sent them.
//
// Video frames carry the camera's microsecond counter (32 bits, wraps every 71
// minutes). Audio frames carry no time: audio advances by each frame's own
// duration and is held to the video beside it. More than `gapMs` behind (audio
// was lost) it jumps forward and ffmpeg fills the hole with silence. Found more
// than `aheadMs` ahead when a video frame arrives, frames are dropped until it
// is back in step. While video alone is missing, audio just carries on.
export function createTimeline({ gapMs = 300, aheadMs = 300, maxJumpMs = 60000 } = {}) {
  let camera = null; // last camera counter value
  let now = null; // ms since the first video frame
  let lastVideo = -1;
  let next = null; // ms
  let dropping = false;
  return {
    // null: the camera clock went back or leapt ahead; start a new timeline.
    video(microseconds) {
      let step = 0;
      if (camera !== null) {
        step = (microseconds - camera) >>> 0;
        if (step >= 2 ** 31) step -= 2 ** 32;
        step /= 1000;
        if (step < -1000 || step > maxJumpMs) return null;
      }
      camera = microseconds;
      now = (now ?? 0) + step;
      if (next !== null && next - now > aheadMs) dropping = true;
      else if (next !== null && next <= now) dropping = false;
      lastVideo = Math.max(Math.round(now * 90), lastVideo + 1);
      return lastVideo;
    },
    // ticks null: drop this frame. gapMs > 0: audio jumped forward by that much.
    audio(durationMs) {
      if (now === null) return { ticks: null, gapMs: 0 };
      let gap = 0;
      if (next === null || now - next > gapMs) {
        gap = next === null ? 0 : now - next;
        next = now;
        dropping = false;
      }
      if (dropping) return { ticks: null, gapMs: 0 };
      const ticks = Math.round(next * 90);
      next += durationMs;
      return { ticks, gapMs: gap };
    },
  };
}

export function publisherArgs({ publishPath }) {
  return [
    "-nostdin", "-loglevel", "warning", "-y",
    "-fflags", "+genpts+discardcorrupt",
    // A filled audio gap is a jump inside one stream. ffmpeg reads a jump over
    // 10 s in MPEG-TS as a broken timeline and shifts both streams by it.
    // Values above about 47700 break timestamp rollover.
    "-dts_delta_threshold", "3600",
    // Short probe limits: the defaults read 5 MB before starting.
    "-analyzeduration", "2000000", "-probesize", "1000000",
    "-f", "mpegts", "-i", "pipe:0",
    "-map", "0:v:0", "-map", "0:a:0",
    "-c:v", "copy",
    "-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "32k",
    "-af", "aresample=async=1000:min_hard_comp=0.100:first_pts=0",
    // Wait at most 0.5 s for the other stream before writing (default 10 s).
    "-max_interleave_delta", "500000",
    "-avoid_negative_ts", "make_zero",
    "-rtsp_transport", "tcp", "-f", "rtsp", publishPath,
  ];
}

// Muxes camera frames into the publisher ffmpeg's stdin. Calls `onFailure`
// once, and writes nothing more, if the publisher should be replaced: ffmpeg
// has stopped reading for `stallMs` (the queue would grow without limit), the
// camera clock jumps, or audio returns after more than `maxGapMs` (ffmpeg
// fills a gap in one allocation, gigabytes for hours of it). `now` (ms) only
// times the stall.
export function createPublisherInput({ proc, videoType, now, onFailure, stallMs = 10000, maxGapMs = 60000 }) {
  const muxer = createTsMuxer(videoType);
  const timeline = createTimeline({ maxJumpMs: maxGapMs });
  const stats = { audioGaps: 0, audioDropped: 0 };
  let stalledSince = null;
  let failed = false;
  proc.stdin.on("drain", () => {
    stalledSince = null;
  });

  const fail = (reason) => {
    if (failed) return;
    failed = true;
    onFailure(reason);
  };
  const write = (packets) => {
    const { stdin } = proc;
    if (failed || proc.killed || stdin.destroyed || stdin.writableEnded) return;
    if (stalledSince !== null && now() - stalledSince > stallMs) {
      fail(`publisher has not read for ${stallMs / 1000} s`);
      return;
    }
    if (!stdin.write(packets)) stalledSince ??= now();
  };

  return {
    video(accessUnit, isKeyframe, microseconds) {
      const ticks = timeline.video(microseconds);
      if (ticks === null) {
        fail("camera clock jumped");
        return;
      }
      write(muxer.video(accessUnit, ticks, isKeyframe));
    },
    audio(data) {
      const durationMs = adtsDurationMs(data);
      const { ticks, gapMs } = durationMs === null ? { ticks: null, gapMs: 0 } : timeline.audio(durationMs);
      if (ticks === null) {
        stats.audioDropped++;
        return;
      }
      if (gapMs > maxGapMs) {
        fail(`audio was missing for ${Math.round(gapMs / 1000)} s`);
        return;
      }
      if (gapMs > 0) stats.audioGaps++;
      write(muxer.audio(data, ticks));
    },
    stats: () => ({ ...stats }),
  };
}
