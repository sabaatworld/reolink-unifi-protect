"""ChangeVideoSettings tolerates scalar fields alongside stream dicts."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from unifi.cams.rtsp import RTSPCam


def _make_cam():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = SimpleNamespace(
        ffmpeg_args="-c:v copy -ar 16000 -c:a aac",
        hi_codec="h264",
        hi_width=2560,
        hi_height=1920,
        hi_fps=20,
        lo_codec="h264",
        lo_width=640,
        lo_height=480,
        lo_fps=15,
        transcode_width=1920,
        transcode_height=1080,
        hw_accel="none",
        lo_h265=False,
    )
    cam.logger = logging.getLogger("test-video-settings")
    cam._streams = {}
    cam._hw_transcoding = Mock(return_value=False)
    cam._lo_h265_transcoding = Mock(return_value=False)
    cam.start_video_stream = AsyncMock()
    cam.stop_video_stream = Mock()
    cam.gen_response = Mock(return_value={"ok": True})
    return cam


async def test_process_video_settings_ignores_scalar_video_fields():
    cam = _make_cam()
    msg = {
        "messageId": 42,
        "payload": {
            "video": {
                "hdrMode": 1,
                "enableHrd": True,
                "videoMode": "default",
                "video1": {
                    "avSerializer": {
                        "destinations": ["tcp://192.0.2.1:7550"],
                        "parameters": {"streamName": "stream_hi"},
                    }
                },
                "video2": {
                    "avSerializer": {
                        "destinations": ["/dev/null"],
                    }
                },
                "video3": {"avSerializer": None},
            }
        },
    }

    res = await cam.process_video_settings(msg)
    assert res == {"ok": True}
    cam.start_video_stream.assert_awaited_once_with(
        "video1", "stream_hi", destination=("192.0.2.1", 7550)
    )
    cam.stop_video_stream.assert_called_once_with("video2")
    assert cam._streams["video1"] == "stream_hi"


async def test_the_reply_announces_the_rate_of_the_audio_sent():
    cam = _make_cam()
    cam.args.ffmpeg_args = "-c:v copy -ar 32000 -c:a aac"

    await cam.process_video_settings({"messageId": 1, "payload": {}})

    audio = cam.gen_response.call_args.args[2]["audio"]
    assert audio["sampleRate"] == 32000
