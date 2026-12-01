"""Lightweight, serving-engine-agnostic real-time STT and LLM capability router.

Routes ``POST /v1/audio/transcriptions`` and ``POST /v1/chat/completions`` to
explicitly declared OpenAI-compatible upstream endpoints (Parakeet, Faster-Whisper,
Speaches, llama.cpp, vLLM, SGLang, Ollama, OpenAI, or another compatible server).

Routing is direct-only:
- Unknown route or model aliases return HTTP 404.
- Unavailable upstream servers return HTTP 502 / 504 with no hidden fallback.
- For ``POST /v1/audio/transcriptions``, both OpenAI ``multipart/form-data``
  uploads and normalized JSON STT envelopes (``{"audio_b64": "...", "format": "wav",
  "route": "..."}``) are supported. When ``protocol = "openai-multipart"`` (default),
  JSON STT envelopes are transparently converted to OpenAI ``multipart/form-data``
  for standard Whisper/Parakeet/Speaches servers.
- Decision logs record only method, path, route, status, and latency — never
  audio, transcripts, prompts, completions, or secrets.
"""
from __future__ import annotations

import base64
import binascii
import email.parser
import email.policy
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Mapping, Optional

from .auth import AuthFileError, read_private_auth_file, resolve_env_value

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - requires-python >= 3.11
    tomllib = None

CONFIG_NAME = "router.toml"
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_MULTIPART_PARTS = 32
_MAX_PART_HEADER_BYTES = 8192
_MAX_BOUNDARY_LEN = 70
_SOCKET_TIMEOUT_SECONDS = 30
_BODY_DEADLINE_SECONDS = 60
_MAX_CONNECTIONS = 32
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_SAFE_BOUNDARY = re.compile(r"^[A-Za-z0-9'()+_,./:=?-]{1,70}\Z")
_SAFE_CONTENT_TYPE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:;[ \t]*[A-Za-z0-9_.+-]+=(?:[A-Za-z0-9_.+-]+|\"[A-Za-z0-9_.:/+ -]{1,80}\"))*\Z")
_LINE_END = re.compile(rb"\r\n|\r(?!\n)|\n")
_BLANK_LINE = re.compile(rb"(?:\r\n|\r(?!\n)|\n)(?:\r\n|\r(?!\n)|\n)")
_ROUTER_KEYS = frozenset({
    "listen_host", "listen_port", "allow_container_bind",
    "client_token_env", "client_token_file", "allow_unauthenticated_loopback",
    "max_upload_bytes", "timeout_seconds", "default_audio_route",
    "audio_routes", "chat_routes",
})
_ROUTE_KEYS = frozenset({
    "upstream_url", "model", "path", "api_key_env", "api_key_file", "timeout_seconds", "protocol",
})
_AUDIO_PROTOCOLS = frozenset({"openai-multipart", "json"})
_SAFE_FORMATS = frozenset({"wav", "ogg", "opus", "mp3", "m4a", "flac", "webm"})


class RouterConfigError(ValueError):
    """A fail-closed, secret-free router configuration error."""


@dataclass(frozen=True)
class RouteTarget:
    route_id: str
    upstream_url: str
    model: str
    path: str
    api_key: str = field(default="", repr=False)
    timeout_seconds: float = 60.0
    protocol: str = "openai-multipart"


@dataclass(frozen=True)
class RouterConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8000
    client_token: Optional[str] = field(default=None, repr=False)
    max_upload_bytes: int = 16 * 1024 * 1024
    timeout_seconds: float = 60.0
    default_audio_route: Optional[str] = None
    audio_routes: Mapping[str, RouteTarget] = field(default_factory=dict)
    chat_routes: Mapping[str, RouteTarget] = field(default_factory=dict)


def _str(table: Mapping, key: str, default: Optional[str] = None, *, prefix: str = "router") -> Optional[str]:
    value = table.get(key, default)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise RouterConfigError(f"{prefix}.{key} must be a non-empty string")
    return value.strip() if value is not None else None


