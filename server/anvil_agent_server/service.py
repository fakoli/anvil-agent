"""Anvil Agent: smart-glasses bridge to self-hosted AI agents and MCP HUD control.

A browser or MemoMind One WebView client sends a spoken (Ogg Opus) or typed turn
to ``POST /v1/agent/turn``. The service transcribes speech through the configured
real-time STT router (``POST /v1/audio/transcriptions``), forwards the turn to the
selected agent backend, and returns the reply. It stores no turn data.

Supported backends under ``[agent.backends.<id>]``:
- ``hermes-api``: Hermes API server (``/v1/chat/completions`` + ``X-Hermes-Session-Id``).
- ``openai-chat``: Any OpenAI-compatible ``/v1/chat/completions`` endpoint (including
  the bundled real-time router, Ollama, vLLM, SGLang, llama.cpp, or cloud APIs).
- ``pi-web``: Pi through pi-web's mobile session bridge.

Agents drive the glasses through one MCP tool, ``memomind_glasses``, served at
``POST /mcp`` (op codes: NOTIFY, TP, LS, RC, MR, ASK, STATUS). The client
long-polls ``GET /v1/glasses/events`` while in the foreground; NOTIFY cards persist
in a bounded ring and control ops expire. Microphone ops only ask — the wearer must
press the glasses button before anything records.

Live push-to-talk previews and captions use ``POST /v1/memos/preview``, which
transcribes a rolling audio window and stores nothing.

Trust model: fail-closed Bearer token and/or loopback Tailscale identity header.
Logs carry method, path, status, sizes, timing, and allow decisions only; never
audio, transcripts, replies, questions, answers, tokens, or identity values.
"""
from __future__ import annotations

import collections
import hmac
import http.client
import io
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from typing import Callable, Mapping, Optional

from . import __version__
from .audio import TranscriptionError, _BoundedServer, parse_multipart, transcribe_memo
from .auth import AuthFileError, read_private_auth_file, resolve_env_value

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - requires-python >= 3.11
    tomllib = None

CONFIG_NAME = "agent.toml"
_MAX_CONFIG_BYTES = 256 * 1024
IDENTITY_HEADER = "Tailscale-User-Login"
DEFAULT_ORIGIN_PATTERN = r"(?:http://127\.0\.0\.1:\d{2,5}|memo-plugin://[0-9a-f]{32}\.plugin\.invalid)"
DEFAULT_PORT = 8792
HEALTH_PATH = "/healthz"
MCP_PATH = "/mcp"
AGENTS_PATH = "/v1/agents"
TURN_PATH = "/v1/agent/turn"
HERMES_TURN_PATH = "/v1/hermes/turn"
PREVIEW_PATH = "/v1/memos/preview"
NOTIFY_PATH = "/v1/glasses/notify"
EVENTS_PATH = "/v1/glasses/events"
ANSWER_PATH = "/v1/glasses/answer"
POST_PATHS = (TURN_PATH, HERMES_TURN_PATH, PREVIEW_PATH, NOTIFY_PATH, ANSWER_PATH, MCP_PATH)
CORS_PATHS = (TURN_PATH, HERMES_TURN_PATH, PREVIEW_PATH, NOTIFY_PATH, ANSWER_PATH, EVENTS_PATH, AGENTS_PATH)
BACKEND_KINDS = ("hermes-api", "openai-chat", "pi-web")
MAX_SEGMENT_SECONDS = 130
MAX_TEXT_CHARS = 4000
_MAX_RESPONSE_BYTES = 1024 * 1024
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
_KEYS = frozenset({
    "router_url", "router_key_env", "router_key_file", "router_auth", "route",
    "allowed_logins_env", "client_token_env", "client_token_file", "allowed_origin_pattern",
    "listen_host", "listen_port", "allow_container_bind",
    "segment_seconds", "max_upload_bytes", "timeout_seconds",
    "turn_timeout_seconds", "max_recording_seconds", "max_concurrent_transcriptions", "backends",
})
_SLOT_WAIT_SECONDS = 30
MAX_INFLIGHT_POSTS = 8
MAX_JSON_BODY = 64 * 1024
MAX_MCP_BATCH = 16
MAX_INFLIGHT_ANSWERS = 2
_SOCKET_TIMEOUT_SECONDS = 30
_BODY_DEADLINE_SECONDS = 60
_MCP_METHODS = frozenset({"initialize", "ping", "tools/list", "tools/call", "notifications/initialized"})
_BACKEND_KEYS = frozenset({"kind", "label", "url", "key_env", "key_file", "auth", "model", "session"})

HUD_HINT = (
    "The user is talking to you through MemoMind smart glasses with a tiny text display. "
    "Reply in plain text, at most two short sentences, no markdown or lists unless asked. "
    "Spoken messages come from speech-to-text, so allow for transcription errors."
)
PI_HINT = "Sent from MemoMind smart glasses with a tiny display: reply in at most two short plain sentences."
PI_POLL_SECONDS = 0.7

MAX_EVENTS = 50
MAX_WAIT_S = 25
CONTROL_TTL_S = 60
PRESENCE_S = 35
GLASSES_OPS = ("NOTIFY", "TP", "LS", "RC", "MR", "ASK", "STATUS")
MIC_OPS = ("LS", "RC", "MR")
MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class ConfigError(ValueError):
    """A fail-closed, secret-free Anvil Agent configuration error."""


