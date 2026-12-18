"""Protect talkback -> camera speaker via an ONVIF RTSP backchannel.

Protect negotiates the wire codec in ChangeTalkbackSettings: older versions
send AAC/ADTS, current (7.x) sends Opus as serverudp-rtp. Either way the
payload is decoded here and re-encoded to G.711 mu-law 8 kHz for the camera.
Self-contained: RTSP client in plain asyncio plus ffmpeg (already in the
image). No companion process.
"""

import asyncio
import base64
import hashlib
import logging
import os
import re
import struct
from typing import Optional
from urllib.parse import urlparse

REQUIRE = "www.onvif.org/ver20/backchannel"


def parse_sdp_backchannel(sdp: str) -> Optional[dict]:
    """Return {control, payload_type, codec} for the first sendonly audio section."""
    sections = re.split(r"(?m)^m=", sdp)[1:]
    for sec in sections:
        lines = sec.replace("\r", "").split("\n")
        if not lines[0].startswith("audio"):
            continue
        if not any(ln.strip() == "a=sendonly" for ln in lines):
            continue
        fmt = lines[0].split()[3] if len(lines[0].split()) > 3 else "0"
        control = next(
            (
                ln[len("a=control:") :].strip()
                for ln in lines
                if ln.startswith("a=control:")
            ),
            None,
        )
        codec = next(
            (ln.split(None, 1)[1] for ln in lines if ln.startswith(f"a=rtpmap:{fmt} ")),
            "",
        )
        return {"control": control, "payload_type": int(fmt), "codec": codec}
    return None


def build_rtp(seq: int, ts: int, ssrc: int, payload: bytes, pt: int = 0) -> bytes:
    return (
        struct.pack(">BBHII", 0x80, pt & 0x7F, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc)
        + payload
    )


def strip_rtp_header(data: bytes) -> Optional[bytes]:
    """Payload of an RTP packet (CSRC list, header extension and padding
    handled), or None if `data` is not a well-formed v2 RTP packet."""
    if len(data) < 12 or data[0] >> 6 != 2:
        return None
    hdr = 12 + 4 * (data[0] & 0x0F)
    if data[0] & 0x10:  # header extension
        if len(data) < hdr + 4:
            return None
        hdr += 4 + 4 * int.from_bytes(data[hdr + 2 : hdr + 4], "big")
    if len(data) < hdr:
        return None
    end = len(data)
    if data[0] & 0x20:  # padding: last byte counts the pad bytes (incl. itself)
        pad = data[-1]
        if pad == 0 or pad > end - hdr:
            return None
        end -= pad
    return data[hdr:end]


def opus_packet_samples(payload: bytes) -> int:
    """Samples at 48 kHz covered by one Opus packet (RFC 6716 TOC parse)."""
    if not payload:
        return 0
    toc = payload[0]
    config, code = toc >> 3, toc & 0x03
    if config < 16:  # SILK (0-11) and hybrid (12-15): 10/20/40/60 ms by config%4
        frame_ms = (10, 20, 40, 60)[config % 4]
    else:  # CELT-only (16-31): 2.5/5/10/20 ms by config%4
        frame_ms = (2.5, 5, 10, 20)[config % 4]
    if code == 3:
        if len(payload) < 2:
            return 0
        frames = payload[1] & 0x3F
    elif code == 0:
        frames = 1
    else:
        frames = 2
    return int(frames * frame_ms * 48)


_OGG_CRC_TABLE = []
for _n in range(256):
    _r = _n << 24
    for _ in range(8):
        _r = ((_r << 1) ^ 0x04C11DB7) if _r & 0x80000000 else _r << 1
    _OGG_CRC_TABLE.append(_r & 0xFFFFFFFF)


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[((crc >> 24) ^ b) & 0xFF]
    return crc