def _bool(table: Mapping, key: str, default: bool = False, *, prefix: str = "router") -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        raise RouterConfigError(f"{prefix}.{key} must be a boolean")
    return value


def _int(table: Mapping, key: str, default: int, low: int, high: int) -> int:
    value = table.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise RouterConfigError(f"router.{key} must be an integer from {low} through {high}")
    return value


def _seconds(table: Mapping, key: str, default: float, *, prefix: str = "router") -> float:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 600:
        raise RouterConfigError(f"{prefix}.{key} must be from 1 through 600")
    return float(value)


def _http_base(value: Optional[str], name: str) -> str:
    raw = value or ""
    parsed = urllib.parse.urlsplit(raw)
    try:
        port_ok = parsed.port != 0
    except ValueError:
        port_ok = False
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not port_ok
        or any(ord(c) < 0x21 or ord(c) > 0x7e for c in raw)
    ):
        raise RouterConfigError(f"{name} must be an http(s) base URL without credentials")
    return raw.rstrip("/")


def _optional_secret(
    table: Mapping,
    prefix: str,
    env_key: str,
    file_key: str,
    environ: Optional[Mapping[str, str]],
    base_dir: str,
) -> Optional[str]:
    has_env = table.get(env_key) is not None
    has_file = table.get(file_key) is not None
    if has_env and has_file:
        raise RouterConfigError(f"{prefix} cannot set both {env_key} and {file_key}")
    if not has_env and not has_file:
        return None
    if has_env:
        name = _str(table, env_key, prefix=prefix)
        assert name is not None
        value = resolve_env_value(name, env=environ)[0]
        if not value:
            raise RouterConfigError(f"{prefix}.{env_key} names {name}, which is unset or empty")
        return value
    key_file = _str(table, file_key, prefix=prefix)
    assert key_file is not None
    try:
        value = read_private_auth_file(os.path.join(base_dir, key_file), max_bytes=4096).decode("utf-8").strip()
    except (AuthFileError, UnicodeDecodeError):
        value = ""
    if not value:
        raise RouterConfigError(f"{prefix}.{file_key} must be a private, non-empty key file")
    return value


def _parse_routes(
    raw: object,
    *,
    section: str,
    default_path: str,
    default_timeout: float,
    environ: Optional[Mapping[str, str]],
    base_dir: str,
    allow_protocol: bool = False,
) -> dict[str, RouteTarget]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RouterConfigError(f"router.{section} must be a table")
    routes: dict[str, RouteTarget] = {}
    for route_id, spec in raw.items():
        prefix = f"router.{section}.{route_id}"
        if _SLUG.fullmatch(route_id) is None or not isinstance(spec, dict):
            raise RouterConfigError(f"{prefix} needs a valid lowercase id and a table")
        unknown = sorted(set(spec) - _ROUTE_KEYS)
        if unknown:
            raise RouterConfigError(f"unknown {prefix} keys: {', '.join(unknown)}")
        upstream_url = _http_base(_str(spec, "upstream_url", prefix=prefix), f"{prefix}.upstream_url")
        if upstream_url.endswith("/v1"):
            upstream_url = upstream_url[:-3]
        model = _str(spec, "model", route_id, prefix=prefix)
        assert model is not None
        path = _str(spec, "path", default_path, prefix=prefix) or default_path
        if not path.startswith("/"):
            raise RouterConfigError(f"{prefix}.path must start with '/'")
        if not allow_protocol and "protocol" in spec:
            raise RouterConfigError(f"unknown {prefix} keys: protocol")
        protocol = _str(spec, "protocol", "openai-multipart", prefix=prefix) or "openai-multipart"
        if allow_protocol and protocol not in _AUDIO_PROTOCOLS:
            raise RouterConfigError(f"{prefix}.protocol must be one of: {', '.join(sorted(_AUDIO_PROTOCOLS))}")
        api_key = _optional_secret(spec, prefix, "api_key_env", "api_key_file", environ, base_dir) or ""
        routes[route_id] = RouteTarget(
            route_id=route_id,
            upstream_url=upstream_url,
            model=model,
            path=path,
            api_key=api_key,
            timeout_seconds=_seconds(spec, "timeout_seconds", default_timeout, prefix=prefix),
            protocol=protocol if allow_protocol else "json",
        )
    return routes


