"""Talkback bridge: Protect's AAC datagrams -> camera speaker over an ONVIF
RTSP backchannel. These tests pin the pieces that do not need a camera: SDP
parsing, RTP framing, RTSP Digest auth, and the whole DESCRIBE / SETUP / PLAY
handshake plus interleaved RTP against a fake RTSP server.
"""

import asyncio
import hashlib
import logging
import re
import shutil
import struct
import subprocess

import pytest

from unifi import talkback
from unifi.talkback import (
    OpusOggFramer,
    RtspBackchannel,
    TalkbackBridge,
    build_rtp,
    opus_packet_samples,
    parse_sdp_backchannel,
    strip_rtp_header,
)

SDP = (
    "v=0\r\n"
    "m=video 0 RTP/AVP 96\r\na=control:trackID=0\r\n"
    "m=audio 0 RTP/AVP 8\r\na=recvonly\r\na=control:trackID=1\r\n"
    "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n"
    "a=sendonly\r\na=control:track3\r\n"
)


def test_sdp_picks_the_sendonly_audio_track():
    track = parse_sdp_backchannel(SDP)
    assert track == {"control": "track3", "payload_type": 0, "codec": "PCMU/8000"}


def test_sdp_without_backchannel_returns_none():
    assert parse_sdp_backchannel("v=0\r\nm=video 0 RTP/AVP 96\r\n") is None


def test_strip_rtp_header_plain_csrc_extension_padding():
    assert strip_rtp_header(build_rtp(1, 0, 7, b"PAYLOAD", pt=111)) == b"PAYLOAD"
    # CSRC entries extend the fixed header
    pkt = build_rtp(1, 0, 7, b"X" * 8 + b"PAYLOAD", pt=111)
    two_csrc = bytes([0x82, 111]) + pkt[2:12] + b"\x01\x02\x03\x04" * 2 + b"PAYLOAD"
    assert strip_rtp_header(two_csrc) == b"PAYLOAD"
    # header extension: one 32-bit word of extension data
    ext = (
        bytes([0x90, 111])
        + pkt[2:12]
        + struct.pack(">HH", 0xBEDE, 1)
        + b"\xaa\xbb\xcc\xdd"
        + b"PAYLOAD"
    )
    assert strip_rtp_header(ext) == b"PAYLOAD"
    # padding: last byte is the pad count including itself
    padded = build_rtp(1, 0, 7, b"PAYLOAD", pt=111)
    padded = bytes([padded[0] | 0x20]) + padded[1:] + b"\x00\x00\x03"
    assert strip_rtp_header(padded) == b"PAYLOAD"


def test_strip_rtp_header_rejects_non_rtp_and_truncated():
    assert strip_rtp_header(b"\xff\xf1\x50\x80" + b"\x00" * 20) is None  # ADTS sync
    assert strip_rtp_header(b"\x90\xef\x00") is None
    assert strip_rtp_header(b"") is None


def test_opus_packet_samples_from_toc():
    # config 31 (CELT 20 ms), frame-count code 0/1/3
    assert opus_packet_samples(bytes([31 << 3])) == 960
    assert opus_packet_samples(bytes([(31 << 3) | 1])) == 1920
    assert opus_packet_samples(bytes([(31 << 3) | 3, 5])) == 5 * 960
    # config 12 (hybrid 10 ms), code 2 -> two frames
    assert opus_packet_samples(bytes([(12 << 3) | 2]) + b"\x0a\x0a") == 960
    assert opus_packet_samples(b"") == 0


