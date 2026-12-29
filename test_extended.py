"""Optional feature integration tests; local Git/LFS/GPG and mocked API only."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import ghbackup as gb


def has_lfs():
    return bool(shutil.which("git") and subprocess.run(
        ["git", "lfs", "version"], capture_output=True).returncode == 0)


def has_gpg():
    if not shutil.which("gpg"):
        return False
    # Some restricted executors prohibit the GnuPG agent IPC socket. Hosted
    # CI explicitly requires the real encryption tests on Linux.
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "plain").write_bytes(b"fixture")
            gb.gpg_transform(root / "plain", root / "cipher.gpg", "fixture", True)
        return True
    except (gb.BackupError, OSError):
        return False


GPG_AVAILABLE = has_gpg()


class ExternalToolTests(unittest.TestCase):
    def test_required_external_tools(self):
        if os.environ.get("GHBACKUP_REQUIRE_GPG_TEST") == "1":
            self.assertTrue(GPG_AVAILABLE, "CI requires GnuPG and working agent IPC")
        if os.environ.get("GHBACKUP_REQUIRE_LFS_TEST") == "1":
            self.assertTrue(has_lfs(), "CI requires Git LFS")


class MetadataTests(unittest.TestCase):
    def records(self, endpoint, params, token):
        if endpoint.endswith("/issues"):
            return [{"number": 1, "title": "Issue"}, {"number": 2, "pull_request": {}}]
        if endpoint.endswith("/pulls"):
            return [{"number": 2, "title": "Pull"}]
        if endpoint.endswith("/releases"):
            return [{"id": 3, "tag_name": "v1"}]
        if endpoint.endswith("/reviews"):
            return [{"id": 4, "body": "review"}]
        if endpoint.endswith("/assets"):
            return [{"id": 5, "name": "binary.zip", "size": 20}]
        if endpoint.endswith("/comments"):
            return [{"id": 6, "body": "comment"}]
        raise AssertionError(endpoint)

    def test_paginated_metadata_and_filter(self):
        with patch.object(gb, "github_api_request", side_effect=[([{"id": 1}], True),
                                                               ([{"id": 2}], False)]) as request:
            self.assertEqual(gb.metadata_api_list("/repos/demo/repo/issues", {"state": "all"}, "token"),
                             [{"id": 1}, {"id": 2}])
            self.assertIn("page=2", request.call_args.args[0])
        with tempfile.TemporaryDirectory() as tmp:
            gitdir = Path(tmp)
            with patch.object(gb, "metadata_api_list", side_effect=self.records):
                meta = gb.metadata_export(gitdir, "demo", "repo")
            folder = gitdir / meta["directory"]
            self.assertEqual(meta["counts"], {"issues": 1, "pull-requests": 1, "releases": 1})
            issue = json.loads((folder / "issues.json").read_text())[0]
            self.assertEqual(issue["number"], 1)
            self.assertEqual(issue["ghbackup_comments"][0]["body"], "comment")
            pull = json.loads((folder / "pull-requests.json").read_text())[0]
            self.assertEqual(pull["ghbackup_reviews"][0]["body"], "review")
            self.assertEqual(pull["ghbackup_review_comments"][0]["body"], "comment")
            release = json.loads((folder / "releases.json").read_text())[0]
            self.assertEqual(release["ghbackup_assets"][0]["name"], "binary.zip")
            self.assertFalse((folder / "binary.zip").exists())

    def test_metadata_pagination_rejects_empty_next(self):
        with patch.object(gb, "github_api_request", return_value=([], True)):
            with self.assertRaises(gb.BackupError):
                gb.metadata_api_list("/repos/demo/repo/issues", {}, None)


@unittest.skipUnless(shutil.which("git"), "Git required")
class ExtendedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / "gitconfig"
        self.config.write_text("", encoding="utf-8")
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": str(self.config), "GIT_CONFIG_NOSYSTEM": "1"}
        self.origin = self.init_repo("source", "hello")
        self.map_repo("demo/repo", self.origin)

    def git(self, cwd, *args, env=None):
        return subprocess.check_output(["git", "-C", str(cwd), *map(str, args)],
                                       stderr=subprocess.STDOUT, env=env or self.env).decode().strip()

    def init_repo(self, name, text):
        folder = self.root / name
        folder.mkdir()
        self.git(folder, "init", "--initial-branch=main")
        self.git(folder, "config", "user.name", "Test")
        self.git(folder, "config", "user.email", "test@example.invalid")
        self.git(folder, "config", "commit.gpgsign", "false")
        (folder / "file.txt").write_text(text + "\n")
        self.git(folder, "add", "file.txt")
        self.git(folder, "commit", "-m", "initial")
        return folder

    def map_repo(self, slug, path):
        with self.config.open("a", encoding="utf-8") as dst:
            dst.write(f'[url "{path.as_uri()}"]\n insteadOf = https://github.com/{slug}.git\n')

    def cli(self, *args, ok=True, env=None):
        proc = subprocess.run([sys.executable, str(Path(gb.__file__).resolve()), *map(str, args)],
                              env=env or self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
        return proc

    def backup(self, filename, *args, env=None):
        proc = self.cli("demo/repo", self.root / filename, "--quiet", "--no-prompt", *args, env=env)
        return Path(proc.stdout.strip())

    def manifest(self, path, env=None):
        return json.loads(self.cli("manifest", path, "--quiet", env=env).stdout)

    def gitlink(self, parent, child, path, url):
        commit = self.git(child, "rev-parse", "HEAD")
        # Build .gitmodules and a gitlink directly, without calling submodule update.
        modules = parent / ".gitmodules"
        with modules.open("a", encoding="utf-8") as dst:
            dst.write(f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n')
        self.git(parent, "add", ".gitmodules")
        self.git(parent, "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
        self.git(parent, "commit", "-m", "add submodule")
        return commit

    def test_recursive_pinned_submodules_offline_restore(self):
        nested = self.init_repo("nested", "nested")
        sub = self.init_repo("sub", "submodule")
        self.map_repo("demo/nested", nested)
        self.map_repo("demo/sub", sub)
        nested_oid = self.gitlink(sub, nested, "deps/nested", "../nested.git")
        sub_oid = self.gitlink(self.origin, sub, "vendor/sub", "../sub.git")
        # Remote sub HEAD can move after the parent pins it.
        (sub / "file.txt").write_text("newer\n")
        self.git(sub, "commit", "-am", "move head")
        archive = self.backup("submodules.zip", "--submodules")
        records = self.manifest(archive)["extensions"]["submodules"]
        self.assertEqual([(i["path"], i["commit"]) for i in records],
                         [("vendor/sub", sub_oid), ("vendor/sub/deps/nested", nested_oid)])
        for p in (sub, nested, self.origin):
            p.rename(self.root / ("unavailable-" + p.name))
        restored = Path(self.cli("restore", archive, self.root / "restored",
                                "--checkout-submodules", "--quiet").stdout.strip())
        self.assertEqual((restored / "vendor/sub/file.txt").read_text(), "submodule\n")
        self.assertEqual((restored / "vendor/sub/deps/nested/file.txt").read_text(), "nested\n")
        self.assertEqual(self.git(restored / "vendor/sub", "rev-parse", "HEAD"), sub_oid)

    def test_bare_submodule_mirror_and_safe_url(self):
        sub = self.init_repo("sub", "sub")
        self.map_repo("demo/sub", sub)
        oid = self.gitlink(self.origin, sub, "sub", "https://github.com/demo/sub.git")
        archive = self.backup("bare.zip", "--bare", "--submodules")
        record = self.manifest(archive)["extensions"]["submodules"][0]
        restored = Path(self.cli("restore", archive, self.root / "restored", "--quiet").stdout.strip())
        mirror = restored / "ghbackup-data/submodules" / record["mirror"]
        self.assertEqual(self.git(mirror, "rev-parse", "HEAD"), oid)
        with self.assertRaises(gb.BackupError):
            gb.submodule_url("https://github.com/demo/repo.git", "file:///etc", False)
        with self.assertRaises(gb.BackupError):
            gb.submodule_url("https://github.com/demo/repo.git", "https://evil.invalid/repo.git", False)
        self.cli("restore", archive, self.root / "no-checkout", "--checkout-submodules", ok=False)
        self.assertFalse((self.root / "no-checkout").exists())

    def test_submodule_failure_atomic(self):
        sub = self.init_repo("sub", "sub")
        self.gitlink(self.origin, sub, "sub", "file:///untrusted")
        target = self.root / "failed.zip"
        self.cli("demo/repo", target, "--submodules", "--no-prompt", ok=False)
        self.assertFalse(target.exists())

    @unittest.skipUnless(has_lfs(), "Git LFS not installed")
    def test_lfs_history_and_offline_checkout(self):
        self.git(self.origin, "lfs", "install", "--local")
        self.git(self.origin, "lfs", "track", "*.bin")
        first, second = b"old binary data\x00", b"new binary data\x01"
        (self.origin / "data.bin").write_bytes(first)
        self.git(self.origin, "add", ".gitattributes", "data.bin")
        self.git(self.origin, "commit", "-m", "old LFS data")
        (self.origin / "data.bin").write_bytes(second)
        self.git(self.origin, "add", "data.bin")
        self.git(self.origin, "commit", "-m", "new LFS data")
        # File-based LFS endpoint with real objects; no external API/network.
        remote = self.root / "lfs-remote.git"
        self.git(self.root, "clone", "--bare", self.origin, remote)
        shutil.copytree(self.origin / ".git/lfs/objects", remote / "lfs/objects")
        self.config.write_text("", encoding="utf-8")
        self.map_repo("demo/repo", remote)
        archive = self.backup("lfs.zip", "--lfs")
        inventory = self.manifest(archive)["extensions"]["lfs"]
        self.assertEqual(inventory["objects"], {
            hashlib.sha256(first).hexdigest(): len(first), hashlib.sha256(second).hexdigest(): len(second)})
        remote.rename(self.root / "unavailable-remote")
        restored = Path(self.cli("restore", archive, self.root / "restored",
                                "--checkout-lfs", "--quiet").stdout.strip())
        self.assertEqual((restored / "data.bin").read_bytes(), second)
        old_oid = hashlib.sha256(first).hexdigest()
        self.assertEqual((restored / ".git/lfs/objects" / old_oid[:2] / old_oid[2:4] /
                          old_oid).read_bytes(), first)

    @unittest.skipUnless(has_lfs(), "Git LFS not installed")
    def test_lfs_inside_pinned_submodule(self):
        sub = self.init_repo("lfs-sub", "submodule")
        self.git(sub, "lfs", "install", "--local")
        self.git(sub, "lfs", "track", "*.bin")
        data = b"submodule LFS binary\x00"
        (sub / "content.bin").write_bytes(data)
        self.git(sub, "add", ".gitattributes", "content.bin")
        self.git(sub, "commit", "-m", "LFS data")
        remote = self.root / "sub-remote.git"
        self.git(self.root, "clone", "--bare", sub, remote)
        shutil.copytree(sub / ".git/lfs/objects", remote / "lfs/objects")
        self.map_repo("demo/sub", remote)
        self.gitlink(self.origin, sub, "sub", "../sub.git")
        archive = self.backup("sub-lfs.zip", "--submodules", "--lfs")
        record = self.manifest(archive)["extensions"]["submodules"][0]
        self.assertEqual(record["lfs"]["count"], 1)
        remote.rename(self.root / "unavailable-sub-remote")
        restored = Path(self.cli("restore", archive, self.root / "restored",
                                "--checkout-submodules", "--checkout-lfs", "--quiet").stdout.strip())
        self.assertEqual((restored / "sub/content.bin").read_bytes(), data)

    @unittest.skipUnless(GPG_AVAILABLE, "GnuPG or agent IPC unavailable")
    def test_encrypt_verify_restore_sidecar_and_wrong_passphrase(self):
        env = {**self.env, "GHBACKUP_PASSPHRASE": "fixture-long-passphrase-not-a-user-secret"}
        archive = self.backup("encrypted.zip", "--encrypt", "--manifest-sidecar", "--sha256", env=env)
        self.assertEqual(archive.name, "encrypted.zip.gpg")
        self.assertFalse((self.root / "encrypted.zip").exists())
        self.assertFalse(zipfile.is_zipfile(archive))
        sidecar = Path(str(archive) + ".manifest.json.gpg")
        self.assertTrue(sidecar.exists())
        self.assertFalse(Path(str(archive) + ".manifest.json").exists())
        manifest = self.manifest(archive, env)
        self.assertEqual(manifest["encrypted"], "openpgp-aes256")
        digest = gb.sha256_file(archive)
        self.cli("verify", archive, "--sha256", digest, "--quiet", env=env)
        wrong = {**env, "GHBACKUP_PASSPHRASE": "incorrect"}
        self.cli("restore", archive, self.root / "wrong", "--quiet", ok=False, env=wrong)
        self.assertFalse((self.root / "wrong").exists())
        restored = Path(self.cli("restore", archive, self.root / "restored", "--sha256", digest,
                                "--quiet", env=env).stdout.strip())
        self.assertEqual((restored / "file.txt").read_text(), "hello\n")
        with gb.plaintext_file(sidecar, env["GHBACKUP_PASSPHRASE"]) as stream:
            meta = json.load(stream)
        self.assertEqual(meta["archive"]["sha256"], digest)
        # Flip a ciphertext byte and require a decryption failure.
        damaged = self.root / "damaged.zip.gpg"
        data = bytearray(archive.read_bytes())
        data[len(data)//2] ^= 1
        damaged.write_bytes(data)
        self.cli("verify", damaged, "--quiet", env=env, ok=False)

    @unittest.skipUnless(GPG_AVAILABLE, "GnuPG or agent IPC unavailable")
    def test_encrypted_retention(self):
        env = {**self.env, "GHBACKUP_PASSPHRASE": "fixture-retention-passphrase"}
        folder = self.root / "managed"
        one = self.backup("managed", "--encrypt", "--manifest-sidecar", env=env)
        two = self.backup("managed", "--encrypt", "--manifest-sidecar", "--keep", "1", env=env)
        self.assertFalse(one.exists())
        self.assertFalse(Path(str(one) + ".manifest.json.gpg").exists())
        self.assertTrue(two.exists())
        no_secret = {k: v for k, v in env.items() if k != "GHBACKUP_PASSPHRASE"}
        report = json.loads(self.cli("prune", folder, "--keep", "1", "--apply", env=no_secret).stdout)
        self.assertEqual(len(report["reports"][0]["skipped"]), 1)
        self.assertTrue(two.exists())

    def test_metadata_in_archive_and_error_cleanup(self):
        with patch.dict(os.environ, self.env, clear=True), patch.object(
                gb, "metadata_api_list", side_effect=MetadataTests().records):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gb.main(["demo/repo", str(self.root / "meta.zip"), "--metadata", "--quiet"]), 0)
        restored = Path(self.cli("restore", self.root / "meta.zip", self.root / "restored",
                                "--quiet").stdout.strip())
        self.assertTrue((restored / ".git/ghbackup-data/github/issues.json").is_file())
        with patch.dict(os.environ, self.env, clear=True), patch.object(
                gb, "metadata_api_list", side_effect=gb.BackupError("API error")):
            with self.assertRaises(gb.BackupError):
                gb.main(["demo/repo", str(self.root / "failure.zip"), "--metadata", "--quiet"])
        self.assertFalse((self.root / "failure.zip").exists())


if __name__ == "__main__":
    unittest.main()
