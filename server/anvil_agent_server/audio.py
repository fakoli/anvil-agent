"""Bounded multipart parsing, ffmpeg Ogg Opus decoding, and gateway STT client."""

from __future__ import annotations

import base64
import email.parser
import email.policy
import http.client
import json
import re
import struct
import subprocess
import threading
import urllib.parse
from http.server import ThreadingHTTPServer
from typing import Optional

SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_MULTIPART_PARTS = 16
_MAX_PART_HEADER_BYTES = 8192
_MAX_CONNECTIONS = 16
_LINE_END = re.compile(rb"\r\n|\r(?!\n)|\n")
_BLANK_LINE = re.compile(rb"(?:\r\n|\r(?!\n)|\n)(?:\r\n|\r(?!\n)|\n)")


class TranscriptionError(RuntimeError):
    """A content-free speech-to-text gateway failure."""


def _form_parts(body: bytes, delimiter: bytes) -> list[bytes]:
    parts, start, pos = [], None, 0
    while True:
        at = body.find(delimiter, pos)
        if at < 0:
            raise ValueError("multipart body has no closing delimiter")
        pos = at + 1
        if at and body[at - 1:at] not in (b"\n", b"\r"):
            continue
        after = at + len(delimiter)
        close = body.startswith(b"--", after)
        end = after + 2 if close else after
        while body[end:end + 1] in (b" ", b"\t"):
            end += 1
        eol = 2 if body.startswith(b"\r\n", end) else 1 if body[end:end + 1] in (b"\r", b"\n") else 0
        if not eol and not (close and end == len(body)):
            continue
        if start is not None:
            stop = at - (2 if body[at - 2:at] == b"\r\n" else 1)
            parts.append(body[start:max(start, stop)])
        if close:
            return parts
        start = pos = end + eol


def _part_header_end(chunk: bytes) -> int:
    window = chunk[:_MAX_PART_HEADER_BYTES + 4]
    leading = _LINE_END.match(window)
    if leading:
        return leading.end()
    blank = _BLANK_LINE.search(window)
    if blank is None:
        raise ValueError("multipart part headers are missing or too long")
    return blank.end()


def parse_multipart(content_type: Optional[str], body: bytes) -> dict:
    """Return ``{field: (filename, bytes)}`` for a flat multipart/form-data body."""
    if not content_type or not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("expected multipart/form-data")
    if len(content_type) > _MAX_PART_HEADER_BYTES:
        raise ValueError("multipart content type is too long")
    parser = email.parser.BytesParser(policy=email.policy.HTTP)
    head = b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n"
    try:
        boundary = parser.parsebytes(head, headersonly=True).get_boundary()
    except RecursionError:
        raise ValueError("multipart content type is malformed") from None
    if not boundary or not boundary.isascii() or len(boundary) > 70:
        raise ValueError("multipart body has no usable boundary")
    delimiter = b"--" + boundary.encode("ascii")
    if body.count(delimiter) > _MAX_MULTIPART_PARTS + 1:
        raise ValueError("too many multipart parts")
    fields = {}
    for chunk in _form_parts(body, delimiter):
        if not chunk:
            continue
        split = _part_header_end(chunk)
        try:
            part = parser.parsebytes(chunk[:split], headersonly=True)
            encoding = (part.get("Content-Transfer-Encoding") or "binary").strip().lower()
            name, filename = part.get_param("name", header="content-disposition"), part.get_filename()
        except RecursionError:
            raise ValueError("multipart part headers are malformed") from None
        if encoding not in ("7bit", "8bit", "binary"):
            raise ValueError("multipart transfer encodings are not accepted")
        if name:
            fields[name] = (filename, chunk[split:])
    return fields


def ogg_to_wav(ogg: bytes, max_seconds: int = 300) -> bytes:
    """Decode Ogg Opus to 16 kHz mono PCM16 WAV through ffmpeg pipes without temp files."""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe", "-f", "ogg",
         "-i", "pipe:0", "-t", str(max_seconds + 1),
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-sample_fmt", "s16", "-f", "wav", "pipe:1"],
        input=ogg, capture_output=True, timeout=60, check=False,
    )
    if result.returncode != 0 or len(result.stdout) <= 44:
        raise ValueError("audio could not be decoded")
    if len(result.stdout) > 44 + max_seconds * BYTES_PER_SECOND + BYTES_PER_SECOND // 10:
        raise ValueError(f"recording is longer than {max_seconds} seconds")
    return result.stdout


def wav_header(pcm_len: int) -> bytes:
    return (
        b"RIFF" + struct.pack("<I", 36 + pcm_len) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, BYTES_PER_SECOND, 2, 16)
        + b"data" + struct.pack("<I", pcm_len)
    )


def split_wav(wav: bytes, seconds: int) -> list[bytes]:
    index = wav.find(b"data", 12)
    if wav[:4] != b"RIFF" or index < 0:
        raise ValueError("not a WAV file")
    pcm = wav[index + 8:]
    pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    step = seconds * BYTES_PER_SECOND
    return [wav_header(len(piece)) + piece
            for piece in (pcm[i:i + step] for i in range(0, len(pcm), step)) if piece]


def _post_json(url: str, payload: dict, token: str, timeout: float):
    parts = urllib.parse.urlsplit(url)
    connection_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_cls(parts.hostname, parts.port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        connection.request("POST", parts.path, body=json.dumps(payload).encode("ascii"), headers=headers)
        response = connection.getresponse()
        return response.status, response.read(_MAX_RESPONSE_BYTES + 1)
    finally:
        connection.close()


def transcribe_segment(config, wav: bytes) -> str:
    payload = {
        "purpose": "stt",
        "format": "wav",
        "is_final": True,
        "audio_b64": base64.b64encode(wav).decode("ascii"),
    }
    if config.route:
        payload["route"] = config.route
    status, raw = _post_json(config.router_url + TRANSCRIPTIONS_PATH, payload, config.router_key, config.timeout_seconds)
    if status != 200:
        raise TranscriptionError(f"gateway returned HTTP {status}")
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise TranscriptionError("gateway response too large")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TranscriptionError("gateway returned invalid JSON") from None
    text = value.get("text") if isinstance(value, dict) else None
    if not isinstance(text, str):
        raise TranscriptionError("gateway returned an invalid transcript")
    return text.strip()


def transcribe_memo(config, ogg: bytes) -> str:
    segments = split_wav(ogg_to_wav(ogg, config.max_recording_seconds), config.segment_seconds)
    return " ".join(t for t in (transcribe_segment(config, s) for s in segments) if t)


class _BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a fixed ceiling on concurrent connection threads."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._connections = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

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