def _ogg_page(
    packets: list[bytes], granule: int, serial: int, seq: int, bos: bool = False
) -> bytes:
    """One Ogg page holding whole packets (no packet spans pages here)."""
    segments = []
    body = b""
    for pkt in packets:
        body += pkt
        n = len(pkt)
        while n >= 255:
            segments.append(255)
            n -= 255
        segments.append(n)
    header = (
        b"OggS"
        + bytes([0, 0x02 if bos else 0])
        + struct.pack("<qII", granule, serial, seq)
        + b"\x00\x00\x00\x00"  # CRC placeholder, filled below
        + bytes([len(segments)])
        + bytes(segments)
    )
    page = header + body
    crc = _ogg_crc(page)
    return page[:22] + struct.pack("<I", crc) + page[26:]


class OpusOggFramer:
    """Wraps raw Opus RTP payloads as an Ogg Opus stream for ffmpeg: header
    page (OpusHead/OpusTags) then one packet per page with cumulative
    48 kHz granule positions."""

    def __init__(self, sample_rate: int = 24000, serial: int = 0x4F707573):
        head = (
            b"OpusHead"
            + bytes([1, 1])  # version, channels
            + struct.pack("<HihB", 0, sample_rate, 0, 0)  # preskip, rate, gain, map
        )
        tags = b"OpusTags" + struct.pack("<II", 0, 0)
        self._serial = serial
        self._seq = 0
        self._granule = 0
        # ffmpeg's ogg demuxer wants OpusHead and OpusTags on separate pages.
        self._header = _ogg_page(
            [head], 0, serial, self._next_seq(), bos=True
        ) + _ogg_page([tags], 0, serial, self._next_seq())

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def header(self) -> bytes:
        return self._header

    def frame(self, payload: bytes) -> bytes:
        self._granule += opus_packet_samples(payload)
        return _ogg_page([payload], self._granule, self._serial, self._next_seq())