def _ogg_crc_bitwise(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def _parse_ogg_pages(stream: bytes):
    pages = []
    pos = 0
    while pos < len(stream):
        assert stream[pos : pos + 4] == b"OggS"
        flags = stream[pos + 5]
        granule, serial, seq, crc = struct.unpack_from("<qIII", stream, pos + 6)
        nseg = stream[pos + 26]
        segs = list(stream[pos + 27 : pos + 27 + nseg])
        body_start = pos + 27 + nseg
        body_len = sum(segs)
        page = bytearray(stream[pos : body_start + body_len])
        stored_crc = crc
        page[22:26] = b"\x00" * 4
        assert _ogg_crc_bitwise(bytes(page)) == stored_crc
        seg_data = []
        off = body_start
        for s in segs:
            seg_data.append(bytes(stream[off : off + s]))
            off += s
        pages.append(
            {
                "bos": bool(flags & 0x02),
                "granule": granule,
                "serial": serial,
                "seq": seq,
                "segments": segs,
                "segment_data": seg_data,
                "body": bytes(page[27 + nseg :]),
            }
        )
        pos = body_start + body_len
    return pages


def test_opus_ogg_framer_structure_and_crc():
    framer = OpusOggFramer(sample_rate=24000)
    frame = bytes([31 << 3]) + b"\x55" * 40  # CELT 20 ms packet
    stream = framer.header() + framer.frame(frame) + framer.frame(frame)
    pages = _parse_ogg_pages(stream)
    assert [p["seq"] for p in pages] == [0, 1, 2, 3]
    assert pages[0]["bos"] and pages[0]["granule"] == 0
    assert pages[0]["body"].startswith(b"OpusHead")
    assert pages[1]["body"].startswith(b"OpusTags") and pages[1]["granule"] == 0
    head = pages[0]["body"]
    # OpusHead: rate field at offset 8+2+2
    assert struct.unpack_from("<I", head, 12)[0] == 24000
    assert pages[2]["granule"] == 960 and pages[3]["granule"] == 1920
    assert pages[2]["body"] == frame
    assert len({p["serial"] for p in pages}) == 1


async def test_bridge_feed_strips_rtp_header():
    bridge = TalkbackBridge(
        "rtsp://127.0.0.1/s", "u", "p", logging.getLogger(), fmt="opus"
    )
    release = asyncio.Event()

    async def fake_run():
        await release.wait()

    bridge._run = fake_run  # type: ignore[method-assign]
    try:
        bridge.feed(build_rtp(1, 0, 7, b"OPUSPkt", pt=111))
        await asyncio.sleep(0.05)
        assert bridge._queue.get_nowait() == b"OPUSPkt"
        # legacy raw datagrams (not RTP) pass through untouched
        bridge.feed(b"\xff\xf1raw-aac")
        await asyncio.sleep(0.05)
        assert bridge._queue.get_nowait() == b"\xff\xf1raw-aac"
    finally:
        release.set()
        await bridge.close()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not available")
def test_framed_opus_decodes_to_mulaw(tmp_path):
    ogg = tmp_path / "tone.ogg"
    enc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=24000",
            "-t",
            "0.5",
            "-c:a",
            "libopus",
            "-f",
            "ogg",
            str(ogg),
        ],
        capture_output=True,
    )
    if enc.returncode != 0:
        pytest.skip("ffmpeg without libopus")
    # extract raw Opus packets (skip OpusHead/OpusTags header packets)
    packets = []
    current = b""
    for page in _parse_ogg_pages(ogg.read_bytes()):
        for seg_len, seg in zip(page["segments"], page["segment_data"]):
            current += seg
            if seg_len < 255:
                packets.append(current)
                current = b""
    packets = [p for p in packets if not p.startswith((b"OpusHead", b"OpusTags"))]
    assert packets
    framer = OpusOggFramer(sample_rate=24000)
    payload = framer.header() + b"".join(framer.frame(p) for p in packets)
    dec = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "ogg",
            "-i",
            "pipe:0",
            "-ar",
            "8000",
            "-ac",
            "1",
            "-f",
            "mulaw",
            "pipe:1",
        ],
        input=payload,
        capture_output=True,
        timeout=30,
    )
    assert dec.returncode == 0, dec.stderr.decode()
    out = dec.stdout
    assert len(out) > 800  # ~0.5 s at 8 kHz mu-law
    assert len(set(out)) > 8  # a tone, not silence/error bytes


def test_rtp_header_layout():
    pkt = build_rtp(65535, 160, 0xDEADBEEF, b"\xff" * 4, pt=0)
    assert pkt[:12] == bytes.fromhex("80" "00" "ffff" "000000a0" "deadbeef")
    assert pkt[12:] == b"\xff" * 4
    # sequence and timestamp wrap instead of overflowing
    wrapped = build_rtp(65536, 2**32 + 1, 1, b"")
    assert struct.unpack(">HI", wrapped[2:8]) == (0, 1)


def test_digest_auth_matches_independent_computation(monkeypatch):
    monkeypatch.setattr(talkback.os, "urandom", lambda n: b"\x01" * n)
    cam = RtspBackchannel("rtsp://x/y", "Mufasa", "Circle Of Life", logging.getLogger())
    cam._auth = cam._parse_challenge(
        'Digest realm="testrealm@host.com", qop="auth", nonce="abc123"'
    )
    header = cam._auth_header("DESCRIBE", "rtsp://x/y")
    cnonce = "01" * 8
    ha1 = hashlib.md5(b"Mufasa:testrealm@host.com:Circle Of Life").hexdigest()
    ha2 = hashlib.md5(b"DESCRIBE:rtsp://x/y").hexdigest()
    expected = hashlib.md5(
        f"{ha1}:abc123:00000001:{cnonce}:auth:{ha2}".encode()
    ).hexdigest()
    assert f'response="{expected}"' in header
    assert 'username="Mufasa"' in header and "nc=00000001" in header


