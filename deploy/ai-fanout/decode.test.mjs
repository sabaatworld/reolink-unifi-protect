import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decodeCopies, createSizeLatch } from './decode.mjs';

const MARKER = [0xff, 0x00, 0x00, 0x01, 0x0b, 0x00, 0x01, 0x08];

test('decodeCopies returns null size when no size TLV present', () => {
  const buf = Buffer.from([...MARKER, ...Array(16).fill(0)]);
  const d = decodeCopies(buf);
  assert.equal(d.frameWidth, null);
  assert.equal(d.frameHeight, null);
});

test('decodeCopies returns TLV size when present', () => {
  const sizeTlv = [0x03, 0x04, 0x00, 0x80, 0x02, 0x60, 0x01]; // 640x352 u16LE
  const buf = Buffer.from([...MARKER, ...sizeTlv, ...Array(8).fill(0)]);
  const d = decodeCopies(buf);
  assert.equal(d.frameWidth, 640);
  assert.equal(d.frameHeight, 352);
});

test('latch defaults, primes, and survives TLV-less frames', () => {
  const latch = createSizeLatch();
  assert.deepEqual(latch.size, { w: 896, h: 480 });
  latch.see(null, null);
  assert.deepEqual(latch.size, { w: 896, h: 480 });
  latch.see(640, 352);
  assert.deepEqual(latch.size, { w: 640, h: 352 });
  latch.see(null, null);
  latch.see(undefined, 352);
  assert.deepEqual(latch.size, { w: 640, h: 352 });
  latch.see(544, 416);
  assert.deepEqual(latch.size, { w: 544, h: 416 });
});
