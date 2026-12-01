# Contributing to Anvil Agent

Thank you for contributing to Anvil Agent!

## Repository Setup

```sh
git config user.name fakoli
git config user.email fakoli@users.noreply.github.com
git config commit.gpgsign false
```

## Public Boundary Rules

- Never commit personal hostnames, private tailnet/LAN IPs, real email addresses, credentials, audio recordings, or third-party proprietary SDK bundles (such as MemoMind's `gm-plugin-web-sdk.esm.js`).
- Use `127.0.0.1` (never `localhost`) and RFC 2606 domains (`*.example.test`) in tests, configs, and docs.
- Keep `memomind/` plain-text-only (`textContent`, never `innerHTML`) with `credentials: 'omit'` and `redirect: 'error'`.

## Local Verification

Run all checks before opening a pull request:

```sh
python3 tools/check_repository.py --history
python3 -m unittest discover -s tests -v
node --test tools/test_memomind_config.mjs
uv run --with playwright python3 tools/test_memomind_playwright.py
```

All tests are synthetic, CPU-only, and require zero live servers or credentials.
