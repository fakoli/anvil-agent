# Anvil Agent

Self-hosted voice agent gateway, MCP smart-glasses bridge (`memomind_glasses`), real-time STT/LLM capability router, and MemoMind One smart-glasses plugin.

Speak or type from your **MemoMind One** smart glasses to any self-hosted AI agent — **Hermes**, **Pi**, or any **OpenAI-compatible LLM** (Ollama, vLLM, SGLang, llama.cpp, OpenAI) — and let your agents send notifications, teleprompter pages, live captions, or quick questions back to your glasses HUD over **MCP (`POST /mcp`)**.

## Screenshots (MemoMind One Plugin)

| Ready & Agent Switcher | Conversation & MCP Notify | Settings |
| --- | --- | --- |
| ![Ready view](docs/screenshots/memomind-agent-main.png) | ![Conversation view](docs/screenshots/memomind-agent-conversation.png) | ![Settings view](docs/screenshots/memomind-agent-settings.png) |

## What's Inside

- **`memomind/`** — MemoMind One smart-glasses Web plugin (`0.3.0`) built for MemoMind's PhoneSDK (`GM Web Bridge v2`). Starts offline by default, renders all model output as plain text, and never stores raw keys unless you opt in.
- **`server/`** — Standalone, stdlib-only Python 3.11+ package (`anvil-agent-server`) providing:
  - **Anvil Agent gateway (`:8792`)** — `/v1/agents`, `/v1/agent/turn`, `/v1/memos/preview` (ephemeral live captions), `/v1/glasses/{events,answer,notify}`, and Streamable HTTP **MCP (`POST /mcp`)** exposing `memomind_glasses`. Stores no conversation data on disk.
  - **Real-time capability router (`:8000`)** — Serving-engine-agnostic explicit router for `/v1/audio/transcriptions` (supporting both OpenAI multipart and JSON STT envelopes) and `/v1/chat/completions`, with zero hidden fallback.
- **`deploy/`** — Hardened, non-root `Dockerfile`, `docker-compose.yml` (`realtime-router` + `anvil-agent` + optional `--profile tls` `caddy`), and example configs.

## Quick Start

### 1. Deploy the Backend & Real-Time Router with Docker Compose

Keep secrets and custom configs outside the repository:

```sh
mkdir -p ~/.config/anvil-agent && chmod 700 ~/.config/anvil-agent
cp deploy/env.example ~/.config/anvil-agent/runtime.env && chmod 600 ~/.config/anvil-agent/runtime.env
cp deploy/router.example.toml ~/.config/anvil-agent/router.toml
cp deploy/agent.example.toml ~/.config/anvil-agent/agent.toml
# Generate strong tokens (`openssl rand -hex 32`) in runtime.env and set your STT/LLM URLs in router.toml
AGENT_ROUTER_CONFIG=~/.config/anvil-agent/router.toml \
AGENT_CONFIG=~/.config/anvil-agent/agent.toml \
  docker compose -f deploy/docker-compose.yml --env-file ~/.config/anvil-agent/runtime.env up --build -d
```

Verify health on loopback:

```sh
curl -sS http://127.0.0.1:8792/healthz
```

### 2. Run the Verification Suite

All checks are hermetic, CPU-only, and zero-secret:

```sh
# Repository guard, backend, MCP bridge, and real-time router tests
python3 tools/check_repository.py
python3 -m unittest discover -s tests -v

# MemoMind plugin config & syntax checks
node --test tools/test_memomind_config.mjs
node --check memomind/*.js memomind/setup-sdk.mjs

# End-to-end Playwright test (MemoMind plugin <-> bundled Agent server + MCP)
uv run --with playwright python3 tools/test_memomind_playwright.py
```

## Documentation

- [Getting Started](docs/getting-started.md) — First-run setup for backend, glasses plugin, and MCP clients.
- [Deployment Guide](docs/deployment.md) — Docker Compose, built-in Caddy HTTPS, native Python, Tailscale Serve, Hermes/Pi backends, and Anvil Serving router integration.
- [MemoMind Plugin Guide](docs/memomind-plugin.md) — Local PhoneSDK installation (excluded from git), Plugin Studio workflow, `.mmpkg` packaging, and button gestures.
- [MCP Glasses Control](docs/mcp-glasses.md) — Connecting agents to `POST /mcp` and using `memomind_glasses` op codes (`NOTIFY`, `TP`, `LS`, `RC`, `MR`, `ASK`, `STATUS`).
- [API & Router Reference](docs/api.md) — Endpoints, authentication, and real-time route mapping.
- [Security](SECURITY.md) & [Public Boundary](PUBLIC_BOUNDARY.md).

## License

[MIT](LICENSE)
