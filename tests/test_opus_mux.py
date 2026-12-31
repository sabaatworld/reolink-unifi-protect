"""unifi.opus_mux: an Ogg Opus track added to ffmpeg's FLV as tag type 10."""

import argparse
import io
import logging
import shlex
import shutil
import subprocess
import sys
import textwrap
import time

import pytest

from unifi import opus_mux
from unifi.cams.base import UnifiCamBase
from unifi.cams.rtsp import RTSPCam
from unifi.opus_mux import (
    OPUS_ARGS_MARKER,
    OPUS_OUT_TOKEN,
    OPUS_SETUP,
    Merger,
    flv_tag,
    parse_ogg_opus,
)

FLV_HEADER = b"FLV\x01\x05" + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")
# TOC 0xB8: CELT wideband, one 20 ms frame (960 samples at 48 kHz).
PACKET_A = b"\xb8" + b"a" * 159
PACKET_B = b"\xb8" + b"b" * 159


def ogg_page(granule, packets):
    lacing, data = [], b""
    for packet in packets:
        lacing += [255] * (len(packet) // 255) + [len(packet) % 255]
        data += packet
    return (
        b"OggS\0\0"
        + granule.to_bytes(8, "little", signed=True)
        + bytes(12)
        + bytes([len(lacing)])
        + bytes(lacing)
        + data
    )


HEADERS = ogg_page(0, [b"OpusHead" + bytes(11)]) + ogg_page(0, [b"OpusTags" + bytes(8)])


def read_tags(data):
    """(type, timestamp_ms, body) for every tag after the FLV header."""
    pos, tags = len(FLV_HEADER), []
    while pos < len(data):
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        stamp = int.from_bytes(data[pos + 4 : pos + 7], "big") | data[pos + 7] << 24
        tags.append((data[pos], stamp, data[pos + 11 : pos + 11 + size]))
        pos += 11 + size + 4
    assert pos == len(data)
    return tags


# --- parser ----------------------------------------------------------------


def test_parser_skips_headers_and_times_packets():
    stream = io.BytesIO(
        HEADERS + ogg_page(4032, [PACKET_A]) + ogg_page(4992, [PACKET_B])
    )

    assert list(parse_ogg_opus(stream)) == [(64, PACKET_A), (84, PACKET_B)]


def test_parser_joins_long_packets_and_times_two_per_page():
    long_packet = b"\xb8" + b"c" * 600
    stream = io.BytesIO(HEADERS + ogg_page(4992, [long_packet, PACKET_B]))

    assert list(parse_ogg_opus(stream)) == [(64, long_packet), (84, PACKET_B)]


@pytest.mark.parametrize(
    "data", [ogg_page(0, [b"\x80theora"]), b"not an ogg stream at all, not even close"]
)
def test_parser_rejects_anything_but_opus(data):
    with pytest.raises(ValueError):
        list(parse_ogg_opus(io.BytesIO(data)))


# --- merger ----------------------------------------------------------------

VIDEO = flv_tag(9, 1000, b"\x17\x01" + b"v" * 30)
AUDIO = flv_tag(8, 936, b"\xaf\x01" + b"a" * 30)


def merged(*actions, **options):
    sink = io.BytesIO()
    merger = Merger(sink, **options)
    for action in actions:
        action(merger)
    return sink.getvalue()


def header(merger):
    merger.write_flv(FLV_HEADER)


def flv(tag):
    return lambda merger: merger.write_flv(tag)


def opus(stamp, packet=PACKET_A):
    return lambda merger: merger.write_opus(stamp, packet)


def test_setup_tag_precedes_the_first_packet_once():
    out = merged(header, flv(VIDEO), opus(1000), opus(1020, PACKET_B))

    assert read_tags(out)[1:] == [
        (10, 1000, OPUS_SETUP),
        (10, 1000, PACKET_A),
        (10, 1020, PACKET_B),
    ]


def test_opus_waits_for_the_header_and_first_flv_tag():
    out = merged(opus(1000), header, opus(1020, PACKET_B), flv(VIDEO), flv(AUDIO))

    assert out.startswith(FLV_HEADER + VIDEO)
    assert [body for kind, _, body in read_tags(out) if kind == 10] == [
        OPUS_SETUP,
        PACKET_A,
        PACKET_B,
    ]


def test_pending_opus_is_bounded_to_the_newest(caplog):
    early = [opus(20 * i) for i in range(700)]

    with caplog.at_level(logging.WARNING):
        out = merged(*early, header, flv(VIDEO))

    stamps = [t for kind, t, body in read_tags(out) if body == PACKET_A]
    assert stamps == [20 * i for i in range(200, 700)]
    assert caplog.text.count("Opus packets dropped") == 1


# --- AAC waits for the Opus packets of its time ----------------------------


def video(at):
    return flv(flv_tag(9, at, b"\x17\x01" + b"v" * 30))


def aac(at):
    return flv(flv_tag(8, at, b"\xaf\x01" + b"a" * 30))


def audio_order(out):
    return [
        (kind, at)
        for kind, at, body in read_tags(out)
        if kind != 9 and body != OPUS_SETUP
    ]


def test_an_aac_frame_waits_for_opus_to_reach_it():
    out = merged(header, video(1000), opus(1000), aac(1064), opus(1020), opus(1040),
                 video(1070), opus(1060), opus(1080))  # fmt: skip

    assert audio_order(out) == [(10, 1000), (10, 1020), (10, 1040), (10, 1060),
                                (8, 1064), (10, 1080)]  # fmt: skip


def test_video_and_the_aac_header_do_not_wait():
    config = flv_tag(8, 0, b"\xaf\x00\x14\x08")
    out = merged(header, flv(config), video(1000), aac(1064), video(1033))

    assert [(k, t) for k, t, _ in read_tags(out)] == [(8, 0), (9, 1000), (9, 1033)]


def test_aac_stops_waiting_when_opus_stalls():
    out = merged(header, video(1000), aac(1000), video(1200), video(1301))

    assert audio_order(out) == [(8, 1000)]


def test_aac_stops_waiting_when_the_opus_track_ends():
    def ended(merger):
        merger.opus_ended()

    out = merged(header, video(1000), aac(1000), ended, aac(1064))

    assert audio_order(out) == [(8, 1000), (8, 1064)]


def test_waiting_aac_is_written_when_the_stream_closes():
    out = merged(header, video(1000), aac(1000), lambda merger: merger.close())

    assert audio_order(out) == [(8, 1000)]


def test_aac_still_waits_after_ffmpegs_timestamp_wrap():
    end = 2**31
    out = merged(header, video(end - 100), opus(end - 100), video(10),
                 aac(10), opus(end + 30))  # fmt: skip

    assert audio_order(out) == [(10, end - 100), (10, end + 30), (8, 10)]


def test_a_cut_off_last_tag_does_not_overtake_waiting_aac():
    waiting = flv_tag(8, 1000, b"\xaf\x01" + b"a" * 30)
    cut = VIDEO[:20]
    sink = io.BytesIO()

    opus_mux._copy_flv(io.BytesIO(FLV_HEADER + VIDEO + waiting + cut), Merger(sink))

    assert sink.getvalue() == FLV_HEADER + VIDEO + waiting + cut


def test_without_an_opus_output_nothing_waits():
    out = merged(header, video(1000), aac(1064), expect_opus=False)

    assert audio_order(out) == [(8, 1064)]


def test_opus_timestamps_never_go_backwards():
    out = merged(header, flv(VIDEO), opus(1040), opus(1010, PACKET_B))

    assert [t for kind, t, _ in read_tags(out) if kind == 10] == [1040, 1040, 1040]


def test_flv_bytes_pass_through_unchanged():
    out = merged(header, flv(VIDEO), flv(AUDIO), expect_opus=False)

    assert out == FLV_HEADER + VIDEO + AUDIO


def test_every_write_is_completed_and_flushed():
    class Trickle(io.BytesIO):
        flushes = 0

        def write(self, data):
            return super().write(bytes(data[:7]))

        def flush(self):
            self.flushes += 1

    sink = Trickle()
    merger = Merger(sink)
    merger.write_flv(FLV_HEADER)
    merger.write_flv(VIDEO)

    assert sink.getvalue() == FLV_HEADER + VIDEO
    assert sink.flushes == 2


# --- run(): a fake ffmpeg --------------------------------------------------


def fake_ffmpeg(body):
    """argv for a child that behaves like ffmpeg with two outputs.

    `body` sees `out` (stdout), `ogg` (the Opus pipe, or None when the Opus
    arguments were left out), HEADERS, FLV_HEADER, VIDEO and PACKET.
    """
    script = textwrap.dedent(f"""
        import os, sys, time
        out = sys.stdout.buffer
        ogg = None
        if sys.argv[-1].startswith("pipe:"):
            ogg = os.fdopen(int(sys.argv[-1][5:]), "wb")
        FLV_HEADER, VIDEO = {FLV_HEADER!r}, {VIDEO!r}
        HEADERS, PAGE = {HEADERS!r}, {ogg_page(4032, [PACKET_A])!r}
        """) + textwrap.dedent(body)
    return [sys.executable, "-c", script, "main", OPUS_ARGS_MARKER, OPUS_OUT_TOKEN]


def run(argv, sink=None):
    sink = io.BytesIO() if sink is None else sink
    return opus_mux.run(argv, sink), sink


def test_both_child_outputs_are_merged():
    code, sink = run(fake_ffmpeg("""
            out.write(FLV_HEADER + VIDEO); out.flush()
            ogg.write(HEADERS + PAGE); ogg.close()
        """))

    assert code == 0
    assert read_tags(sink.getvalue()) == [
        (9, 1000, VIDEO[11:-4]),
        (10, 64, OPUS_SETUP),
        (10, 64, PACKET_A),
    ]


def test_broken_opus_pipe_keeps_video_flowing(caplog):
    with caplog.at_level(logging.WARNING):
        code, sink = run(fake_ffmpeg("""
                ogg.write(b"garbage" * 10); ogg.flush()
                ogg.write(b"x" * 5_000_000); ogg.flush()
                out.write(FLV_HEADER + VIDEO * 200); out.flush()
            """))

    assert code == 0
    assert sink.getvalue() == FLV_HEADER + VIDEO * 200
    assert caplog.text.count("Opus track lost") == 1


def test_closed_sink_kills_the_child_instead_of_hanging():
    class Closed(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError()

    started = time.monotonic()
    code, _ = run(
        fake_ffmpeg("""
            out.write(FLV_HEADER + VIDEO); out.flush()
            time.sleep(60)
        """),
        Closed(),
    )

    assert code != 0
    assert time.monotonic() - started < 5


def test_child_exit_code_is_returned():
    code, _ = run(fake_ffmpeg("sys.exit(7)"))

    assert code == 7


def test_a_broken_opus_track_restarts_the_stream(caplog):
    # A camera that advertises Opus must not run on without it.
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        code, _ = run(fake_ffmpeg("""
                out.write(FLV_HEADER + VIDEO); out.flush()
                ogg.write(HEADERS + PAGE); ogg.flush()
                time.sleep(0.3)
                ogg.write(b"garbage" * 10); ogg.flush()
                time.sleep(60)
            """))

    assert code != 0
    assert time.monotonic() - started < 10
    assert caplog.text.count("Opus track lost; restarting") == 1


def test_no_retry_once_the_stream_has_started():
    code, sink = run(fake_ffmpeg(f"""
            out.write(FLV_HEADER + VIDEO); out.flush()
            sys.stderr.write("{NO_STREAM}\\n"); sys.exit(2)
        """))

    assert code == 2
    assert sink.getvalue() == FLV_HEADER + VIDEO


NO_STREAM = "Output file does not contain any stream"


def test_source_without_audio_is_restarted_without_the_opus_output():
    code, sink = run(fake_ffmpeg(f"""
            if ogg is not None:
                sys.stderr.write("[out#1/ogg] {NO_STREAM}\\n"); sys.exit(234)
            out.write(FLV_HEADER + VIDEO); out.flush()
        """))

    assert code == 0
    assert sink.getvalue() == FLV_HEADER + VIDEO


def test_other_failures_are_not_retried(capfd):
    code, sink = run(fake_ffmpeg("""
            sys.stderr.write("connection refused " + ("with" if ogg else "without"))
            sys.exit(1)
        """))

    assert code == 1
    assert sink.getvalue() == b""
    assert capfd.readouterr().err == "connection refused with"


def test_arguments_are_never_logged(caplog, capfd):
    argv = fake_ffmpeg(f'sys.stderr.write("{NO_STREAM}\\n"); sys.exit(2)')
    argv[3] = "rtsp://user:hunter2@127.0.0.1/stream"

    with caplog.at_level(logging.DEBUG):
        run(argv)

    captured = capfd.readouterr()
    assert "hunter2" not in caplog.text + captured.out + captured.err


def test_module_entry_point_writes_to_stdout():
    argv = fake_ffmpeg("out.write(FLV_HEADER + VIDEO); out.flush()")

    done = subprocess.run(
        [sys.executable, "-m", "unifi.opus_mux", "--", *argv],
        capture_output=True,
        timeout=20,
    )

    assert done.returncode == 0
    assert done.stdout == FLV_HEADER + VIDEO


# --- run(): the real ffmpeg ------------------------------------------------


def _has_encoders():
    if not shutil.which("ffmpeg"):
        return False
    listed = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True
    ).stdout
    return "libopus" in listed and "libx264" in listed


needs_ffmpeg = pytest.mark.skipif(not _has_encoders(), reason="ffmpeg with libopus")

RESYNC = ["-af", UnifiCamBase.AUDIO_RESYNC_FILTER]
TIMING = ["-output_ts_offset", "1", "-avoid_negative_ts", "disabled"]


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *args], check=True)


