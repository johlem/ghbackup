#!/usr/bin/env python3
"""ghbackup - back up a GitHub repository to a verified ZIP.

Usage:
  ghbackup.py owner/repository /path/to/backups
  ghbackup.py https://github.com/owner/repository /path/archive.zip
  ghbackup.py git@github.com:owner/repository.git ~/backups
  ghbackup.py                      (interactive mode)

The ZIP contains accessible Git references and their objects, plus the
default branch working tree (unless --bare is used).
Git LFS content, submodule repositories and GitHub-specific data
(issues, PRs, release assets, settings, etc.) are not included.
For private repositories, use SSH or a Git credential manager.
Requirements: Python 3.8+ and Git. No pip dependencies.
"""
import argparse
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

REPO_RE = re.compile(
    r"^(?:(?P<https>https://(?:www\.)?github\.com/)"
    r"|(?P<ssh>git@github\.com:|ssh://git@github\.com/))?"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<name>[A-Za-z0-9._-]+?)"
    r"(?:\.git)?/?$"
)
PROGRESS_RE = re.compile(r"^(?:remote: )?([A-Z][A-Za-z ]+):\s+(\d+)% \((\d+)/(\d+)\)(.*)")
LABELS = {
    "Counting objects": "Inventory",
    "Compressing objects": "Preparing",
    "Receiving objects": "Downloading",
    "Resolving deltas": "Resolving",
    "Updating files": "Checkout",
}
CHUNK = 1024 * 1024


class BackupError(Exception):
    pass


