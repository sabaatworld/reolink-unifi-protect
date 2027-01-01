import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createTsMuxer } from './mpegts.mjs';

const PMT_PID = 0x1000;
const VIDEO_PID = 0x100;
const AUDIO_PID = 0x101;
const WRAP = 2 ** 33;

function packets(buf) {
  assert.equal(buf.length % 188, 0, 'output is whole packets');
  const out = [];
  for (let i = 0; i < buf.length; i += 188) {
    const p = buf.subarray(i, i + 188);
    assert.equal(p[0], 0x47, 'sync byte');
    const adaptation = p[3] & 0x20;
    out.push({
      pid: ((p[1] & 0x1f) << 8) | p[2],
      start: Boolean(p[1] & 0x40),
      cc: p[3] & 15,
      payload: p.subarray(adaptation ? 5 + p[4] : 4),
    });
  }
  return out;
}

// Reassemble the PES packets of one PID.
function pes(buf, pid) {
  const units = [];
  for (const p of packets(buf)) {
    if (p.pid !== pid) continue;
    if (p.start) units.push([]);
    units.at(-1).push(p.payload);
  }
  return units.map((parts) => {
    const u = Buffer.concat(parts);
    assert.deepEqual([...u.subarray(0, 3)], [0, 0, 1]);
    const t = u.subarray(9, 14);
    const pts = (t[0] & 0x0e) * 2 ** 29 + t[1] * 2 ** 22 + (t[2] & 0xfe) * 2 ** 14 + t[3] * 2 ** 7 + (t[4] >> 1);
    return { streamId: u[3], length: u.readUInt16BE(4), pts, data: u.subarray(9 + u[8]) };
  });
}

function crc32(bytes) {
  let c = 0xffffffff;
  for (const b of bytes) {
    c = (c ^ (b << 24)) >>> 0;
    for (let i = 0; i < 8; i++) c = (c & 0x80000000 ? (c << 1) ^ 0x04c11db7 : c << 1) >>> 0;
  }
  return c;
}

function section(packet) {
  const s = packet.payload.subarray(1 + packet.payload[0]);
  return s.subarray(0, 3 + (((s[1] & 0x0f) << 8) | s[2]));
}

const bytes = (n) => Buffer.from({ length: n }, (_, i) => (i * 7 + 1) & 255);

test('every call returns whole packets and counters run on per PID', () => {
  const mux = createTsMuxer('H264');
  const all = Buffer.concat([
    mux.video(bytes(1000), 90000, true),
    mux.audio(bytes(500), 90100),
    ...Array.from({ length: 20 }, (_, i) => mux.video(bytes(300), 96000 + i, i === 10)),
    mux.audio(bytes(500), 99000),
  ]);
  const last = new Map();
  for (const p of packets(all)) {
    if (last.has(p.pid)) assert.equal(p.cc, (last.get(p.pid) + 1) & 15, `counter of PID ${p.pid}`);
    last.set(p.pid, p.cc);
  }
  assert.deepEqual([...last.keys()].sort((a, b) => a - b), [0, VIDEO_PID, AUDIO_PID, PMT_PID]);
});

test('payloads round-trip byte for byte at every stuffing length', () => {
  const mux = createTsMuxer('H264');
  for (const n of [...Array.from({ length: 400 }, (_, i) => i + 1), 200000]) {
    const au = bytes(n);
    const [v] = pes(mux.video(au, 90000 + n, false), VIDEO_PID);
    assert.ok(v.data.equals(au), `video ${n}`);
    if (n > 8000) continue; // an ADTS frame is at most 8191 bytes
    const [a] = pes(mux.audio(au, 90000 + n), AUDIO_PID);
    assert.ok(a.data.equals(au), `audio ${n}`);
  }
});

test('PTS is the tick count modulo 2^33', () => {
  const mux = createTsMuxer('H264');
  for (const ticks of [0, 1, 90000, WRAP - 1, WRAP + 90]) {
    assert.equal(pes(mux.video(bytes(50), ticks, false), VIDEO_PID)[0].pts, ticks % WRAP);
    assert.equal(pes(mux.audio(bytes(50), ticks), AUDIO_PID)[0].pts, ticks % WRAP);
  }
});

