import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { adtsDurationMs, createTimeline, createPublisherInput, publisherArgs } from './publisher.mjs';

const FRAME_MS = 64; // 1024 samples at 16 kHz

function adts({ rateIndex = 8, blocks = 1, length = 100 } = {}) {
  const b = Buffer.alloc(length, 0x11);
  b.set([0xff, 0xf1, 0x40 | (rateIndex << 2), 0x40 | (length >> 11), (length >> 3) & 0xff, ((length & 7) << 5) | 0x1f, 0xfc | (blocks - 1)]);
  return b;
}

// Replays what a camera sends, in stream order: video frames carry the
// camera's clock in microseconds, audio frames carry none.
function camera({ start = 5_000_000 } = {}) {
  const timeline = createTimeline();
  let sound = 0;
  const video = (ms) => timeline.video((start + ms * 1000) >>> 0);
  const audio = () => timeline.audio(FRAME_MS);
  // `ms` of both streams from `from`; `lost` says which frames never arrive.
  const play = (from, ms, lost = () => false) => {
    const heard = [];
    for (let at = from; at < from + ms; at += FRAME_MS) {
      if (!lost('video', at)) video(at);
      if (!lost('audio', at)) heard.push({ at, ...audio() });
      sound++;
    }
    return heard;
  };
  return { timeline, video, audio, play };
}

const apartMs = (r) => r.ticks / 90 - r.at;

test('ADTS duration sums every frame and rejects junk', () => {
  assert.equal(adtsDurationMs(adts()), 64);
  assert.equal(adtsDurationMs(Buffer.concat([adts(), adts({ length: 40 })])), 128);
  assert.equal(adtsDurationMs(adts({ blocks: 2 })), 128);
  assert.equal(adtsDurationMs(adts({ rateIndex: 4 })), 1024 * 1000 / 44100);
  assert.equal(adtsDurationMs(Buffer.from('not audio')), null);
  assert.equal(adtsDurationMs(adts({ rateIndex: 15 })), null);
  assert.equal(adtsDurationMs(adts({ length: 100 }).subarray(0, 60)), null);
  assert.equal(adtsDurationMs(Buffer.alloc(0)), null);
});

test('video follows the camera clock, across its 32-bit wrap, and always increases', () => {
  const { video } = camera({ start: 2 ** 32 - 100_000 });
  assert.equal(video(0), 0);
  assert.equal(video(50), 4500);
  assert.equal(video(150), 13500); // the microsecond counter has wrapped
  assert.equal(video(150), 13501);
  assert.equal(video(140), 13502);
});

test('a camera clock that jumps back or far ahead is rejected', () => {
  const back = camera();
  back.video(0);
  back.video(5000);
  assert.equal(back.video(3000), null);
  const ahead = camera();
  ahead.video(0);
  assert.equal(ahead.video(61000), null);
});

test('audio waits for the first video frame, then advances by its duration', () => {
  const { audio, video } = camera();
  assert.deepEqual(audio(), { ticks: null, gapMs: 0 });
  video(0);
  assert.deepEqual(audio(), { ticks: 0, gapMs: 0 });
  assert.deepEqual(audio(), { ticks: FRAME_MS * 90, gapMs: 0 });
});

test('700 ms of lost audio jumps to the video beside it', () => {
  const { play } = camera();
  const heard = play(0, 5000, (kind, at) => kind === 'audio' && at >= 2000 && at < 2700);
  assert.equal(heard.filter((r) => r.gapMs > 0).length, 1);
  assert.ok(heard.every((r) => r.ticks !== null && Math.abs(apartMs(r)) <= FRAME_MS));
});

test('a stretch lost from both streams jumps both', () => {
  const { play } = camera();
  const heard = play(0, 20000, (kind, at) => at >= 2000 && at < 16000);
  const jumps = heard.filter((r) => r.gapMs > 0);
  assert.equal(jumps.length, 1);
  assert.ok(Math.abs(jumps[0].gapMs - 14000) <= 2 * FRAME_MS);
  assert.ok(heard.every((r) => Math.abs(apartMs(r)) <= FRAME_MS));
});

test('audio keeps playing while only video is lost, and stays in step', () => {
  const { play } = camera();
  const heard = play(0, 8000, (kind, at) => kind === 'video' && at >= 2000 && at < 5000);
  assert.ok(heard.every((r) => r.ticks !== null && r.gapMs === 0 && Math.abs(apartMs(r)) <= FRAME_MS));
});

test('audio running ahead of the video is dropped until it is in step', () => {
  const { video, audio } = camera();
  video(0);
  const ticks = [];
  for (let i = 1; i <= 200; i++) {
    const r = audio();
    ticks.push(r.ticks);
    // one video frame of 64 ms per audio frame, but audio comes twice as often
    // for the first 20
    if (i > 20 || i % 2 === 0) video((i > 20 ? i - 10 : i / 2) * FRAME_MS);
  }
  assert.ok(ticks.some((t) => t === null), 'the surplus is dropped');
  const kept = ticks.filter((t) => t !== null);
  assert.ok(kept.every((t, i) => i === 0 || t > kept[i - 1]));
  assert.ok(Math.abs(kept.at(-1) / 90 - 189 * FRAME_MS) <= 2 * FRAME_MS, 'in step at the end');
});

