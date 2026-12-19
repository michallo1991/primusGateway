import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from primus_gateway import paths
from primus_gateway.diagnostics import diagnose, ready
from primus_gateway import tokens
from primus_gateway.rest import load_tokens
from primus_gateway.storage import ensure_private_file

ROOT = Path(__file__).resolve().parents[1]


class PathsTest(unittest.TestCase):
    def test_env_override_and_default_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {paths.ENV_HOME: tmp}, clear=False):
                self.assertEqual(paths.home(), Path(tmp))
                self.assertEqual(paths.database(), Path(tmp) / "rpc.sqlite3")
                self.assertEqual(paths.token_file(), Path(tmp) / "token.json")
                self.assertEqual(paths.token_file(sheets=True), Path(tmp) / "token-sheets.json")
                self.assertEqual(paths.desktop(), Path(tmp) / "desktop")
                self.assertEqual(paths.locks(), Path(tmp) / "locks")

    def test_legacy_fallback_only_when_new_directory_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / paths.LEGACY_DIR
            current = home / paths.DEFAULT_DIR
            with patch.dict(os.environ, {paths.ENV_HOME: ""}, clear=False), \
                    patch.object(paths.Path, "home", return_value=home):
                self.assertEqual(paths.home(), current)
                legacy.mkdir()
                self.assertEqual(paths.home(), legacy)
                current.mkdir()
                self.assertEqual(paths.home(), current)


class DiagnosticsTest(unittest.TestCase):
    def test_diagnose_is_read_only_and_reports_expected_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "not-created"
            with patch.dict(os.environ, {paths.ENV_HOME: str(target)}, clear=False):
                report = diagnose()
            self.assertTrue(report["python"]["supported"])
            self.assertEqual(report["storage"]["home"], str(target))
            self.assertTrue(report["storage"]["env_override"])
            self.assertFalse(report["storage"]["exists"])
            self.assertFalse(target.exists())
            self.assertEqual(report["version"], __import__("primus_gateway").__version__)
            self.assertTrue(set(report["optional"]) == {
                "google_docs", "google_sheets", "keyring", "tkinter"})
            self.assertTrue(ready(report))

    def test_cli_version_and_diagnose(self):
        version = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--version"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=True)
        self.assertIn("Primus Gateway", version.stdout)
        result = subprocess.run(
            [sys.executable, "-m", "primus_gateway", "--diagnose"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=True)
        report = json.loads(result.stdout)
        self.assertIn("storage", report)
        self.assertIn("version", report)


class TokenHelperTest(unittest.TestCase):
    def test_create_validate_and_force_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "private" / "tokens.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(tokens.main([
                    "create", "--output", str(target), "--scopes", "read,write",
                    "--campaign-id", "demo"]), 0)
            saved = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["scopes"], ["read", "write"])
            self.assertEqual(saved[0]["campaign_id"], "demo")
            self.assertEqual(load_tokens(target)[saved[0]["token"]]["scopes"],
                             frozenset({"read", "write"}))
            self.assertIn(saved[0]["token"], out.getvalue())
            if os.name != "nt":
                self.assertEqual(target.stat().st_mode & 0o077, 0)
            # Existing token files are not silently overwritten.
            self.assertEqual(tokens.main(["create", "--output", str(target)]), 1)
            old = saved[0]["token"]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tokens.main([
                    "create", "--output", str(target), "--scopes", "read", "--force"]), 0)
            new = json.loads(target.read_text(encoding="utf-8"))[0]
            self.assertEqual(new["scopes"], ["read"])
            self.assertNotEqual(new["token"], old)
            check = io.StringIO()
            with contextlib.redirect_stdout(check):
                self.assertEqual(tokens.main(["check", "--tokens", str(target)]), 0)
            self.assertIn("1 token", check.getvalue())

    def test_invalid_scopes_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                tokens.create(path=Path(tmp) / "tokens.json", scopes=["admin"])

    def test_private_file_helper_creates_missing_file_with_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "private" / "new-token.json"
            ensure_private_file(target)
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_text(encoding="utf-8"), "")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertFalse(target.with_name(target.name + ".tmp").exists())


class ReleaseMetadataTest(unittest.TestCase):
    def test_package_version_and_release_label_are_consistent(self):
        import primus_gateway
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), primus_gateway.__version__)
        self.assertEqual(primus_gateway.__version__, "0.6.0a2")
        self.assertEqual(primus_gateway.VERSION_LABEL, "0.6.0-alpha.2")
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("0.6.0-alpha.2", changelog)
        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("recursive-include examples *.py *.md", manifest)


if __name__ == "__main__":
    unittest.main()
