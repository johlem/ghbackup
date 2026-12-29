"""Offline v1.2 integration and adversarial restore tests."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path

import ghbackup as gb


@unittest.skipUnless(shutil.which("git"), "Git required")
class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = self.root / "source"
        self.origin.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.origin / "file.txt").write_text("first\n")
        self.git("add", "file.txt")
        self.git("commit", "-m", "first")
        self.git("branch", "obsolete")
        self.git("tag", "old-tag")
        self.git("update-ref", "refs/custom/demo", "HEAD")
        config = self.root / "gitconfig"
        config.write_text('[url "' + self.origin.as_uri() + '"]\n'
                          '    insteadOf = https://github.com/test/repo.git\n')
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        self.bar = gb.Bar(enabled=False)

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-C", str(cwd or self.origin), *args],
                                       stderr=subprocess.STDOUT).decode().strip()

    def cli(self, *args, ok=True):
        proc = subprocess.run([sys.executable, str(Path(gb.__file__).resolve()), *map(str, args)],
                              env=self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
        return proc

    def backup(self, name, *args):
        path = self.root / name
        self.cli("test/repo", path, "--no-prompt", "--quiet", *args)
        return path

    def manifest(self, path):
        return json.loads(self.cli("manifest", path, "--quiet").stdout)

    def rewrite(self, source, filename, mutate):
        dest = self.root / filename
        with zipfile.ZipFile(source) as src, zipfile.ZipFile(dest, "w") as out:
            for info in src.infolist():
                data = mutate(info.filename, src.read(info))
                out.writestr(info, data)
        return dest

    def test_incremental_prunes_and_changes_head_standalone(self):
        cache = self.root / "cache"
        one = self.backup("one.zip", "--incremental", "--cache-dir", cache, "--bare",
                          "--manifest-sidecar")
        first = self.manifest(one)
        self.assertFalse(first["cache_reused"])
        self.assertEqual(first["head"]["ref"], "refs/heads/main")
        self.assertIn("refs/heads/obsolete", first["refs"])
        before = gb.sha256_file(one)
        sidecar = json.loads(Path(str(one) + ".manifest.json").read_text())
        self.assertEqual(sidecar["archive"]["sha256"], before)
        self.assertEqual(sidecar["archive"]["size"], one.stat().st_size)
        self.assertEqual(sidecar["refs"], first["refs"])
        self.git("checkout", "-b", "next")
        (self.origin / "file.txt").write_text("second\n")
        self.git("commit", "-am", "second")
        self.git("branch", "-D", "main", "obsolete")
        self.git("tag", "-d", "old-tag")
        self.git("tag", "new-tag")
        self.git("update-ref", "-d", "refs/custom/demo")
        two = self.backup("two.zip", "--incremental", "--cache-dir", cache)
        second = self.manifest(two)
        self.assertTrue(second["cache_reused"])
        self.assertEqual(second["head"]["ref"], "refs/heads/next")
        self.assertNotIn("refs/heads/obsolete", second["refs"])
        self.assertNotIn("refs/tags/old-tag", second["refs"])
        self.assertNotIn("refs/custom/demo", second["refs"])
        self.assertIn("refs/tags/new-tag", second["refs"])
        self.assertEqual(gb.sha256_file(one), before)
        self.assertEqual(len(list(cache.glob("*.git"))), 1)
        self.assertFalse(list(cache.glob("*.lock")))
        # Make both paths inaccessible without deleting read-only Git objects
        # (Git for Windows marks them read-only).
        self.origin.rename(self.root / "unavailable-origin")
        cache.rename(self.root / "unavailable-cache")
        restored1 = Path(self.cli("restore", one, self.root / "restore1", "--quiet",
                                  "--sha256", before).stdout.strip())
        restored2 = Path(self.cli("restore", two, self.root / "restore2", "--quiet").stdout.strip())
        self.assertEqual(self.git("show", "old-tag:file.txt", cwd=restored1), "first")
        self.assertEqual((restored2 / "file.txt").read_text(), "second\n")
        self.assertEqual(self.git("branch", "--show-current", cwd=restored2), "next")
        self.assertEqual(self.manifest(two)["refs"], second["refs"])

    def test_empty_incremental_then_populated(self):
        old = self.root / "empty.git"
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(old)],
                       check=True, capture_output=True)
        config = Path(self.env["GIT_CONFIG_GLOBAL"])
        config.write_text('[url "' + old.as_uri() + '"]\n'
                          '    insteadOf = https://github.com/test/repo.git\n')
        cache = self.root / "cache"
        one = self.backup("empty.zip", "--incremental", "--cache-dir", cache, "--bare")
        self.assertIsNone(self.manifest(one)["head"]["oid"])
        self.assertFalse(self.manifest(one)["refs"])
        self.git("push", old.as_uri(), "main:main")
        two = self.backup("filled.zip", "--incremental", "--cache-dir", cache, "--bare")
        self.assertTrue(self.manifest(two)["cache_reused"])
        self.assertEqual(self.manifest(two)["head"]["oid"], self.git("rev-parse", "HEAD"))
        self.cli("restore", one, self.root / "empty-restore", "--quiet")
        self.cli("restore", two, self.root / "filled-restore", "--quiet")

    def test_cache_lock_and_failed_fetch(self):
        cache = self.root / "cache"
        one = self.backup("one.zip", "--incremental", "--cache-dir", cache)
        mirror = next(cache.glob("*.git"))
        lock = mirror.with_suffix(".lock")
        lock.mkdir()
        target = self.root / "locked.zip"
        proc = self.cli("test/repo", target, "--incremental", "--cache-dir", cache, ok=False)
        self.assertIn("locked", proc.stderr)
        self.assertFalse(target.exists())
        lock.rmdir()
        self.origin.rename(self.root / "unavailable-origin")
        target = self.root / "offline.zip"
        self.cli("test/repo", target, "--incremental", "--cache-dir", cache, ok=False)
        self.assertFalse(target.exists())
        self.assertFalse(lock.exists())
        self.cli("verify", one, "--quiet")

    def test_manifest_verification_and_tamper(self):
        original = self.backup("good.zip")
        self.cli("verify", original, "--sha256", gb.sha256_file(original), "--quiet")
        self.cli("verify", original, "--sha256", "0" * 64, ok=False)
        changed = self.rewrite(original, "tampered.zip",
                               lambda name, data: b"other\n" if name == "repo/file.txt" else data)
        proc = self.cli("verify", changed, "--quiet", ok=False)
        self.assertIn("SHA-256 mismatch", proc.stderr)
        dest = self.root / "tampered-restore"
        self.cli("restore", changed, dest, "--quiet", ok=False)
        self.assertFalse(dest.exists())
        self.assertFalse(list(self.root.glob(".ghbackup-restore-*")))

    def test_manifest_reference_mismatch(self):
        src = self.backup("source.zip")
        def changed(name, data):
            if name == gb.MANIFEST_NAME:
                manifest = json.loads(data)
                manifest["refs"]["refs/heads/main"] = "0" * 40
                return json.dumps(manifest).encode()
            return data
        out = self.rewrite(src, "bad-refs.zip", changed)
        self.cli("verify", out, "--quiet")  # ZIP hashes still match.
        dest = self.root / "bad-ref-dest"
        proc = self.cli("restore", out, dest, "--quiet", ok=False)
        self.assertIn("refs or HEAD do not match", proc.stderr)
        self.assertFalse(dest.exists())

    def test_restore_refuses_existing_destination_and_sidecar(self):
        original = self.backup("good.zip")
        dest = self.root / "existing"
        dest.mkdir()
        (dest / "keep").write_text("original")
        self.cli("restore", original, dest, ok=False)
        self.assertEqual((dest / "keep").read_text(), "original")
        target = self.root / "new.zip"
        sidecar = Path(str(target) + ".manifest.json")
        sidecar.write_text("keep")
        self.cli("test/repo", target, "--manifest-sidecar", ok=False)
        self.assertFalse(target.exists())
        self.assertEqual(sidecar.read_text(), "keep")

    def test_legacy_requires_opt_in_and_restores(self):
        workdir = self.root / "legacy-repo"
        workdir.mkdir()
        gb.clone(self.origin.as_uri(), "https://github.com/test/repo.git", workdir, self.bar)
        old = self.root / "old.zip"
        gb.make_zip(workdir, old, self.bar)
        self.cli("verify", old, ok=False)
        self.cli("verify", old, "--allow-legacy", "--quiet")
        restored = Path(self.cli("restore", old, self.root / "legacy-restore",
                                 "--allow-legacy", "--quiet").stdout.strip())
        self.assertEqual((restored / "file.txt").read_text(), "first\n")

    def test_unsafe_archive_members(self):
        original = self.backup("original.zip")
        names = ["../outside", "/absolute", "repo/../outside", "repo\\evil",
                 "repo/C:evil", "repo/FILE.txt", "repo/file.txt/descendant"]
        for index, name in enumerate(names):
            with self.subTest(name=name):
                out = self.root / f"bad{index}.zip"
                shutil.copyfile(original, out)
                with zipfile.ZipFile(out, "a") as archive:
                    archive.writestr(name, b"evil")
                dest = self.root / f"dest{index}"
                self.cli("restore", out, dest, "--quiet", ok=False)
                self.assertFalse(dest.exists())
        self.assertFalse((self.root / "outside").exists())

    def test_duplicate_manifest(self):
        original = self.backup("original.zip")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(original, "a") as archive:
                archive.writestr(gb.MANIFEST_NAME, "{}")
        self.cli("verify", original, "--quiet", ok=False)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks and permissions")
    def test_restore_symlinks_and_executable(self):
        script = self.origin / "script.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        (self.origin / "link").symlink_to("script.sh")
        self.git("add", "script.sh", "link")
        self.git("commit", "-m", "links")
        archive = self.backup("symlink.zip")
        restored = Path(self.cli("restore", archive, self.root / "symlink-restore",
                                 "--quiet").stdout.strip())
        self.assertTrue((restored / "link").is_symlink())
        self.assertEqual(os.readlink(restored / "link"), "script.sh")
        self.assertTrue((restored / "script.sh").stat().st_mode & stat.S_IXUSR)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_restore_through_symlinked_destination_parent(self):
        (self.origin / "link").symlink_to("file.txt")
        self.git("add", "link")
        self.git("commit", "-m", "internal symlink")
        archive = self.backup("symlink-parent.zip")
        real = self.root / "real"
        real.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(real, target_is_directory=True)
        recovered = Path(self.cli("restore", archive, alias / "new", "--quiet").stdout.strip())
        self.assertTrue((recovered / "link").is_symlink())
        self.assertEqual((recovered / "link").read_text(), "first\n")
        self.assertTrue((real / "new" / "repo" / "file.txt").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_restore_rejects_symlink_chain_escape(self):
        (self.origin / "dir").mkdir()
        (self.origin / "dir" / "up").symlink_to("..")
        # Lexically points inside the repository but resolves outside via dir/up.
        (self.origin / "escape").symlink_to("dir/up/../file.txt")
        self.git("add", "dir/up", "escape")
        self.git("commit", "-m", "escaping chain")
        archive = self.backup("chain.zip")
        dest = self.root / "chain-restore"
        proc = self.cli("restore", archive, dest, "--quiet", ok=False)
        self.assertIn("escapes repository", proc.stderr)
        self.assertFalse(dest.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_restore_rejects_external_symlink(self):
        (self.origin / "link").symlink_to("../outside")
        self.git("add", "link")
        self.git("commit", "-m", "outside link")
        archive = self.backup("unsafe-link.zip")
        self.cli("verify", archive, "--quiet")
        dest = self.root / "link-restore"
        proc = self.cli("restore", archive, dest, "--quiet", ok=False)
        self.assertIn("escapes repository", proc.stderr)
        self.assertFalse(dest.exists())
        self.assertFalse((self.root / "outside").exists())


if __name__ == "__main__":
    unittest.main()
