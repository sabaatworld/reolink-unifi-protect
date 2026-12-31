"""Tests for universal upstream camera health probes (unifi/health.py)."""

import asyncio
import base64
import hashlib

import pytest

from unifi.health import probe_any_source, probe_stream_source


async def _start_rtsp_server(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _read_rtsp_request(
    reader: asyncio.StreamReader,
) -> tuple[str, dict[str, str]]:
    data = await reader.readuntil(b"\r\n\r\n")
    lines = data.decode("latin-1").split("\r\n")
    req_line = lines[0]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return req_line, headers


async def test_rtsp_describe_200_returns_true():
    seen = {}

    async def handle(reader, writer):
        try:
            req_line, headers = await _read_rtsp_request(reader)
            seen["req_line"] = req_line
            seen["headers"] = headers
            writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        url = f"rtsp://user:secret@127.0.0.1:{port}/e1_main"
        assert await probe_stream_source(url, timeout=2.0) is True
        assert seen["req_line"] == f"DESCRIBE rtsp://127.0.0.1:{port}/e1_main RTSP/1.0"
        assert "secret" not in seen["req_line"]
    finally:
        server.close()
        await server.wait_closed()


async def test_rtsp_describe_404_returns_false():
    async def handle(reader, writer):
        try:
            await _read_rtsp_request(reader)
            writer.write(b"RTSP/1.0 404 Not Found\r\nCSeq: 1\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        assert (
            await probe_stream_source(f"rtsp://127.0.0.1:{port}/e1_main", timeout=2.0)
            is False
        )
    finally:
        server.close()
        await server.wait_closed()


async def test_rtsp_describe_401_without_creds_returns_true():
    async def handle(reader, writer):
        try:
            await _read_rtsp_request(reader)
            writer.write(
                b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest realm="cam", nonce="n1"\r\n\r\n'
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        assert (
            await probe_stream_source(f"rtsp://127.0.0.1:{port}/main", timeout=2.0)
            is True
        )
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    "second_status,expected",
    [(b"200 OK", True), (b"404 Not Found", False)],
)
async def test_rtsp_describe_401_digest_auth_retries_and_checks_status(
    second_status, expected
):
    realm = "reolink"
    nonce = "abc123"
    seen_auth = []

    async def handle(reader, writer):
        try:
            req1, _ = await _read_rtsp_request(reader)
            uri = req1.split(" ")[1]
            writer.write(
                f'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest realm="{realm}", nonce="{nonce}"\r\n\r\n'.encode()
            )
            await writer.drain()

            req2, headers2 = await _read_rtsp_request(reader)
            seen_auth.append(headers2.get("authorization", ""))
            ha1 = hashlib.md5(f"admin:{realm}:s3cr3t".encode()).hexdigest()
            ha2 = hashlib.md5(f"DESCRIBE:{uri}".encode()).hexdigest()
            expected_resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
            assert f'response="{expected_resp}"' in headers2.get("authorization", "")
            writer.write(b"RTSP/1.0 " + second_status + b"\r\nCSeq: 2\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        url = f"rtsp://admin:s3cr3t@127.0.0.1:{port}/h264Preview_01_main"
        assert await probe_stream_source(url, timeout=2.0) is expected
        assert seen_auth and seen_auth[0].startswith("Digest ")
    finally:
        server.close()
        await server.wait_closed()


async def test_rtsp_describe_401_basic_auth_retries():
    async def handle(reader, writer):
        try:
            await _read_rtsp_request(reader)
            writer.write(
                b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Basic realm="cam"\r\n\r\n'
            )
            await writer.drain()
            _, headers2 = await _read_rtsp_request(reader)
            expected_token = base64.b64encode(b"admin:pw").decode("ascii")
            assert headers2.get("authorization") == f"Basic {expected_token}"
            writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 2\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        url = f"rtsp://admin:pw@127.0.0.1:{port}/main"
        assert await probe_stream_source(url, timeout=2.0) is True
    finally:
        server.close()
        await server.wait_closed()


async def test_rtsp_connection_refused_returns_false():
    server, port = await _start_rtsp_server(lambda r, w: None)
    server.close()
    await server.wait_closed()
    assert (
        await probe_stream_source(f"rtsp://127.0.0.1:{port}/main", timeout=0.5) is False
    )


async def test_rtsp_timeout_returns_false():
    async def stall(reader, writer):
        try:
            # Wait until client disconnects instead of sleeping past teardown.
            while await reader.read(1024):
                pass
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()

    server, port = await _start_rtsp_server(stall)
    try:
        assert (
            await probe_stream_source(f"rtsp://127.0.0.1:{port}/main", timeout=0.1)
            is False
        )
    finally:
        server.close()
        await server.wait_closed()


async def test_non_network_source_returns_true():
    assert await probe_stream_source("/dev/video0", timeout=0.5) is True
    assert await probe_stream_source("", timeout=0.5) is True


async def test_probe_any_source_short_circuits_and_deduplicates():
    hits = []

    async def handle_ok(reader, writer):
        try:
            req, _ = await _read_rtsp_request(reader)
            hits.append(req)
            writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def handle_404(reader, writer):
        try:
            req, _ = await _read_rtsp_request(reader)
            hits.append(req)
            writer.write(b"RTSP/1.0 404 Not Found\r\nCSeq: 1\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    s_ok, p_ok = await _start_rtsp_server(handle_ok)
    s_404, p_404 = await _start_rtsp_server(handle_404)
    try:
        live = f"rtsp://127.0.0.1:{p_ok}/main"
        dead = f"rtsp://127.0.0.1:{p_404}/sub"

        # Healthy first -> short-circuits without probing second
        hits.clear()
        assert await probe_any_source([live, dead], timeout=2.0) is True
        assert len(hits) == 1

        # Dead first, healthy second -> falls through and returns True
        hits.clear()
        assert await probe_any_source([dead, live], timeout=2.0) is True
        assert len(hits) == 2

        # Duplicate dead URLs -> deduplicated to 1 probe
        hits.clear()
        assert await probe_any_source([dead, dead], timeout=2.0) is False
        assert len(hits) == 1
    finally:
        s_ok.close()
        s_404.close()
        await s_ok.wait_closed()
        await s_404.wait_closed()


async def test_rtsp_digest_qop_auth_opaque_and_401_body_and_multi_www_auth():
    realm = "cam"
    nonce = "n99"
    opaque = "op42"
    seen_auth = []

    async def handle(reader, writer):
        try:
            req1, _ = await _read_rtsp_request(reader)
            uri = req1.split(" ")[1]
            body = b"Unauthorized\r\n"
            # Advertise Basic first and Digest second, plus a body on 401.
            writer.write(
                (
                    f"RTSP/1.0 401 Unauthorized\r\n"
                    f"CSeq: 1\r\n"
                    f'WWW-Authenticate: Basic realm="{realm}"\r\n'
                    f'WWW-Authenticate: Digest realm="{realm}", nonce="{nonce}", qop="auth", opaque="{opaque}"\r\n'
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode()
                + body
            )
            await writer.drain()

            _, headers2 = await _read_rtsp_request(reader)
            auth = headers2.get("authorization", "")
            seen_auth.append(auth)
            ha1 = hashlib.md5(f"u@1:{realm}:p:w".encode()).hexdigest()
            ha2 = hashlib.md5(f"DESCRIBE:{uri}".encode()).hexdigest()
            expected = hashlib.md5(
                f"{ha1}:{nonce}:00000001:0a4f113b:auth:{ha2}".encode()
            ).hexdigest()
            assert auth.startswith("Digest ")
            assert f'response="{expected}"' in auth
            assert f'opaque="{opaque}"' in auth
            writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 2\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        # Percent-encoded username ("u@1") and password ("p:w").
        url = f"rtsp://u%401:p%3Aw@127.0.0.1:{port}/main"
        assert await probe_stream_source(url, timeout=2.0) is True
        assert seen_auth
    finally:
        server.close()
        await server.wait_closed()


async def test_rtsp_401_socket_close_retries_on_new_connection():
    conns = {"n": 0}

    async def handle(reader, writer):
        conns["n"] += 1
        try:
            _, headers = await _read_rtsp_request(reader)
            if "authorization" not in headers:
                writer.write(
                    b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Basic realm="cam"\r\n\r\n'
                )
                await writer.drain()
                # Close socket immediately after 401.
                return
            writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 2\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        assert (
            await probe_stream_source(
                f"rtsp://admin:pw@127.0.0.1:{port}/main", timeout=2.0
            )
            is True
        )
        assert conns["n"] == 2
    finally:
        server.close()
        await server.wait_closed()


async def test_http_tcp_probe():
    async def handle(reader, writer):
        writer.close()
        await writer.wait_closed()

    server, port = await _start_rtsp_server(handle)
    try:
        assert await probe_stream_source(f"http://127.0.0.1:{port}/stream", 2.0) is True
    finally:
        server.close()
        await server.wait_closed()
    assert await probe_stream_source(f"http://127.0.0.1:{port}/stream", 0.5) is False
