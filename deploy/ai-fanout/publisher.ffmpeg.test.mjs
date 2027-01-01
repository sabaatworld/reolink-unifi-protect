// End-to-end against a real ffmpeg, in real time: losing camera audio must not
// hold video back or put the streams out of step, and uneven delivery must not
// cost any audio. Takes about 25 s.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { publisherArgs, createPublisherInput } from './publisher.mjs';

const hasFfmpeg = spawnSync('ffmpeg', ['-version']).status === 0;
const FPS = 15;
const SECONDS = 20;
// A talk-sized loss, then one longer than ffmpeg's 10 s discontinuity limit.
const AUDIO_LOST = [[2, 2.7], [4, 16]];
// Delivery as over a congested link: nothing for this long, then all of it.
const STALLS = [[16.5, 17.4], [18, 18.9]];
// The camera's microsecond clock, starting 5 s short of its 32-bit wrap.
const CLOCK_START = 2 ** 32 - 5_000_000;

function generate(args) {
  const r = spawnSync('ffmpeg', ['-nostdin', '-loglevel', 'error', '-f', 'lavfi', ...args, 'pipe:1'], { maxBuffer: 2 ** 26 });
  assert.equal(r.status, 0, String(r.stderr));
  return r.stdout;
}

// H.264 access units as the cameras send them: no delimiters, one slice.
function videoFrames() {
  const stream = generate(['-i', `testsrc2=size=640x360:rate=${FPS}`, '-t', String(SECONDS + 1), '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-g', String(FPS), '-b:v', '256k', '-x264-params', 'sliced-threads=0:aud=1', '-f', 'h264']);
  const delimiter = Buffer.from([0, 0, 0, 1, 9]);
  const frames = [];
  for (let i = stream.indexOf(delimiter); i >= 0; ) {
    const j = stream.indexOf(delimiter, i + 6);
    frames.push(stream.subarray(i + 6, j < 0 ? stream.length : j));
    i = j;
  }
  return frames;
}

function audioFrames() {
  const stream = generate(['-i', 'sine=frequency=440:sample_rate=16000', '-t', String(SECONDS + 1), '-ac', '1', '-c:a', 'aac', '-b:a', '64k', '-f', 'adts']);
  const frames = [];
  for (let i = 0; i + 7 <= stream.length; ) {
    const n = ((stream[i + 3] & 3) << 11) | (stream[i + 4] << 3) | (stream[i + 5] >> 5);
    frames.push(stream.subarray(i, i + n));
    i += n;
  }
  return frames;
}

// PTS of every PES packet on ffmpeg's video (0x100) and audio (0x101) PIDs.
function outputTimes(ts) {
  const times = { 256: [], 257: [] };
  for (let i = 0; i + 188 <= ts.length; i += 188) {
    const pid = ((ts[i + 1] & 0x1f) << 8) | ts[i + 2];
    if (!(ts[i + 1] & 0x40) || !times[pid]) continue;
    const t = i + (ts[i + 3] & 0x20 ? 5 + ts[i + 4] : 4) + 9;
    times[pid].push((ts[t] & 0x0e) * 2 ** 29 + ts[t + 1] * 2 ** 22 + (ts[t + 2] & 0xfe) * 2 ** 14 + ts[t + 3] * 2 ** 7 + (ts[t + 4] >> 1));
  }
  return { video: times[256], audio: times[257] };
}

test('video stays current and in step when camera audio goes missing', { skip: !hasFfmpeg && 'ffmpeg not installed', timeout: 60000 }, async () => {
  const video = videoFrames();
  const audio = audioFrames();
  const args = publisherArgs({ publishPath: 'rtsp://127.0.0.1:1/unused' });
  const output = [...args.slice(0, args.indexOf('-rtsp_transport')), '-flush_packets', '1', '-f', 'mpegts', 'pipe:1'];
  const proc = spawn('ffmpeg', output, { stdio: ['pipe', 'pipe', 'pipe', 'pipe'] });
  const chunks = [];
  let stderr = '';
  proc.stdout.on('data', (d) => chunks.push(d));
  proc.stderr.on('data', (d) => (stderr += d));
  for (const pipe of [proc.stdin, proc.stdio[3]]) pipe.on('error', () => {});
  const exited = once(proc, 'exit');

  const start = performance.now();
  const input = createPublisherInput({ proc, videoType: 'H264', now: () => performance.now() - start, onFailure: (reason) => assert.fail(reason) });
  let fed = 0;
  let sounds = 0;
  await new Promise((resolve) => {
    const timer = setInterval(() => {
      const t = (performance.now() - start) / 1000;
      if (STALLS.some(([from, to]) => t >= from && t < to)) return;
      // in capture order, as the camera interleaves its stream
      while (Math.min(fed / FPS, sounds * 0.064) <= Math.min(t, SECONDS)) {
        if (fed / FPS <= sounds * 0.064) {
          input.video(video[fed], (video[fed][4] & 31) === 7, (CLOCK_START + Math.round((fed * 1e6) / FPS)) >>> 0);
          fed++;
        } else {
          const at = sounds * 0.064;
          if (!AUDIO_LOST.some(([from, to]) => at >= from && at < to)) input.audio(audio[sounds]);
          sounds++;
        }
      }
      if (t >= SECONDS) {
        clearInterval(timer);
        resolve();
      }
    }, 5);
  });
  await new Promise((resolve) => setTimeout(resolve, 500));
  const behind = fed - outputTimes(Buffer.concat(chunks)).video.length;

  proc.stdin.end();
  proc.stdio[3].end();
  const kill = setTimeout(() => proc.kill('SIGKILL'), 5000);
  await exited;
  clearTimeout(kill);
  const times = outputTimes(Buffer.concat(chunks));

  assert.deepEqual(input.stats(), { audioGaps: AUDIO_LOST.length, audioDropped: 0 });
  assert.ok(behind < 2 * FPS, `video output is ${behind} frames behind`);
  const apart = (times.audio.at(-1) - times.video.at(-1)) / 90000;
  assert.ok(Math.abs(apart) < 0.5, `audio ends ${apart.toFixed(2)} s from video`);
  assert.doesNotMatch(stderr, /discontinuity/i);
});