class RtspBackchannel:
    def __init__(
        self, url: str, user: str, password: str, logger: logging.Logger
    ) -> None:
        self.url = url
        self.user = user
        self.password = password
        self.logger = logger
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._cseq = 0
        self._session: Optional[str] = None
        self._auth: Optional[dict] = None
        self._nc = 0
        self._chan = 0
        self._seq = 0
        self._ts = 0
        self._ssrc = int.from_bytes(os.urandom(4), "big")
        self._pt = 0
        self._content_base = url
        self._rx_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.ready = False

    def _auth_header(self, method: str, uri: str) -> Optional[str]:
        if not self._auth:
            return None
        if self._auth["scheme"] == "basic":
            tok = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            return f"Basic {tok}"
        a = self._auth
        ha1 = hashlib.md5(
            f"{self.user}:{a['realm']}:{self.password}".encode()
        ).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
        if "auth" in a.get("qop", ""):
            self._nc += 1
            nc = f"{self._nc:08x}"
            cnonce = os.urandom(8).hex()
            resp = hashlib.md5(
                f"{ha1}:{a['nonce']}:{nc}:{cnonce}:auth:{ha2}".encode()
            ).hexdigest()
            return (
                f'Digest username="{self.user}", realm="{a["realm"]}", nonce="{a["nonce"]}", '
                f'uri="{uri}", response="{resp}", qop=auth, nc={nc}, cnonce="{cnonce}"'
            )
        resp = hashlib.md5(f"{ha1}:{a['nonce']}:{ha2}".encode()).hexdigest()
        return (
            f'Digest username="{self.user}", realm="{a["realm"]}", nonce="{a["nonce"]}", '
            f'uri="{uri}", response="{resp}"'
        )

    @staticmethod
    def _parse_challenge(value: str) -> dict:
        if value.lower().startswith("basic"):
            return {"scheme": "basic"}
        fields = dict(re.findall(r'(\w+)="?([^",]+)"?', value))
        return {
            "scheme": "digest",
            "realm": fields.get("realm", ""),
            "nonce": fields.get("nonce", ""),
            "qop": fields.get("qop", ""),
        }

    async def _read_response(self) -> tuple[int, dict, bytes]:
        assert self._reader
        while True:
            first = await asyncio.wait_for(self._reader.readexactly(1), 10)
            if first == b"$":
                hdr = await self._reader.readexactly(3)
                await self._reader.readexactly(struct.unpack(">H", hdr[1:3])[0])
                continue
            head = first + await asyncio.wait_for(
                self._reader.readuntil(b"\r\n\r\n"), 10
            )
            break
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1])
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        body = b""
        if "content-length" in headers:
            body = await self._reader.readexactly(int(headers["content-length"]))
        return status, headers, body

    async def _request(
        self, method: str, url: str, extra: Optional[dict] = None
    ) -> tuple[int, dict, bytes]:
        assert self._writer
        for attempt in (1, 2):
            self._cseq += 1
            lines = [
                f"{method} {url} RTSP/1.0",
                f"CSeq: {self._cseq}",
                "User-Agent: unifi-cam-proxy",
            ]
            if self._session:
                lines.append(f"Session: {self._session}")
            for k, v in (extra or {}).items():
                lines.append(f"{k}: {v}")
            auth = self._auth_header(method, url)
            if auth:
                lines.append(f"Authorization: {auth}")
            self._writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await self._writer.drain()
            status, headers, body = await self._read_response()
            if status == 401 and attempt == 1 and "www-authenticate" in headers:
                self._auth = self._parse_challenge(headers["www-authenticate"])
                continue
            return status, headers, body
        return status, headers, body

    async def open(self) -> None:
        u = urlparse(self.url)
        port = u.port or 554
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(u.hostname, port), 8
        )
        self.url = f"rtsp://{u.hostname}:{port}{u.path}"
        status, headers, body = await self._request(
            "DESCRIBE", self.url, {"Require": REQUIRE, "Accept": "application/sdp"}
        )
        if status != 200:
            raise RuntimeError(f"DESCRIBE failed: {status}")
        self._content_base = headers.get("content-base", self.url).rstrip("/")
        track = parse_sdp_backchannel(body.decode("latin-1"))
        if not track:
            raise RuntimeError("no sendonly audio (backchannel) track in SDP")
        self._pt = track["payload_type"]
        ctl = track["control"] or ""
        track_url = ctl if ctl.startswith("rtsp://") else f"{self._content_base}/{ctl}"
        self.logger.info(
            f"Backchannel track: {track['codec']} pt={self._pt} control={ctl}"
        )
        status, headers, _ = await self._request(
            "SETUP",
            track_url,
            {"Require": REQUIRE, "Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"},
        )
        if status != 200:
            raise RuntimeError(f"SETUP failed: {status}")
        self._session = headers.get("session", "").split(";")[0] or None
        m = re.search(r"interleaved=(\d+)-(\d+)", headers.get("transport", ""))
        self._chan = int(m.group(1)) if m else 0
        status, _, _ = await self._request(
            "PLAY", self._content_base, {"Require": REQUIRE, "Range": "npt=0.000-"}
        )
        if status != 200:
            raise RuntimeError(f"PLAY failed: {status}")
        self.ready = True
        self._rx_task = asyncio.create_task(self._drain_rx())
        self.logger.info("Backchannel ready (RTSP PLAY ok)")

    async def _drain_rx(self) -> None:
        try:
            while True:
                await self._read_response()
        except Exception:
            self.ready = False

    async def send_mulaw(self, payload: bytes) -> None:
        if not self.ready or not self._writer:
            return
        pkt = build_rtp(self._seq, self._ts, self._ssrc, payload, self._pt)
        self._seq += 1
        self._ts += len(payload)  # 8 kHz, 1 byte per sample
        async with self._lock:
            self._writer.write(
                b"$" + bytes([self._chan]) + struct.pack(">H", len(pkt)) + pkt
            )
            await self._writer.drain()

    async def close(self) -> None:
        self.ready = False
        if self._rx_task:
            self._rx_task.cancel()
        if self._writer:
            try:
                self._cseq += 1
                self._writer.write(
                    f"TEARDOWN {self._content_base} RTSP/1.0\r\nCSeq: {self._cseq}\r\n"
                    f"Session: {self._session}\r\nRequire: {REQUIRE}\r\n\r\n".encode()
                )
                await self._writer.drain()
            except Exception:
                pass
            self._writer.close()