test('ffmpeg gets one MPEG-TS input carrying both streams', () => {
  const path = 'rtsp://127.0.0.1:18554/doorbell_main';
  const a = publisherArgs({ publishPath: path });
  assert.equal(a.filter((x) => x === '-i').length, 1);
  const input = a.indexOf('-i');
  assert.deepEqual(a.slice(input - 2, input + 2), ['-f', 'mpegts', '-i', 'pipe:0']);
  for (const gone of ['pipe:3', '-use_wallclock_as_timestamps', '-framerate']) assert.ok(!a.includes(gone), gone);
  const value = (flag) => a[a.indexOf(flag) + 1];
  assert.deepEqual(a.filter((x, i) => a[i - 1] === '-map'), ['0:v:0', '0:a:0']);
  assert.equal(value('-max_interleave_delta'), '500000');
  assert.equal(value('-dts_delta_threshold'), '3600');
  assert.ok(a.indexOf('-dts_delta_threshold') < input, 'a global option');
  assert.equal(value('-c:v'), 'copy');
  assert.equal(value('-analyzeduration'), '2000000');
  assert.equal(value('-probesize'), '1000000');
  assert.equal(value('-avoid_negative_ts'), 'make_zero');
  assert.deepEqual(a.slice(-3), ['-f', 'rtsp', path]);
});

// A publisher process whose stdin records writes and can stop draining.
function fakePublisher() {
  const clock = { ms: 0 };
  const writes = [];
  const failures = [];
  const stdin = Object.assign(new EventEmitter(), {
    destroyed: false,
    writableEnded: false,
    draining: true,
    write(data) {
      writes.push(data);
      return this.draining;
    },
  });
  const input = createPublisherInput({
    proc: { killed: false, stdin },
    videoType: 'H264',
    now: () => clock.ms,
    onFailure: (reason) => failures.push(reason),
  });
  return { clock, stdin, writes, failures, input };
}

test('both streams are written to the one pipe as transport packets', () => {
  const { input, writes } = fakePublisher();
  input.video(Buffer.alloc(500, 1), true, 1000);
  input.audio(adts());
  assert.equal(writes.length, 2);
  for (const w of writes) {
    assert.equal(w.length % 188, 0);
    assert.equal(w[0], 0x47);
  }
});

test('audio that is not ADTS is dropped and counted', () => {
  const { input, writes } = fakePublisher();
  input.video(Buffer.alloc(10), true, 1000);
  input.audio(Buffer.from('noise'));
  assert.equal(writes.length, 1);
  assert.deepEqual(input.stats(), { audioGaps: 0, audioDropped: 1 });
});

test('a filled gap is counted', () => {
  const { input } = fakePublisher();
  input.video(Buffer.alloc(10), true, 0);
  input.audio(adts());
  input.video(Buffer.alloc(10), false, 900_000);
  input.audio(adts());
  assert.deepEqual(input.stats(), { audioGaps: 1, audioDropped: 0 });
});

test('ffmpeg not reading for 10 s fails the publisher once', () => {
  const { input, clock, stdin, writes, failures } = fakePublisher();
  stdin.draining = false;
  input.video(Buffer.alloc(10), true, 0);
  clock.ms = 10000;
  input.video(Buffer.alloc(10), false, 50_000);
  assert.deepEqual(failures, []);
  clock.ms = 10001;
  input.video(Buffer.alloc(10), false, 100_000);
  input.video(Buffer.alloc(10), false, 150_000);
  assert.equal(failures.length, 1);
  assert.match(failures[0], /not read/);
  assert.equal(writes.length, 2, 'nothing more is queued');
});

test('a drain clears the stall', () => {
  const { input, clock, stdin, failures } = fakePublisher();
  stdin.draining = false;
  input.video(Buffer.alloc(10), true, 0);
  clock.ms = 9000;
  stdin.emit('drain');
  clock.ms = 20000;
  input.video(Buffer.alloc(10), false, 50_000);
  assert.deepEqual(failures, []);
});

test('audio back after more than 60 s restarts instead of being filled', () => {
  const { input, writes, failures } = fakePublisher();
  input.video(Buffer.alloc(10), true, 0);
  input.audio(adts());
  for (let s = 1; s <= 61; s++) input.video(Buffer.alloc(10), false, s * 1_000_000);
  const before = writes.length;
  input.audio(adts());
  input.video(Buffer.alloc(10), false, 62_000_000);
  assert.equal(writes.length, before);
  assert.equal(failures.length, 1);
  assert.match(failures[0], /audio was missing/);
});

test('a camera clock jump restarts the publisher', () => {
  const { input, writes, failures } = fakePublisher();
  input.video(Buffer.alloc(10), true, 100_000_000);
  input.video(Buffer.alloc(10), true, 1_000_000);
  assert.equal(writes.length, 1);
  assert.match(failures[0], /camera clock/);
});
