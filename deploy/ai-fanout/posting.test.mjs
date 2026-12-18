import { test } from 'node:test';
import assert from 'node:assert/strict';
import { shouldPost, buildPostBody } from './posting.mjs';

const base = { lastSentJson: '[]', lastPostMs: 1000, fastMs: 100, heartbeatMs: 400, posting: true };

test('present-or-changed boxes post at fast cadence', () => {
  // changed, but <100ms since last post
  assert.equal(shouldPost({ ...base, nowMs: 1050, boxesJson: '[1]' }), false);
  // changed, fast interval elapsed
  assert.equal(shouldPost({ ...base, nowMs: 1100, boxesJson: '[1]' }), true);
  // unchanged but present -> still fast (spec rule)
  assert.equal(shouldPost({ ...base, nowMs: 1200, boxesJson: '[1]', lastPostMs: 1100, lastSentJson: '[1]' }), true);
});

test('unchanged empty boxes post only at heartbeat', () => {
  assert.equal(shouldPost({ ...base, nowMs: 1200, boxesJson: '[]', lastPostMs: 1000, lastSentJson: '[]' }), false);
  assert.equal(shouldPost({ ...base, nowMs: 1400, boxesJson: '[]', lastPostMs: 1000, lastSentJson: '[]' }), true);
  assert.equal(shouldPost({ ...base, nowMs: 9999, boxesJson: '[1]', lastPostMs: 1000, posting: false }), false);
});

test('unchanged present boxes with same frameKey wait for heartbeat (no dt=0 spam)', () => {
  const opts = {
    ...base,
    boxesJson: '[1]',
    lastSentJson: '[1]',
    lastPostMs: 1000,
    frameKey: '1000:500',
    lastSentFrameKey: '1000:500',
  };
  // Same frameKey + same boxes: do not re-post at 100ms
  assert.equal(shouldPost({ ...opts, nowMs: 1100 }), false);
  // Keepalive heartbeat still fires at 400ms
  assert.equal(shouldPost({ ...opts, nowMs: 1400 }), true);
  // New frameKey with same boxes posts at fast cadence (100ms)
  assert.equal(shouldPost({ ...opts, nowMs: 1100, frameKey: '1100:600' }), true);
});

test('buildPostBody stamps latest non-empty frame only', () => {
  assert.deepEqual(
    buildPostBody([{ type: 'person' }], { microseconds: 123, receivedAtMs: 999 }),
    { boxes: [{ type: 'person' }], frameWallMs: 999, frameMicroseconds: 123 },
  );
  assert.deepEqual(buildPostBody([], { microseconds: 123, receivedAtMs: 999 }), { boxes: [] });
  assert.deepEqual(buildPostBody([{ type: 'person' }], null), { boxes: [{ type: 'person' }] });
});