def av_file(path, video_at=0.0, audio_at=0.0, b_frames=0, seconds=4):
    ffmpeg(
        "-itsoffset", str(video_at), "-f", "lavfi",
        "-i", f"testsrc=d={seconds}:r=20:s=320x240",
        "-itsoffset", str(audio_at), "-f", "lavfi",
        "-i", f"sine=r=16000:d={seconds}",
        "-c:v", "libx264", "-preset", "ultrafast", "-bf", str(b_frames),
        "-c:a", "aac", str(path),
    )  # fmt: skip
    return path


def first_pts_ms(path, stream):
    """Where a stream of the input file really starts, in milliseconds.

    Not always the requested offset: the AAC priming frame sits 64 ms before it,
    and ffmpeg versions differ in whether they keep it.
    """
    listed = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
         "packet=pts_time", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    return float(listed[0].strip(",")) * 1000


def decoded_start_ms(path):
    """Timestamp of the first audio sample the decoder actually hands over."""
    listed = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "frame=pts_time", "-read_intervals", "%+0.2", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    return float(listed[0].strip(",")) * 1000


def opus_output_args(audio_filter):
    """get_opus_ffmpeg_args() as an argv, with `audio_filter` or none."""
    cam = UnifiCamBase.__new__(RTSPCam)
    cam.args = argparse.Namespace(ffmpeg_args="-c:a aac", no_audio=False)
    cam.get_extra_ffmpeg_args = lambda _index="": "-c:a aac"
    argv = shlex.split(cam.get_opus_ffmpeg_args())
    argv = argv[: argv.index("-f")] + ["-f", "ogg", OPUS_OUT_TOKEN]
    at = argv.index("-af")
    argv[at : at + 2] = audio_filter
    return argv