test('PES headers: video is unbounded, audio carries its length', () => {
  const mux = createTsMuxer('H264');
  const v = pes(mux.video(bytes(700), 1, true), VIDEO_PID)[0];
  assert.equal(v.streamId, 0xe0);
  assert.equal(v.length, 0);
  const a = pes(mux.audio(bytes(700), 2), AUDIO_PID)[0];
  assert.equal(a.streamId, 0xc0);
  assert.equal(a.length, 708);
});

for (const [videoType, streamType] of [['H264', 0x1b], ['H265', 0x24]]) {
  test(`program tables declare ${videoType} and AAC with valid checksums`, () => {
    const out = packets(createTsMuxer(videoType).video(bytes(100), 1, true));
    const pat = section(out.find((p) => p.pid === 0));
    const pmt = section(out.find((p) => p.pid === PMT_PID));
    assert.equal(crc32(pat), 0);
    assert.equal(crc32(pmt), 0);
    assert.equal(pat[0], 0x00);
    assert.equal(pat.readUInt16BE(10) & 0x1fff, PMT_PID);
    assert.equal(pmt[0], 0x02);
    assert.equal(pmt.readUInt16BE(8) & 0x1fff, VIDEO_PID, 'PCR PID');
    assert.deepEqual([pmt[12], pmt.readUInt16BE(13) & 0x1fff], [streamType, VIDEO_PID]);
    assert.deepEqual([pmt[17], pmt.readUInt16BE(18) & 0x1fff], [0x0f, AUDIO_PID]);
  });
}

test('tables precede the first write and every keyframe only', () => {
  const pids = (buf) => packets(buf).slice(0, 2).map((p) => p.pid);
  const mux = createTsMuxer('H264');
  assert.deepEqual(pids(mux.video(bytes(400), 1, false)), [0, PMT_PID]);
  assert.equal(packets(mux.video(bytes(400), 2, false))[0].pid, VIDEO_PID);
  assert.equal(packets(mux.audio(bytes(400), 3))[0].pid, AUDIO_PID);
  assert.deepEqual(pids(mux.video(bytes(400), 4, true)), [0, PMT_PID]);
  assert.deepEqual(pids(createTsMuxer('H264').audio(bytes(400), 1)), [0, PMT_PID]);
});

test('an unknown video type is rejected', () => {
  assert.throws(() => createTsMuxer('VP9'), /video type/);
});

const hasFfmpeg = spawnSync('ffmpeg', ['-version']).status === 0;

test('ffmpeg reads across a timestamp rollover without a jump', { skip: !hasFfmpeg && 'ffmpeg not installed' }, () => {
  const dir = mkdtempSync(join(tmpdir(), 'ts-rollover-'));
  try {
    const made = (args) => {
      const r = spawnSync('ffmpeg', ['-nostdin', '-loglevel', 'error', ...args, 'pipe:1'], { maxBuffer: 2 ** 26 });
      assert.equal(r.status, 0, String(r.stderr));
      return r.stdout;
    };
    const keyframe = made(['-f', 'lavfi', '-i', 'testsrc2=size=128x72:rate=15', '-frames:v', '1', '-c:v', 'libx264', '-preset', 'ultrafast', '-x264-params', 'sliced-threads=0', '-f', 'h264']);
    const aac = made(['-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono', '-frames:a', '1', '-c:a', 'aac', '-f', 'adts']);
    // The encoder adds a priming frame; keep the first ADTS frame only.
    const adts = aac.subarray(0, ((aac[3] & 3) << 11) | (aac[4] << 3) | (aac[5] >> 5));
    const mux = createTsMuxer('H264');
    const step = 5 * 90000;
    const count = 27 * 3600 / 5; // 27 h: one rollover at 26.5 h
    const parts = [];
    for (let i = 0; i < count; i++) {
      parts.push(mux.video(keyframe, 90000 + i * step, true), mux.audio(adts, 90900 + i * step));
    }
    const file = join(dir, 'rollover.ts');
    writeFileSync(file, Buffer.concat(parts));
    const out = made(['-f', 'mpegts', '-i', file, '-map', '0', '-c', 'copy', '-f', 'framecrc']).toString();
    const times = [[], []];
    for (const line of out.split('\n')) {
      if (!line || line.startsWith('#')) continue;
      const f = line.split(',');
      times[Number(f[0])].push(Number(f[1]));
    }
    for (const dts of times) {
      assert.equal(dts.length, count);
      assert.ok(dts.every((t, i) => i === 0 || t > dts[i - 1]), 'times only increase');
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
