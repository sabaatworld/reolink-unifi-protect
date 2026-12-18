import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import {
  publisherArgs,
  resolvePostIntervals,
  attachPipeErrorHandlers,
  isRecoverableSocketError,
} from './fanout.mjs';

test('doorbell main publisher argv', () => {
  const a = publisherArgs({ videoFormat: 'h264', publishPath: 'rtsp://127.0.0.1:18554/doorbell_main', fps: 20 });
  const s = a.join(' ');
  assert.ok(s.includes('-f h264'));
  assert.ok(s.includes('-framerate 20'));
  assert.ok(s.includes('-i pipe:0'));
  assert.ok(s.includes('-i pipe:3'));
  assert.ok(s.includes('-use_wallclock_as_timestamps 1'));
  assert.ok(s.includes('-analyzeduration 2000000'));
  assert.ok(s.includes('-probesize 1000000'));
  assert.ok(s.includes('-c:v copy'));
  assert.ok(s.includes('make_zero'));
  assert.ok(s.includes('rtsp://127.0.0.1:18554/doorbell_main'));
});

test('publisher argv orders inputs, maps and output (pipe pairing)', () => {
  const a = publisherArgs({ videoFormat: 'h264', publishPath: 'rtsp://127.0.0.1:18554/doorbell_main', fps: 20 });
  // Video input (pipe:0) is declared before audio (pipe:3), so
  // -map 0:v:0 / -map 1:a:0 pair with the right pipes; per-input
  // probe limits precede each input; the publish target is last.
  const at = (needle) => a.indexOf(needle);
  assert.ok(at('pipe:0') > at('-f'));
  assert.ok(at('pipe:0') < at('pipe:3'));
  assert.deepEqual(a.slice(at('-map'), at('-map') + 4), ['-map', '0:v:0', '-map', '1:a:0']);
  assert.ok(at('-map') > at('pipe:3'));
  assert.equal(a[a.length - 1], 'rtsp://127.0.0.1:18554/doorbell_main');
  assert.deepEqual(a.slice(-3), ['-f', 'rtsp', 'rtsp://127.0.0.1:18554/doorbell_main']);
  // Both inputs carry the short probe limits (audio pipe starves otherwise).
  assert.equal(a.filter((x) => x === '-analyzeduration').length, 2);
  assert.equal(a.filter((x) => x === '-probesize').length, 2);
  assert.ok(at('pipe:0') > a.indexOf('-probesize'));
  assert.ok(at('pipe:3') > at('pipe:0'));
});

test('e1 sub publisher argv is format-parameterized (G1 decides)', () => {
  const h264 = publisherArgs({ videoFormat: 'h264', publishPath: 'rtsp://127.0.0.1:18555/e1_sub_raw', fps: 15 }).join(' ');
  assert.ok(h264.includes('-f h264'));
  assert.ok(h264.includes('-framerate 15'));
  const hevc = publisherArgs({ videoFormat: 'hevc', publishPath: 'rtsp://127.0.0.1:18555/e1_sub_raw', fps: 15 }).join(' ');
  assert.ok(hevc.includes('-f hevc'));
});

test('post intervals come only from AI_POST_* (legacy alias deleted)', () => {
  assert.deepEqual(resolvePostIntervals({}), { fastMs: 100, heartbeatMs: 400 });
  assert.deepEqual(resolvePostIntervals({ AI_POST_FAST_MS: '50' }), { fastMs: 50, heartbeatMs: 400 });
  assert.deepEqual(resolvePostIntervals({ AI_POST_HEARTBEAT_MS: '250' }), { fastMs: 100, heartbeatMs: 250 });
  assert.deepEqual(resolvePostIntervals({ POST_INTERVAL_MS: '999' }), { fastMs: 100, heartbeatMs: 400 });
});

test('attachPipeErrorHandlers catches ECONNRESET/EPIPE on all ffmpeg stdio pipes', () => {
  const streams = [new EventEmitter(), new EventEmitter(), new EventEmitter(), new EventEmitter()];
  const proc = { stdin: streams[0], stdout: streams[1], stderr: streams[2], stdio: streams };
  const seen = [];
  attachPipeErrorHandlers(proc, (fd, err) => seen.push([fd, err.code]));
  for (let i = 0; i < 4; i++) {
    const err = Object.assign(new Error('reset'), { code: i === 0 ? 'EPIPE' : 'ECONNRESET' });
    streams[i].emit('error', err);
  }
  assert.deepEqual(seen, [
    [0, 'EPIPE'],
    [1, 'ECONNRESET'],
    [2, 'ECONNRESET'],
    [3, 'ECONNRESET'],
  ]);
});

test('isRecoverableSocketError classifies network/pipe errors only', () => {
  assert.equal(isRecoverableSocketError(Object.assign(new Error('reset'), { code: 'ECONNRESET' })), true);
  assert.equal(isRecoverableSocketError(Object.assign(new Error('pipe'), { code: 'EPIPE' })), true);
  assert.equal(isRecoverableSocketError(Object.assign(new Error('timeout'), { code: 'ETIMEDOUT' })), true);
  assert.equal(isRecoverableSocketError(new TypeError('bug')), false);
  assert.equal(isRecoverableSocketError(null), false);
});
