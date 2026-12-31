"""Lightweight upstream camera health probes.

Determines whether an upstream stream source (local RTSP relay or direct
camera) is reachable and serving media without opening Reolink CGI login
sessions or holding RTSP PLAY slots.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import ssl
from typing import Optional, Sequence
from urllib.parse import unquote, urlsplit

_DEFAULT_PORTS = {
    "rtsp": 554,
    "rtsps": 322,
    "http": 80,
    "https": 443,
    "rtmp": 1935,
}

_DIGEST_PARAM_RE = re.compile(r'([a-zA-Z0-9_-]+)=(?:"([^"]*)"|([^,\s]*))')
_MAX_401_BODY_BYTES = 65536


def _clean_rtsp_uri(parsed) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{netloc}{path}{query}"


def _escape_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _build_single_auth_header(
    www_authenticate: str, method: str, uri: str, username: str, password: str
) -> Optional[str]:
    challenge = www_authenticate.strip()
    lower = challenge.lower()
    if lower.startswith("basic"):
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode(
            "ascii"
        )
        return f"Basic {token}"
    if lower.startswith("digest "):
        params: dict[str, str] = {}
        for m in _DIGEST_PARAM_RE.finditer(challenge[7:]):
            key = m.group(1).lower()
            val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
            params[key] = val
        realm = params.get("realm")
        nonce = params.get("nonce")
        if realm is None or nonce is None:
            return None
        ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
        qop_raw = params.get("qop", "")
        qop_opts = [q.strip().lower() for q in qop_raw.split(",") if q.strip()]
        q_user = _escape_quoted(username)
        q_realm = _escape_quoted(realm)
        q_nonce = _escape_quoted(nonce)
        q_uri = _escape_quoted(uri)
        opaque = params.get("opaque")
        opaque_part = (
            f', opaque="{_escape_quoted(opaque)}"' if opaque is not None else ""
        )
        if "auth" in qop_opts:
            nc = "00000001"
            cnonce = "0a4f113b"
            response = hashlib.md5(
                f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode("utf-8")
            ).hexdigest()
            return (
                f'Digest username="{q_user}", realm="{q_realm}", nonce="{q_nonce}", '
                f'uri="{q_uri}", qop=auth, nc={nc}, cnonce="{cnonce}", '
                f'response="{response}"{opaque_part}'
            )
        response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
        return (
            f'Digest username="{q_user}", realm="{q_realm}", nonce="{q_nonce}", '
            f'uri="{q_uri}", response="{response}"{opaque_part}'
        )
    return None


def _select_auth_header(
    challenges: Sequence[str], method: str, uri: str, username: str, password: str
) -> Optional[str]:
    # Prefer Digest over Basic when the server advertises both.
    ordered = sorted(
        challenges,
        key=lambda c: 0 if c.strip().lower().startswith("digest ") else 1,
    )
    for challenge in ordered:
        hdr = _build_single_auth_header(challenge, method, uri, username, password)
        if hdr:
            return hdr
    return None


async def _send_describe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    uri: str,
    cseq: int,
    auth_header: Optional[str] = None,
) -> tuple[int, list[str]]:
    lines = [
        f"DESCRIBE {uri} RTSP/1.0",
        f"CSeq: {cseq}",
        "Accept: application/sdp",
    ]
    if auth_header:
        lines.append(f"Authorization: {auth_header}")
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
    writer.write(payload)
    await writer.drain()

    raw = await reader.readuntil(b"\r\n\r\n")
    text = raw.decode("latin-1", errors="replace")
    resp_lines = text.split("\r\n")
    if not resp_lines:
        return 0, []
    parts = resp_lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].upper().startswith("RTSP/"):
        return 0, []
    try:
        status = int(parts[1])
    except ValueError:
        return 0, []

    www_authenticates: list[str] = []
    content_length = 0
    for line in resp_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            val = v.strip()
            if kl == "www-authenticate":
                www_authenticates.append(val)
            elif kl == "content-length":
                try:
                    content_length = max(0, int(val))
                except ValueError:
                    content_length = 0

    if status == 401 and 0 < content_length <= _MAX_401_BODY_BYTES:
        await reader.readexactly(content_length)

    return status, www_authenticates


async def _close_writer(writer: Optional[asyncio.StreamWriter]) -> None:
    if writer is None:
        return
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
    except Exception:
        pass


async def _probe_rtsp_inner(parsed) -> bool:
    host = parsed.hostname
    if not host:
        return True
    scheme = parsed.scheme.lower()
    port = parsed.port or _DEFAULT_PORTS.get(scheme, 554)
    ssl_ctx = None
    if scheme == "rtsps":
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    clean_uri = _clean_rtsp_uri(parsed)
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else ""

    writer: Optional[asyncio.StreamWriter] = None
    try:
        reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
        status, challenges = await _send_describe(reader, writer, clean_uri, cseq=1)
        if status == 200:
            return True
        if status == 401:
            if username is None:
                return True
            auth_hdr = _select_auth_header(
                challenges, "DESCRIBE", clean_uri, username, password
            )
            if not auth_hdr:
                return False
            try:
                status2, _ = await _send_describe(
                    reader, writer, clean_uri, cseq=2, auth_header=auth_hdr
                )
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                # Some RTSP servers close the TCP socket after 401; retry once on a new socket.
                await _close_writer(writer)
                writer = None
                reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
                status2, _ = await _send_describe(
                    reader, writer, clean_uri, cseq=2, auth_header=auth_hdr
                )
            return status2 == 200
        return False
    finally:
        await _close_writer(writer)


async def _probe_rtsp(parsed, timeout: float) -> bool:
    try:
        return await asyncio.wait_for(_probe_rtsp_inner(parsed), timeout=timeout)
    except (
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        OSError,
        ssl.SSLError,
        UnicodeError,
    ):
        return False


async def _probe_tcp(parsed, timeout: float) -> bool:
    host = parsed.hostname
    if not host:
        return True
    port = parsed.port or _DEFAULT_PORTS.get(parsed.scheme.lower())
    if not port:
        return True
    writer: Optional[asyncio.StreamWriter] = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        return True
    except (asyncio.TimeoutError, OSError):
        return False
    finally:
        await _close_writer(writer)


async def probe_stream_source(url: str, timeout: float = 3.0) -> bool:
    """Return True if a single stream source URL is healthy and reachable."""
    if not url:
        return True
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if not parsed.hostname:
        return True
    if scheme in ("rtsp", "rtsps"):
        return await _probe_rtsp(parsed, timeout=timeout)
    if scheme in ("http", "https", "rtmp"):
        return await _probe_tcp(parsed, timeout=timeout)
    return True


async def probe_any_source(urls: Sequence[str], timeout: float = 3.0) -> bool:
    """Return True if any unique stream source URL in *urls* is healthy.

    Short-circuits on the first healthy URL so normal idle checks send at most
    one probe.
    """
    unique = list(dict.fromkeys(u for u in urls if u))
    if not unique:
        return True
    for url in unique:
        if await probe_stream_source(url, timeout=timeout):
            return True
    return False