def merged_ffmpeg(source, aac_rate="16000", opus_filter=RESYNC):
    argv = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source)]
    argv += ["-c:v", "copy", "-ar", aac_rate, "-ac", "1", "-c:a", "aac", *RESYNC]
    argv += [*TIMING, "-f", "flv", "-", OPUS_ARGS_MARKER]
    argv += opus_output_args(opus_filter)
    code, sink = run(argv)
    assert code == 0
    return read_tags(sink.getvalue())


def stamps(tags, kind):
    """Timestamps of the media tags of one type, setup tags left out."""
    if kind == 10:
        return [t for k, t, body in tags if k == 10 and body != OPUS_SETUP]
    return [t for k, t, body in tags if k == kind and body[1] == 1]


@needs_ffmpeg
@pytest.mark.parametrize(
    "video_at,audio_at,b_frames,aac_rate",
    [
        (0, 0, 0, "16000"),
        (0, 0.5, 0, "16000"),
        (0.5, 0, 0, "16000"),
        (0, 0.03, 0, "16000"),
        (0, 0, 2, "16000"),
        (0, 0.5, 2, "8000"),
    ],
)
def test_opus_matches_the_video_timeline(
    tmp_path, video_at, audio_at, b_frames, aac_rate
):
    source = av_file(tmp_path / "in.mkv", video_at, audio_at, b_frames)

    tags = merged_ffmpeg(source, aac_rate)

    body, first_video = next(
        (body, t) for k, t, body in tags if k == 9 and body[1] == 1
    )
    video_pts = first_video + int.from_bytes(body[2:5], "big", signed=True)
    opus_pts = stamps(tags, 10)[0]
    # Opus starts where the decoded audio starts, relative to the video.
    expected = decoded_start_ms(source) - first_pts_ms(source, "v:0")
    assert abs((opus_pts - video_pts) - expected) <= 5
    # Nothing wrapped around from a negative time.
    assert max(t for _, t, _ in tags) < 2**30