def load_router_config(path: str, *, env: Optional[Mapping[str, str]] = None) -> RouterConfig:
    """Load ``[router]`` config and resolve secret references fail-closed."""
    try:
        with open(path, "rb") as handle:
            payload = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(payload) > _MAX_CONFIG_BYTES:
            raise RouterConfigError(f"router config exceeds {_MAX_CONFIG_BYTES} bytes: {path}")
        data = tomllib.loads(payload.decode("utf-8"))
    except FileNotFoundError:
        raise RouterConfigError(f"router config not found: {path}") from None
    except OSError as exc:
        raise RouterConfigError(f"cannot read router config {path}: {type(exc).__name__}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RouterConfigError(f"cannot parse router config {path}: {exc}") from None

    table = data.get("router")
    if not isinstance(table, dict):
        raise RouterConfigError(f"router config has no [router] table: {path}")
    unknown = sorted(set(table) - _ROUTER_KEYS)
    if unknown:
        raise RouterConfigError(f"unknown router keys: {', '.join(unknown)}")

    base_dir = os.path.dirname(os.path.abspath(path))
    listen_host = _str(table, "listen_host", "127.0.0.1") or "127.0.0.1"
    allow_container_bind = _bool(table, "allow_container_bind", False)
    try:
        addr = ipaddress.ip_address(listen_host)
        loopback = addr.version == 4 and addr.is_loopback
    except ValueError:
        loopback = False
    if not loopback and not (allow_container_bind and listen_host == "0.0.0.0"):
        raise RouterConfigError(
            "router.listen_host must be an IPv4 loopback address (or 0.0.0.0 with allow_container_bind = true)"
        )

    client_token = _optional_secret(table, "router", "client_token_env", "client_token_file", env, base_dir)
    allow_unauth_loopback = _bool(table, "allow_unauthenticated_loopback", False)
    if client_token is None:
        if not (allow_unauth_loopback and loopback):
            raise RouterConfigError(
                "router requires client_token_env or client_token_file (or allow_unauthenticated_loopback = true on 127.0.0.1)"
            )

    default_timeout = _seconds(table, "timeout_seconds", 60.0)
    audio_routes = _parse_routes(
        table.get("audio_routes"),
        section="audio_routes",
        default_path="/v1/audio/transcriptions",
        default_timeout=default_timeout,
        environ=env,
        base_dir=base_dir,
        allow_protocol=True,
    )
    chat_routes = _parse_routes(
        table.get("chat_routes"),
        section="chat_routes",
        default_path="/v1/chat/completions",
        default_timeout=default_timeout,
        environ=env,
        base_dir=base_dir,
    )
    if not audio_routes and not chat_routes:
        raise RouterConfigError("router must declare at least one route under [router.audio_routes] or [router.chat_routes]")

    default_audio_route = _str(table, "default_audio_route")
    if default_audio_route is not None and default_audio_route not in audio_routes:
        raise RouterConfigError(f"router.default_audio_route '{default_audio_route}' is not in [router.audio_routes]")

    return RouterConfig(
        listen_host=listen_host,
        listen_port=_int(table, "listen_port", 8000, 1, 65535),
        client_token=client_token,
        max_upload_bytes=_int(table, "max_upload_bytes", 16 * 1024 * 1024, 1024, 64 * 1024 * 1024),
        timeout_seconds=default_timeout,
        default_audio_route=default_audio_route,
        audio_routes=audio_routes,
        chat_routes=chat_routes,
    )


def router_config_summary(config: RouterConfig) -> dict:
    """Secret-free summary for ``router validate``."""
    return {
        "ok": True,
        "listen": f"{config.listen_host}:{config.listen_port}",
        "auth": "bearer" if config.client_token else "unauthenticated-loopback",
        "default_audio_route": config.default_audio_route,
        "audio_routes": sorted(config.audio_routes),
        "chat_routes": sorted(config.chat_routes),
    }


def _extract_boundary(content_type: str) -> bytes:
    if "\r" in content_type or "\n" in content_type or len(content_type) > _MAX_PART_HEADER_BYTES:
        raise ValueError("invalid Content-Type header")
    try:
        header = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n"
        )
    except RecursionError:
        raise ValueError("malformed Content-Type header") from None
    if header.get_content_type() != "multipart/form-data":
        raise ValueError("expected multipart/form-data")
    boundary = header.get_param("boundary")
    if not boundary or not isinstance(boundary, str) or len(boundary) > _MAX_BOUNDARY_LEN:
        raise ValueError("missing or oversized multipart boundary")
    if _SAFE_BOUNDARY.fullmatch(boundary) is None:
        raise ValueError("invalid multipart boundary characters")
    return boundary.encode("ascii")


