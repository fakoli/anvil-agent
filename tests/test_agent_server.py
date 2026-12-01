"""Hermetic unit and integration tests for the standalone Anvil Agent server, MCP bridge, and router."""

from __future__ import annotations

import contextlib
import http.client
import http.server
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))

from anvil_agent_server import audio, auth, cli, router, service  # noqa: E402


def _request(port: int, method: str, path: str, *, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else None
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def _multipart(fields: dict[str, bytes | tuple[str, bytes]], boundary="anvil-agent-boundary", line_end=b"\r\n"):
    parts = []
    for name, val in fields.items():
        if isinstance(val, tuple):
            filename, payload = val
            parts.append(
                b"--" + boundary.encode("ascii") + line_end
                + f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'.encode("utf-8") + line_end
                + b"Content-Type: application/octet-stream" + line_end + line_end
                + payload + line_end
            )
        else:
            parts.append(
                b"--" + boundary.encode("ascii") + line_end
                + f'Content-Disposition: form-data; name="{name}"'.encode("utf-8") + line_end + line_end
                + val + line_end
            )
    parts.append(b"--" + boundary.encode("ascii") + b"--" + line_end)
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


class AgentServerTests(unittest.TestCase):
    def test_auth_private_key_file_permissions_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            secret_file = p / "token.key"
            secret_file.write_text("agent-secret-token\n", encoding="utf-8")
            os.chmod(secret_file, 0o644)
            with self.assertRaises(auth.AuthFileError):
                auth.read_private_auth_file(secret_file)
            os.chmod(secret_file, 0o600)
            self.assertEqual(auth.read_private_auth_file(secret_file).decode("utf-8").strip(), "agent-secret-token")

            link = p / "link.key"
            link.symlink_to(secret_file)
            with self.assertRaises(auth.AuthFileError):
                auth.read_private_auth_file(link)

    def test_audio_split_wav_produces_valid_segments(self):
        pcm = b"\x01\x02" * (audio.SAMPLE_RATE * 3)  # 3 seconds of 16 kHz mono PCM16
        wav = audio.wav_header(len(pcm)) + pcm
        segs = audio.split_wav(wav, seconds=2)
        self.assertEqual(len(segs), 2)
        self.assertTrue(segs[0].startswith(b"RIFF"))
        self.assertEqual(len(segs[0]), 44 + audio.BYTES_PER_SECOND * 2)
        self.assertEqual(len(segs[1]), 44 + audio.BYTES_PER_SECOND * 1)

    def test_config_fail_closed_auth_bind_backends_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "agent.toml"

            # Missing both allowed_logins_env and client_token_env must fail
            cfg_path.write_text(
                '[agent]\nrouter_url = "http://127.0.0.1:8000"\nrouter_key_env = "RK"\n'
                '[agent.backends.a]\nkind = "openai-chat"\nurl = "http://127.0.0.1:8000"\nmodel = "m"\nkey_env = "RK"\n',
                encoding="utf-8",
            )
            with self.assertRaises(service.ConfigError):
                service.load_config(str(cfg_path), env={"RK": "rsec"})

            # Embedded credentials (including empty userinfo :@) must fail
            for bad_url in ("https://u:p@router.example.test:8000", "http://:@127.0.0.1:8000"):
                cfg_path.write_text(
                    f'[agent]\nrouter_url = "{bad_url}"\nrouter_key_env = "RK"\nclient_token_env = "CT"\n'
                    '[agent.backends.a]\nkind = "openai-chat"\nurl = "http://127.0.0.1:8000"\nmodel = "m"\nkey_env = "RK"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(service.ConfigError):
                    service.load_config(str(cfg_path), env={"RK": "rsec", "CT": "csec"})

            # Non-loopback bind with Tailscale logins must fail
            cfg_path.write_text(
                '[agent]\nrouter_url = "http://127.0.0.1:8000"\nrouter_key_env = "RK"\n'
                'allowed_logins_env = "LOGINS"\nlisten_host = "0.0.0.0"\nallow_container_bind = true\n'
                '[agent.backends.a]\nkind = "openai-chat"\nurl = "http://127.0.0.1:8000"\nmodel = "m"\nkey_env = "RK"\n',
                encoding="utf-8",
            )
            with self.assertRaises(service.ConfigError):
                service.load_config(str(cfg_path), env={"RK": "rsec", "LOGINS": "user@example.test"})

            # openai-chat with auth = "none" and agent router_auth = "none" works
            cfg_path.write_text(
                '[agent]\nrouter_url = "http://127.0.0.1:8000"\nrouter_auth = "none"\nclient_token_env = "CT"\n'
                '[agent.backends.ollama]\nkind = "openai-chat"\nurl = "http://127.0.0.1:11434"\nmodel = "qwen"\nauth = "none"\n',
                encoding="utf-8",
            )
            loaded = service.load_config(str(cfg_path), env={"CT": "csec"})
            self.assertEqual(loaded.router_key, "")
            self.assertEqual(loaded.backends["ollama"].key, "")

            # pi-web missing session, openai-chat missing model, and hermes auth="none" must fail
            for bad_backend in (
                '[agent.backends.p]\nkind = "pi-web"\nurl = "http://127.0.0.1:8765"\nkey_env = "CT"\n',
                '[agent.backends.o]\nkind = "openai-chat"\nurl = "http://127.0.0.1:8000"\nkey_env = "CT"\n',
                '[agent.backends.h]\nkind = "hermes-api"\nurl = "http://127.0.0.1:8642"\nauth = "none"\n',
            ):
                cfg_path.write_text(
                    '[agent]\nrouter_url = "http://127.0.0.1:8000"\nrouter_auth = "none"\nclient_token_env = "CT"\n'
                    + bad_backend,
                    encoding="utf-8",
                )
                with self.assertRaises(service.ConfigError):
                    service.load_config(str(cfg_path), env={"CT": "csec"})

            # Router config checks: reject string bool, chat protocol key, and unauth non-loopback
            rcfg_path = pathlib.Path(tmp) / "router.toml"
            rcfg_path.write_text(
                '[router]\nlisten_host = "0.0.0.0"\nallow_container_bind = "false"\nclient_token_env = "RT"\n'
                '[router.audio_routes.stt]\nupstream_url = "http://127.0.0.1:30110"\nmodel = "whisper-1"\n',
                encoding="utf-8",
            )
            with self.assertRaises(router.RouterConfigError):
                router.load_router_config(str(rcfg_path), env={"RT": "tok"})

            rcfg_path.write_text(
                '[router]\nlisten_host = "127.0.0.1"\nallow_unauthenticated_loopback = true\n'
                '[router.chat_routes.c]\nupstream_url = "http://127.0.0.1:11434"\nmodel = "m"\nprotocol = "bogus"\n',
                encoding="utf-8",
            )
            with self.assertRaises(router.RouterConfigError):
                router.load_router_config(str(rcfg_path), env={})

            # Defense-in-depth in make_router_server rejects unauthenticated 0.0.0.0
            with self.assertRaises(router.RouterConfigError):
                router.make_router_server(router.RouterConfig(listen_host="0.0.0.0", client_token=None))

    def test_agent_turns_preview_notify_origin_hardening_and_mcp_protocol(self):
        cfg = service.AgentConfig(
            router_url="http://127.0.0.1:8000",
            router_key="rk",
            allowed_logins=frozenset({"wearer@example.test"}),
            client_token="agent-client-token",
            listen_host="127.0.0.1",
            listen_port=0,
            backends={
                "assistant": service.Backend(kind="openai-chat", label="Assistant", url="http://127.0.0.1:8000", key="rk", model="assistant-llm"),
                "hermes": service.Backend(kind="hermes-api", label="Hermes", url="http://127.0.0.1:8642", key="hk", session="anvil-agent"),
            },
        )
        srv = service.make_server(
            cfg,
            transcribe=lambda blob: f"spoken({len(blob)}B)",
            ask=lambda agent_id, text: (f"[{agent_id}] {text}", f"sess-{agent_id}", "stop"),
        )
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, _, data = _request(port, "GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])

            # Dual auth: unauthorized & non-ASCII Bearer header rejected cleanly; Tailscale login succeeds
            self.assertEqual(_request(port, "GET", "/v1/agents")[0], 403)
            self.assertEqual(_request(port, "GET", "/v1/agents", headers={"Authorization": "Bearer \xe9\xe8"})[0], 403)
            self.assertEqual(_request(port, "GET", "/v1/agents", headers={"Tailscale-User-Login": "wearer@example.test"})[0], 200)

            auth_hdr = {"Authorization": "Bearer agent-client-token"}
            memo_origin = "memo-plugin://0123456789abcdef0123456789abcdef.plugin.invalid"

            # Empty Origin header is rejected on /v1/agents and /mcp
            self.assertEqual(_request(port, "GET", "/v1/agents", headers={**auth_hdr, "Origin": ""})[0], 403)
            self.assertEqual(
                _request(
                    port, "POST", "/mcp",
                    headers={**auth_hdr, "Origin": "", "Content-Type": "application/json"},
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(),
                )[0],
                403,
            )

            # OPTIONS preflight allowed on /v1/agent/turn and /v1/memos/preview, refused on /mcp
            status, hdrs, _ = _request(port, "OPTIONS", "/v1/agent/turn", headers={"Origin": memo_origin})
            self.assertEqual(status, 204)
            self.assertIn("Authorization", hdrs.get("Access-Control-Allow-Headers", ""))
            self.assertEqual(_request(port, "OPTIONS", "/mcp", headers={"Origin": memo_origin})[0], 403)
            self.assertEqual(_request(port, "GET", "/mcp", headers=auth_hdr)[0], 405)

            # Spoken turn, typed turn, and /v1/hermes/turn alias
            ct, body = _multipart({"agent": b"hermes", "audio": ("turn.ogg", b"synthetic-ogg")})
            status, _, turn = _request(port, "POST", "/v1/agent/turn", headers={**auth_hdr, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertEqual(turn["reply"], "[hermes] spoken(13B)")

            ct, body = _multipart({"agent": b"assistant", "text": b"typed hello"})
            status, _, turn2 = _request(port, "POST", "/v1/agent/turn", headers={**auth_hdr, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertEqual(turn2["reply"], "[assistant] typed hello")

            ct, body = _multipart({"text": b"legacy route"})
            status, _, turn3 = _request(port, "POST", "/v1/hermes/turn", headers={**auth_hdr, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertEqual(turn3["agent"], "hermes")

            # Ephemeral preview (/v1/memos/preview)
            ct, body = _multipart({"audio": ("captions.ogg", b"rolling-window")})
            status, _, prev = _request(port, "POST", "/v1/memos/preview", headers={**auth_hdr, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertTrue(prev["partial"])

            # /v1/glasses/notify accepts JSON, refuses non-JSON browser Origin CSRF
            status, _, nres = _request(
                port, "POST", "/v1/glasses/notify",
                headers={**auth_hdr, "Content-Type": "application/json"},
                body=json.dumps({"title": "Alert", "body": "Ready", "kind": "task"}).encode(),
            )
            self.assertEqual(status, 200)
            self.assertIn("id", nres)
            status, _, _ = _request(
                port, "POST", "/v1/glasses/notify",
                headers={**auth_hdr, "Origin": memo_origin, "Content-Type": "text/plain"},
                body=b'{"body":"x"}',
            )
            self.assertEqual(status, 403)

            # MCP JSON-RPC 2.0 edge cases
            mcp_hdr = {**auth_hdr, "Content-Type": "application/json"}
            # Notification (no id) -> 202
            status, _, _ = _request(
                port, "POST", "/mcp", headers=mcp_hdr,
                body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            )
            self.assertEqual(status, 202)
            # Explicit id: null -> -32600 (NOT treated as notification)
            status, _, err_null = _request(
                port, "POST", "/mcp", headers=mcp_hdr,
                body=json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"}).encode(),
            )
            self.assertEqual(status, 200)
            self.assertEqual(err_null["error"]["code"], -32600)
            # Falsy non-object params -> -32602
            status, _, err_params = _request(
                port, "POST", "/mcp", headers=mcp_hdr,
                body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": []}).encode(),
            )
            self.assertEqual(status, 200)
            self.assertEqual(err_params["error"]["code"], -32602)
            # Deeply nested JSON / RecursionError -> clean 400 -32700 (never 500)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                with mock.patch.object(service.json, "loads", side_effect=RecursionError("max depth")):
                    conn.request("POST", "/mcp", body=b"{}", headers=mcp_hdr)
                    resp = conn.getresponse()
                    status, raw_err = resp.status, resp.read()
            finally:
                conn.close()
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(raw_err.decode("utf-8"))["error"]["code"], -32700)

            # ASK when glasses app is not open returns status=not_open
            status, _, not_open = _request(
                port, "POST", "/mcp", headers=mcp_hdr,
                body=json.dumps({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "memomind_glasses", "arguments": {"op": "ASK", "content": "Open?"}},
                }).encode(),
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(not_open["result"]["content"][0]["text"])["status"], "not_open")

            # Mark glasses present via poll, verify STATUS/TP/LS/RC/MR, control TTL expiry, and ASK answer + declined
            status, _, evs0 = _request(port, "GET", "/v1/glasses/events?after=0&wait=0", headers=auth_hdr)
            self.assertEqual(status, 200)
            cursor = evs0["events"][-1]["id"]

            for op_args in (
                {"op": "STATUS"},
                {"op": "TP", "v": 1, "content": "Line one"},
                {"op": "LS", "v": 1},
                {"op": "RC", "v": 1, "mode": "note"},
                {"op": "MR", "v": 1},
            ):
                s, _, r = _request(
                    port, "POST", "/mcp", headers=mcp_hdr,
                    body=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memomind_glasses", "arguments": op_args}}).encode(),
                )
                self.assertEqual(s, 200)
                self.assertFalse(r["result"]["isError"])

            # Expired control op is dropped from events_after
            srv.glasses.add_event({"op": "TP", "v": 1, "content": "short"}, ttl_s=0.01)
            time.sleep(0.03)
            _, _, evs_after = _request(port, "GET", f"/v1/glasses/events?after={cursor}&wait=0", headers=auth_hdr)
            self.assertFalse(any(e.get("content") == "short" for e in evs_after["events"]))
            cursor = evs_after["events"][-1]["id"]

            # ASK + declined=1 round-trip
            ask_result = {}

            def run_ask():
                s, _, r = _request(
                    port, "POST", "/mcp", headers=mcp_hdr,
                    body=json.dumps({
                        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                        "params": {"name": "memomind_glasses", "arguments": {"op": "ASK", "content": "Proceed?", "timeoutMs": 5000}},
                    }).encode(),
                )
                ask_result["status"] = s
                ask_result["body"] = r

            ask_thread = threading.Thread(target=run_ask, daemon=True)
            ask_thread.start()
            _, _, evs1 = _request(port, "GET", f"/v1/glasses/events?after={cursor}&wait=3", headers=auth_hdr)
            ask_id = evs1["events"][0]["askId"]
            ct, body = _multipart({"askId": ask_id.encode("utf-8"), "declined": b"1"})
            status, _, ans = _request(port, "POST", "/v1/glasses/answer", headers={**auth_hdr, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertEqual(ans["status"], "declined")
            ask_thread.join(timeout=5)
            self.assertEqual(json.loads(ask_result["body"]["result"]["content"][0]["text"]), {"status": "declined"})

            # Late answer for settled askId returns 404
            ct, body = _multipart({"askId": ask_id.encode("utf-8"), "text": b"too late"})
            self.assertEqual(_request(port, "POST", "/v1/glasses/answer", headers={**auth_hdr, "Content-Type": ct}, body=body)[0], 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hermes_and_pi_backend_http_adapters(self):
        pi_state = {"count": 1, "messages": [{"role": "user", "content": "old"}]}

        class BackendHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path.endswith("/state"):
                    payload = json.dumps({"state": {"isStreaming": False, "messageCount": pi_state["count"]}}).encode()
                elif self.path.endswith("/context"):
                    payload = json.dumps({"context": {"messages": pi_state["messages"]}}).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                req = json.loads(raw.decode("utf-8"))
                if self.path == "/v1/chat/completions":
                    payload = json.dumps({
                        "choices": [{"message": {"content": "hermes says hi"}, "finish_reason": "stop"}],
                    }).encode()
                    self.send_response(200)
                    self.send_header("X-Hermes-Session-Id", self.headers.get("X-Hermes-Session-Id", ""))
                elif self.path.endswith("/command"):
                    pi_state["count"] += 1
                    pi_state["messages"].append({"role": "assistant", "content": [{"type": "text", "text": "pi says hi"}], "stopReason": "stop"})
                    payload = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BackendHandler)
        bport = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            hermes = service.Backend(kind="hermes-api", label="Hermes", url=f"http://127.0.0.1:{bport}", key="hk", session="s1")
            reply, sid, finish = service.ask_hermes(hermes, "hello", 5.0)
            self.assertEqual((reply, sid, finish), ("hermes says hi", "s1", "stop"))

            pi = service.Backend(kind="pi-web", label="Pi", url=f"http://127.0.0.1:{bport}", key="pk", session="main")
            reply, sid, finish = service.ask_pi(pi, "hello", 5.0, poll_seconds=0.02)
            self.assertEqual((reply, sid, finish), ("pi says hi", "main", "stop"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_end_to_end_agent_to_router_to_openai_upstreams_and_router_edge_cases(self):
        seen_upstream = []

        class UpstreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                seen_upstream.append({"path": self.path, "auth": self.headers.get("Authorization"), "ct": self.headers.get("Content-Type", ""), "body": raw})
                if self.path == "/v1/audio/transcriptions":
                    ct = self.headers.get("Content-Type", "")
                    if ct.startswith("application/json"):
                        req = json.loads(raw.decode("utf-8"))
                        payload = json.dumps({"text": f"json-stt({req['model']})"}).encode("utf-8")
                    elif ct.startswith("multipart/form-data"):
                        _, parts = router._parse_multipart_parts(ct, raw)
                        fields = {name: payload for _, name, payload in parts if name}
                        payload = json.dumps({
                            "text": f"stt({fields.get('model', b'').decode()}):{len(fields.get('file', b''))}B",
                        }).encode("utf-8")
                    else:
                        self.send_response(415)
                        self.end_headers()
                        return
                elif self.path == "/v1/chat/completions":
                    req = json.loads(raw.decode("utf-8"))
                    payload = json.dumps({
                        "model": req["model"],
                        "choices": [{"message": {"content": f"assistant({req['model']}): ok"}, "finish_reason": "stop"}],
                    }).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        upstream_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        up_port = upstream_srv.server_address[1]
        threading.Thread(target=upstream_srv.serve_forever, daemon=True).start()

        rcfg = router.RouterConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            client_token="router-token-xyz",
            audio_routes={
                "stt-fast": router.RouteTarget("stt-fast", f"http://127.0.0.1:{up_port}", "parakeet-v2", "/v1/audio/transcriptions", "up-stt-key"),
                "stt-json": router.RouteTarget("stt-json", f"http://127.0.0.1:{up_port}", "custom-json-stt", "/v1/audio/transcriptions", "", protocol="json"),
            },
            chat_routes={
                "assistant-llm": router.RouteTarget("assistant-llm", f"http://127.0.0.1:{up_port}", "qwen-7b", "/v1/chat/completions", "up-llm-key"),
            },
            default_audio_route="stt-fast",
        )
        rsrv = router.make_router_server(rcfg)
        rport = rsrv.server_address[1]
        threading.Thread(target=rsrv.serve_forever, daemon=True).start()

        try:
            # HTTP/1.1 Connection: close emitted on 401 and /healthz
            status, hdrs, _ = _request(rport, "GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("Connection"), "close")

            status, hdrs, _ = _request(rport, "GET", "/v1/models")
            self.assertEqual(status, 401)
            self.assertEqual(hdrs.get("Connection"), "close")

            rauth = {"Authorization": "Bearer router-token-xyz"}
            status, _, models = _request(rport, "GET", "/v1/models", headers=rauth)
            self.assertEqual(status, 200)
            self.assertEqual({m["id"] for m in models["data"]}, {"stt-fast", "stt-json", "assistant-llm"})

            # End-to-end audio.transcribe_segment -> router -> OpenAI multipart STT upstream
            acfg = service.AgentConfig(
                router_url=f"http://127.0.0.1:{rport}",
                router_key="router-token-xyz",
                allowed_logins=frozenset(),
                client_token="ct",
                route="stt-fast",
                backends={
                    "assistant": service.Backend(
                        kind="openai-chat", label="Assistant", url=f"http://127.0.0.1:{rport}", key="router-token-xyz", model="assistant-llm",
                    ),
                },
            )
            wav_bytes = audio.wav_header(32) + (b"\x01\x02" * 16)
            transcript = audio.transcribe_segment(acfg, wav_bytes)
            self.assertEqual(transcript, f"stt(parakeet-v2):{len(wav_bytes)}B")
            self.assertEqual(seen_upstream[-1]["auth"], "Bearer up-stt-key")

            # protocol="json" audio route forwards JSON directly
            status, _, jstt = _request(
                rport, "POST", "/v1/audio/transcriptions",
                headers={**rauth, "Content-Type": "application/json"},
                body=json.dumps({"route": "stt-json", "audio_b64": "AAAA"}).encode(),
            )
            self.assertEqual(status, 200)
            self.assertEqual(jstt["text"], "json-stt(custom-json-stt)")

            # End-to-end ask_backend(openai-chat) -> router -> OpenAI chat upstream
            reply, _, finish = service.ask_backend(acfg, "assistant", transcript)
            self.assertEqual(reply, "assistant(qwen-7b): ok")
            self.assertEqual(finish, "stop")

            # Unknown explicit routes return 404 across JSON STT, multipart STT, and chat
            self.assertEqual(
                _request(rport, "POST", "/v1/audio/transcriptions", headers={**rauth, "Content-Type": "application/json"},
                         body=json.dumps({"route": "missing", "audio_b64": "AAAA"}).encode())[0],
                404,
            )
            ct_u, body_u = _multipart({"model": b"missing", "file": ("a.wav", b"1234")})
            self.assertEqual(_request(rport, "POST", "/v1/audio/transcriptions", headers={**rauth, "Content-Type": ct_u}, body=body_u)[0], 404)
            self.assertEqual(
                _request(rport, "POST", "/v1/chat/completions", headers={**rauth, "Content-Type": "application/json"},
                         body=json.dumps({"model": "missing", "messages": []}).encode())[0],
                404,
            )

            # Multipart boundary quote breakout & deeply nested Content-Type comments rejected with 400
            self.assertEqual(
                _request(rport, "POST", "/v1/audio/transcriptions",
                         headers={**rauth, "Content-Type": 'multipart/form-data; boundary="abc\\";x=y"'},
                         body=b"--abc\r\n--abc--\r\n")[0],
                400,
            )
            nested_ct = "multipart/form-data; boundary=abc " + ("(" * 600) + (")" * 600)
            self.assertEqual(
                _request(rport, "POST", "/v1/audio/transcriptions",
                         headers={**rauth, "Content-Type": nested_ct},
                         body=b"--abc--\r\n")[0],
                400,
            )

            # Multipart edge case: filename="model", LF line endings, and CRLF header normalization
            raw_audio = b"RIFF0000WAVEbinary-payload"
            ct, body = _multipart({"file": ("model", raw_audio)}, line_end=b"\n")
            status, _, stt = _request(rport, "POST", "/v1/audio/transcriptions", headers={**rauth, "Content-Type": ct}, body=body)
            self.assertEqual(status, 200)
            self.assertEqual(stt["text"], f"stt(parakeet-v2):{len(raw_audio)}B")
            self.assertIn(raw_audio, seen_upstream[-1]["body"])
            # Forwarded headers must have CRLF, never bare LF
            fwd = seen_upstream[-1]["body"]
            self.assertIn(b'Content-Disposition: form-data; name="file"; filename="model"\r\nContent-Type: application/octet-stream\r\n\r\n', fwd)

            # Exact 32-part multipart body is accepted (no off-by-one rejection)
            parts_32 = {f"k{i}": b"v" for i in range(32)}
            ct32, body32 = _multipart(parts_32)
            _, parsed32 = router._parse_multipart_parts(ct32, body32)
            self.assertEqual(len(parsed32), 32)

            # CLI validate works offline on real deploy/*.example.toml files
            with mock.patch.dict(os.environ, {
                "AGENT_ROUTER_TOKEN": "synthetic-router-token",
                "AGENT_CLIENT_TOKEN": "synthetic-client-token",
            }, clear=False):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli.main(["router", "validate", "--config", str(REPO_ROOT / "deploy" / "router.example.toml")])
                self.assertEqual(rc, 0)
                self.assertIn("assistant-llm", buf.getvalue())

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli.main(["agent", "validate", "--config", str(REPO_ROOT / "deploy" / "agent.example.toml")])
                self.assertEqual(rc, 0)
                self.assertIn('"assistant"', buf.getvalue())
        finally:
            rsrv.shutdown()
            rsrv.server_close()
            upstream_srv.shutdown()
            upstream_srv.server_close()


if __name__ == "__main__":
    unittest.main()
