"""Add an Opus track to ffmpeg's FLV output, the way UniFi cameras carry it.

A real camera sends AAC in ordinary FLV audio tags and, beside it, Opus in its
own tag type 10: one raw Opus packet per tag, after a 4-byte setup tag. Protect
records the AAC and plays the Opus in its low-latency web viewer. ffmpeg cannot
write that into FLV, so it encodes Opus to a second output (Ogg, on an extra
pipe) and this filter interleaves the two:

    python -m unifi.opus_mux -- ffmpeg ... -f flv - __OPUS_ARGS__ \
        <Opus output options> -f ogg __OPUS_OUT__ \
        | python -m unifi.clock_sync | nc <nvr> 7550

FLV tags pass through unchanged and Opus tags are added as their packets
arrive. unifi.clock_sync needs every Opus packet ahead of the AAC frame covering
the same instant, so an AAC frame waits, for at most MAX_AAC_WAIT_MS of media,
until Opus has reached it. The encoder is normally ahead and nothing waits.
"""

import collections
import logging
import os
import struct
import subprocess
import sys
import threading

from unifi.clock_sync import (
    AUDIO_TAG_TYPE,
    OPUS_SETUP,
    OPUS_TAG_TYPE,
    unwrap_ms,
)
from unifi.talkback import opus_packet_samples

logger = logging.getLogger("opus_mux")

# ffmpeg arguments before the marker are the FLV output; after it, the Opus one.
OPUS_ARGS_MARKER = "__OPUS_ARGS__"
OPUS_OUT_TOKEN = "__OPUS_OUT__"
# ffmpeg's words when the source has no audio for the Opus output.
NO_STREAM_MESSAGE = b"does not contain any stream"

FLV_HEADER_LEN = 13  # 9-byte header + first previous-tag-size
TAG_HEADER_LEN = 11
PREV_SIZE_LEN = 4
OGG_PAGE_HEADER_LEN = 27
OPUS_PACKET_MS = 20
# The longest an AAC frame waits for Opus. It stays well under the 800 ms at
# which clock_sync would take the delay for a stall and move its clock.
MAX_AAC_WAIT_MS = 300


def _read_exact(stream, count):
    buf = b""
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def parse_ogg_opus(stream):
    """Yield (timestamp_ms, packet) for every audio packet of an Ogg Opus stream.

    A page's granule position is where its last packet ends, in 48 kHz samples.
    Raises ValueError for anything that is not Ogg Opus.
    """
    partial = b""
    seen_head = False
    while True:
        header = _read_exact(stream, OGG_PAGE_HEADER_LEN)
        if len(header) < OGG_PAGE_HEADER_LEN and header[:4] == b"OggS"[: len(header)]:
            return  # end of stream
        if header[:4] != b"OggS":
            raise ValueError("not an Ogg stream")
        granule = int.from_bytes(header[6:14], "little", signed=True)
        lacing = _read_exact(stream, header[26])
        data = _read_exact(stream, sum(lacing))
        if len(data) < sum(lacing):
            return
        audio, pos = [], 0
        for length in lacing:
            partial += data[pos : pos + length]
            pos += length
            if length == 255:
                continue  # the packet goes on in the next segment
            packet, partial = partial, b""
            if not seen_head:
                if not packet.startswith(b"OpusHead"):
                    raise ValueError("not an Opus stream")
                seen_head = True
            elif not packet.startswith(b"OpusTags"):
                audio.append(packet)
        remaining = sum(opus_packet_samples(packet) for packet in audio)
        for packet in audio:
            yield max(0, round((granule - remaining) / 48)), packet
            remaining -= opus_packet_samples(packet)


def flv_tag(tag_type, timestamp_ms, body):
    """One FLV tag followed by its previous-tag-size."""
    return (
        bytes([tag_type])
        + len(body).to_bytes(3, "big")
        + (timestamp_ms & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(timestamp_ms >> 24) & 0xFF, 0, 0, 0])
        + body
        + struct.pack(">I", TAG_HEADER_LEN + len(body))
    )


class SinkError(OSError):
    """The next stage of the pipeline is gone."""


def _tag_ms(tag):
    return int.from_bytes(tag[4:7], "big") | tag[7] << 24


def _is_aac_frame(tag):
    return (
        len(tag) > TAG_HEADER_LEN + 1
        and tag[0] == AUDIO_TAG_TYPE
        and tag[TAG_HEADER_LEN] >> 4 == 10
        and tag[TAG_HEADER_LEN + 1] == 1
    )


