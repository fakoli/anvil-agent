# AGENTS.md — Anvil Agent

Read `README.md`, `PUBLIC_BOUNDARY.md`, `SECURITY.md`, and `CONTRIBUTING.md` before making changes.

- **Public repository hygiene:** Never commit personal names, private hostnames, tailnet/LAN IPs, credentials, audio files, or MemoMind's proprietary `gm-plugin-web-sdk.esm.js` bundle (`memomind/vendor/` is git-ignored).
- **Stdlib-only server:** Keep `server/anvil_agent_server/` free of third-party Python dependencies (`ffmpeg` is the only external runtime binary for Ogg Opus decoding).
- **Direct-only explicit routing:** Keep `router.py` serving-engine agnostic with explicit route mappings and zero hidden fallback or model substitution.
- **Loopback URLs:** Use `127.0.0.1`, never `localhost`, in configs, fixtures, docs, and tests.
- **Security invariants:** Keep `memomind/` offline by default, plain-text-only (`textContent`), `credentials: 'omit'`, `redirect: 'error'`, and session-only API keys unless explicitly opted into `gm.storage`.
- **Verification:** Run `python3 tools/check_repository.py`, `python3 -m unittest discover -s tests -v`, `node --test tools/test_memomind_config.mjs`, and `uv run --with playwright python3 tools/test_memomind_playwright.py` before merging.
