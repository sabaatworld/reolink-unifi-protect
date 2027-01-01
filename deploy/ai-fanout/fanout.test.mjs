import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import {
  resolvePostIntervals,
  attachPipeErrorHandlers,
  isRecoverableSocketError,
} from './fanout.mjs';

test('post intervals come only from AI_POST_* (legacy alias deleted)', () => {
  assert.deepEqual(resolvePostIntervals({}), { fastMs: 100, heartbeatMs: 400 });
  assert.deepEqual(resolvePostIntervals({ AI_POST_FAST_MS: '50' }), { fastMs: 50, heartbeatMs: 400 });
  assert.deepEqual(resolvePostIntervals({ AI_POST_HEARTBEAT_MS: '250' }), { fastMs: 100, heartbeatMs: 250 });
  assert.deepEqual(resolvePostIntervals({ POST_INTERVAL_MS: '999' }), { fastMs: 100, heartbeatMs: 400 });
});

test('attachPipeErrorHandlers catches ECONNRESET/EPIPE on all ffmpeg stdio pipes', () => {
  const streams = [new EventEmitter(), new EventEmitter(), new EventEmitter()];
  const proc = { stdin: streams[0], stdout: streams[1], stderr: streams[2], stdio: streams };
  const seen = [];
  attachPipeErrorHandlers(proc, (fd, err) => seen.push([fd, err.code]));
  for (let i = 0; i < 3; i++) {
    const err = Object.assign(new Error('reset'), { code: i === 0 ? 'EPIPE' : 'ECONNRESET' });
    streams[i].emit('error', err);
  }
  assert.deepEqual(seen, [
    [0, 'EPIPE'],
    [1, 'ECONNRESET'],
    [2, 'ECONNRESET'],
  ]);
});

test('isRecoverableSocketError classifies network/pipe errors only', () => {
  assert.equal(isRecoverableSocketError(Object.assign(new Error('reset'), { code: 'ECONNRESET' })), true);
  assert.equal(isRecoverableSocketError(Object.assign(new Error('pipe'), { code: 'EPIPE' })), true);
  assert.equal(isRecoverableSocketError(Object.assign(new Error('timeout'), { code: 'ETIMEDOUT' })), true);
  assert.equal(isRecoverableSocketError(new TypeError('bug')), false);
  assert.equal(isRecoverableSocketError(null), false);
});