def human(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


class Bar:
    """Progress bar: one line per stage."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.label = None
        self.last = 0.0
        self.finished = False
        self.tty = sys.stderr.isatty()

    def update(self, label, done, total, info=""):
        if not self.enabled:
            return
        if label != self.label:
            self.close()
            self.label = label
            self.last = 0.0
            self.finished = False
        if self.finished:
            return
        finished = self.finished = done >= total
        now = time.monotonic()
        # Outside a terminal (cron, logs): one line per completed stage.
        if not finished and (not self.tty or now - self.last < 0.05):
            return
        self.last = now
        ratio = min(done / total, 1.0) if total else 1.0
        columns = shutil.get_terminal_size((80, 24)).columns
        width = max(10, min(30, columns - 62))
        filled = int(width * ratio)
        line = f"{label:<15} [{'█' * filled}{'░' * (width - filled)}] {ratio:4.0%}  {info}"
        line = line[: columns - 1]
        sys.stderr.write(f"\r\x1b[K{line}" if self.tty else line + "\n")
        sys.stderr.flush()

    def close(self):
        if self.label and self.tty:
            sys.stderr.write("\n")
            sys.stderr.flush()
        self.label = None


def parse_repo(text, ssh):
    value = text.strip()
    if re.match(r"https?://[^/]*@", value, re.I):
        raise BackupError(
            "Credentials in URLs are not allowed: use SSH or a Git "
            "credential manager (do not pass a token on the command line)"
        )
    match = REPO_RE.fullmatch(value)
    if not match or match["name"] in (".", ".."):
        raise BackupError(
            "Invalid repository: expected owner/repository or a GitHub HTTPS/SSH URL"
        )
    owner, name = match["owner"], match["name"]
    # Avoid reserved Windows directory names.
    if name.rstrip(" .").split(".")[0].upper() in (
        "CON", "PRN", "AUX", "NUL",
        *("COM" + str(i) for i in range(1, 10)),
        *("LPT" + str(i) for i in range(1, 10)),
    ) or name.endswith(".") or name.lower() == ".git":
        raise BackupError("Repository name is not portable across filesystems")
    clean = f"https://github.com/{owner}/{name}.git"
    if ssh or match["ssh"]:
        clean = f"git@github.com:{owner}/{name}.git"
    return owner, name, clean, clean


def git_env():
    env = {**os.environ, "LC_ALL": "C", "GIT_LFS_SKIP_SMUDGE": "1"}
    # Prevent inherited repository-specific environment variables from redirecting Git.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_NAMESPACE", "GIT_PREFIX", "GIT_SHALLOW_FILE", "GIT_CONFIG",
                "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE"):
        env.pop(key, None)
    return env


def run_git(args, bar=None):
    """Run Git and report progress on stderr."""
    env = git_env()
    proc = subprocess.Popen(
        ["git", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env
    )
    messages, buffer = deque(maxlen=12), b""
    try:
        while True:
            data = os.read(proc.stdout.fileno(), 4096)
            buffer += data
            parts = re.split(rb"[\r\n]", buffer)
            buffer = b"" if not data else parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                found = PROGRESS_RE.match(line)
                if found:
                    if bar and found[1] in LABELS:
                        extra = re.sub(r",?\s*done\.?$", "", found[5]).strip(", |")
                        info = f"{found[3]}/{found[4]} {extra}".strip()
                        bar.update(LABELS[found[1]], int(found[3]), int(found[4]), info)
                elif line:
                    messages.append(line)
            if not data:
                break
        code = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
        if bar:
            bar.close()
    if code:
        detail = "\n".join(messages)
        detail = re.sub(r"(https?://)[^@/\s]+@", r"\1***@", detail)
        raise BackupError(f"Git failed (exit code {code}):\n{detail}")


def clone(source, clean, workdir, bar, bare=False, check=True):
    """Mirror accessible refs, then optionally create a working tree."""
    gitdir = workdir if bare else workdir / ".git"
    run_git(["clone", "--mirror", "--no-local", "--progress", "--",
             source, str(gitdir)], bar)
    git = ["-C", str(gitdir)]
    run_git([*git, "config", "remote.origin.url", clean])
    if check:
        print("Checking Git objects and references...", file=sys.stderr)
        run_git([*git, "fsck", "--full"])
    if bare:
        return
    git = ["-C", str(workdir)]
    run_git([*git, "config", "core.bare", "false"])
    run_git([*git, "config", "--unset", "remote.origin.mirror"])
    run_git([*git, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"])
    has_commit = subprocess.run(
        ["git", *git, "rev-parse", "--verify", "-q", "HEAD^{commit}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=git_env(),
    ).returncode == 0
    if has_commit:
        # Do not execute globally configured checkout hooks.
        with tempfile.TemporaryDirectory(prefix="hooks-", dir=workdir.parent) as hooks:
            run_git([*git, "-c", f"core.hooksPath={hooks}", "checkout",
                     "--force", "--progress"], bar)
    else:
        print("Warning: repository is empty or has no default branch.", file=sys.stderr)


def make_zip(root, target, bar, store=False):
    entries, total = [], 0
    def walk_error(error):
        raise error

    for folder, dirs, files in os.walk(root, onerror=walk_error):
        base = Path(folder)
        links = [d for d in dirs if (base / d).is_symlink()]
        dirs[:] = sorted(d for d in dirs if d not in links)
        entries.append((base, None))
        for name in sorted(files + links):
            info = os.lstat(base / name)
            entries.append((base / name, info))
            total += info.st_size
    done = 0
    method = zipfile.ZIP_STORED if store else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(target, "x", method, allowZip64=True,
                         strict_timestamps=False) as archive:
        for path, info in entries:
            arcname = path.relative_to(root.parent).as_posix()
            if info is None:
                archive.write(path, arcname)
                continue
            entry = zipfile.ZipInfo.from_file(path, arcname, strict_timestamps=False) \
                if not stat.S_ISLNK(info.st_mode) else zipfile.ZipInfo(Path(arcname).as_posix())
            if stat.S_ISLNK(info.st_mode):
                entry.create_system = 3
                entry.external_attr = info.st_mode << 16
                archive.writestr(entry, os.fsencode(os.readlink(path)))
                done += info.st_size
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise BackupError(f"Unsupported special file: {path}")
                entry.compress_type = method
                # Reserve the ZIP64 header before streaming the file.
                entry.file_size = info.st_size
                with open(path, "rb") as src, archive.open(
                    entry, "w", force_zip64=info.st_size >= zipfile.ZIP64_LIMIT
                ) as dst:
                    while True:
                        block = src.read(CHUNK)
                        if not block:
                            break
                        dst.write(block)
                        done += len(block)
                        bar.update("Compressing", done, total, f"{human(done)}/{human(total)}")
        bar.update("Compressing", total, total, f"{human(total)}/{human(total)}")
    bar.close()


def verify_zip(target, bar):
    """Read every entry so zipfile verifies its CRC."""
    with zipfile.ZipFile(target) as archive:
        items = archive.infolist()
        total, done = sum(i.file_size for i in items), 0
        for item in items:
            with archive.open(item) as src:
                while True:
                    block = src.read(CHUNK)
                    if not block:
                        break
                    done += len(block)
                    bar.update("Verifying", done, total, f"{human(done)}/{human(total)}")
        bar.update("Verifying", total, total, f"{human(total)}/{human(total)}")
    bar.close()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def publish(partial, target):
    """Publish atomically without overwriting a concurrently created file."""
    os.chmod(partial, 0o600)  # Archives may contain private content.
    with partial.open("r+b") as src:
        os.fsync(src.fileno())
    try:
        # On the same filesystem, the link makes the finished ZIP visible atomically.
        os.link(partial, target)
    except FileExistsError:
        raise BackupError(f"{target} already exists; refusing to overwrite") from None
    except OSError as error:
        raise BackupError(
            f"Cannot publish archive (hard links required): {error}"
        ) from error


def main():
    parser = argparse.ArgumentParser(
        description="Back up accessible Git references and objects to a ZIP.",
        epilog=("LFS content, submodules and non-Git GitHub data are excluded. "
                "The destination must support hard links; automatically generated "
                "filenames use UTC timestamps."),
    )
    parser.add_argument("repo", nargs="?", help="owner/repository or GitHub URL")
    parser.add_argument("dest", nargs="?", help="destination directory or .zip filename")
    parser.add_argument("--ssh", action="store_true", help="clone via SSH (private repositories with a key)")
    parser.add_argument("--bare", action="store_true", help="bare Git mirror only, without checked-out files")
    parser.add_argument("--store", action="store_true", help="store files without compression (faster)")
    parser.add_argument("--sha256", action="store_true", help="print the ZIP SHA-256 digest on stderr")
    parser.add_argument("--skip-git-check", action="store_true", help="skip git fsck (ZIP CRC is still verified)")
    parser.add_argument("--quiet", action="store_true", help="hide progress bars")
    parser.add_argument("--no-prompt", action="store_true", help="disable Git terminal authentication prompts")
    args = parser.parse_args()
    if args.no_prompt:
        os.environ["GIT_TERMINAL_PROMPT"] = "0"
        if not args.repo or not args.dest:
            parser.error("--no-prompt requires repo and dest")

    if not shutil.which("git"):
        raise BackupError("Git not found; install Git first")
    repo = args.repo or input("GitHub repository (owner/repository or URL): ")
    owner, name, source, clean = parse_repo(repo, args.ssh)
    dest = args.dest or input("Backup destination: ").strip()
    if not dest:
        raise BackupError("No destination path provided")

    target = Path(os.path.abspath(os.path.expanduser(dest)))
    if target.is_dir() or target.suffix.lower() != ".zip":
        target = target / f"{owner}_{name}_{datetime.now(timezone.utc):%Y-%m-%d_%H%M%S}Z.zip"
    if os.path.lexists(target):
        raise BackupError(f"{target} already exists; refusing to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)

    print(f"Repository  : {owner}/{name}\nDestination : {target}\n", file=sys.stderr)
    bar = Bar(enabled=not args.quiet)
    # Work beside the target, on the same filesystem, without filling /tmp.
    with tempfile.TemporaryDirectory(prefix=".ghbackup-", dir=target.parent) as tmp:
        workdir = Path(tmp) / "repo" / name
        workdir.mkdir(parents=True)
        partial = Path(tmp) / "partial.zip.tmp"
        try:
            clone(source, clean, workdir, bar, bare=args.bare,
                  check=not args.skip_git_check)
            make_zip(workdir, partial, bar, store=args.store)
            verify_zip(partial, bar)
            digest = sha256_file(partial) if args.sha256 else None
            publish(partial, target)
        finally:
            bar.close()

    print(f"\nBackup complete ({human(target.stat().st_size)})", file=sys.stderr)
    if digest:
        print(f"SHA-256: {digest}", file=sys.stderr)
    print(target)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except (BackupError, OSError, zipfile.BadZipFile) as error:
        sys.exit(f"Error: {error}")
