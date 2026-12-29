"""Offline batch, organization discovery and retention tests."""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import ghbackup as gb


class OrganizationTests(unittest.TestCase):
    def item(self, name, fork=False, archived=False):
        return {"full_name": "demo/" + name, "fork": fork, "archived": archived}

    def test_paginated_org_filters(self):
        pages = [([self.item("first"), self.item("fork", fork=True)], True),
                 ([self.item("archived", archived=True), self.item("second")], False)]
        with patch.dict(os.environ, {"GH_TOKEN": "fixture-only"}, clear=False), \
                patch.object(gb, "api_page", side_effect=pages) as fetch:
            self.assertEqual(gb.organization_repos("demo", True, True), ["demo/first", "demo/second"])
            self.assertEqual([call.args for call in fetch.call_args_list],
                             [("demo", 1, "fixture-only"), ("demo", 2, "fixture-only")])

    def test_api_request_headers_and_next_link_not_followed(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps([self.item("first")]).encode()
        response.headers = {"Link": '<https://untrusted.invalid/next>; rel="next"'}
        opener = Mock()
        opener.open.return_value = response
        with patch.object(gb.urllib.request, "build_opener", return_value=opener):
            records, more = gb.api_page("demo", 2, "fixture-token")
        self.assertTrue(more)
        self.assertEqual(records, [self.item("first")])
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith("https://api.github.com/orgs/demo/repos?"))
        self.assertIn("page=2", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
        self.assertIsNone(gb.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.invalid"))

    def test_api_error_does_not_log_token(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://api.github.com", 403, "fixture-token", {}, None)
        with patch.object(gb.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(gb.BackupError) as cm:
                gb.api_page("demo", 1, "fixture-token")
        self.assertIn("403", str(cm.exception))
        self.assertNotIn("fixture-token", str(cm.exception))

    def test_invalid_org_data_and_empty_page(self):
        for page in [([{"full_name": "other/repo", "fork": False, "archived": False}], False),
                     ([], True), ([{"full_name": "demo/repo"}], False)]:
            with patch.object(gb, "api_page", return_value=page):
                with self.assertRaises(gb.BackupError):
                    gb.organization_repos("demo")
        with self.assertRaises(gb.BackupError):
            gb.organization_repos("demo/other")

    def test_org_discovery_dry_run_and_explicit_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            listed = root / "repos.txt"
            listed.write_text("# comment\nDEMO/first\ndemo/second\n", encoding="utf-8")
            output = io.StringIO()
            args = ["batch", str(root / "backups"), "--repo", "demo/first",
                    "--repo-file", str(listed), "--organization", "demo", "--dry-run"]
            with patch.object(gb, "organization_repos", return_value=["demo/second", "demo/third"]), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(gb.main(args), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["summary"]["planned"], 3)
            self.assertEqual([r["repository"] for r in report["results"]],
                             ["demo/first", "demo/second", "demo/third"])
            self.assertFalse((root / "backups").exists())

    def test_discovery_failure_prevents_partial_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backups"
            with patch.object(gb, "organization_repos", side_effect=gb.BackupError("API failed")):
                with self.assertRaises(gb.BackupError):
                    gb.main(["batch", str(target), "--repo", "demo/first", "--org", "demo"])
            self.assertFalse(target.exists())


@unittest.skipUnless(shutil.which("git"), "Git required")
class BatchRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "gitconfig"
        mappings = []
        self.origins = {}
        for name in ("first", "second"):
            source = self.root / name
            source.mkdir()
            self.git(source, "init", "--initial-branch=main")
            self.git(source, "config", "user.name", "Test")
            self.git(source, "config", "user.email", "test@example.invalid")
            self.git(source, "config", "commit.gpgsign", "false")
            (source / "file.txt").write_text(name + "\n")
            self.git(source, "add", "file.txt")
            self.git(source, "commit", "-m", "initial")
            mappings.append(f'[url "{source.as_uri()}"]\n insteadOf = https://github.com/demo/{name}.git\n')
            self.origins[name] = source
        mappings.append(f'[url "{(self.root / "missing").as_uri()}"]\n insteadOf = https://github.com/demo/missing.git\n')
        self.config.write_text("".join(mappings), encoding="utf-8")
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": str(self.config), "GIT_CONFIG_NOSYSTEM": "1"}
        self.output = self.root / "backups"

    def git(self, cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args],
                                       stderr=subprocess.STDOUT).decode().strip()

    def cli(self, *args, ok=True):
        proc = subprocess.run([sys.executable, str(Path(gb.__file__).resolve()), *map(str, args)],
                              env=self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
        return proc

    def backup(self, repo="first", *args, dest=None):
        proc = self.cli("demo/" + repo, dest or self.output, "--quiet", "--no-prompt", *args)
        return Path(proc.stdout.strip())

    def test_batch_incremental_retention_per_repository(self):
        args = ["batch", self.output, "--repo", "demo/first", "--repo", "demo/second",
                "--incremental", "--bare", "--manifest-sidecar", "--keep", "1",
                "--quiet", "--no-prompt"]
        first = json.loads(self.cli(*args).stdout)
        second = json.loads(self.cli(*args).stdout)
        self.assertEqual(second["summary"]["success"], 2)
        for previous, latest in zip(first["results"], second["results"]):
            self.assertFalse(Path(previous["archive"]).exists())
            self.assertFalse(Path(previous["archive"] + ".manifest.json").exists())
            self.assertTrue(Path(latest["archive"]).exists())
            with zipfile.ZipFile(latest["archive"]) as archive:
                manifest = json.loads(archive.read(gb.MANIFEST_NAME))
            self.assertTrue(manifest["cache_reused"])
            self.assertTrue(manifest["retention_managed"])
            self.assertEqual(manifest["managed_filename"], Path(latest["archive"]).name)
        self.assertEqual(len(list((self.output / ".ghbackup-cache").glob("*.git"))), 2)

    def test_batch_failure_continues_and_fail_fast(self):
        for flag, success, skipped in [((), 1, 0), (("--fail-fast",), 0, 1)]:
            dest = self.root / ("fast" if flag else "continue")
            proc = self.cli("batch", dest, "--repo", "demo/missing", "--repo", "demo/second",
                            "--keep", "1", "--no-prompt", "--quiet", *flag, ok=False)
            summary = json.loads(proc.stdout)["summary"]
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(summary["success"], success)
            self.assertEqual(summary["skipped"], skipped)

    def test_failed_backup_never_prunes_existing(self):
        previous = self.backup("first")
        newer = self.backup("first")
        self.origins["first"].rename(self.root / "unavailable-first")
        self.cli("demo/first", self.output, "--keep", "1", "--quiet", "--no-prompt", ok=False)
        self.assertTrue(previous.exists())
        self.assertTrue(newer.exists())

    def test_prune_dry_run_and_apply_scoped(self):
        old = self.backup("first", "--manifest-sidecar")
        newest = self.backup("first", "--manifest-sidecar")
        other = self.backup("second")
        manual = self.backup("first", dest=self.output / "manual.zip")
        junk = self.output / "notes.zip"
        junk.write_bytes(b"not a backup")
        dry = json.loads(self.cli("prune", self.output, "--repo", "demo/first", "--keep", "1").stdout)
        self.assertEqual(dry["reports"][0]["candidates"][0]["path"], str(old))
        self.assertTrue(old.exists())
        self.cli("prune", self.output, "--repo", "demo/first", "--keep", "1", "--apply")
        self.assertFalse(old.exists())
        self.assertFalse(Path(str(old) + ".manifest.json").exists())
        self.assertTrue(newest.exists())
        self.assertTrue(other.exists())
        self.assertTrue(manual.exists())
        self.assertTrue(junk.exists())

    def test_retention_ignores_corrupt_unmanaged_invalid_sidecar(self):
        corrupt = self.backup("first")
        corrupt.write_bytes(b"corrupt")
        sidecar_bad = self.backup("first", "--manifest-sidecar")
        Path(str(sidecar_bad) + ".manifest.json").write_text("{}")
        manually_named = self.output / "demo_first_2020-01-01_000000Z.zip"
        self.backup("first", dest=manually_named)
        verified_old = self.backup("first")
        recent = self.backup("first")
        result = json.loads(self.cli("prune", self.output, "--keep", "1", "--apply").stdout)["reports"][0]
        self.assertFalse(verified_old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(corrupt.exists())
        self.assertTrue(sidecar_bad.exists())
        self.assertTrue(manually_named.exists())
        self.assertEqual(len(result["skipped"]), 3)

    def test_age_policy_protects_newest_and_combines_with_count(self):
        one = self.backup("first")
        two = self.backup("first")
        three = self.backup("first")
        now = datetime.now(timezone.utc) + timedelta(days=40)
        report = gb.execute_retention(self.output, 5, 30, False, now=now)
        self.assertEqual(report["kept"], [str(three)])
        self.assertEqual({r["path"] for r in report["candidates"]}, {str(one), str(two)})
        self.assertTrue(one.exists())
        self.assertTrue(two.exists())

    def test_automatic_retention_preview_and_invalid_options(self):
        one = self.backup("first")
        two = self.backup("first", "--keep", "1", "--retention-dry-run")
        self.assertTrue(one.exists())
        self.assertTrue(two.exists())
        self.cli("demo/first", self.output, "--keep", "0", ok=False)
        self.cli("demo/first", self.output, "--keep", "1", "--skip-git-check", ok=False)
        self.cli("demo/first", self.output / "explicit.zip", "--keep", "1", ok=False)

    def test_prune_batch_subdirectories(self):
        for _ in range(2):
            self.cli("batch", self.output, "--repo", "demo/first", "--repo", "demo/second",
                     "--quiet", "--no-prompt")
        dry = json.loads(self.cli("prune", self.output, "--batch", "--keep", "1").stdout)
        self.assertEqual(len(dry["reports"]), 2)
        self.cli("prune", self.output, "--batch", "--keep", "1", "--apply")
        self.assertEqual(len(list(self.output.glob("*/*.zip"))), 2)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_prune_never_follows_archive_symlink(self):
        actual = self.backup("first", dest=self.root / "outside.zip")
        self.output.mkdir()
        link = self.output / "demo_first_2020-01-01_000000Z.zip"
        link.symlink_to(actual)
        self.backup("first")
        self.cli("prune", self.output, "--keep", "1", "--apply")
        self.assertTrue(actual.exists())
        self.assertTrue(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
