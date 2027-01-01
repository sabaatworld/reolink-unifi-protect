"""
Helper program to inject absolute wall clock time into FLV stream for recordings

Every tag is followed by a trailer that tells Protect when the tag happened.
Protect uses that value as the frame's timestamp, so it must be evenly spaced
like the media itself AND stay close to real elapsed wall-clock time. See
TrailerClock for how both are met.
"""

import argparse
import collections
import math
import struct
import sys
import time

from flvlib3.astypes import FLVObject
from flvlib3.primitives import make_ui8
from flvlib3.tags import create_script_tag


def read_bytes(source, num_bytes):
    read_bytes = 0
    buf = b""
    while read_bytes < num_bytes:
        d_in = source.read(num_bytes - read_bytes)
        if d_in:
            read_bytes += len(d_in)
            buf += d_in
        else:
            return buf
    return buf


def write(data):
    sys.stdout.buffer.write(data)


def write_log(data):
    sys.stderr.buffer.write(f"{data}\n".encode())


class TrailerClock:
    """Media timestamps anchored to elapsed wall-clock time.

    Stamping each tag with the moment it passes through this process (its
    ARRIVAL time) is wrong: ffmpeg hands tags over in bursts, so the tags of
    one burst all get the same time and the next burst is far ahead. Protect
    stores those values as frame timestamps: on a real stream, 39% of audio
    frames had a 0 ms step and others up to 438 ms where 32 ms is correct.
    Native apps tolerate that; browser (MSE) live view sees overlapping and
    missing audio, starves its audio buffer and seeks forever.

    So the trailer carries the tag's own media time plus an offset that ties
    it to elapsed wall-clock time:

    - the offset follows the SMALLEST (arrival - media) seen, i.e. the tags
      that were delayed least. A trailer is therefore never later than the
      tag's real arrival, and Protect never sees a frame "from the future"
      (except that the caller keeps video frames MIN_VIDEO_STEP apart);
    - when arrival runs ahead of media time the offset only creeps up, at
      MAX_SLEW seconds per second of media. That follows camera clock drift
      and ignores bursts;
    - late delivery alone does not move it: frames of one camera arrive up to
      1.2 s unevenly, and following each late one tore the timeline (bunched
      and jumping audio in the recordings);
    - only when every tag for REANCHOR_AFTER seconds is more than REANCHOR
      late (the source paused while its media time carried on) is the offset
      reset, and at once when media time itself restarts;
    - no trailer is more than MAX_BEHIND older than the arrival it follows:
      Protect discards a frame more than 1000 ms old, so what a stall held back
      is stamped closer to its arrival than to its media time.

    One offset serves audio and video, so their sync stays as ffmpeg made it.
    The onClockSync marker takes its wall-clock from the same value, so the
    marker and the trailers around it always describe one timeline.

    `reanchored` is True after a stamp() that reset the offset by more than
    REANCHOR: the stream-to-wall-clock mapping just jumped.
    """

    MAX_SLEW = 0.001
    REANCHOR = 0.8
    REANCHOR_AFTER = 3.0
    # Media time going back further than this is a new timeline, not the
    # interleaving of audio and video.
    RESTART = 2.0
    # Leaves Protect's 1000 ms limit some room for the way there.
    MAX_BEHIND = 0.8

    def __init__(self):
        self._offset = None
        # Furthest media time seen: audio and video take turns, so a step from
        # the previous tag would count the same time over and over.
        self._newest = 0.0
        self._late = None  # (arrival it began, smallest error since)
        self._arrival = 0.0
        self.reanchored = False

    def stamp(self, media_seconds, arrival_elapsed):
        self._arrival = arrival_elapsed
        error = arrival_elapsed - media_seconds
        previous = self._offset
        late, self._late = self._late, None
        restarted = media_seconds < self._newest - self.RESTART
        if previous is None or error < previous or restarted:
            self._offset = error
        elif error - previous > self.REANCHOR:
            since, smallest = late or (arrival_elapsed, error)
            smallest = min(smallest, error)
            if arrival_elapsed - since >= self.REANCHOR_AFTER:
                self._offset = smallest
            else:
                self._late = (since, smallest)
        else:
            advanced = max(0.0, media_seconds - self._newest)
            self._offset += min(error - previous, self.MAX_SLEW * advanced)
        self.reanchored = (
            previous is not None and abs(self._offset - previous) > self.REANCHOR
        )
        self._newest = media_seconds if restarted else max(media_seconds, self._newest)
        return self.project(media_seconds)

    def project(self, media_seconds):
        """Trailer time for a tag that must not steer the clock.

        Used for the Opus track: it is interleaved slightly ahead of or behind
        the AAC and video tags that drive the offset.
        """
        return max(
            0.0,
            media_seconds + (self._offset or 0.0),
            self._arrival - self.MAX_BEHIND,
        )