class BackendHTTPError(OSError):
    """An agent backend answered with a non-200 status; its body is never kept."""

    def __init__(self, code: int):
        super().__init__(f"backend answered HTTP {code}")
        self.code = code


@dataclass(frozen=True)
class Backend:
    kind: str
    label: str
    url: str
    key: str = field(default="", repr=False)
    model: Optional[str] = None
    session: Optional[str] = None


@dataclass(frozen=True)
class AgentConfig:
    router_url: str
    router_key: str = field(repr=False)
    allowed_logins: frozenset = field(repr=False)
    backends: Mapping[str, Backend] = field(default_factory=dict)
    client_token: str = field(default="", repr=False)
    route: Optional[str] = None
    listen_host: str = "127.0.0.1"
    listen_port: int = DEFAULT_PORT
    origin_pattern: re.Pattern = re.compile(DEFAULT_ORIGIN_PATTERN)
    segment_seconds: int = 110
    max_upload_bytes: int = 8 * 1024 * 1024
    timeout_seconds: float = 60.0
    turn_timeout_seconds: float = 150.0
    max_recording_seconds: int = 300
    max_concurrent_transcriptions: int = 2


def _int(table, key, default, low, high):
    value = table.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"agent.{key} must be an integer from {low} through {high}")
    return value


def _str(table, key, default=None, prefix="agent"):
    value = table.get(key, default)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ConfigError(f"{prefix}.{key} must be a non-empty string")
    return value.strip() if value is not None else None


def _seconds(table, key, default):
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 600:
        raise ConfigError(f"agent.{key} must be from 1 through 600")
    return float(value)


def _http_base(value, name):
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
        raise ConfigError(f"{name} must be an http(s) base URL without credentials")
    return raw.rstrip("/")


def _secret(table, prefix, env_key, file_key, environ, base_dir):
    """Exactly one of an environment reference or a protected file; never a literal."""
    key_file = _str(table, file_key, prefix=prefix)
    if (key_file is None) == (table.get(env_key) is None):
        raise ConfigError(f"{prefix} needs exactly one of {env_key} or {file_key}")
    if key_file is None:
        name = _str(table, env_key, prefix=prefix)
        value = resolve_env_value(name, env=environ)[0]
        if not value:
            raise ConfigError(f"{prefix}.{env_key} names {name}, which is unset or empty")
        return value
    try:
        value = read_private_auth_file(os.path.join(base_dir, key_file), max_bytes=4096).decode("utf-8").strip()
    except (AuthFileError, UnicodeDecodeError):
        value = ""
    if not value:
        raise ConfigError(f"{prefix}.{file_key} must be a private, non-empty key file")
    return value


def _backends(table, environ, base_dir):
    raw = table.get("backends", {})
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 8:
        raise ConfigError("agent.backends must declare from 1 through 8 backends")
    backends = {}
    for backend_id, spec in raw.items():
        prefix = f"agent.backends.{backend_id}"
        if _SLUG.fullmatch(backend_id) is None or not isinstance(spec, dict):
            raise ConfigError(f"{prefix} needs a lowercase id and a table")
        unknown = sorted(set(spec) - _BACKEND_KEYS)
        if unknown:
            raise ConfigError(f"unknown {prefix} keys: {', '.join(unknown)}")
        kind = spec.get("kind")
        if kind not in BACKEND_KINDS:
            raise ConfigError(f"{prefix}.kind must be one of {', '.join(BACKEND_KINDS)}")
        session = _str(spec, "session", prefix=prefix)
        model = _str(spec, "model", prefix=prefix)
        auth_mode = _str(spec, "auth", "bearer", prefix=prefix)
        if auth_mode not in ("bearer", "none"):
            raise ConfigError(f"{prefix}.auth must be 'bearer' or 'none'")
        if auth_mode == "none" and kind != "openai-chat":
            raise ConfigError(f"{prefix}.auth = 'none' is only supported for openai-chat backends")
        if kind == "pi-web" and session is None:
            raise ConfigError(f"{prefix}.session must name an existing pi-web session")
        if kind == "openai-chat" and model is None:
            raise ConfigError(f"{prefix}.model is required for openai-chat backends")
        if auth_mode == "none":
            if spec.get("key_env") is not None or spec.get("key_file") is not None:
                raise ConfigError(f"{prefix}.auth = 'none' cannot be combined with key_env/key_file")
            key = ""
        else:
            key = _secret(spec, prefix, "key_env", "key_file", environ, base_dir)
        url = _http_base(_str(spec, "url", prefix=prefix), prefix + ".url")
        if url.endswith("/v1") and kind in ("hermes-api", "openai-chat"):
            url = url[:-3]
        backends[backend_id] = Backend(
            kind=kind,
            label=_str(spec, "label", backend_id, prefix=prefix),
            url=url,
            key=key,
            model=model,
            session=session or ("anvil-agent" if kind == "hermes-api" else None),
        )
    return backends


def default_config_path() -> str:
    env_path = os.environ.get("ANVIL_AGENT_CONFIG")
    if env_path:
        return os.path.expanduser(env_path)
    return os.path.expanduser(f"~/.config/anvil-agent/{CONFIG_NAME}")


