"""Opt-in Opus audio: the flag, the pipeline command and the advertisement."""

import argparse
import asyncio
import logging
import os
import shlex
import socket
import stat
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from unifi.cams import base
from unifi.cams.rtsp import RTSPCam

NVR = ("192.0.2.1", 7550)
SOURCES = ("rtsp://127.0.0.1:8554/main", "rtsp://127.0.0.1:8554/sub")
FFMPEG_ARGS = "-c:v copy -ar 16000 -ac 1 -c:a aac -b:a 32k"
RESYNC = "aresample=async=100:min_hard_comp=1.0"

# The two shapes the native units run: every channel HEVC, every channel H.264.
CAMERAS = {
    "hevc": ["--hi-codec", "h265", "--lo-codec", "h265"],
    "h264": ["--hi-codec", "h264", "--lo-codec", "h264"],
}
STREAMS = ["video1", "video2", "video3"]


REAL_LIBOPUS_AVAILABLE = base.libopus_available


@pytest.fixture(autouse=True)
def libopus_present():
    with patch("unifi.cams.base.libopus_available", return_value=True):
        yield


def make_cam(*options):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = parser.parse_args(
        ["--source", *SOURCES, "--ffmpeg-args", FFMPEG_ARGS, *options]
    )
    cam.args.rtsp_transport = "tcp"
    cam.logger = logging.getLogger("test")
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = True
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.stream_fps = (20, 10)
    return cam


async def built_command(cam, stream):
    """The shell pipeline start_video_stream would run for this channel."""

    async def source(_index):
        return SOURCES[0]

    with (
        patch.object(cam, "get_stream_source", source),
        patch.object(cam, "get_base_ffmpeg_args", lambda _index="": "BASE"),
        patch("unifi.cams.base.subprocess.Popen") as popen,
    ):
        await cam.start_video_stream(stream, "NAME", NVR)
    return popen.call_args.args[0]


def todays_command(camera):
    hevc = f"{sys.executable} -m unifi.hevc_flv | " if camera == "hevc" else ""
    return (
        "ffmpeg -nostdin -loglevel error -y BASE -rtsp_transport tcp"
        f" -i {SOURCES[0]} {FFMPEG_ARGS} -af {RESYNC}"
        f" -metadata streamName=NAME -f flv - | {hevc}{sys.executable} -m"
        " unifi.clock_sync --write-timestamps | nc 192.0.2.1 7550"
    )


@pytest.mark.parametrize("camera", CAMERAS)
@pytest.mark.parametrize("stream", STREAMS)
async def test_without_the_flag_the_command_is_unchanged(camera, stream):
    cam = make_cam(*CAMERAS[camera])

    assert await built_command(cam, stream) == todays_command(camera)


@pytest.mark.parametrize("camera", CAMERAS)
async def test_without_the_flag_only_aac_is_advertised(camera):
    flags = await make_cam(*CAMERAS[camera]).get_feature_flags()

    assert flags["audioCodecs"] == ["aac"]


# --- with the flag ---------------------------------------------------------

TIMING = "-output_ts_offset 1 -avoid_negative_ts disabled"


def opus_command(camera):
    hevc = f"{sys.executable} -m unifi.hevc_flv | " if camera == "hevc" else ""
    return (
        f"{sys.executable} -m unifi.opus_mux -- "
        "ffmpeg -nostdin -loglevel error -y BASE -rtsp_transport tcp"
        f" -i {SOURCES[0]} {FFMPEG_ARGS} -af {RESYNC}"
        f" -metadata streamName=NAME {TIMING} -f flv - __OPUS_ARGS__"
        f" -map '0:a:0?' -vn -sn -dn -af {RESYNC}"
        " -c:a libopus -ar 16000 -ac 1 -b:a 64k -vbr off -application lowdelay"
        f" -frame_duration 20 {TIMING}"
        " -page_duration 20000 -flush_packets 1 -f ogg __OPUS_OUT__"
        f" | {hevc}{sys.executable} -m"
        " unifi.clock_sync --write-timestamps | nc 192.0.2.1 7550"
    )


@pytest.mark.parametrize("camera", CAMERAS)
@pytest.mark.parametrize("stream", STREAMS)
async def test_the_flag_adds_an_opus_output_to_every_channel(camera, stream):
    cam = make_cam(*CAMERAS[camera], "--opus-audio")

    assert await built_command(cam, stream) == opus_command(camera)


@pytest.mark.parametrize("camera", CAMERAS)
async def test_the_flag_advertises_opus(camera):
    flags = await make_cam(*CAMERAS[camera], "--opus-audio").get_feature_flags()

    assert flags["audioCodecs"] == ["aac", "opus"]


