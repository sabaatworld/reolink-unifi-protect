"""Worker-pre-encoded HEVC lo streams need the hevc_flv rewrite too.

The bridge only rewrites lo FLV when it transcodes lo itself
(--lo-h265-transcode). With a worker-side HEVC encode the bridge copies
the lo stream (--lo-codec h265, no lo transcode), and stock-FLV HEVC
tags are undecodable by Protect, so video2/video3 must take the same
rewrite as a transcoded or hi HEVC channel.
"""

import argparse
import logging
import shlex
import struct
import time

import pytest

from unifi import hevc_flv
from unifi.cams.rtsp import RTSPCam


def make_cam(*options):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = parser.parse_args(
        [
            "--source",
            "rtsp://192.0.2.10/sub",
            "--hi-codec",
            "h265",
            "--lo-codec",
            "h265",
            *options,
        ]
    )
    cam.logger = logging.getLogger("test")
    cam._ffmpeg_handles = {}
    cam._stream_meta = {}
    cam._streams = {}
    cam._needs_flv_timestamps = False
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.stream_fps = (20, 15)
    return cam


def test_worker_encoded_hevc_lo_emits_h265():
    cam = make_cam()
    assert cam.args.lo_codec == "h265"
    assert not cam.args.lo_h265_transcode
    assert cam._emits_h265("video2") is True
    assert cam._emits_h265("video3") is True


def test_h264_lo_does_not_emit_h265():
    cam = make_cam()
    cam.args.lo_codec = "h264"
    assert cam._emits_h265("video2") is False
    assert cam._emits_h265("video3") is False


@pytest.mark.parametrize("stream", ["video2", "video3"])
async def test_worker_encoded_hevc_lo_spawn_uses_hevc_flv(stream, monkeypatch):
    cam = make_cam()
    commands = []

    class Process:
        def __init__(self, command, **kwargs):
            commands.append(command)

    async def source(_):
        return "rtsp://192.0.2.10/input"

    cam.get_stream_source = source
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    monkeypatch.setattr("unifi.cams.base.subprocess.Popen", Process)
    await cam.start_video_stream(stream, "test", ("127.0.0.1", 7550))
    assert "unifi.hevc_flv" in shlex.split(commands[0])


async def test_feature_flags_advertise_h265_for_worker_encoded_lo():
    cam = make_cam()
    cam.args.hi_codec = "h264"
    assert cam._emits_h265("video1") is False
    flags = await cam.get_feature_flags()
    assert "h265" in flags["videoCodecs"]


@pytest.mark.parametrize("rate", [16000.0, 32000.0])
def test_metadata_announces_the_sample_rate_of_the_source(rate):
    # ffmpeg's own onMetaData says what it encodes; a fixed 32000 did not.
    source = (
        b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x02"
        b"\x00\x0faudiosamplerate\x00"
        + struct.pack(">d", rate)
        + b"\x00\x0astreamName\x02\x00\x04NAME\x00\x00\x09"
    )

    out = hevc_flv.replace_metadata(source)

    at = out.index(b"audioFrequency") + len(b"audioFrequency")
    assert out[at] == 0
    assert struct.unpack(">d", out[at + 1 : at + 9])[0] == rate


def test_the_bridge_does_not_let_ffmpeg_correct_timestamp_overflows(monkeypatch):
    # Seen live: one stream's video froze at 2^32 / 90000 - 60 seconds.
    # The args probe ffmpeg for its timeout option; the CI runner has none.
    monkeypatch.setattr("unifi.cams.base.subprocess.check_output", lambda _: b"")
    args = make_cam().get_base_ffmpeg_args("video1")

    assert "-correct_ts_overflow 0" in args
