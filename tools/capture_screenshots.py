#!/usr/bin/env python3
"""Capture synthetic-data screenshots of the Anvil Agent MemoMind plugin into docs/screenshots/."""
from __future__ import annotations

import pathlib
import sys
import threading

from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "server"))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from anvil_agent_server import service  # noqa: E402
from test_memomind_playwright import BRIDGE_INIT_SCRIPT, _mcp_call, start_plugin_static_server  # noqa: E402


def main() -> None:
    out_dir = REPO_ROOT / "docs" / "screenshots"
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = service.AgentConfig(
        router_url="http://127.0.0.1:8000",
        router_key="synthetic-router-key",
        allowed_logins=frozenset(),
        client_token="demo-token",
        listen_host="127.0.0.1",
        listen_port=0,
        backends={
            "assistant": service.Backend(kind="openai-chat", label="Assistant", url="http://127.0.0.1:8000", key="rk", model="assistant-llm"),
            "hermes": service.Backend(kind="hermes-api", label="Hermes", url="http://127.0.0.1:8642", key="hk", session="anvil-agent"),
            "pi": service.Backend(kind="pi-web", label="Pi", url="http://127.0.0.1:8765", key="pk", session="default"),
        },
    )

    def fake_ask(agent_id: str, text: str) -> tuple[str, str, str]:
        if "checklist" in text.lower():
            return "All three release gates are green. Ready to publish the tag when you are.", "sess-1", "stop"
        return "You have two design reviews at 10:00 AM and a release sync at 2:00 PM.", "sess-1", "stop"

    srv = service.make_server(cfg, transcribe=lambda _: "", ask=fake_ask)
    agent_port = srv.server_address[1]
    agent_url = f"http://127.0.0.1:{agent_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    static_srv = start_plugin_static_server(REPO_ROOT / "memomind")
    static_url = f"http://127.0.0.1:{static_srv.server_address[1]}"

    storage = {
        "anvil-agent.config.v1": {
            "agentUrl": agent_url,
            "voiceUrl": "",
            "defaultAgent": "hermes",
            "rememberKeys": True,
        },
        "anvil-agent.keys.v1": {
            "agentKey": "demo-token",
            "voiceKey": "",
        },
    }

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
                page = ctx.new_page()
                page.expose_function("__pwStorageGet", lambda key: {"found": key in storage, "value": storage.get(key)})
                page.expose_function("__pwStorageSet", lambda key, value: storage.__setitem__(key, value))
                page.expose_function("__pwStorageRemove", lambda key: storage.pop(key, None))
                page.expose_function("__pwStorageClear", lambda: storage.clear())
                page.expose_function("__pwRecordHud", lambda op, text: None)
                page.add_init_script(BRIDGE_INIT_SCRIPT)

                page.goto(f"{static_url}/index.html", wait_until="domcontentloaded")
                page.wait_for_function("document.querySelectorAll('#agent-list button').length === 3")

                def mask_display_host() -> None:
                    page.evaluate("""() => {
                        const foot = document.querySelector('#foot');
                        if (foot) foot.textContent = 'Connected to agent.example.test:8455 · Audio and replies stay on your own server.';
                        document.querySelectorAll('#notifications .meta, #notifications time, #notifications small').forEach((el) => {
                            if (/\\d{1,2}\\/\\d{1,2}\\/\\d{4}|202\\d/.test(el.textContent || '')) {
                                el.textContent = 'Apr 15, 2026, 2:22 PM';
                            }
                        });
                    }""")

                # Main ready view
                page.wait_for_timeout(150)
                mask_display_host()
                page.screenshot(path=str(out_dir / "memomind-agent-main.png"), full_page=True)

                # Conversation + MCP NOTIFY view
                page.fill("#question", "What is on my schedule today?")
                page.click("#send")
                page.wait_for_function("document.querySelector('#conversation').textContent.includes('design reviews')")
                page.fill("#question", "Check the release checklist status.")
                page.click("#send")
                page.wait_for_function("document.querySelector('#conversation').textContent.includes('release gates are green')")

                _mcp_call(agent_port, "demo-token", {
                    "op": "NOTIFY",
                    "title": "CI Check Passed",
                    "content": "All 18 checks passed on main. Ready to tag v0.3.0.",
                    "style": "task",
                })
                page.wait_for_function("document.querySelector('#notifications').textContent.includes('All 18 checks passed')")
                page.wait_for_timeout(150)
                mask_display_host()
                page.screenshot(path=str(out_dir / "memomind-agent-conversation.png"), full_page=True)

                # Settings view
                page.click("#btn-settings")
                page.wait_for_selector("#view-settings:not([hidden])")
                page.fill("#cfg-agent-url", "https://agent.example.test:8455")
                page.fill("#cfg-voice-url", "https://scribe.example.test:8454")
                page.wait_for_timeout(150)
                mask_display_host()
                page.screenshot(path=str(out_dir / "memomind-agent-settings.png"), full_page=True)
                ctx.close()
            finally:
                browser.close()
    finally:
        static_srv.shutdown()
        static_srv.server_close()
        srv.shutdown()
        srv.server_close()

    for img in sorted(out_dir.glob("*.png")):
        print(f"CAPTURED {img.relative_to(REPO_ROOT)} ({img.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