SYNC_INTERVAL_MS = 5000
# The recorder can drop a video frame stamped in the same millisecond as the one
# before it, and a browser playing H.265 does not recover from the missing frame.
MIN_VIDEO_STEP = 0.002
# Video this far behind audio, in media time and for that long in real time, has
# stopped moving. ffmpeg's own interleaving never holds more than 10 s.
STUCK_BEHIND = 30.0
STUCK_FOR = 5.0
AUDIO_TAG_TYPE = 8
VIDEO_TAG_TYPE = 9
SCRIPT_TAG_TYPE = 18
# UniFi's own FLV tag type for the Opus track that runs beside AAC.
OPUS_TAG_TYPE = 10
# Setup tag a real camera sends once for it: mono, 48 kHz, 20 ms.
OPUS_SETUP = b"\xcf\x00\x03\x00"
# Trailer clocks a real camera uses. AAC uses its sample rate; script tags share
# the video clock.
VIDEO_RATE = 90000
OPUS_RATE = 48000
# Used only for AAC whose sequence header gives no rate, and reported when it is.
DEFAULT_AUDIO_RATE = 16000
# Sampling frequency index of an AAC AudioSpecificConfig.
AAC_SAMPLE_RATES = (
    96000, 88200, 64000, 48000, 44100, 32000, 24000,
    22050, 16000, 12000, 11025, 8000, 7350,
)  # fmt: skip


def aac_sample_rate(payload):
    """The sample rate of an AAC sequence header tag, else None."""
    if len(payload) < 4 or payload[0] >> 4 != 10 or payload[1] != 0:
        return None
    config = int.from_bytes(payload[2:], "big")
    left = 8 * (len(payload) - 2)

    def take(width):
        nonlocal left
        if width > left:
            raise ValueError("AudioSpecificConfig too short")
        left -= width
        return (config >> left) & ((1 << width) - 1)

    try:
        if take(5) == 31:  # escaped object type
            take(6)
        index = take(4)
        if index == 15:  # the rate itself follows
            return take(24) or None
    except ValueError:
        return None
    return AAC_SAMPLE_RATES[index] if index < len(AAC_SAMPLE_RATES) else None


def unwrap_ms(raw, previous):
    """The full media time of an FLV timestamp close to `previous` (None at first).

    ffmpeg restarts its timestamps after 31 bits (24.9 days), while the Opus
    ones from unifi.opus_mux count on to 32. A difference taken modulo 2^31
    reads both.
    """
    if previous is None:
        return raw
    delta = (raw - previous) & 0x7FFFFFFF
    return previous + (delta - 0x80000000 if delta & 0x40000000 else delta)


def with_timestamp(header, timestamp_ms):
    """An FLV tag header carrying `timestamp_ms` (32 bits)."""
    return (
        header[:4]
        + (timestamp_ms & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(timestamp_ms >> 24) & 0xFF])
        + header[8:]
    )


class AacTime:
    """AAC media time counted in samples, as a camera stamps it.

    FLV rounds timestamps to whole milliseconds, which makes frames of 44.1 or
    48 kHz audio uneven. While the timestamp stays within that rounding of the
    sample count, the count is used; a real gap or jump is taken as it is.
    """

    FRAME = 1024
    SNAP = 0.0015

    def __init__(self):
        self._next = None

    def __call__(self, media_seconds, rate):
        if self._next is not None and abs(media_seconds - self._next) <= self.SNAP:
            media_seconds = self._next
        self._next = media_seconds + self.FRAME / rate
        return media_seconds