def _parse_multipart_parts(content_type: str, body: bytes) -> tuple[bytes, list[tuple[bytes, Optional[str], bytes]]]:
    """Parse RFC 2046 multipart/form-data into ``(boundary, [(raw_headers, field_name, payload), ...])``."""
    boundary = _extract_boundary(content_type)
    dash = b"--" + boundary
    pos = body.find(dash)
    if pos == -1:
        raise ValueError("missing multipart boundary delimiter")
    if pos > 0 and body[pos - 1:pos] not in (b"\n", b"\r"):
        raise ValueError("malformed multipart preamble")

    parts: list[tuple[bytes, Optional[str], bytes]] = []
    closed = False
    cursor = pos
    while True:
        after_dash = cursor + len(dash)
        if body[after_dash:after_dash + 2] == b"--":
            closed = True
            break
        if len(parts) >= _MAX_MULTIPART_PARTS:
            raise ValueError("too many multipart parts")
        m = _LINE_END.match(body, after_dash)
        if m is None:
            raise ValueError("malformed multipart delimiter line")
        part_start = m.end()
        search = part_start
        next_delim = -1
        line_break_len = 0
        while True:
            idx = body.find(dash, search)
            if idx == -1:
                raise ValueError("unterminated multipart body")
            if idx >= 2 and body[idx - 2:idx] == b"\r\n":
                next_delim = idx - 2
                line_break_len = 2
            elif idx >= 1 and body[idx - 1:idx] in (b"\n", b"\r"):
                next_delim = idx - 1
                line_break_len = 1
            else:
                search = idx + len(dash)
                continue
            after = idx + len(dash)
            if body[after:after + 2] == b"--" or _LINE_END.match(body, after) is not None:
                break
            search = idx + len(dash)

        raw_part = body[part_start:next_delim]
        sep = _BLANK_LINE.search(raw_part, 0, _MAX_PART_HEADER_BYTES + 4)
        if sep is None or sep.start() > _MAX_PART_HEADER_BYTES:
            raise ValueError("malformed multipart part headers")
        raw_headers = raw_part[:sep.start()]
        payload = raw_part[sep.end():]
        try:
            parsed_hdr = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(raw_headers + b"\r\n\r\n")
        except RecursionError:
            raise ValueError("malformed multipart part headers") from None
        field_name = parsed_hdr.get_param("name", header="content-disposition")
        if not isinstance(field_name, str):
            field_name = None
        parts.append((raw_headers, field_name, payload))
        cursor = next_delim + line_break_len
    if not closed:
        raise ValueError("missing closing multipart delimiter")
    return boundary, parts


