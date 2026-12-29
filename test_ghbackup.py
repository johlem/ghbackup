"""Offline tests: no GitHub access or pip dependencies.
python3 -m unittest -v test_ghbackup.py
"""
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import ghbackup as gb


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bar = gb.Bar(enabled=False)

    def test_parse_repo(self):
        expected = ("alice", "project", "https://github.com/alice/project.git",
                    "https://github.com/alice/project.git")
        for value in ("alice/project", "https://github.com/alice/project.git",
                      "https://www.github.com/alice/project/"):
            self.assertEqual(gb.parse_repo(value, False), expected)
        self.assertEqual(gb.parse_repo("alice/project", True)[2],
                         "git@github.com:alice/project.git")
        self.assertEqual(gb.parse_repo("ssh://git@github.com/alice/project.git", False)[2],
                         "git@github.com:alice/project.git")
        for value in ("https://user:secret@github.com/alice/project",
                      "http://github.com/alice/project", "https://evil.com/alice/project",
                      "alice/..", "alice/CON", "alice/.git"):
            with self.assertRaises(gb.BackupError) as error:
                gb.parse_repo(value, False)
            self.assertNotIn("secret", str(error.exception))

    def test_publish_never_overwrites(self):
        part = self.root / "partial"
        final = self.root / "final"
        part.write_bytes(b"new")
        final.write_bytes(b"original")
        with self.assertRaises(gb.BackupError):
            gb.publish(part, final)
        self.assertEqual(final.read_bytes(), b"original")
        final.unlink()
        gb.publish(part, final)
        self.assertEqual(final.read_bytes(), b"new")

    def test_zip64_and_crc(self):
        folder = self.root / "source"
        folder.mkdir()
        (folder / "large.bin").write_bytes(b"x" * 2048)
        out = self.root / "back.zip"
        # Lower the threshold to exercise ZIP64 with a tiny fixture.
        with patch.object(zipfile, "ZIP64_LIMIT", 1024):
            gb.make_zip(folder, out, self.bar, store=True)
        gb.verify_zip(out, self.bar)
        with zipfile.ZipFile(out) as archive:
            self.assertGreaterEqual(archive.getinfo("source/large.bin").extract_version, 45)
        self.assertEqual(gb.sha256_file(out), hashlib.sha256(out.read_bytes()).hexdigest())
        data = out.read_bytes().replace(b"x" * 2048, b"y" + b"x" * 2047, 1)
        out.write_bytes(data)
        with self.assertRaises(zipfile.BadZipFile):
            gb.verify_zip(out, self.bar)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions and symlinks")
    def test_symlink_and_executable(self):
        folder = self.root / "source"
        folder.mkdir()
        script = folder / "script.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        (folder / "link").symlink_to("script.sh")
        out = self.root / "back.zip"
        gb.make_zip(folder, out, self.bar)
        with zipfile.ZipFile(out) as archive:
            self.assertTrue(stat.S_ISLNK(archive.getinfo("source/link").external_attr >> 16))
            self.assertEqual(archive.read("source/link"), b"script.sh")
            self.assertTrue(archive.getinfo("source/script.sh").external_attr >> 16 & 0o111)

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_mirror_history_and_cli(self):
        source = self.root / "origin"
        source.mkdir()
        def git(*args, cwd=source):
            return subprocess.check_output(["git", "-C", str(cwd), *args],
                                           stderr=subprocess.STDOUT).decode().strip()
        git("init", "--initial-branch=main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        (source / "file.txt").write_text("first\n")
        git("add", "file.txt")
        git("commit", "-m", "first")
        git("branch", "old")
        (source / "file.txt").write_text("second\n")
        git("commit", "-am", "second")
        git("tag", "v1")
        git("update-ref", "refs/custom/demo", "HEAD")
        refs = git("show-ref")
        config = self.root / "gitconfig"
        config.write_text('[url "' + source.as_uri() + '"]\n'
                          '    insteadOf = https://github.com/test/repo.git\n')
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        for bare in (False, True):
            with self.subTest(bare=bare):
                target = self.root / ("bare.zip" if bare else "normal.zip")
                cmd = [sys.executable, str(Path(gb.__file__).resolve()), "test/repo",
                       str(target), "--no-prompt", "--sha256", "--quiet"]
                if bare:
                    cmd.append("--bare")
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(gb.sha256_file(target), proc.stderr)
                extracted = self.root / ("restore-bare" if bare else "restore-normal")
                with zipfile.ZipFile(target) as archive:
                    archive.extractall(extracted)  # fixture has no symlinks
                repo = extracted / "repo"
                self.assertEqual(git("show-ref", cwd=repo), refs)
                git("fsck", "--full", cwd=repo)
                self.assertEqual(git("show", "old:file.txt", cwd=repo), "first")
                if bare:
                    self.assertFalse((repo / "file.txt").exists())
                else:
                    self.assertEqual((repo / "file.txt").read_text(), "second\n")
                    self.assertEqual(git("status", "--porcelain", cwd=repo), "")
                self.assertEqual(git("config", "remote.origin.url", cwd=repo),
                                 "https://github.com/test/repo.git")
                retry = subprocess.run(cmd, env=env, capture_output=True, text=True)
                self.assertNotEqual(retry.returncode, 0)
                self.assertIn("already exists", retry.stderr)
        self.assertFalse(list(self.root.glob(".ghbackup-*")))

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_failed_clone_cleans_up(self):
        config = self.root / "gitconfig"
        config.write_text('[url "' + (self.root / "missing").as_uri() + '"]\n'
                          '    insteadOf = https://github.com/test/repo.git\n')
        target = self.root / "failed.zip"
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        proc = subprocess.run([sys.executable, str(Path(gb.__file__).resolve()),
                               "test/repo", str(target), "--no-prompt"],
                              env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.root.glob(".ghbackup-*")))

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_empty_repo(self):
        source = self.root / "empty"
        subprocess.run(["git", "init", "--bare", str(source)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        work = self.root / "repo"
        work.mkdir()
        gb.clone(source.as_uri(), "https://github.com/test/empty.git", work, self.bar)
        self.assertTrue((work / ".git" / "HEAD").exists())
        self.assertFalse((work / ".git" / "index").exists())


if __name__ == "__main__":
    unittest.main()