class Merger:
    """Serialized writer of the FLV stream and the Opus tags added to it."""

    # Packets that arrive before the FLV header: 500 are 10 s.
    MAX_PENDING = 500

    def __init__(self, sink, expect_opus=True):
        self._sink = sink
        self._lock = threading.Lock()
        self._pending = collections.deque(maxlen=self.MAX_PENDING)
        self._dropped = False
        self._waiting = collections.deque()  # AAC frames Opus has not reached
        self._expect_opus = expect_opus
        self._writes = 0
        self._started = False
        self._setup_sent = False
        self._last_opus_ms = 0
        self._latest_flv_ms = None

    @property
    def delivered_opus(self):
        return self._setup_sent

    def _write(self, data):
        view = memoryview(data)
        try:
            while view:
                view = view[self._sink.write(view) :]
            self._sink.flush()
        except OSError as exc:
            raise SinkError(str(exc)) from exc

    def write_flv(self, chunk):
        """Write the FLV header (first call) or one whole tag."""
        with self._lock:
            self._writes += 1
            if self._writes == 1:
                self._write(chunk)
                return
            stamp = self._latest_flv_ms or 0
            if len(chunk) >= TAG_HEADER_LEN:
                stamp = unwrap_ms(_tag_ms(chunk), self._latest_flv_ms)
                self._latest_flv_ms = max(stamp, self._latest_flv_ms or stamp)
            if self._expect_opus and _is_aac_frame(chunk):
                self._waiting.append((stamp, chunk))
            else:
                self._write(chunk)
            if not self._started:
                self._started = True
                while self._pending:
                    self._emit(*self._pending.popleft())
            self._release()

    def write_opus(self, timestamp_ms, packet):
        with self._lock:
            if self._started:
                self._emit(timestamp_ms, packet)
                self._release()
                return
            if len(self._pending) == self.MAX_PENDING and not self._dropped:
                self._dropped = True
                logger.warning("No video or AAC for 10 s; Opus packets dropped")
            self._pending.append((timestamp_ms, packet))

    def opus_ended(self):
        """No more Opus will come: stop holding AAC for it."""
        with self._lock:
            self._expect_opus = False
            self._release()

    def close(self):
        """Write the AAC frames still waiting."""
        with self._lock:
            while self._waiting:
                self._write(self._waiting.popleft()[1])

    def _release(self):
        while self._waiting:
            stamp = self._waiting[0][0]
            if not (
                not self._expect_opus
                # The next Opus packet would be later than this frame.
                or (self._setup_sent and stamp < self._last_opus_ms + OPUS_PACKET_MS)
                or self._latest_flv_ms - stamp > MAX_AAC_WAIT_MS
            ):
                return
            self._write(self._waiting.popleft()[1])

    def _emit(self, timestamp_ms, packet):
        stamp = max(timestamp_ms, self._last_opus_ms)
        self._last_opus_ms = stamp
        if not self._setup_sent:
            self._setup_sent = True
            self._write(flv_tag(OPUS_TAG_TYPE, stamp, OPUS_SETUP))
        self._write(flv_tag(OPUS_TAG_TYPE, stamp, packet))


def _merge_opus(pipe, merger, child):
    try:
        for stamp, packet in parse_ogg_opus(pipe):
            merger.write_opus(stamp, packet)
    except SinkError:
        child.kill()
    except Exception:  # noqa: BLE001 - video and AAC must keep flowing
        if merger.delivered_opus:
            # It worked until now: restart the stream to get it back.
            logger.warning("Opus track lost; restarting the stream", exc_info=True)
            child.kill()
        else:
            # It never worked; a restart would lose the video for nothing.
            logger.warning("Opus track lost; streaming without it", exc_info=True)
    try:
        merger.opus_ended()
    except SinkError:
        child.kill()
    # ffmpeg blocks if this pipe fills up, which would stop the video too.
    while pipe.read(65536):
        pass


def _forward_errors(child, seen_no_stream):
    for line in child.stderr:
        if NO_STREAM_MESSAGE in line:
            seen_no_stream.set()
        os.write(2, line)


def _copy_flv(source, merger):
    """Pass ffmpeg's FLV through tag by tag. True once anything was written."""
    wrote = False
    head = _read_exact(source, FLV_HEADER_LEN)
    if head:
        merger.write_flv(head)
        wrote = True
    while True:
        header = _read_exact(source, TAG_HEADER_LEN)
        if len(header) < TAG_HEADER_LEN:
            rest = header
        else:
            size = int.from_bytes(header[1:4], "big") + PREV_SIZE_LEN
            body = _read_exact(source, size)
            rest = None if len(body) == size else header + body
        if rest is not None:
            if rest:
                merger.close()  # what is waiting was complete before this
                merger.write_flv(rest)
            return wrote
        merger.write_flv(header + body)
        wrote = True


def _run_once(argv, opus_argv, sink):
    """Run ffmpeg once. Returns (exit code, wrote FLV, source had no audio)."""
    pipes = ()
    if opus_argv:
        read_fd, write_fd = os.pipe()
        pipes = (write_fd,)
        argv = argv + [a.replace(OPUS_OUT_TOKEN, f"pipe:{write_fd}") for a in opus_argv]
    child = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pipes
    )
    merger = Merger(sink, expect_opus=bool(opus_argv))
    no_stream = threading.Event()
    readers = [threading.Thread(target=_forward_errors, args=(child, no_stream))]
    if opus_argv:
        os.close(write_fd)
        pipe = os.fdopen(read_fd, "rb")
        readers.append(threading.Thread(target=_merge_opus, args=(pipe, merger, child)))
    for reader in readers:
        reader.daemon = True
        reader.start()
    wrote = False
    try:
        wrote = _copy_flv(child.stdout, merger)
    except SinkError:
        child.kill()
        wrote = True
    code = child.wait()
    for reader in readers:
        reader.join(timeout=2)
    try:
        merger.close()
    except SinkError:
        pass
    return (code if code >= 0 else 1), wrote, no_stream.is_set()


def run(argv, sink):
    """Run the ffmpeg command in `argv`, writing the merged FLV to `sink`."""
    marker = argv.index(OPUS_ARGS_MARKER)
    main_argv, opus_argv = argv[:marker], argv[marker + 1 :]
    code, wrote, no_audio = _run_once(main_argv, opus_argv, sink)
    if code and no_audio and not wrote:
        logger.warning("Source has no audio; streaming without an Opus track")
        code, _, _ = _run_once(main_argv, [], sink)
    return code


def main():
    logging.basicConfig(format="%(name)s: %(message)s")
    argv = sys.argv[1:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    with os.fdopen(sys.stdout.fileno(), "wb", buffering=0, closefd=False) as sink:
        return run(argv, sink)


if __name__ == "__main__":
    sys.exit(main())