def load_config(path: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None) -> AgentConfig:
    """Load ``[agent]`` and resolve every credential reference fail-closed."""
    environ = env
    path = path or default_config_path()
    try:
        with open(path, "rb") as handle:
            payload = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(payload) > _MAX_CONFIG_BYTES:
            raise ConfigError(f"Anvil Agent config exceeds {_MAX_CONFIG_BYTES} bytes: {path}")
        data = tomllib.loads(payload.decode("utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Anvil Agent config not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read Anvil Agent config {path}: {type(exc).__name__}") from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot parse Anvil Agent config {path}: {exc}") from None

    table = data.get("agent")
    if not isinstance(table, dict):
        raise ConfigError(f"Anvil Agent config has no [agent] table: {path}")
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise ConfigError(f"unknown agent keys: {', '.join(unknown)}")

    router_url = _http_base(_str(table, "router_url"), "agent.router_url")
    if router_url.endswith("/v1"):
        router_url = router_url[:-3]
    base_dir = os.path.dirname(os.path.abspath(path))

    router_auth = _str(table, "router_auth", "bearer")
    if router_auth not in ("bearer", "none"):
        raise ConfigError("agent.router_auth must be 'bearer' or 'none'")
    if router_auth == "none":
        if table.get("router_key_env") is not None or table.get("router_key_file") is not None:
            raise ConfigError("agent.router_auth = 'none' cannot be combined with router_key_env/router_key_file")
        router_key = ""
    else:
        router_key = _secret(table, "agent", "router_key_env", "router_key_file", environ, base_dir)

    logins = frozenset()
    if table.get("allowed_logins_env") is not None:
        logins_env = _str(table, "allowed_logins_env")
        logins_value = resolve_env_value(logins_env, env=environ)[0] or ""
        logins = frozenset(s.strip() for s in logins_value.split(",") if s.strip())
        if not logins:
            raise ConfigError(f"agent.allowed_logins_env names {logins_env}, which resolves to no logins")

    client_token = ""
    has_c_env = table.get("client_token_env") is not None
    has_c_file = table.get("client_token_file") is not None
    if has_c_env or has_c_file:
        client_token = _secret(table, "agent", "client_token_env", "client_token_file", environ, base_dir)

    if not logins and not client_token:
        raise ConfigError("agent requires allowed_logins_env and/or client_token_env (or client_token_file)")

    listen_host = _str(table, "listen_host", "127.0.0.1")
    allow_container_bind = table.get("allow_container_bind", False)
    if not isinstance(allow_container_bind, bool):
        raise ConfigError("agent.allow_container_bind must be a boolean")
    try:
        address = ipaddress.ip_address(listen_host)
        valid_ipv4 = address.version == 4
        loopback = valid_ipv4 and address.is_loopback
    except ValueError:
        valid_ipv4 = loopback = False
    if not valid_ipv4:
        raise ConfigError("agent.listen_host must be an IPv4 address")
    if not loopback:
        if logins or not allow_container_bind:
            raise ConfigError(
                "agent.listen_host must be an IPv4 loopback address when trusting identity headers "
                "(or set allow_container_bind = true with Bearer token auth only)"
            )

    try:
        origin_pattern = re.compile(_str(table, "allowed_origin_pattern", DEFAULT_ORIGIN_PATTERN))
    except re.error as exc:
        raise ConfigError("agent.allowed_origin_pattern is not a valid regex") from exc

    return AgentConfig(
        router_url=router_url,
        router_key=router_key,
        allowed_logins=logins,
        client_token=client_token,
        backends=_backends(table, environ, base_dir),
        route=_str(table, "route"),
        listen_host=listen_host,
        listen_port=_int(table, "listen_port", DEFAULT_PORT, 1, 65535),
        origin_pattern=origin_pattern,
        segment_seconds=_int(table, "segment_seconds", 110, 1, MAX_SEGMENT_SECONDS),
        max_upload_bytes=_int(table, "max_upload_bytes", 8 * 1024 * 1024, 1024, 32 * 1024 * 1024),
        timeout_seconds=_seconds(table, "timeout_seconds", 60),
        turn_timeout_seconds=_seconds(table, "turn_timeout_seconds", 150),
        max_recording_seconds=_int(table, "max_recording_seconds", 300, 1, 3600),
        max_concurrent_transcriptions=_int(table, "max_concurrent_transcriptions", 2, 1, 16),
    )


# ---- Agent backends: each returns (reply, session_id, finish_status) ----

def _request_json(url, payload=None, headers=None, timeout=30.0):
    """GET (payload None) or POST JSON without proxy discovery or redirects."""
    parts = urllib.parse.urlsplit(url)
    connection_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_cls(parts.hostname, parts.port, timeout=timeout)
    path = parts.path + ("?" + parts.query if parts.query else "")
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    try:
        connection.request(
            "GET" if body is None else "POST",
            path,
            body=body,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        response = connection.getresponse()
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if response.status != 200:
            raise BackendHTTPError(response.status)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("backend response too large")
        return json.loads(raw.decode("utf-8")), response.headers
    finally:
        connection.close()


def ask_hermes(backend: Backend, text: str, timeout: float):
    """One turn in a Hermes API server session; Hermes keeps history server-side."""
    req_headers = {"X-Hermes-Session-Id": backend.session}
    if backend.key:
        req_headers["Authorization"] = "Bearer " + backend.key
    payload = {
        "stream": False,
        "messages": [{"role": "system", "content": HUD_HINT}, {"role": "user", "content": text}],
    }
    if backend.model:
        payload["model"] = backend.model
    data, headers = _request_json(backend.url + "/v1/chat/completions", payload, req_headers, timeout)
    choice = data["choices"][0]
    session_id = headers.get("X-Hermes-Session-Id") or backend.session
    return (choice["message"].get("content") or "").strip(), session_id, choice.get("finish_reason")


def ask_openai_chat(backend: Backend, text: str, timeout: float):
    """One turn against any OpenAI-compatible ``/v1/chat/completions`` endpoint."""
    req_headers = {}
    if backend.key:
        req_headers["Authorization"] = "Bearer " + backend.key
    data, _ = _request_json(
        backend.url + "/v1/chat/completions",
        {
            "model": backend.model,
            "stream": False,
            "messages": [{"role": "system", "content": HUD_HINT}, {"role": "user", "content": text}],
        },
        req_headers,
        timeout,
    )
    choice = data["choices"][0]
    return (choice["message"].get("content") or "").strip(), backend.session or backend.model, choice.get("finish_reason")


def _assistant_text(message):
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    return "".join(
        p.get("text", "") for p in content or []
        if isinstance(p, dict) and p.get("type") == "text"
    ).strip()


def ask_pi(backend: Backend, text: str, timeout: float, poll_seconds: float = PI_POLL_SECONDS):
    """One Pi turn through pi-web's mobile session bridge."""
    base = f"{backend.url}/api/mobile-pi/sessions/{urllib.parse.quote(backend.session, safe='')}"
    auth = {"Authorization": "Bearer " + backend.key}

    def state():
        return _request_json(base + "/state", headers=auth, timeout=10)[0].get("state") or {}

    before = state().get("messageCount") or 0
    _request_json(
        base + "/command",
        {"type": "prompt", "message": f"[{PI_HINT}]\n\n{text}", "requestId": str(uuid.uuid4())},
        auth,
        timeout=30,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(poll_seconds)
        current = state()
        if current.get("isStreaming") or (current.get("messageCount") or 0) <= before:
            continue
        newest = _request_json(base + "/context", headers=auth, timeout=10)[0]["context"]["messages"][-1]
        if newest.get("role") != "assistant" or newest.get("stopReason") == "toolUse":
            continue
        if newest.get("stopReason") in ("error", "aborted"):
            raise OSError(f"Pi turn ended with {newest['stopReason']}")
        return _assistant_text(newest), backend.session, newest.get("stopReason") or "stop"
    raise TimeoutError("Pi did not finish in time")


_ASK = {"hermes-api": ask_hermes, "openai-chat": ask_openai_chat, "pi-web": ask_pi}


def ask_backend(config: AgentConfig, agent_id: str, text: str):
    backend = config.backends[agent_id]
    return _ASK[backend.kind](backend, text, config.turn_timeout_seconds)


def is_timeout(error) -> bool:
    return isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError)


# ---- Glasses ops (pure validation) ----

def parse_glasses_op(args) -> dict:
    """Validate memomind_glasses tool arguments into an event."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    op = str(args.get("op") or "").upper()
    if op not in GLASSES_OPS:
        raise ValueError(f"op must be one of {', '.join(GLASSES_OPS)}")
    title = "" if args.get("title") is None else args["title"]
    content = "" if args.get("content") is None else args["content"]
    v = args.get("v", 1)
    if not isinstance(title, str) or len(title) > 120:
        raise ValueError("title must be at most 120 characters")
    if not isinstance(content, str) or len(content) > MAX_TEXT_CHARS:
        raise ValueError(f"content must be at most {MAX_TEXT_CHARS} characters")
    if v not in (0, 1) or isinstance(v, bool):
        raise ValueError("v must be 0 (off/stop) or 1 (on/start)")
    event = {"op": op, "title": title.strip()}
    content = content.strip()
    if op == "NOTIFY":
        style = args.get("style") or "notify"
        if style not in ("notify", "task"):
            raise ValueError("style must be notify or task")
        if not content or len(content) > 2000:
            raise ValueError("NOTIFY needs content (1-2000 characters)")
        event.update(style=style, content=content)
    elif op == "TP":
        if v == 1 and not content:
            raise ValueError("TP with v=1 needs content")
        event.update(v=int(v), content=content)
    elif op in MIC_OPS:
        mode = args.get("mode") or ("minutes" if op == "MR" else "")
        if not isinstance(mode, str) or not re.fullmatch(r"[a-z0-9_-]{0,32}", mode):
            raise ValueError("mode must be a short lowercase id")
        event.update(v=int(v), mode=mode)
    elif op == "ASK":
        if not content or len(content) > 300:
            raise ValueError("ASK needs a question in content (1-300 characters)")
        event["content"] = content
    return event


def parse_notify(body: bytes) -> dict:
    """Parse ``{body, title?, kind: notify|task}`` as a NOTIFY event."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("expected a JSON object") from error
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return parse_glasses_op({
        "op": "NOTIFY",
        "content": data.get("body"),
        "title": data.get("title"),
        "style": data.get("kind") or "notify",
    })


# ---- Glasses session state ----

class Glasses:
    """In-memory event ring, client presence, and pending questions waiting for the wearer."""

    def __init__(self):
        self.events = collections.deque(maxlen=MAX_EVENTS)
        self.changed = threading.Condition()
        self.polls = {"active": 0, "last": float("-inf")}
        self.asks = {}

    def add_event(self, fields, ttl_s=None):
        with self.changed:
            newest = self.events[-1]["id"] if self.events else 0
            event = {
                "id": max(int(time.time() * 1000), newest + 1),
                **fields,
                "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "_expires": None if fields["op"] == "NOTIFY" else time.monotonic() + (ttl_s if ttl_s is not None else CONTROL_TTL_S),
            }
            self.events.append(event)
            self.changed.notify_all()
        return event

    def events_after(self, after, wait_s):
        deadline = time.monotonic() + wait_s
        with self.changed:
            self.polls["active"] += 1
            try:
                while True:
                    now = time.monotonic()
                    fresh = [
                        {k: v for k, v in e.items() if not k.startswith("_")}
                        for e in self.events
                        if e["id"] > after and (e["_expires"] is None or e["_expires"] > now)
                    ]
                    remaining = deadline - time.monotonic()
                    if fresh or remaining <= 0:
                        return fresh
                    self.changed.wait(remaining)
            finally:
                self.polls["active"] -= 1
                self.polls["last"] = time.monotonic()

    def is_open(self):
        with self.changed:
            return self.polls["active"] > 0 or time.monotonic() - self.polls["last"] < PRESENCE_S

    def ask_wearer(self, event, timeout_s):
        ask_id = secrets.token_hex(8)
        slot = {"done": threading.Event(), "answer": None}
        with self.changed:
            if self.asks:
                return {"status": "busy", "detail": "Another question is already waiting for the wearer."}
            self.asks[ask_id] = slot
        queued = None
        try:
            queued = self.add_event({**event, "askId": ask_id, "timeoutMs": int(timeout_s * 1000)}, ttl_s=timeout_s)
            slot["done"].wait(timeout_s)
            with self.changed:
                self.asks.pop(ask_id, None)
            if not slot["done"].is_set():
                return {"status": "timeout", "detail": "No answer from the wearer in time."}
            return slot["answer"]
        finally:
            with self.changed:
                self.asks.pop(ask_id, None)
                if queued is not None:
                    queued["_expires"] = 0

    def pending(self, ask_id):
        with self.changed:
            return ask_id in self.asks

    def settle(self, ask_id, answer):
        with self.changed:
            slot = self.asks.get(ask_id)
            if slot is None or slot["done"].is_set():
                return False
            slot["answer"] = answer
            slot["done"].set()
            return True

    def run_tool(self, args):
        try:
            event = parse_glasses_op(args)
        except ValueError as error:
            return str(error), True
        open_now = self.is_open()
        if event["op"] == "STATUS":
            return json.dumps({"glassesAppOpen": open_now}), False
        if event["op"] == "ASK":
            timeout_ms = 60_000 if args.get("timeoutMs") is None else args["timeoutMs"]
            if type(timeout_ms) is not int or not 5_000 <= timeout_ms <= 120_000:
                return "timeoutMs must be an integer from 5000 to 120000", True
            if not open_now:
                return json.dumps({
                    "status": "not_open",
                    "detail": "The glasses app is not open on the phone. Ask again later, or send a NOTIFY card instead.",
                }), False
            return json.dumps(self.ask_wearer(event, timeout_ms / 1000)), False
        queued = self.add_event(event)
        result = {"status": "sent" if open_now else "queued", "id": queued["id"], "glassesAppOpen": open_now}
        if event["op"] in MIC_OPS and event["v"] == 1:
            result["detail"] = "The wearer has to press the glasses button to start; nothing records until then."
        if not open_now and event["op"] != "NOTIFY":
            result["detail"] = f"The glasses app is not open; this {event['op']} expires in {CONTROL_TTL_S} s."
        return json.dumps(result), False


# ---- MCP (Streamable HTTP, JSON responses only) ----

MCP_TOOL = {
    "name": "memomind_glasses",
    "description": (
        "Drive the user's MemoMind One smart-glasses display through their own Anvil Agent service. Op codes "
        "mirror MemoMind's memomind_control, limited to what the glasses app can do: NOTIFY (card; style "
        "notify|task), TP (teleprompter: v=1 shows content as pages, v=0 closes), LS (live captions on/off), RC "
        "(record a voice memo on/off, optional Scribe profile as mode), MR (meeting minutes: RC with mode "
        "minutes), ASK (show a short question in content and wait up to timeoutMs for the wearer's spoken or "
        "typed answer), STATUS (is the glasses app open). LS, RC, MR and ASK only start after the wearer presses "
        "the glasses button. Commands reach the glasses only while the app is open on the phone; control ops "
        "expire after 60 s."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(GLASSES_OPS)},
            "v": {"type": "integer", "enum": [0, 1], "description": "1 = on/start, 0 = off/stop (TP, LS, RC, MR)"},
            "title": {"type": "string", "maxLength": 120},
            "content": {"type": "string", "maxLength": MAX_TEXT_CHARS, "description": "NOTIFY body, TP text, or ASK question"},
            "style": {"type": "string", "enum": ["notify", "task"]},
            "mode": {"type": "string", "description": "RC Scribe profile id, e.g. note, message, minutes, tasks"},
            "timeoutMs": {"type": "integer", "minimum": 5000, "maximum": 120000},
        },
        "required": ["op"],
    },
}


