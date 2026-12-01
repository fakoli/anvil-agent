#!/usr/bin/env python3
"""Hermetic Playwright E2E test for the Anvil Agent MemoMind plugin against the bundled server.

Runs entirely on loopback with synthetic fixtures and a clean-room MemoMind SDK test shim,
never touching MemoMind's proprietary PhoneSDK bundle or any live external service.
"""
from __future__ import annotations

import http.client
import http.server
import json
import pathlib
import socketserver
import sys
import threading
from typing import Any

from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))

from anvil_agent_server import service  # noqa: E402

SDK_TEST_SHIM = r"""
export function opusRecordingToOgg(frames) {
  const bytes = new Uint8Array(64);
  bytes.set([0x4f, 0x67, 0x67, 0x53]);
  return new Blob([bytes], { type: 'audio/ogg' });
}

export function createGMPlugin() {
  const listeners = new Map();
  const pending = new Map();
  let seq = 0;

  window.__gmPluginReceive = (msg) => {
    const data = typeof msg === 'string' ? JSON.parse(msg) : msg;
    if (data.type === 'event') {
      const set = listeners.get(data.event);
      if (set) for (const fn of set) fn(data.payload);
      return;
    }
    const entry = pending.get(data.requestId);
    if (!entry) return;
    pending.delete(data.requestId);
    if (data.ok) entry.resolve(data.result);
    else entry.reject(new Error(data.error?.message || 'bridge error'));
  };

  function call(method, params = {}) {
    const requestId = `req-${++seq}`;
    return new Promise((resolve, reject) => {
      pending.set(requestId, { resolve, reject });
      window.MemoPluginBridge.postMessage(JSON.stringify({
        version: '2.0',
        requestId,
        runtimeGeneration: 1,
        method,
        params,
      }));
    });
  }

  return {
    ready: () => call('runtime.ready'),
    close: () => {},
    on: (name, fn) => {
      if (!listeners.has(name)) listeners.set(name, new Set());
      listeners.get(name).add(fn);
      return () => listeners.get(name)?.delete(fn);
    },
    runtime: {
      getCapabilities: () => call('runtime.getCapabilities'),
      getLifecycleState: () => call('runtime.getLifecycleState'),
    },
    device: {
      getInfo: () => call('device.getInfo'),
      subscribeEvents: (types) => call('device.subscribeEvents', { types }),
      unsubscribeEvents: (subscriptionId) => call('device.unsubscribeEvents', { subscriptionId }),
    },
    display: {
      createPage: () => call('display.createPage'),
      updateText: (p) => call('display.updateText', p),
      closePage: () => call('display.closePage'),
    },
    storage: {
      get: (key) => call('storage.get', { key }),
      set: (key, value) => call('storage.set', { key, value }),
      remove: (key) => call('storage.remove', { key }),
      clear: () => call('storage.clear'),
    },
    audio: {
      openCapture: async (options = {}) => {
        const ticket = await call('audio.openCapture', options);
        let stopped = false;
        let timer = null;
        let ctrl = null;
        const stream = new ReadableStream({
          start(controller) {
            ctrl = controller;
            controller.enqueue({
              frameLengths: [6, 6],
              droppedFrameCount: 0,
              data: new Uint8Array(12).fill(0x78),
            });
            timer = setInterval(() => {
              if (stopped) return;
              controller.enqueue({
                frameLengths: [6, 6],
                droppedFrameCount: 0,
                data: new Uint8Array(12).fill(0x78),
              });
            }, 35);
          },
          cancel() {
            stopped = true;
            clearInterval(timer);
          },
        });
        return {
          sessionId: ticket.sessionId,
          stream,
          async stop() {
            stopped = true;
            clearInterval(timer);
            try { ctrl?.close(); } catch {}
            await call('audio.closeCapture', { sessionId: ticket.sessionId });
          },
        };
      },
    },
  };
}
"""

