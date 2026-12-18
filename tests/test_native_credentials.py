"""Native service secrets must not require command-line exposure or enter logs."""

import logging
import os
from types import SimpleNamespace

import pytest
import websockets

from unifi.core import Core
from unifi.main import parse_args


def _argv():
    return [
        "unifi-cam-proxy",
        "--host",
        "192.0.2.1",
        "--cert",
        "/dummy",
        "rtsp",
        "--source",
        "rtsp://127.0.0.1/example",
    ]


def test_native_sensitive_arguments_default_from_environment(monkeypatch):
    monkeypatch.setenv("UNIFI_CAM_PROXY_TOKEN", "dummy-environment-token")
    monkeypatch.setenv("REOLINK_AI_PASSWORD", "dummy-camera-password")
    monkeypatch.setenv("PROTECT_RING_PASSWORD", "dummy-ring-password")
    monkeypatch.setattr("sys.argv", _argv())
    args = parse_args()
    assert args.token == "dummy-environment-token"
    assert args.reolink_ai_password == "dummy-camera-password"
    assert args.protect_ring_password == "dummy-ring-password"
    assert (
        not {"UNIFI_CAM_PROXY_TOKEN", "REOLINK_AI_PASSWORD", "PROTECT_RING_PASSWORD"}
        & os.environ.keys()
    )


def test_explicit_sensitive_cli_values_override_environment(monkeypatch):
    monkeypatch.setenv("UNIFI_CAM_PROXY_TOKEN", "dummy-environment-token")
    monkeypatch.setenv("REOLINK_AI_PASSWORD", "dummy-camera-password")
    monkeypatch.setenv("PROTECT_RING_PASSWORD", "dummy-ring-password")
    args = _argv()
    args[1:1] = ["--token", "dummy-cli-token"]
    args += [
        "--reolink-ai-password",
        "dummy-cli-camera",
        "--protect-ring-password",
        "dummy-cli-ring",
    ]
    monkeypatch.setattr("sys.argv", args)
    parsed = parse_args()
    assert parsed.token == "dummy-cli-token"
    assert parsed.reolink_ai_password == "dummy-cli-camera"
    assert parsed.protect_ring_password == "dummy-cli-ring"


@pytest.mark.asyncio
async def test_core_never_logs_token_or_prefix_on_auth_rejection(monkeypatch, caplog):
    token = "ZXq9-private-dummy-adoption-token"
    core = Core.__new__(Core)
    core.host = "192.0.2.1"
    core.token = token
    core.mac = "020000000003"
    core.args = SimpleNamespace(sysid=None)
    core.logger = logging.getLogger("native-credential-test")
    core.ssl_context = None

    async def reject(*args, **kwargs):
        raise websockets.exceptions.InvalidStatusCode(403, {})

    monkeypatch.setattr(websockets, "connect", reject)
    with (
        caplog.at_level(logging.INFO),
        pytest.raises(websockets.exceptions.InvalidStatusCode),
    ):
        await core.run()
    assert token not in caplog.text
    assert token[:4] not in caplog.text


@pytest.mark.asyncio
async def test_protocol_debug_logs_do_not_dump_credentials(caplog):
    import json
    from unittest.mock import AsyncMock

    from unifi.cams.rtsp import RTSPCam

    cam = RTSPCam.__new__(RTSPCam)
    cam.logger = logging.getLogger("native-protocol-test")
    cam._session = SimpleNamespace(send=AsyncMock())
    message = {
        "functionName": "hello",
        "payload": {
            "authToken": "dummy-private-auth",
            "adoptionCode": "dummy-private-code",
        },
    }
    with caplog.at_level(logging.DEBUG):
        await cam.send(message)
        await cam.process(
            json.dumps(
                {
                    "functionName": "unknown",
                    "responseExpected": False,
                    "payload": {"password": "dummy-incoming-password"},
                }
            ).encode()
        )
    assert "dummy-private-auth" not in caplog.text
    assert "dummy-private-code" not in caplog.text
    assert "dummy-incoming-password" not in caplog.text
    assert json.loads(cam._session.send.call_args.args[0]) == message


@pytest.mark.asyncio
async def test_adoption_log_never_contains_token_prefix(caplog):
    import time
    from unittest.mock import AsyncMock

    from unifi.cams.rtsp import RTSPCam

    cam = RTSPCam.__new__(RTSPCam)
    cam.logger = logging.getLogger("native-adoption-test")
    cam.args = SimpleNamespace(
        token="ZXq9-private-token",
        mac="020000000003",
        host="192.0.2.1",
        fw_version="5.5.51",
        ip="192.0.2.2",
        model="UVC G5 Pro",
        name="Doorbell",
        sysid=None,
    )
    cam._msg_id = 0
    cam._init_time = time.time()
    cam.get_feature_flags = AsyncMock(return_value={})
    cam.send = AsyncMock()
    with caplog.at_level(logging.INFO):
        await cam.init_adoption()
    assert "ZXq9" not in caplog.text
    assert cam.send.call_args.args[0]["payload"]["adoptionCode"] == cam.args.token