class TalkbackBridge:
    """Feeds Protect's talkback datagrams to the camera speaker; one active talk at a time.

    `fmt` is the codec Protect negotiated in ChangeTalkbackSettings:
    "opus" (serverudp-rtp on current Protect) or "aac" (legacy raw ADTS).
    """

    IDLE_SECONDS = 3.0

    def __init__(
        self,
        url: str,
        user: str,
        password: str,
        logger: logging.Logger,
        fmt: str = "aac",
        sample_rate: int = 24000,
    ) -> None:
        self.url, self.user, self.password, self.logger = url, user, password, logger
        self.fmt = (fmt or "aac").lower()
        self.sample_rate = int(sample_rate or 24000)
        self._queue: "asyncio.Queue[bytes]" = asyncio.Queue(maxsize=200)
        self._task: Optional[asyncio.Task] = None
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        while not self._queue.empty():
            self._queue.get_nowait()

    def feed(self, datagram: bytes) -> None:
        if self._closed:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        # Protect sends RTP packets (serverudp-rtp); older code fed whole
        # datagrams to the AAC demuxer, which choked on the RTP headers.
        payload = strip_rtp_header(datagram)
        if payload is None:
            payload = datagram  # legacy raw ADTS frame, no RTP header
        try:
            self._queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    async def _run(self) -> None:
        bc = RtspBackchannel(self.url, self.user, self.password, self.logger)
        ff = None
        out_task = None
        try:
            await bc.open()
            ff = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-probesize",
                "32",
                "-analyzeduration",
                "0",
                "-f",
                "ogg" if self.fmt == "opus" else "aac",
                "-i",
                "pipe:0",
                "-ar",
                "8000",
                "-ac",
                "1",
                "-f",
                "mulaw",
                "-flush_packets",
                "1",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            self.logger.info("Talkback bridge active")
            sent = 0

            async def pump_out() -> None:
                nonlocal sent
                assert ff and ff.stdout
                while True:
                    chunk = await ff.stdout.readexactly(160)
                    await bc.send_mulaw(chunk)
                    sent += 1

            out_task = asyncio.create_task(pump_out())
            # Opus arrives as raw RTP payloads; ffmpeg's ogg demuxer needs
            # Ogg framing (OpusHead page, then one packet per page).
            framer = OpusOggFramer(self.sample_rate) if self.fmt == "opus" else None
            if framer is not None:
                assert ff.stdin
                ff.stdin.write(framer.header())
                await ff.stdin.drain()
            while True:
                try:
                    data = await asyncio.wait_for(self._queue.get(), self.IDLE_SECONDS)
                except asyncio.TimeoutError:
                    break
                assert ff.stdin
                ff.stdin.write(framer.frame(data) if framer is not None else data)
                await ff.stdin.drain()
                if out_task.done():
                    break
            out_task.cancel()
            self.logger.info(f"Talkback bridge ended ({sent} G.711 packets sent)")
        except Exception as e:
            self.logger.warning(f"Talkback bridge failed: {e!r}")
        finally:
            if out_task is not None:
                out_task.cancel()
                await asyncio.gather(out_task, return_exceptions=True)
            if ff and ff.returncode is None:
                ff.kill()
                await ff.wait()
            await bc.close()
            while not self._queue.empty():
                self._queue.get_nowait()