BRIDGE_INIT_SCRIPT = r"""
(() => {
  window.__pwSubCounter = 0;
  window.__pwHudTexts = [];
  window.MemoPluginBridge = {
    postMessage(raw) {
      const req = JSON.parse(raw);
      const reply = (ok, result, error) => {
        setTimeout(() => {
          window.__gmPluginReceive({
            version: '2.0',
            requestId: req.requestId,
            runtimeGeneration: 1,
            ok,
            result,
            error,
          });
        }, 0);
      };
      (async () => {
        try {
          switch (req.method) {
            case 'runtime.ready':
              return reply(true, { protocolVersion: '2.0' });
            case 'runtime.getCapabilities':
              return reply(true, { permissions: ['display', 'audio', 'device', 'storage'], audio: true, display: true, storage: true, device: true });
            case 'runtime.getLifecycleState':
              return reply(true, { state: 'running' });
            case 'device.getInfo':
              return reply(true, { connected: true, name: 'MemoMind One (Sim)', battery: 92 });
            case 'device.subscribeEvents':
              return reply(true, { subscriptionId: `sub-${++window.__pwSubCounter}` });
            case 'device.unsubscribeEvents':
              return reply(true, { ok: true });
            case 'display.createPage':
              await window.__pwRecordHud('createPage', '');
              return reply(true, { ok: true });
            case 'display.updateText': {
              const text = req.params?.text || '';
              await window.__pwRecordHud('updateText', text);
              window.__pwHudTexts.push(text);
              return reply(true, { ok: true });
            }
            case 'display.closePage':
              await window.__pwRecordHud('closePage', '');
              return reply(true, { ok: true });
            case 'storage.get':
              return reply(true, await window.__pwStorageGet(req.params.key));
            case 'storage.set':
              await window.__pwStorageSet(req.params.key, req.params.value);
              return reply(true, { ok: true });
            case 'storage.remove':
              await window.__pwStorageRemove(req.params.key);
              return reply(true, { ok: true });
            case 'storage.clear':
              await window.__pwStorageClear();
              return reply(true, { ok: true });
            case 'audio.openCapture':
              return reply(true, { sessionId: `cap-${++window.__pwSubCounter}` });
            case 'audio.closeCapture':
              return reply(true, { ok: true });
            default:
              return reply(false, null, { code: 'UNSUPPORTED', message: req.method });
          }
        } catch (err) {
          return reply(false, null, { code: 'ERROR', message: String(err) });
        }
      })();
    },
  };
})();
"""


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_plugin_static_server(plugin_dir: pathlib.Path) -> ThreadedHTTPServer:
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(plugin_dir), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/vendor/gm-plugin-web-sdk.esm.js":
                body = SDK_TEST_SHIM.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

    srv = ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _mcp_call(port: int, token: str, arguments: dict) -> dict:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "memomind_glasses", "arguments": arguments},
        }).encode("utf-8")
        conn.request(
            "POST",
            "/mcp",
            body=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def run_e2e() -> None:
    cfg = service.AgentConfig(
        router_url="http://127.0.0.1:8000",
        router_key="synthetic-router-key",
        allowed_logins=frozenset(),
        client_token="demo-agent-token",
        listen_host="127.0.0.1",
        listen_port=0,
        backends={
            "assistant": service.Backend(kind="openai-chat", label="Assistant", url="http://127.0.0.1:8000", key="rk", model="assistant-llm"),
            "hermes": service.Backend(kind="hermes-api", label="Hermes", url="http://127.0.0.1:8642", key="hk", session="anvil-agent"),
        },
    )

    def fake_ask(agent_id: str, text: str) -> tuple[str, str, str]:
        return f"Reply from {agent_id}: confirmed '{text}'.", f"sess-{agent_id}", "stop"

    srv = service.make_server(
        cfg,
        transcribe=lambda audio: "check build status on main",
        ask=fake_ask,
    )
    agent_port = srv.server_address[1]
    agent_url = f"http://127.0.0.1:{agent_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    static_srv = start_plugin_static_server(REPO_ROOT / "memomind")
    static_url = f"http://127.0.0.1:{static_srv.server_address[1]}"

    storage: dict[str, Any] = {}
    hud_log: list[tuple[str, str]] = []
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 390, "height": 844})
                page = ctx.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.expose_function("__pwStorageGet", lambda key: {"found": key in storage, "value": storage.get(key)})
                page.expose_function("__pwStorageSet", lambda key, value: storage.__setitem__(key, value))
                page.expose_function("__pwStorageRemove", lambda key: storage.pop(key, None))
                page.expose_function("__pwStorageClear", lambda: storage.clear())
                page.expose_function("__pwRecordHud", lambda op, text: hud_log.append((op, text)))
                page.add_init_script(BRIDGE_INIT_SCRIPT)

                page.goto(f"{static_url}/index.html", wait_until="domcontentloaded")
                page.wait_for_selector("#setup-banner:not([hidden])")

                # Open Settings, test invalid URL rejection, then connect to bundled Agent server
                page.click("#btn-open-setup")
                page.wait_for_selector("#view-settings:not([hidden])")
                page.fill("#cfg-agent-url", "http://remote.example.test:8792")
                page.click("#cfg-save")
                page.wait_for_function("document.querySelector('#cfg-feedback').textContent.includes('https://')")

                page.fill("#cfg-agent-url", agent_url)
                page.fill("#cfg-agent-key", "demo-agent-token")
                page.click("#cfg-test")
                page.wait_for_function("document.querySelector('#cfg-feedback').textContent.includes('Agent server OK')")

                page.click("#cfg-save")
                page.wait_for_selector("#view-agent:not([hidden])")
                page.wait_for_function("document.querySelectorAll('#agent-list button').length === 2")
                # Session-only default: API key must NOT be persisted in gm.storage
                assert "anvil-agent.keys.v1" not in storage, "key persisted when rememberKeys was unchecked"

                # Typed turn through /v1/agent/turn
                page.fill("#question", "Summarize today's deploy checklist")
                page.click("#send")
                page.wait_for_function("document.querySelector('#conversation').textContent.includes('Reply from assistant')")

                # Spoken turn (push-to-talk) through SDK shim + /v1/agent/turn
                page.click("#talk")
                page.wait_for_selector("#stop:not([hidden])")
                page.click("#stop")
                page.wait_for_function("document.querySelector('#conversation').textContent.includes('check build status on main')")

                # MCP memomind_glasses NOTIFY arrives on phone UI & glasses HUD via long-poll
                mcp_res = _mcp_call(agent_port, "demo-agent-token", {
                    "op": "NOTIFY",
                    "title": "Build Green",
                    "content": "Release checks passed on main.",
                    "style": "notify",
                })
                assert not mcp_res["result"]["isError"]
                page.wait_for_function("document.querySelector('#notifications').textContent.includes('Release checks passed on main.')")
                page.wait_for_function("window.__pwHudTexts.some((t) => t.includes('Release checks passed'))")
                assert any("Release checks passed" in text for op, text in hud_log if op == "updateText"), "HUD did not render NOTIFY"
                ctx.close()
                assert not page_errors, f"Unexpected page errors: {page_errors}"
            finally:
                browser.close()
    finally:
        static_srv.shutdown()
        static_srv.server_close()
        srv.shutdown()
        srv.server_close()

    print("PASS: Anvil Agent MemoMind plugin <-> bundled Agent server + MCP E2E")


if __name__ == "__main__":
    run_e2e()
