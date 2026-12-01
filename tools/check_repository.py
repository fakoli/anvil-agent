#!/usr/bin/env python3
"""Heuristic source-only and public-boundary guard for Anvil Agent."""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import subprocess

DENIED_DIRS = {
    "private", "datasets", "checkpoints", "outputs", "credentials", "secrets",
    ".build", "node_modules", "__pycache__", "target", "dist", "site", "vendor",
}
DENIED_SUFFIXES = {
    ".wav", ".aiff", ".mp3", ".m4a", ".ogg", ".opus", ".mmpkg", ".gmp",
    ".safetensors", ".ckpt", ".pt", ".pth", ".gguf", ".db", ".sqlite", ".sqlite3",
    ".pem", ".p12", ".key", ".jsonl",
}
PATTERNS = {
    "private-key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "github-token": re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,}"),
    "aws-access-key": re.compile(rb"AKIA[A-Z0-9]{16}"),
    "provider-key": re.compile(rb"sk-(?:proj-|ant-)[A-Za-z0-9_-]{24,}"),
    "openai-key": re.compile(rb"(?<![A-Za-z0-9_-])sk-(?:svcacct-|admin-)?[A-Za-z0-9_-]{32,}"),
    "google-api-key": re.compile(rb"AIza[0-9A-Za-z_-]{35}"),
    "perplexity-key": re.compile(rb"pplx-[A-Za-z0-9]{40,}"),
    "npm-token": re.compile(rb"npm_[A-Za-z0-9]{36}"),
    "huggingface-token": re.compile(rb"hf_[A-Za-z0-9]{30,}"),
    "slack-token": re.compile(rb"xox[abposr]-[A-Za-z0-9-]{10,}"),
    "assigned-secret": re.compile(
        rb'(?i:api[_-]?key|secret|token|password)["\']?\s*[:=]\s*["\']'
        rb'(?=[^"\'\s]*[0-9])(?=[^"\'\s]*[A-Z])[A-Za-z0-9_/+=]{24,}["\']'
    ),
    "tailnet-host": re.compile(rb"\b[a-z0-9-]+\.ts\.net\b", re.IGNORECASE),
    "mdns-host": re.compile(rb"\b[a-z0-9-]+\.local\b", re.IGNORECASE),
    "cgnat-ip": re.compile(rb"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    "rfc1918-ip": re.compile(rb"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"),
    "local-home-path": re.compile(rb"/(?:Users|home)/[A-Za-z0-9._-]+/"),
}
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
MAX_SCREENSHOT_BYTES = 512 * 1024


def is_allowed_screenshot(name: str, data: bytes) -> bool:
    p = pathlib.PurePosixPath(name)
    return (
        len(p.parts) == 3
        and p.parts[0] == "docs"
        and p.parts[1] == "screenshots"
        and p.suffix.lower() == ".png"
        and data.startswith(PNG_HEADER)
        and len(data) <= MAX_SCREENSHOT_BYTES
    )


def path_issues(name: str) -> list[str]:
    p = pathlib.PurePosixPath(name)
    is_env = p.name == ".env" or p.name.endswith(".env") or (p.name.startswith(".env.") and not p.name.endswith(".example"))
    if any(x in DENIED_DIRS for x in p.parts) or p.suffix.lower() in DENIED_SUFFIXES or is_env:
        return ["private/generated/vendor path"]
    return []


def content_issues(data: bytes, name: str | None = None) -> list[str]:
    allow_bin = bool(name and is_allowed_screenshot(name, data))
    issues = [] if allow_bin else (["binary content"] if b"\0" in data else [])
    if not allow_bin:
        issues.extend(label for label, pattern in PATTERNS.items() if pattern.search(data))
    return issues


def git(*args: str, cwd: pathlib.Path | None = None) -> bytes:
    return subprocess.check_output(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
    )


def scan_repo(*, history: bool = False, cwd: pathlib.Path | None = None) -> tuple[list[tuple[str, str]], int, int]:
    root = cwd or pathlib.Path.cwd()
    findings: list[tuple[str, str]] = []
    blobs: set[tuple[str, str]] = set()
    paths: set[str] = set()

    # Always scan currently tracked/staged files in the working tree.
    for raw in git("ls-files", "-z", cwd=root).split(b"\0"):
        if not raw:
            continue
        name = raw.decode()
        paths.add(name)
        p = root / name
        if p.is_symlink():
            findings.append((name, "symlink requires manual review"))
        elif p.is_file():
            for reason in content_issues(p.read_bytes(), name):
                findings.append((name, reason))

    # Additionally scan all reachable commits when --history is requested.
    if history:
        for commit in git("rev-list", "--exclude=refs/stash", "--all", cwd=root).decode().splitlines():
            for row in git("ls-tree", "-r", "-z", commit, cwd=root).split(b"\0"):
                if not row:
                    continue
                info, name_b = row.split(b"\t", 1)
                mode, kind, oid = info.split()
                name = name_b.decode()
                paths.add(name)
                if mode == b"120000":
                    findings.append((name, "symlink requires manual review"))
                if kind == b"blob":
                    blobs.add((oid.decode(), name))

    for name in paths:
        for reason in path_issues(name):
            findings.append((name, reason))
    for oid, name in blobs:
        for reason in content_issues(git("cat-file", "blob", oid, cwd=root), name):
            findings.append((name, reason))
    return sorted(set(findings)), len(paths), len(blobs)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--history", action="store_true")
    args = parser.parse_args()
    findings, path_count, blob_count = scan_repo(history=args.history)
    for name, reason in findings:
        print(f"{name}: {reason}")
    print(f"Checked {path_count} paths, {blob_count} historical blobs; {len(findings)} findings. Heuristics only; human review still required.")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