@needs_ffmpeg
def test_jittery_camera_audio_stays_together(tmp_path):
    clean = av_file(tmp_path / "clean.mkv", seconds=30)
    jittered = tmp_path / "jit.mkv"
    ffmpeg(
        "-i", str(clean), "-c", "copy", "-bsf:a",
        r"setts=ts=PTS+if(eq(mod(N\,5)\,1)\,150\,0)-if(eq(mod(N\,7)\,3)\,40\,0)",
        str(jittered),
    )  # fmt: skip

    tags = merged_ffmpeg(jittered)
    unfiltered = merged_ffmpeg(jittered, opus_filter=[])

    aac, opus = stamps(tags, 8), stamps(tags, 10)
    # How far each track has moved from a perfectly regular one, at the same
    # point of the audio: 20 ms Opus packets against 64 ms AAC frames.
    for packet in range(100, len(opus), 200):
        frame = packet * 20 // 64
        opus_shift = opus[packet] - opus[0] - packet * 20
        aac_shift = aac[frame] - aac[0] - frame * 64
        assert abs(opus_shift - aac_shift) <= 100

    def largest_step(values):
        return max(b - a for a, b in zip(values, values[1:]))

    assert largest_step(opus) < largest_step(stamps(unfiltered, 10))


@needs_ffmpeg
def test_source_without_audio_still_streams(tmp_path):
    source = tmp_path / "silent.mkv"
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc=d=2:r=20:s=320x240",
        "-c:v", "libx264", "-preset", "ultrafast", str(source),
    )  # fmt: skip

    tags = merged_ffmpeg(source)

    assert len(stamps(tags, 9)) == 40
    assert stamps(tags, 10) == []
