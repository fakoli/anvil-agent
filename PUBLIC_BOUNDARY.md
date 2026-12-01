# Public Boundary

This repository contains only public-safe code, synthetic tests, deployment templates, and generic documentation for Anvil Agent:

- `memomind/`: MemoMind One smart-glasses Web plugin source (excluding MemoMind's proprietary PhoneSDK bundle, which developers install locally into the git-ignored `memomind/vendor/` folder).
- `server/`: Standalone stdlib-only Python 3.11+ Anvil Agent gateway, MCP `memomind_glasses` bridge, and real-time STT/LLM capability router.
- `deploy/`: Hardened Docker and Docker Compose deployment templates with placeholder variables only.
- `docs/`, `tools/`, `tests/`: Generic documentation, synthetic-data screenshots under `docs/screenshots/`, and zero-secret tests.

Never commit credentials, `.env` files, personal transcripts/recordings, machine names, tailnet/LAN addresses, private repository names, or proprietary third-party SDK bundles.