def _rebuild_multipart_with_model(
    boundary: bytes,
    parts: list[tuple[bytes, Optional[str], bytes]],
    new_model: str,
) -> tuple[str, bytes]:
    """Rewrite or insert the ``model`` form field while preserving all binary part bytes."""
    out = bytearray()
    dash = b"--" + boundary
    model_written = False
    for raw_headers, field_name, payload in parts:
        if field_name == "model":
            if not model_written:
                out.extend(dash + b'\r\nContent-Disposition: form-data; name="model"\r\n\r\n')
                out.extend(new_model.encode("utf-8") + b"\r\n")
                model_written = True
            continue
        out.extend(dash + b"\r\n")
        out.extend(_LINE_END.sub(b"\r\n", raw_headers) + b"\r\n\r\n")
        out.extend(payload + b"\r\n")
    if not model_written:
        out.extend(dash + b'\r\nContent-Disposition: form-data; name="model"\r\n\r\n')
        out.extend(new_model.encode("utf-8") + b"\r\n")
    out.extend(dash + b"--\r\n")
    return f'multipart/form-data; boundary="{boundary.decode("ascii")}"', bytes(out)


def _build_audio_multipart(audio_bytes: bytes, *, model: str, fmt: str = "wav") -> tuple[str, bytes]:
    """Encode raw audio bytes + model field as standard OpenAI ``multipart/form-data``."""
    safe_fmt = fmt.lower() if fmt.lower() in _SAFE_FORMATS else "wav"
    mime = "audio/wav" if safe_fmt == "wav" else f"audio/{safe_fmt}"
    boundary = f"anvilrouter{secrets.token_hex(16)}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="model"\r\n\r\n'
        f"{model}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="audio.{safe_fmt}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


def _sanitize_content_type(raw: Optional[str]) -> str:
    value = (raw or "").strip()
    if value and _SAFE_CONTENT_TYPE.fullmatch(value) is not None:
        return value
    return "application/json"