def _next_tick(seconds, rate):
    """`seconds` rounded up to a whole tick of a `rate` Hz clock."""
    return math.ceil(seconds * rate - 1e-6) / rate


class AudioOrder:
    """Keeps the AAC and Opus tracks in one forward-only sequence.

    Protect's media server compares every audio tag with the previous one,
    whichever codec it is, and drops the connection on any step back. (A real
    camera's two tracks do step back across each other; why Protect accepts
    that from it was never established.) Opus packets are ready before the AAC
    frame covering the same instant, which unifi.opus_mux guarantees, so they
    wait here and go out just ahead of it, stamped between it and the AAC frame
    before. Video is written exactly as it would be without Opus, and so is AAC
    except where its own stamp would step back, which is then raised.
    """

    # Opus packets waiting for AAC: 500 are 10 s, ffmpeg's interleave window.
    MAX_HELD = 500
    # Kept clear of the AAC stamps, which are rounded to their own clock.
    MARGIN = 0.001

    def __init__(self):
        self._setup = None
        self._held = collections.deque()
        self._dropped = False
        self._in_use = False
        self._media_ms = None
        self._seconds = 0.0

    def hold(self, timestamp_ms, tag):
        """Queue a whole Opus tag (header, body and previous-tag-size)."""
        self._in_use = True
        if tag[11:-4] == OPUS_SETUP:
            # Sent once and never again, so never dropped for lack of room.
            self._setup = (timestamp_ms, tag)
            return
        self._held.append((timestamp_ms, tag))
        if len(self._held) > self.MAX_HELD:
            self._held.popleft()
            if not self._dropped:
                self._dropped = True
                write_log("clock_sync: AAC over 10 s behind Opus; Opus dropped")

    def release(self, clock, timestamp_ms, trailer_ts, rate):
        """Write what belongs before the AAC tag at `timestamp_ms`.

        Returns the trailer time to give that AAC tag.
        """
        # The AAC trailer as it will be written, in whole ticks of its clock.
        written = int(trailer_ts * rate) / rate
        aac = max(written, _next_tick(self._seconds, rate))
        if self._in_use:
            if self._setup and self._setup[0] <= timestamp_ms:
                self._write(clock, *self._setup, aac)
                self._setup = None
            while self._held and self._held[0][0] <= timestamp_ms:
                self._write(clock, *self._held.popleft(), aac)
            # Those stamps may have rounded a hair past the AAC one.
            aac = max(aac, _next_tick(self._seconds, rate))
        if self._media_ms is None or timestamp_ms > self._media_ms:
            self._media_ms = timestamp_ms
        self._seconds = aac
        return trailer_ts if aac == written else aac + 1e-9

    def _write(self, clock, media_ms, tag, aac):
        stamp = max(
            min(clock.project(media_ms / 1000.0), aac - self.MARGIN),
            min(self._seconds + self.MARGIN, aac),
        )
        # Up to this clock's next tick: rounding down into ticks must never put
        # it behind an AAC stamp that it equals.
        self._seconds = _next_tick(max(stamp, self._seconds), OPUS_RATE)
        if self._media_ms is None or media_ms > self._media_ms:
            self._media_ms = media_ms
        write(with_timestamp(tag, self._media_ms))
        write_timestamp_trailer(OPUS_RATE, self._seconds + 1e-9)


def write_timestamp_trailer(clock_rate, ts):
    # 16-byte inter-tag trailer: one zero byte, a 3-byte clock rate, 4 zero
    # bytes, then elapsed wall-clock as a 64-bit count of TICKS OF THAT CLOCK
    # (as produced by TrailerClock: evenly spaced media time, anchored to
    # wall-clock). Protect reads all 64 bits, as a real camera sends them; cut
    # to 32, video stepped back every 13.3 h and Protect dropped the stream.
    # The old fixed ts*100000 made Protect's ms derive audio wall-clocks running
    # 9x fast and video 1.11x fast; once the drift crossed its 1000 ms
    # threshold it dropped frames (InNetLiveFLVStream::FeedData FAILED),
    # starving live view and the recorder.
    # Protect's RTSPS output counts AAC ticks as samples, so AAC on any other
    # clock than its sample rate comes out mistimed: a 16 kHz track on 11025 was
    # stamped 44 ms per 64 ms frame.
    write(make_ui8(0))
    write(clock_rate.to_bytes(3, "big") + bytes(4))
    write(struct.pack(">Q", int(ts * clock_rate)))