async def assert_behaves_as_without_the_flag(caplog, *options):
    cam = make_cam(*CAMERAS["h264"], *options, "--opus-audio")
    plain = make_cam(*CAMERAS["h264"], *options)

    for stream in STREAMS:
        assert await built_command(cam, stream) == await built_command(plain, stream)
    assert (await cam.get_feature_flags())["audioCodecs"] == ["aac"]
    assert caplog.text.count("--opus-audio ignored") == 1


async def test_no_audio_wins_over_the_flag(caplog):
    await assert_behaves_as_without_the_flag(caplog, "--no-audio")


async def test_an_in_the_ffmpeg_arguments_wins_over_the_flag(caplog):
    await assert_behaves_as_without_the_flag(caplog, "--ffmpeg-args", "-c:v copy -an")


async def test_without_libopus_the_flag_is_ignored(caplog):
    with patch("unifi.cams.base.libopus_available", return_value=False):
        await assert_behaves_as_without_the_flag(caplog)


@pytest.mark.parametrize(
    "extra,expected",
    [
        ("-c:a aac", RESYNC),
        ("-c:a aac -af volume=2", "volume=2"),
        ("-c:a aac -filter:a volume=3", "volume=3"),
    ],
)
def test_live_sound_gets_the_same_filter_as_recorded_sound(extra, expected):
    cam = make_cam("--ffmpeg-args", extra, "--opus-audio")

    argv = shlex.split(cam.get_opus_ffmpeg_args("video1"))

    assert argv[argv.index("-af") + 1] == expected


def test_live_sound_takes_the_same_audio_track():
    cam = make_cam("--ffmpeg-args", "-map 0:v:0 -map 0:a:1 -c:a aac")

    argv = shlex.split(cam.get_opus_ffmpeg_args("video1"))

    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-map"] == ["0:a:1"]


def test_an_in_the_low_stream_arguments_wins_over_the_flag():
    cam = make_cam(
        *CAMERAS["hevc"], "--lo-h265-transcode", "--lo-audio-args=-an", "--opus-audio"
    )

    assert not cam.opus_enabled()


@pytest.mark.parametrize(
    "options,rate",
    [
        (["--ffmpeg-args", FFMPEG_ARGS], 16000),
        (["--ffmpeg-args", "-c:v copy -ar 32000 -c:a aac"], 32000),
        (["--ffmpeg-args", "-c:v copy -c:a copy"], 16000),
    ],
)
def test_the_announced_sample_rate_is_the_one_sent(options, rate):
    assert make_cam(*options).audio_sample_rate() == rate


@pytest.mark.parametrize(
    "listed,found", [(b" A....D libopus  Opus", True), (b" A....D aac  AAC", False)]
)
def test_libopus_is_looked_up_in_ffmpeg(listed, found):
    with patch("unifi.cams.base.subprocess.check_output", return_value=listed):
        assert REAL_LIBOPUS_AVAILABLE() is found


@pytest.mark.parametrize(
    "ffmpeg_args,added",
    [("-c:v copy -c:a copy", True), ("-c:v copy -acodec copy", True),
     (FFMPEG_ARGS, False), ("-c:v copy -an", False), ("-c copy", True),
     ("-codec copy", True), ("-c copy -c:a aac", False)],
)  # fmt: skip
async def test_copied_audio_keeps_its_first_packets(ffmpeg_args, added):
    # Without -copyinkf, ffmpeg 7.1 drops every copied AAC packet of these
    # cameras: 0 packets in 6 s against 94.
    cam = make_cam("--ffmpeg-args", ffmpeg_args)

    assert (" -copyinkf:a" in await built_command(cam, "video1")) is added


# --- stopping a running stream ---------------------------------------------


def group_members(pgid):
    listed = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pgid=,stat=,command="],
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    rows = [line.split(None, 2) for line in listed]
    return [r[2] for r in rows if int(r[0]) == pgid and not r[1].startswith("Z")]


async def test_stopping_a_stream_leaves_no_mux_or_ffmpeg(tmp_path, monkeypatch):
    stub = tmp_path / "ffmpeg"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *-h\\ full*) echo timeout ;;\n"
        "  *) exec sleep 60 ;;\n"
        "esac\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    cam = make_cam(*CAMERAS["h264"], "--opus-audio")

    async def source(_index):
        return SOURCES[0]

    cam.get_stream_source = source
    with socket.socket() as nvr:
        nvr.bind(("127.0.0.1", 0))
        nvr.listen()
        await cam.start_video_stream("video1", "NAME", nvr.getsockname())
        handle = cam._ffmpeg_handles["video1"]
        try:
            for _ in range(100):
                running = group_members(handle.pid)
                if any("sleep 60" in c for c in running):
                    break
                await asyncio.sleep(0.05)
            assert any("unifi.opus_mux" in c for c in running)
            assert any("sleep 60" in c for c in running)

            cam.stop_video_stream("video1")

            for _ in range(100):
                if not group_members(handle.pid):
                    break
                await asyncio.sleep(0.05)
            assert group_members(handle.pid) == []
        finally:
            cam.close_streams()