def _forward_upstream(
    target: RouteTarget,
    body: bytes,
    content_type: str,
    *,
    method: str = "POST",
) -> tuple[int, str, bytes]:
    """Forward a request to one declared upstream without redirects or proxy discovery."""
    parts = urllib.parse.urlsplit(target.upstream_url)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parts.hostname, parts.port, timeout=target.timeout_seconds)
    base_path = parts.path.rstrip("/")
    full_path = base_path + target.path
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "Accept": "application/json",
    }
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"
    try:
        conn.request(method, full_path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("upstream response exceeded limit")
        resp_ct = _sanitize_content_type(resp.getheader("Content-Type"))
        return resp.status, resp_ct, raw
    finally:
        conn.close()


class _BoundedRouterServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler_cls):
        self._connections = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(address, handler_cls)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_router_server(config: RouterConfig) -> _BoundedRouterServer:
    """Create the real-time STT and LLM capability router HTTP server."""
    try:
        bind_addr = ipaddress.ip_address(config.listen_host)
        valid_ipv4 = bind_addr.version == 4
        bind_loopback = valid_ipv4 and bind_addr.is_loopback
    except ValueError:
        valid_ipv4 = bind_loopback = False
    if not valid_ipv4:
        raise RouterConfigError("router.listen_host must be an IPv4 address")
    if config.client_token is None and not bind_loopback:
        raise RouterConfigError("router requires client_token when binding a non-loopback address")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "anvil-realtime-router/1"
        timeout = _SOCKET_TIMEOUT_SECONDS

        def log_message(self, fmt, *args):
            pass

        def _log(self, status: int, started: float, route: str = "", note: str = ""):
            print(
                json.dumps({
                    "ts": _now(),
                    "method": self.command,
                    "path": self.path.split("?", 1)[0],
                    "route": route,
                    "status": status,
                    "ms": round((time.monotonic() - started) * 1000),
                    "note": note,
                }),
                file=sys.stderr,
                flush=True,
            )

        def _send_bytes(self, status: int, data: bytes, content_type: str, started: float, route: str = "", note: str = ""):
            self.send_response(status)
            self.send_header("Content-Type", _sanitize_content_type(content_type))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            self._log(status, started, route=route, note=note)

        def _send_json(self, status: int, payload: dict, started: float, route: str = "", note: str = ""):
            self._send_bytes(status, json.dumps(payload).encode("utf-8"), "application/json", started, route=route, note=note)

        def _authorized(self, started: float) -> bool:
            if config.client_token is None:
                return True
            auth_headers = self.headers.get_all("Authorization") or []
            if len(auth_headers) != 1:
                self.close_connection = True
                self._send_json(401, {"error": "unauthorized"}, started, note="auth refused")
                return False
            scheme, _, token = auth_headers[0].strip().partition(" ")
            token = token.strip()
            if (
                scheme.lower() != "bearer"
                or not token
                or not hmac.compare_digest(token.encode("utf-8"), config.client_token.encode("utf-8"))
            ):
                self.close_connection = True
                self._send_json(401, {"error": "unauthorized"}, started, note="auth refused")
                return False
            return True

        def _read_body(self, max_bytes: int, started: float) -> Optional[bytes]:
            if self.headers.get("Transfer-Encoding") is not None:
                self.close_connection = True
                self._send_json(400, {"error": "Transfer-Encoding is not supported"}, started)
                return None
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) == 0:
                self.close_connection = True
                self._send_json(411, {"error": "Content-Length required"}, started)
                return None
            if len(cl_headers) > 1:
                self.close_connection = True
                self._send_json(400, {"error": "duplicate Content-Length header"}, started)
                return None
            raw_len = cl_headers[0].strip()
            if not raw_len.isascii() or not raw_len.isdigit():
                self.close_connection = True
                self._send_json(400, {"error": "invalid Content-Length"}, started)
                return None
            length = int(raw_len)
            if length <= 0:
                self.close_connection = True
                self._send_json(400, {"error": "empty request body"}, started)
                return None
            if length > max_bytes:
                self.close_connection = True
                self._send_json(413, {"error": "payload too large"}, started)
                return None
            deadline = time.monotonic() + _BODY_DEADLINE_SECONDS
            previous_timeout = self.connection.gettimeout()
            chunks = []
            remaining = length
            try:
                while remaining > 0:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        self.close_connection = True
                        self._send_json(408, {"error": "upload timeout"}, started)
                        return None
                    self.connection.settimeout(min(_SOCKET_TIMEOUT_SECONDS, max(0.001, left)))
                    try:
                        chunk = self.rfile.read1(min(remaining, 65536))
                    except TimeoutError:
                        self.close_connection = True
                        self._send_json(408, {"error": "upload timeout"}, started)
                        return None
                    if not chunk:
                        self.close_connection = True
                        self._send_json(400, {"error": "incomplete body"}, started)
                        return None
                    chunks.append(chunk)
                    remaining -= len(chunk)
            finally:
                try:
                    self.connection.settimeout(previous_timeout)
                except OSError:
                    pass
            return b"".join(chunks)

        def do_GET(self):
            started = time.monotonic()
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self.close_connection = True
                return self._send_json(200, {"ok": True}, started)
            if path == "/v1/models":
                if not self._authorized(started):
                    return None
                models = [
                    {"id": rid, "object": "model", "capability": "stt"}
                    for rid in sorted(config.audio_routes)
                ] + [
                    {"id": rid, "object": "model", "capability": "chat"}
                    for rid in sorted(config.chat_routes)
                ]
                return self._send_json(200, {"object": "list", "data": models}, started)
            self.close_connection = True
            return self._send_json(404, {"error": "not found"}, started)

        def do_POST(self):
            started = time.monotonic()
            path = self.path.split("?", 1)[0]
            if path not in ("/v1/audio/transcriptions", "/v1/chat/completions"):
                self.close_connection = True
                return self._send_json(404, {"error": "not found"}, started)
            if not self._authorized(started):
                return None

            if path == "/v1/audio/transcriptions":
                body = self._read_body(config.max_upload_bytes, started)
                if body is None:
                    return None
                content_type = self.headers.get("Content-Type") or ""
                media_type = content_type.split(";", 1)[0].strip().lower()
                if media_type == "application/json":
                    try:
                        payload = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                        return self._send_json(400, {"error": "expected JSON object"}, started)
                    if not isinstance(payload, dict):
                        return self._send_json(400, {"error": "expected JSON object"}, started)
                    raw_route = payload.get("route")
                    if raw_route is None:
                        raw_route = payload.get("model")
                    if raw_route is not None and not isinstance(raw_route, str):
                        return self._send_json(400, {"error": "route must be a string"}, started)
                    explicit_route = raw_route.strip() if isinstance(raw_route, str) and raw_route.strip() else None
                    route_id = explicit_route or config.default_audio_route
                    route = config.audio_routes.get(route_id or "")
                    if route is None:
                        return self._send_json(404, {"error": f"unknown audio route '{route_id or ''}'"}, started, note="unknown route")
                    if route.protocol == "json":
                        forward_payload = dict(payload)
                        forward_payload["model"] = route.model
                        forward_ct = "application/json"
                        forward_body = json.dumps(forward_payload).encode("utf-8")
                    else:
                        audio_b64 = payload.get("audio_b64")
                        if not isinstance(audio_b64, str) or not audio_b64:
                            return self._send_json(400, {"error": "missing audio_b64 field"}, started)
                        try:
                            audio_bytes = base64.b64decode(audio_b64, validate=True)
                        except (binascii.Error, ValueError):
                            return self._send_json(400, {"error": "invalid base64 audio"}, started)
                        fmt = payload.get("format") if isinstance(payload.get("format"), str) else "wav"
                        forward_ct, forward_body = _build_audio_multipart(audio_bytes, model=route.model, fmt=fmt)
                elif media_type == "multipart/form-data":
                    try:
                        boundary, parts = _parse_multipart_parts(content_type, body)
                    except ValueError as exc:
                        return self._send_json(400, {"error": str(exc)}, started)
                    requested_model = None
                    for _, field_name, payload_bytes in parts:
                        if field_name == "model":
                            requested_model = payload_bytes.decode("utf-8", "replace").strip() or None
                            break
                    route_id = requested_model or config.default_audio_route
                    route = config.audio_routes.get(route_id or "")
                    if route is None:
                        return self._send_json(404, {"error": f"unknown audio route '{route_id or ''}'"}, started, note="unknown route")
                    forward_ct, forward_body = _rebuild_multipart_with_model(boundary, parts, route.model)
                else:
                    return self._send_json(415, {"error": "unsupported media type"}, started)

                try:
                    status, resp_ct, raw = _forward_upstream(route, forward_body, forward_ct)
                except TimeoutError:
                    return self._send_json(504, {"error": "upstream audio timeout"}, started, route=route.route_id, note="timeout")
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    return self._send_json(502, {"error": "upstream audio error"}, started, route=route.route_id, note=type(exc).__name__)
                return self._send_bytes(status, raw, resp_ct, started, route=route.route_id)

            # /v1/chat/completions
            body = self._read_body(2 * 1024 * 1024, started)
            if body is None:
                return None
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                return self._send_json(400, {"error": "expected JSON object"}, started)
            if not isinstance(payload, dict):
                return self._send_json(400, {"error": "expected JSON object"}, started)
            model_alias = payload.get("model")
            if not isinstance(model_alias, str) or not model_alias.strip():
                return self._send_json(400, {"error": "missing model field"}, started)
            route = config.chat_routes.get(model_alias.strip())
            if route is None:
                return self._send_json(404, {"error": f"unknown chat route '{model_alias.strip()}'"}, started, note="unknown route")
            forward_payload = dict(payload)
            forward_payload["model"] = route.model
            forward_body = json.dumps(forward_payload).encode("utf-8")
            try:
                status, resp_ct, raw = _forward_upstream(route, forward_body, "application/json")
            except TimeoutError:
                return self._send_json(504, {"error": "upstream chat timeout"}, started, route=route.route_id, note="timeout")
            except (OSError, http.client.HTTPException, ValueError) as exc:
                return self._send_json(502, {"error": "upstream chat error"}, started, route=route.route_id, note=type(exc).__name__)
            return self._send_bytes(status, raw, resp_ct, started, route=route.route_id)

    return _BoundedRouterServer((config.listen_host, config.listen_port), Handler)


__all__ = [
    "RouteTarget",
    "RouterConfig",
    "RouterConfigError",
    "load_router_config",
    "make_router_server",
    "router_config_summary",
]
