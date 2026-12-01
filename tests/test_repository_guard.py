"""Tests for the heuristic repository and public-boundary guard."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import check_repository  # noqa: E402


class RepositoryGuardTests(unittest.TestCase):
    def test_vendor_and_secret_paths_rejected(self):
        self.assertTrue(check_repository.path_issues("memomind/vendor/gm-plugin-web-sdk.esm.js"))
        self.assertTrue(check_repository.path_issues("deploy/runtime.env"))
        self.assertTrue(check_repository.path_issues("dist/anvil-agent-0.3.0.mmpkg"))
        self.assertFalse(check_repository.path_issues("deploy/env.example"))
        self.assertFalse(check_repository.path_issues("memomind/plugin.js"))

    def test_valid_docs_screenshot_allowed_and_other_binary_rejected(self):
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        self.assertEqual(check_repository.content_issues(png, "docs/screenshots/demo.png"), [])
        self.assertIn("binary content", check_repository.content_issues(png, "memomind/demo.png"))
        self.assertIn("binary content", check_repository.content_issues(b"not-a-png\x00", "docs/screenshots/bad.png"))

    def test_private_hosts_and_tokens_rejected(self):
        self.assertIn("tailnet-host", check_repository.content_issues(b"https://box.tail1234." + b"ts.net"))
        self.assertIn("mdns-host", check_repository.content_issues(b"http://macbook." + b"local:8792"))
        self.assertIn("cgnat-ip", check_repository.content_issues(b"http://100." + b"64.1.20:8792"))
        self.assertIn("rfc1918-ip", check_repository.content_issues(b"http://192." + b"168.1.50:8792"))
        self.assertIn("local-home-path", check_repository.content_issues(b"/Us" + b"ers/exampleuser/secret"))
        self.assertEqual(check_repository.content_issues(b"https://agent.example.test:8455"), [])

    def test_history_mode_still_scans_staged_working_tree_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            subprocess.check_call(["git", "init", "-b", "main"], cwd=repo, stdout=subprocess.DEVNULL)
            bad = repo / "staged.txt"
            bad.write_bytes(b"https://box.tail1234." + b"ts.net\n")
            subprocess.check_call(["git", "add", "staged.txt"], cwd=repo)
            findings, path_count, _ = check_repository.scan_repo(history=True, cwd=repo)
            self.assertEqual(path_count, 1)
            self.assertIn(("staged.txt", "tailnet-host"), findings)


if __name__ == "__main__":
    unittest.main()
