// Minimal MPEG-TS muxer for the fan-out publisher: one H.264 or H.265 video
// stream (Annex B access units) and one AAC stream (ADTS), passed through
// byte for byte. The publisher hands ffmpeg this single input, so ffmpeg can
// never hold one stream back to wait for the other.

const PACKET = 188;
const SPACE = 184; // packet minus the 4-byte header
const PMT_PID = 0x1000;
const VIDEO_PID = 0x100;
const AUDIO_PID = 0x101;
const STREAM_TYPES = { H264: 0x1b, H265: 0x24 };
const AAC_ADTS = 0x0f;
const PTS_WRAP = 2 ** 33;

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n << 24;
  for (let i = 0; i < 8; i++) c = c & 0x80000000 ? (c << 1) ^ 0x04c11db7 : c << 1;
  return c >>> 0;
});

function crc32(bytes) {
  let c = 0xffffffff;
  for (const b of bytes) c = ((c << 8) ^ CRC_TABLE[((c >>> 24) ^ b) & 0xff]) >>> 0;
  return c;
}

// A whole single-section table packet; only its counter changes afterwards.
function tablePacket(pid, tableId, body) {
  const section = Buffer.from([tableId, 0xb0, body.length + 9, 0, 1, 0xc1, 0, 0, ...body]);
  const packet = Buffer.alloc(PACKET, 0xff);
  packet.set([0x47, 0x40 | (pid >> 8), pid & 0xff, 0x10, 0x00]);
  section.copy(packet, 5);
  packet.writeUInt32BE(crc32(section), 5 + section.length);
  return packet;
}

function pesHeader(streamId, dataLength, pts) {
  // Video is left unbounded (length 0): a frame can exceed the 16-bit field.
  const length = dataLength === null ? 0 : dataLength + 8;
  return Buffer.from([
    0, 0, 1, streamId, length >> 8, length & 0xff, 0x80, 0x80, 5,
    0x21 | (Math.floor(pts / 2 ** 30) << 1),
    Math.floor(pts / 2 ** 22) & 0xff,
    (Math.floor(pts / 2 ** 14) & 0xfe) | 1,
    Math.floor(pts / 2 ** 7) & 0xff,
    ((pts % 128) << 1) | 1,
  ]);
}

export function createTsMuxer(videoType) {
  const streamType = STREAM_TYPES[videoType];
  if (!streamType) throw new Error(`mpegts: unsupported video type ${videoType}`);
  const es = (type, pid) => [type, 0xe0 | (pid >> 8), pid & 0xff, 0xf0, 0];
  const tables = [
    tablePacket(0, 0x00, [0, 1, 0xe0 | (PMT_PID >> 8), PMT_PID & 0xff]),
    tablePacket(PMT_PID, 0x02, [
      0xe0 | (VIDEO_PID >> 8), VIDEO_PID & 0xff, 0xf0, 0,
      ...es(streamType, VIDEO_PID),
      ...es(AAC_ADTS, AUDIO_PID),
    ]),
  ];
  const counters = { 0: 0, [PMT_PID]: 0, [VIDEO_PID]: 0, [AUDIO_PID]: 0 };
  let tablesSent = false;

  const nextCounter = (pid) => {
    const n = counters[pid];
    counters[pid] = (n + 1) & 15;
    return n;
  };

  // One PES packet (header + data) as TS packets, preceded by the tables when
  // asked. `pcr` goes into the first packet's adaptation field.
  function write(pid, header, data, withTables, pcr) {
    const total = header.length + data.length;
    const firstRoom = SPACE - (pcr === undefined ? 0 : 8);
    const count = total <= firstRoom ? 1 : 1 + Math.ceil((total - firstRoom) / SPACE);
    const out = Buffer.allocUnsafe((count + (withTables ? tables.length : 0)) * PACKET);
    let at = 0;
    if (withTables) {
      for (const table of tables) {
        table.copy(out, at);
        out[at + 3] = 0x10 | nextCounter(((table[1] & 0x1f) << 8) | table[2]);
        at += PACKET;
      }
      tablesSent = true;
    }
    let done = 0;
    for (let i = 0; i < count; i++, at += PACKET) {
      const clock = i === 0 ? pcr : undefined;
      // Adaptation field bytes, its length byte included: the PCR, plus
      // whatever stuffing the last packet needs.
      const adaptation = Math.max(clock === undefined ? 0 : 8, SPACE - (total - done));
      out[at] = 0x47;
      out[at + 1] = (i === 0 ? 0x40 : 0) | (pid >> 8);
      out[at + 2] = pid & 0xff;
      out[at + 3] = (adaptation ? 0x30 : 0x10) | nextCounter(pid);
      if (adaptation) {
        out[at + 4] = adaptation - 1;
        if (adaptation > 1) {
          out.fill(0xff, at + 5, at + 4 + adaptation);
          out[at + 5] = clock === undefined ? 0 : 0x10;
        }
        if (clock !== undefined) {
          out.writeUInt32BE(Math.floor(clock / 2), at + 6);
          out[at + 10] = ((clock % 2) << 7) | 0x7e;
          out[at + 11] = 0;
        }
      }
      let to = at + 4 + adaptation;
      const end = at + PACKET;
      if (done < header.length) {
        const n = header.copy(out, to, done, Math.min(header.length, done + (end - to)));
        to += n;
        done += n;
      }
      if (to < end) done += data.copy(out, to, done - header.length, done - header.length + (end - to));
    }
    return out;
  }

  return {
    // `ticks` is a 90 kHz time; tables repeat before every keyframe.
    video(accessUnit, ticks, isKeyframe) {
      const pts = ticks % PTS_WRAP;
      return write(VIDEO_PID, pesHeader(0xe0, null, pts), accessUnit, isKeyframe || !tablesSent, pts);
    },
    audio(adts, ticks) {
      return write(AUDIO_PID, pesHeader(0xc0, adts.length, ticks % PTS_WRAP), adts, !tablesSent);
    },
  };
}
