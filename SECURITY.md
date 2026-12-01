# Security & Privacy Policy

## Core Invariants

1. **Offline by default:** The MemoMind plugin boots offline with zero network calls until the user configures an Agent server URL in Settings.
2. **Strict transport & credential hygiene:**
   - Remote URLs must use `https://`; plaintext `http://` is permitted strictly for loopback (`127.0.0.1` or `[::1]`).
   - Embedded credentials, query strings, fragments, and HTTP redirects (`redirect: 'error'`) are rejected.
   - Optional Bearer API keys default to **session-only in memory**. Persistence in MemoMind's per-account `gm.storage` is off by default and requires explicit opt-in.
   - Agent and Voice/STT keys are isolated across origins and dropped automatically when a server origin changes or a separate voice URL is cleared.
   - All fetches use `credentials: 'omit'`. All model/agent outputs render strictly as plain text (`textContent`).
3. **Consent-first microphone & HUD control:** Agents cannot open the glasses microphone without an explicit button press from the wearer. Control ops (`LS`, `RC`, `MR`, `ASK`) expire automatically so stale commands cannot fire later.
4. **Fail-closed server & metadata-only logs:** The standalone backend and real-time router require authentication on all `/v1/*` and `/mcp` endpoints and never log audio, transcripts, prompts, replies, questions, answers, or credentials.
5. **Non-training device terms:** Smart-glasses audio and transcripts must never be used to train, fine-tune, or evaluate models.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories rather than public issues. Never share tokens, private hostnames, or user transcripts in reports.