def test_basic_auth_challenge():
    cam = RtspBackchannel("rtsp://x/y", "u", "p", logging.getLogger())
    cam._auth = cam._parse_challenge('Basic realm="IPC"')
    assert cam._auth_header("DESCRIBE", "rtsp://x/y") == "Basic dTpw"


class FakeRtspServer:
    """Minimal RTSP server: optional Digest challenge, then the ONVIF backchannel."""

    def __init__(self, require_auth=False):
        self.require_auth = require_auth
        self.requests = []
        self.frames = []
        self.torn_down = asyncio.Event()
        self.got_frame = asyncio.Event()

    async def handle(self, reader, writer):
        try:
            while True:
                first = await reader.readexactly(1)
                if first == b"$":
                    hdr = await reader.readexactly(3)
                    payload = await reader.readexactly(struct.unpack(">H", hdr[1:])[0])
                    self.frames.append((hdr[0], payload))
                    self.got_frame.set()
                    continue
                head = (first + await reader.readuntil(b"\r\n\r\n")).decode()
                lines = head.split("\r\n")
                method = lines[0].split()[0]
                headers = {
                    k.strip().lower(): v.strip()
                    for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)
                }
                self.requests.append((method, headers))
                cseq = headers["cseq"]
                if self.require_auth and "authorization" not in headers:
                    resp = (
                        f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\n"
                        'WWW-Authenticate: Digest realm="IPC", nonce="n0nce", '
                        'qop="auth"\r\n\r\n'
                    )
                elif method == "DESCRIBE":
                    body = SDP.encode()
                    resp = (
                        f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n"
                        "Content-Base: rtsp://127.0.0.1/stream/\r\n"
                        "Content-Type: application/sdp\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n{SDP}"
                    )
                elif method == "SETUP":
                    resp = (
                        f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: ABCD1234;timeout=60\r\n"
                        "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n"
                    )
                elif method == "TEARDOWN":
                    self.torn_down.set()
                    resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n\r\n"
                else:
                    resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n\r\n"
                writer.write(resp.encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            writer.close()


async def _serve(server):
    srv = await asyncio.start_server(server.handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


@pytest.mark.parametrize("require_auth", [False, True])
async def test_backchannel_handshake_and_rtp(require_auth):
    server = FakeRtspServer(require_auth=require_auth)
    srv, port = await _serve(server)
    cam = RtspBackchannel(
        f"rtsp://127.0.0.1:{port}/stream", "user", "pw", logging.getLogger()
    )
    try:
        await cam.open()
        assert cam.ready
        await cam.send_mulaw(b"\xff" * 160)
        await asyncio.wait_for(server.got_frame.wait(), 2)
    finally:
        await cam.close()
        srv.close()

    methods = [m for m, _ in server.requests]
    assert [m for m in methods if m != "TEARDOWN"][-3:] == ["DESCRIBE", "SETUP", "PLAY"]
    for method, headers in server.requests:
        if method in ("DESCRIBE", "SETUP", "PLAY"):
            assert headers["require"] == talkback.REQUIRE
    if require_auth:
        assert any("authorization" in h for _, h in server.requests)
        assert re.search(r'username="user"', server.requests[1][1]["authorization"])
    setup = next(h for m, h in server.requests if m == "SETUP")
    assert "interleaved" in setup["transport"]
    chan, payload = server.frames[0]
    assert chan == 0
    assert payload[0] == 0x80 and payload[1] == 0  # RTP v2, PCMU
    assert payload[12:] == b"\xff" * 160


async def test_open_fails_without_a_backchannel_track():
    server = FakeRtspServer()
    srv, port = await _serve(server)

    original = talkback.parse_sdp_backchannel
    talkback.parse_sdp_backchannel = lambda sdp: None
    cam = RtspBackchannel(f"rtsp://127.0.0.1:{port}/s", "u", "p", logging.getLogger())
    try:
        with pytest.raises(RuntimeError, match="backchannel"):
            await cam.open()
        assert not cam.ready
    finally:
        talkback.parse_sdp_backchannel = original
        await cam.close()
        srv.close()