def main(args):
    source = sys.stdin.buffer

    header = read_bytes(source, 3)

    if header != b"FLV":
        print("Not a valid FLV file")
        return
    write(header)

    # Skip rest of FLV header
    write(read_bytes(source, 1))
    read_bytes(source, 1)
    # Write custom bitmask for FLV type
    write(make_ui8(7))
    write(read_bytes(source, 4))

    # Tag 0 previous size
    write(read_bytes(source, 4))

    # Elapsed time comes from the monotonic clock, so that a step of the host's
    # wall-clock moves only the marker's mapping, never the frame times.
    start = time.monotonic()
    clock = TrailerClock()
    audio = AudioOrder()
    aac_time = AacTime()
    audio_rate = None
    rate_reported = False
    media_ms = None
    # Latest video trailer time; each is at least MIN_VIDEO_STEP after the one
    # before, and Protect drops the connection on any step back. (The AAC and
    # Opus sequence is kept by AudioOrder.)
    video_ts = -MIN_VIDEO_STEP
    # Latest media time of each track, and since when video has been left behind.
    latest = {}
    stuck_since = None
    # Media timestamp (ms) of the tag the last onClockSync went out with.
    last_sync = None
    while True:
        # Packet structure from Wikipedia:
        #
        # Size of previous packet	uint32_be	0	For first packet set to NULL
        #
        # Packet Type	uint8	18	For first packet set to AMF Metadata
        # Payload Size	uint24_be	varies	Size of packet data only
        # Timestamp Lower	uint24_be	0	For first packet set to NULL
        # Timestamp Upper	uint8	0	Extension to create a uint32_be value
        # Stream ID	uint24_be	0	For first stream of same type set to NULL
        #
        # Payload Data	freeform	varies	Data as defined by packet type

        header = read_bytes(source, 12)
        if len(header) != 12:
            write(header)
            return

        # Packet type
        packet_type = header[0]

        # Get payload size to know how many bytes to read
        high, low = struct.unpack(">BH", header[1:4])
        payload_size = (high << 16) + low

        # Get timestamp to inject into clock sync tag
        low_high = header[4:8]
        combined = bytes([low_high[3]]) + low_high[:3]
        timestamp = struct.unpack(">i", combined)[0]
        media_ms = unwrap_ms(timestamp & 0xFFFFFFFF, media_ms)
        # Written with the unwrapped time, so that no track steps back at
        # ffmpeg's wrap.
        header = with_timestamp(header, media_ms)
        timestamp = struct.unpack(">i", (media_ms & 0xFFFFFFFF).to_bytes(4, "big"))[0]

        elapsed = time.monotonic() - start
        wall_start = time.time() - elapsed
        # The 12-byte header read above ends with the payload's first byte, so
        # this reads the rest of the payload and one byte past it.
        rest = read_bytes(source, payload_size)
        if packet_type == OPUS_TAG_TYPE:
            audio.hold(media_ms, header + rest + read_bytes(source, 3))
            continue
        payload = (header[11:] + rest)[:payload_size]
        media_seconds = media_ms / 1000.0
        is_aac = packet_type == AUDIO_TAG_TYPE and payload[:1] != b""
        is_aac = is_aac and payload[0] >> 4 == 10
        if is_aac and payload[1:2] == b"\x00":
            if len(payload) < 4:
                # ffmpeg's placeholder before the real header; it says nothing.
                read_bytes(source, 3)
                continue
            audio_rate = aac_sample_rate(payload) or audio_rate
        elif is_aac and audio_rate:
            media_seconds = aac_time(media_seconds, audio_rate)

        header_tag = is_aac and payload[1:2] == b"\x00"
        if packet_type in (AUDIO_TAG_TYPE, VIDEO_TAG_TYPE) and not header_tag:
            latest[packet_type] = media_seconds
        behind = latest.get(AUDIO_TAG_TYPE, 0.0) - latest.get(VIDEO_TAG_TYPE, 1e12)
        if behind <= STUCK_BEHIND:
            stuck_since = None
        elif stuck_since is None:
            stuck_since = elapsed
        elif elapsed - stuck_since >= STUCK_FOR:
            # The clamped trailer times would hide this from Protect for good.
            write_log("clock_sync: video stopped advancing; ending the stream")
            sys.exit(1)

        # Only frames steer the clock. Script tags and sequence headers are
        # stamped with whatever time the muxer had at hand.
        if last_sync is None or not (header_tag or packet_type == SCRIPT_TAG_TYPE):
            trailer_ts = clock.stamp(media_seconds, elapsed)
        else:
            trailer_ts = clock.project(media_seconds)
            clock.reanchored = False
        if packet_type == AUDIO_TAG_TYPE:
            rate = audio_rate or DEFAULT_AUDIO_RATE
            if not audio_rate and not rate_reported:
                rate_reported = True
                write_log(f"clock_sync: audio sample rate unknown; using {rate}")
            trailer_ts = audio.release(clock, media_ms, trailer_ts, rate)
        else:
            rate = VIDEO_RATE
            if packet_type == VIDEO_TAG_TYPE:
                trailer_ts = video_ts = max(trailer_ts, video_ts + MIN_VIDEO_STEP)
        if last_sync is None:
            last_sync = media_ms
        # Every SYNC_INTERVAL_MS of MEDIA time (arrival is bursty, so counting
        # wall-clock seconds made the marker land on a different frame each
        # time), and at once when the mapping jumps: the timestamps restart
        # or the trailer clock re-anchors after a stall.
        if abs(media_ms - last_sync) >= SYNC_INTERVAL_MS or clock.reanchored:
            last_sync = media_ms
            # Insert a custom packet every so often for time synchronization
            data = FLVObject()
            # streamClock must use the same TrailerClock timeline as the
            # 16-byte inter-tag trailers (not the raw FLV tag timestamp):
            # Protect derives each frame's wall-clock from
            # wallClock + (trailer_ms - streamClock), so any offset between
            # raw media time and trailer_ts (e.g. a startup GOP burst from
            # MediaMTX) shifts video in time relative to EventSmartDetect.
            data["streamClock"] = int(round(trailer_ts * 1000))
            data["streamClockBase"] = 0
            # The wall-clock of THIS tag on the trailer timeline, not the
            # moment it arrived: with arrival time, a marker inside a burst
            # disagreed with the trailers by up to the length of the burst.
            data["wallClock"] = (wall_start + trailer_ts) * 1000
            packet_to_inject = create_script_tag("onClockSync", data, timestamp)
            write(packet_to_inject)

            write_timestamp_trailer(VIDEO_RATE, trailer_ts)

            # Write mpma tag
            # {'cs': {'cur': 1500000.0,
            #         'max': 1500000.0,
            #         'min': 32000.0},
            #  'm': {'cur': 750000.0,
            #        'max': 1500000.0,
            #        'min': 750000.0},
            #  'r': 0.0,
            #  'sp': {'cur': 1500000.0,
            #         'max': 1500000.0,
            #         'min': 150000.0},
            #  't': 750000.0}

            data = FLVObject()
            data["cs"] = FLVObject()
            data["cs"]["cur"] = 1500000
            data["cs"]["max"] = 1500000
            data["cs"]["min"] = 1500000

            data["m"] = FLVObject()
            data["m"]["cur"] = 1500000
            data["m"]["max"] = 1500000
            data["m"]["min"] = 1500000
            data["r"] = 0

            data["sp"] = FLVObject()
            data["sp"]["cur"] = 1500000
            data["sp"]["max"] = 1500000
            data["sp"]["min"] = 1500000
            data["t"] = 75000.0
            packet_to_inject = create_script_tag("onMpma", data, 0)

            write(packet_to_inject)
            write_timestamp_trailer(VIDEO_RATE, trailer_ts)

        # Write the original packet
        write(header)
        write(rest)

        # Write previous packet size
        write(read_bytes(source, 3))
        write_timestamp_trailer(rate, trailer_ts)


def parse_args():
    parser = argparse.ArgumentParser(description="Modify Protect FLV stream")
    parser.add_argument(
        "--write-timestamps",
        action="store_true",
        help="Indicates we should write timestamp in between packets",
    )
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