def mcp_response(glasses: Glasses, message):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method = message["method"]
    if "id" not in message:
        return None
    msg_id = message["id"]
    if not isinstance(msg_id, (str, int)) or isinstance(msg_id, bool):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    raw_params = message.get("params")
    params = {} if raw_params is None else raw_params
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "invalid params"}}
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "memomind-glasses", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [MCP_TOOL]}
    elif method == "tools/call" and params.get("name") == MCP_TOOL["name"]:
        raw_args = params.get("arguments")
        tool_args = {} if raw_args is None else raw_args
        text, is_error = glasses.run_tool(tool_args)
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    elif method == "tools/call":
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "unknown tool"}}
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


# ---- HTTP service ----

_STT_FAILURES = (TranscriptionError, ValueError, OSError, http.client.HTTPException, subprocess.TimeoutExpired)
_AGENT_FAILURES = (ValueError, OSError, http.client.HTTPException, KeyError, IndexError, TypeError, AttributeError)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _field(fields, name):
    return (fields.get(name) or (None, b""))[1].decode("utf-8", "replace").strip()


def _length(headers) -> int:
    value = headers.get("Content-Length") or ""
    return int(value) if value.isascii() and value.isdigit() else 0


def make_server(
    config: AgentConfig,
    *,
    transcribe: Optional[Callable[[bytes], str]] = None,
    ask: Optional[Callable[[str, str], tuple]] = None,
) -> _BoundedServer:
    """Bind the listener; ``transcribe`` and ``ask`` are injectable for hermetic tests."""
    if not config.allowed_logins and not config.client_token:
        raise ConfigError("agent requires allowed_logins and/or client_token")
    try:
        bind_addr = ipaddress.ip_address(config.listen_host)
        bind_loopback = bind_addr.version == 4 and bind_addr.is_loopback
    except ValueError:
        bind_loopback = False
    if config.allowed_logins and not bind_loopback:
        raise ConfigError("agent.listen_host must be an IPv4 loopback address when allowed_logins is set")

    glasses = Glasses()
    decode_slots = threading.BoundedSemaphore(config.max_concurrent_transcriptions)
    intake = threading.BoundedSemaphore(MAX_INFLIGHT_POSTS)
    answer_intake = threading.BoundedSemaphore(MAX_INFLIGHT_ANSWERS)
    transcriber = transcribe or (lambda ogg: transcribe_memo(config, ogg))
    asker = ask or (lambda agent_id, text: ask_backend(config, agent_id, text))
    agents_view = {"agents": [{"id": bid, "label": b.label} for bid, b in config.backends.items()]}

    def origin_allowed(origin):
        return bool(origin) and config.origin_pattern.fullmatch(origin) is not None

    class _Sent(Exception):
        """The response is already written; stop handling this request."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "anvil-agent/1"
        timeout = _SOCKET_TIMEOUT_SECONDS

        def _read_body(self, length, started):
            deadline = time.monotonic() + _BODY_DEADLINE_SECONDS
            previous_timeout = self.connection.gettimeout()
            chunks, received = [], 0
            try:
                while received < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.close_connection = True
                        self._send(408, {"error": "upload too slow"}, started)
                        return None
                    self.connection.settimeout(min(_SOCKET_TIMEOUT_SECONDS, max(0.001, remaining)))
                    try:
                        chunk = self.rfile.read1(min(65536, length - received))
                    except TimeoutError:
                        self.close_connection = True
                        self._send(408, {"error": "upload too slow"}, started)
                        return None
                    if not chunk:
                        self.close_connection = True
                        self._send(400, {"error": "incomplete upload"}, started)
                        return None
                    chunks.append(chunk)
                    received += len(chunk)
            finally:
                try:
                    self.connection.settimeout(previous_timeout)
                except OSError:
                    pass
            return b"".join(chunks)

        def log_message(self, fmt, *args):
            pass

        def _bearer_ok(self):
            if not config.client_token:
                return False
            auth_headers = self.headers.get_all("Authorization") or []
            if len(auth_headers) != 1:
                return False
            header = auth_headers[0].strip()
            if not header.lower().startswith("bearer "):
                return False
            token = header[7:].strip()
            return bool(token) and hmac.compare_digest(
                token.encode("utf-8"), config.client_token.encode("utf-8")
            )

        def _auth_ok(self):
            if config.allowed_logins:
                login_headers = self.headers.get_all(IDENTITY_HEADER) or []
                if len(login_headers) == 1 and login_headers[0] in config.allowed_logins:
                    return True
            return self._bearer_ok()

        def _single_allowed_origin(self):
            origins = self.headers.get_all("Origin") or []
            if len(origins) == 1 and origin_allowed(origins[0]):
                return origins[0]
            return None

        def _log(self, status, started, note=""):
            print(
                json.dumps({
                    "ts": _now(),
                    "method": self.command,
                    "path": self.path.split("?", 1)[0],
                    "status": status,
                    "bytes_in": _length(self.headers),
                    "ms": round((time.monotonic() - started) * 1000),
                    "auth_ok": self._auth_ok(),
                    "origin_ok": self._single_allowed_origin() is not None,
                    "note": note,
                }),
                file=sys.stderr,
                flush=True,
            )

        def _send(self, status, payload, started, note="", headers=()):
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            allowed_origin = self._single_allowed_origin()
            if allowed_origin is not None and self.path.split("?", 1)[0] in CORS_PATHS:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            self._log(status, started, note)

        def _refused(self, started):
            if not self._auth_ok():
                self.close_connection = True
                code = 401 if config.client_token and not config.allowed_logins else 403
                self._send(code, {"error": "unauthorized"}, started, "auth refused")
                return True
            origins = self.headers.get_all("Origin") or []
            if len(origins) > 1 or (len(origins) == 1 and not origin_allowed(origins[0])):
                self.close_connection = True
                self._send(403, {"error": "origin not allowed"}, started, "origin refused")
                return True
            return False

        def do_GET(self):
            started = time.monotonic()
            path, _, query = self.path.partition("?")
            if path == HEALTH_PATH:
                return self._send(200, {"ok": True}, started)
            if path == MCP_PATH:
                return self._send(405, {"error": "use POST"}, started, headers=(("Allow", "POST"),))
            if path not in (EVENTS_PATH, AGENTS_PATH):
                return self._send(404, {"error": "not found"}, started)
            if self._refused(started):
                return None
            if path == AGENTS_PATH:
                return self._send(200, agents_view, started)
            params = urllib.parse.parse_qs(query)
            try:
                after = int(params.get("after", ["0"])[0])
                wait_s = min(max(float(params.get("wait", ["0"])[0]), 0.0), MAX_WAIT_S)
            except ValueError:
                return self._send(400, {"error": "after and wait must be numbers"}, started)
            if wait_s != wait_s:
                return self._send(400, {"error": "after and wait must be numbers"}, started)
            events = glasses.events_after(after, wait_s)
            return self._send(200, {"events": events}, started, f"events={len(events)}")

        def do_OPTIONS(self):
            started = time.monotonic()
            allowed_origin = self._single_allowed_origin()
            if self.path.split("?", 1)[0] not in CORS_PATHS or allowed_origin is None:
                return self._send(403, {"error": "origin not allowed"}, started, "preflight refused")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.end_headers()
            self._log(204, started)

        def do_POST(self):
            started = time.monotonic()
            path = self.path.split("?", 1)[0]
            if path not in POST_PATHS:
                self.close_connection = True
                return self._send(404, {"error": "not found"}, started)
            if self._refused(started):
                return None
            origins = self.headers.get_all("Origin") or []
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if origins and (path == MCP_PATH or (path == NOTIFY_PATH and content_type != "application/json")):
                self.close_connection = True
                return self._send(403, {"error": "origin not allowed"}, started, "origin refused")
            if self.headers.get("Transfer-Encoding") is not None:
                self.close_connection = True
                return self._send(400, {"error": "Transfer-Encoding is not supported"}, started)
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) != 1:
                self.close_connection = True
                code = 411 if not cl_headers else 400
                return self._send(code, {"error": "valid Content-Length required"}, started)
            raw_len = cl_headers[0].strip()
            if not raw_len.isascii() or not raw_len.isdigit():
                self.close_connection = True
                return self._send(400, {"error": "invalid Content-Length"}, started)
            length = int(raw_len)
            limit = MAX_JSON_BODY if path in (MCP_PATH, NOTIFY_PATH) else config.max_upload_bytes
            if not 0 < length <= limit:
                self.close_connection = True
                return self._send(413 if length > limit else 400, {"error": "upload missing or too large"}, started)
            slots = answer_intake if path == ANSWER_PATH else intake
            if not slots.acquire(blocking=False):
                self.close_connection = True
                return self._send(503, {"error": "busy"}, started, "intake busy")
            wire, self.wfile = self.wfile, io.BytesIO()
            body = None
            try:
                body = self._read_body(length, started)
                if body is not None:
                    self._handle_post(path, body, started)
            finally:
                body = None
                reply, self.wfile = self.wfile.getvalue(), wire
                slots.release()
                if reply:
                    wire.write(reply)
            return None

        def _handle_post(self, path, body, started):
            try:
                if path == NOTIFY_PATH:
                    return self._notify(body, started)
                if path == MCP_PATH:
                    return self._mcp(body, started)
                fields = parse_multipart(self.headers.get("Content-Type"), body)
                audio = fields.get("audio", (None, b""))[1]
                if path == PREVIEW_PATH:
                    return self._preview(audio, started)
                if path == ANSWER_PATH:
                    return self._answer(fields, audio, started)
                agent = "hermes" if path == HERMES_TURN_PATH else _field(fields, "agent")
                return self._turn(agent, fields, audio, started)
            except ValueError as error:
                return self._send(400, {"error": str(error)}, started)
            except _Sent:
                return None
            except Exception as error:  # noqa: BLE001
                self.close_connection = True
                return self._send(500, {"error": "internal error"}, started, type(error).__name__)

        def _preview(self, audio, started):
            """Ephemeral rolling-window STT preview for live captions and push-to-talk; stores nothing."""
            if not audio:
                raise ValueError("missing audio field")
            if not decode_slots.acquire(blocking=False):
                return self._send(503, {"error": "busy"}, started, "preview busy")
            try:
                text = transcriber(audio)
            except _STT_FAILURES as error:
                return self._send(502, {"error": "transcription failed"}, started, type(error).__name__)
            finally:
                decode_slots.release()
            return self._send(200, {"transcript": text, "partial": True}, started, "preview")

        def _text_or_speech(self, fields, audio, started):
            text = _field(fields, "text")
            if not text and not audio:
                raise ValueError("send a text or audio field")
            if len(text) > MAX_TEXT_CHARS:
                raise ValueError(f"text is longer than {MAX_TEXT_CHARS} characters")
            if text:
                return text
            if not decode_slots.acquire(timeout=_SLOT_WAIT_SECONDS):
                self._send(503, {"error": "busy"}, started, "decode busy")
                raise _Sent()
            try:
                text = transcriber(audio)
            except _STT_FAILURES as error:
                self._send(502, {"error": "transcription failed"}, started, type(error).__name__)
                raise _Sent() from None
            finally:
                decode_slots.release()
            if not text:
                self._send(422, {"error": "no speech recognized", "transcript": ""}, started, "empty")
                raise _Sent()
            return text

        def _turn(self, agent, fields, audio, started):
            ready = list(config.backends)
            agent = agent or (ready[0] if ready else "")
            if agent not in ready:
                raise ValueError(f"agent '{agent}' is not configured (available: {', '.join(ready) or 'none'})")
            text = self._text_or_speech(fields, audio, started)
            label = config.backends[agent].label
            try:
                reply, session_id, finish = asker(agent, text)
            except BackendHTTPError as error:
                return self._send(
                    502,
                    {"error": f"{label} answered HTTP {error.code}", "transcript": text},
                    started,
                    f"{agent} {error.code}",
                )
            except _AGENT_FAILURES as error:
                if is_timeout(error):
                    return self._send(
                        504,
                        {"error": f"{label} did not answer in time", "unconfirmed": True, "transcript": text},
                        started,
                        f"{agent} timeout",
                    )
                return self._send(
                    502,
                    {"error": f"{label} is unavailable", "transcript": text},
                    started,
                    f"{agent} {type(error).__name__}",
                )
            return self._send(
                200,
                {"agent": agent, "transcript": text, "reply": reply, "sessionId": session_id, "status": finish},
                started,
                f"{agent} turn finish={finish}",
            )

        def _answer(self, fields, audio, started):
            ask_id = _field(fields, "askId")
            if not ask_id:
                raise ValueError("missing askId")
            if not glasses.pending(ask_id):
                return self._send(404, {"error": "that question has expired"}, started, "ask expired")
            if _field(fields, "declined") == "1":
                answer, text = {"status": "declined"}, ""
            else:
                text = self._text_or_speech(fields, audio, started)
                answer = {"status": "answered", "answer": text}
            if not glasses.settle(ask_id, answer):
                return self._send(404, {"error": "that question has expired"}, started, "ask expired")
            return self._send(200, {"status": answer["status"], "transcript": text}, started, f"ask {answer['status']}")

        def _notify(self, body, started):
            try:
                event = parse_notify(body)
            except ValueError as error:
                return self._send(400, {"error": str(error)}, started)
            return self._send(200, {"id": glasses.add_event(event)["id"]}, started, event["style"])

        def _mcp(self, body, started):
            try:
                message = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                return self._send(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
                    started,
                )
            if message == [] or (isinstance(message, list) and len(message) > MAX_MCP_BATCH):
                return self._send(
                    200,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}},
                    started,
                    "mcp batch refused",
                )
            batch = message if isinstance(message, list) else [message]
            replies = [r for r in (mcp_response(glasses, m) for m in batch) if r is not None]
            if not replies:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return self._log(202, started, "mcp notification")
            methods = dict.fromkeys(
                m["method"] if isinstance(m, dict) and isinstance(m.get("method"), str) and m["method"] in _MCP_METHODS
                else "other"
                for m in batch
            )
            return self._send(
                200,
                replies if isinstance(message, list) else replies[0],
                started,
                f"mcp {','.join(methods)} n={len(batch)}",
            )

    server = _BoundedServer((config.listen_host, config.listen_port), Handler)
    server.glasses = glasses
    return server


def config_summary(config: AgentConfig) -> dict:
    """Presence-only view for ``agent validate``: never keys, logins, or session ids."""
    return {
        "ok": True,
        "listen": f"{config.listen_host}:{config.listen_port}",
        "router_url": config.router_url,
        "stt_route": config.route,
        "auth_modes": [
            m for m, on in (("tailscale", bool(config.allowed_logins)), ("bearer", bool(config.client_token))) if on
        ],
        "backends": [{"id": bid, "kind": b.kind, "label": b.label} for bid, b in config.backends.items()],
    }


__all__ = [
    "AgentConfig",
    "Backend",
    "BackendHTTPError",
    "ConfigError",
    "Glasses",
    "MCP_TOOL",
    "ask_backend",
    "ask_hermes",
    "ask_openai_chat",
    "ask_pi",
    "config_summary",
    "default_config_path",
    "load_config",
    "make_server",
    "mcp_response",
    "parse_glasses_op",
    "parse_notify",
]
