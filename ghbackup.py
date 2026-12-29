#!/usr/bin/env python3
"""ghbackup - back up a GitHub repository to a verified ZIP.

Usage:
  ghbackup.py owner/repository /path/to/backups
  ghbackup.py https://github.com/owner/repository /path/archive.zip
  ghbackup.py git@github.com:owner/repository.git ~/backups
  ghbackup.py                      (interactive mode)
  ghbackup.py backup owner/repository /path --incremental
  ghbackup.py batch /path --repo owner/repository --organization org
  ghbackup.py prune /path --keep 3
  ghbackup.py verify archive.zip
  ghbackup.py manifest archive.zip
  ghbackup.py restore archive.zip /path/to/new-directory

The ZIP contains accessible Git references and their objects, plus the
default branch working tree (unless --bare is used).
Optional Git LFS, recursive default-HEAD submodule mirrors, GitHub metadata
exports and GnuPG encryption are available; release asset binaries are excluded.
For private repositories, use SSH or a Git credential manager.
Requirements: Python 3.8+ and Git. No pip dependencies.
"""
import argparse
import hashlib
import getpass
import posixpath
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from contextlib import contextmanager, nullcontext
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
VERSION = "1.4.0"
MANIFEST_NAME = "ghbackup-manifest.json"
MANIFEST_LIMIT = 64 * 1024 * 1024
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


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
                "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE", "GHBACKUP_PASSPHRASE"):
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


def git_capture(args, optional=False):
    """Capture machine-readable Git output without exposing credentials."""
    proc = subprocess.run(["git", *args], env=git_env(), capture_output=True)
    if proc.returncode:
        if optional and proc.returncode == 1:
            return None
        detail = proc.stderr.decode("utf-8", "replace")
        detail = re.sub(r"(https?://)[^@/\s]+@", r"\1***@", detail)
        raise BackupError(f"Git failed (exit code {proc.returncode}): {detail.strip()}")
    return proc.stdout.decode("utf-8", "surrogateescape").rstrip("\n")


def git_snapshot(gitdir):
    cmd = ["--git-dir", str(gitdir)]
    raw = git_capture([*cmd, "for-each-ref", "--format=%(objectname) %(refname)"])
    refs = {ref: oid for oid, ref in (line.split(" ", 1) for line in raw.split("\n") if line)}
    ref = git_capture([*cmd, "symbolic-ref", "-q", "HEAD"], optional=True)
    oid = git_capture([*cmd, "rev-parse", "--verify", "-q", "HEAD^{commit}"], optional=True)
    return {"head": {"ref": ref, "oid": oid}, "refs": refs}


@contextmanager
def cache_lock(lock, label="Cache"):
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise BackupError(f"{label} is locked: {lock}. Remove a stale lock only when no backup or prune is running.") from None
    try:
        yield
    finally:
        lock.rmdir()


def refresh_head(cache, bar):
    """Synchronize the mirror HEAD separately: fetch does not update it."""
    cmd = ["--git-dir", str(cache)]
    remote = git_capture([*cmd, "ls-remote", "--symref", "origin", "HEAD"])
    ref, oid = None, None
    for line in remote.splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            ref = line[5:].split("\t", 1)[0]
        elif line.endswith("\tHEAD"):
            oid = line.split("\t", 1)[0]
    if ref:
        if not ref.startswith("refs/heads/"):
            raise BackupError("Remote HEAD does not refer to a branch")
        run_git([*cmd, "check-ref-format", ref])
        local = git_capture([*cmd, "rev-parse", "--verify", "-q", ref], optional=True)
        if oid and local != oid:
            raise BackupError("Remote default branch changed while fetching; retry backup")
        run_git([*cmd, "symbolic-ref", "HEAD", ref])
    elif oid:
        if not OBJECT_ID.fullmatch(oid):
            raise BackupError("Unexpected remote HEAD object ID")
        run_git([*cmd, "cat-file", "-e", oid + "^{commit}"])
        run_git([*cmd, "update-ref", "--no-deref", "HEAD", oid])
    else:
        # An empty repository or a remote with no advertised default branch.
        name = "refs/heads/__ghbackup_no_default__"
        while git_capture([*cmd, "rev-parse", "--verify", "-q", name], optional=True):
            name += "_"
        run_git([*cmd, "symbolic-ref", "HEAD", name])


def incremental_clone(source, clean, owner, name, cache_dir, workdir, bar,
                      bare=False, check=True):
    """Fetch into a persistent mirror, then clone a standalone local snapshot."""
    cache_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    key = hashlib.sha256(f"{owner}/{name}".lower().encode()).hexdigest()
    cache = cache_dir / (key + ".git")
    with cache_lock(cache_dir / (key + ".lock")):
        reused = os.path.lexists(cache)
        if reused:
            if cache.is_symlink() or not cache.is_dir():
                raise BackupError(f"Invalid cache directory: {cache}")
            cmd = ["--git-dir", str(cache)]
            if git_capture([*cmd, "rev-parse", "--is-bare-repository"]) != "true":
                raise BackupError("Existing cache is not a bare Git repository")
            previous = git_capture([*cmd, "config", "--local", "--get", "remote.origin.url"])
            old_owner, old_name, _, _ = parse_repo(previous, False)
            if (old_owner.lower(), old_name.lower()) != (owner.lower(), name.lower()):
                raise BackupError("Existing cache belongs to another repository")
            run_git([*cmd, "config", "--local", "remote.origin.url", clean])
            print("Incremental backup: fetching changes into existing mirror...", file=sys.stderr)
            run_git([*cmd, "fetch", "--atomic", "--prune", "--force", "--no-tags",
                     "--progress", "origin", "+refs/*:refs/*"], bar)
            refresh_head(cache, bar)
        else:
            print("Incremental backup: initializing persistent mirror...", file=sys.stderr)
            with tempfile.TemporaryDirectory(prefix=".ghbackup-cache-", dir=cache_dir) as tmp:
                new = Path(tmp) / "mirror.git"
                run_git(["clone", "--mirror", "--no-local", "--progress", "--",
                         source, str(new)], bar)
                run_git(["-C", str(new), "config", "--local", "remote.origin.url", clean])
                os.rename(new, cache)
        # --no-local prevents alternates and borrowed/hard-linked objects.
        snapshot = git_snapshot(cache)
        clone(cache.as_uri(), clean, workdir, bar, bare=bare, check=check,
              mirror_head=snapshot["head"])
        if git_snapshot(workdir if bare else workdir / ".git") != snapshot:
            raise BackupError("Local snapshot refs or HEAD do not match cached mirror")
        return reused


def clone(source, clean, workdir, bar, bare=False, check=True, mirror_head=None):
    """Mirror accessible refs, then optionally create a working tree."""
    gitdir = workdir if bare else workdir / ".git"
    run_git(["clone", "--mirror", "--no-local", "--progress", "--",
             source, str(gitdir)], bar)
    git = ["-C", str(gitdir)]
    run_git([*git, "config", "remote.origin.url", clean])
    if mirror_head is not None:
        if mirror_head["ref"]:
            run_git([*git, "symbolic-ref", "HEAD", mirror_head["ref"]])
        elif mirror_head["oid"]:
            run_git([*git, "update-ref", "--no-deref", "HEAD", mirror_head["oid"]])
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


def make_zip(root, target, bar, store=False, manifest=None):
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
    files_manifest = {}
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
            digest = hashlib.sha256()
            size = 0
            if stat.S_ISLNK(info.st_mode):
                entry.create_system = 3
                entry.external_attr = info.st_mode << 16
                data = os.fsencode(os.readlink(path))
                archive.writestr(entry, data)
                digest.update(data)
                size = len(data)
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
                        digest.update(block)
                        size += len(block)
                        done += len(block)
                        bar.update("Compressing", done, total, f"{human(done)}/{human(total)}")
            if manifest is not None:
                files_manifest[arcname] = {
                    "sha256": digest.hexdigest(), "size": size,
                    "kind": "symlink" if stat.S_ISLNK(info.st_mode) else "file",
                    "mode": stat.S_IMODE(info.st_mode) & 0o777,
                }
        if manifest is not None:
            manifest["files"] = files_manifest
            manifest["file_count"] = len(files_manifest)
            manifest["uncompressed_bytes"] = sum(i["size"] for i in files_manifest.values())
            payload = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=True).encode() + b"\n"
            if len(payload) > MANIFEST_LIMIT:
                raise BackupError("Manifest exceeds the supported size limit")
            archive.writestr(MANIFEST_NAME, payload)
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


def member_parts(name):
    """Reject ambiguous or unsafe paths before touching the destination."""
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        raise BackupError(f"Unsafe archive path: {name!r}")
    parts = name.rstrip("/").split("/")
    for part in parts:
        stem = part.split(".")[0].upper()
        if (part in ("", ".", "..") or ":" in part or part.endswith((" ", "."))
                or any(ord(char) < 32 or char in '<>"|?*' for char in part)
                or stem in ("CON", "PRN", "AUX", "NUL",
                            *("COM" + str(i) for i in range(1, 10)),
                            *("LPT" + str(i) for i in range(1, 10)))):
            raise BackupError(f"Unsafe or non-portable archive path: {name!r}")
    return tuple(parts)


def entry_kind(info):
    mode = info.external_attr >> 16
    kind = stat.S_IFMT(mode)
    if info.is_dir():
        if kind not in (0, stat.S_IFDIR):
            raise BackupError(f"Inconsistent directory metadata: {info.filename}")
        return "dir"
    if kind == stat.S_IFLNK and info.create_system == 3:
        return "symlink"
    if kind not in (0, stat.S_IFREG):
        raise BackupError(f"Unsupported special archive entry: {info.filename}")
    return "file"


def read_manifest(archive, allow_legacy):
    try:
        info = archive.getinfo(MANIFEST_NAME)
    except KeyError:
        if allow_legacy:
            print("Warning: legacy archive has no manifest; checking ZIP CRC only.", file=sys.stderr)
            return None
        raise BackupError("No backup manifest found; use --allow-legacy for earlier ghbackup archives") from None
    if entry_kind(info) != "file" or info.file_size > MANIFEST_LIMIT:
        raise BackupError("Invalid manifest entry or manifest exceeds size limit")
    try:
        manifest = json.loads(archive.read(info), object_pairs_hook=unique_json)
    except (ValueError, UnicodeError) as error:
        raise BackupError("Invalid backup manifest JSON") from error
    if (not isinstance(manifest, dict) or manifest.get("format") != "ghbackup"
            or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1
            or not isinstance(manifest.get("root"), str)
            or not isinstance(manifest.get("bare"), bool)
            or not isinstance(manifest.get("files"), dict)
            or not isinstance(manifest.get("refs"), dict)
            or not isinstance(manifest.get("head"), dict)
            or set(manifest["head"]) != {"ref", "oid"}):
        raise BackupError("Invalid or unsupported backup manifest schema")
    head = manifest["head"]
    if ((head["ref"] is not None and
         (not isinstance(head["ref"], str) or not head["ref"].startswith("refs/")))
            or (head["oid"] is not None and
                (not isinstance(head["oid"], str) or not OBJECT_ID.fullmatch(head["oid"])))):
        raise BackupError("Invalid manifest HEAD")
    for ref, oid in manifest["refs"].items():
        if not ref.startswith("refs/") or not isinstance(oid, str) or not OBJECT_ID.fullmatch(oid):
            raise BackupError("Invalid manifest Git reference")
    return manifest


def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate manifest key: {key}")
        result[key] = value
    return result


def archive_layout(archive, manifest):
    entries = {}
    spellings = {}
    roots = set()
    for info in archive.infolist():
        if info.orig_filename != info.filename:
            raise BackupError("Truncated or ambiguous ZIP filename")
        parts = member_parts(info.filename)
        if parts in entries:
            raise BackupError(f"Duplicate ZIP entry: {info.filename}")
        # Reject case collisions on any component, including implicit parents.
        for n in range(1, len(parts) + 1):
            prefix = parts[:n]
            folded = tuple(unicodedata.normalize("NFC", x).casefold() for x in prefix)
            if folded in spellings and spellings[folded] != prefix:
                raise BackupError(f"Case-colliding ZIP paths: {info.filename}")
            spellings[folded] = prefix
        kind = entry_kind(info)
        entries[parts] = (info, kind)
        if parts != (MANIFEST_NAME,):
            roots.add(parts[0])
    if len(roots) != 1:
        raise BackupError("Archive must contain exactly one repository root")
    root = roots.pop()
    if manifest and manifest["root"] != root:
        raise BackupError("Manifest repository root does not match archive")
    if (root,) in entries and entries[(root,)][1] != "dir":
        raise BackupError("Repository root must be a directory")
    for parts in entries:
        for i in range(1, len(parts)):
            if parts[:i] in entries and entries[parts[:i]][1] != "dir":
                raise BackupError(f"Archive entry nested under a file or symlink: {'/'.join(parts)}")
    if manifest is not None:
        files = {info.filename: (info, kind) for parts, (info, kind) in entries.items()
                 if kind != "dir" and parts != (MANIFEST_NAME,)}
        expected = manifest["files"]
        if files.keys() != expected.keys():
            raise BackupError("Manifest file inventory does not match ZIP contents")
        for name, (info, kind) in files.items():
            item = expected[name]
            mode = (info.external_attr >> 16) & 0o777
            if (not isinstance(item, dict) or item.get("kind") != kind
                    or type(item.get("size")) is not int or item["size"] != info.file_size
                    or type(item.get("mode")) is not int or item["mode"] != mode
                    or not isinstance(item.get("sha256"), str)
                    or not HEX_DIGEST.fullmatch(item["sha256"])):
                raise BackupError(f"Manifest metadata mismatch: {name}")
        if (manifest.get("file_count") != len(files) or
                manifest.get("uncompressed_bytes") != sum(info.file_size for info, _ in files.values())):
            raise BackupError("Manifest totals do not match ZIP contents")
    return root, entries


def inspect_archive(archive, bar, allow_legacy=False, stage=None):
    """Validate structure and hashes; optionally extract to a private staging directory."""
    # Reject duplicate manifests before reading one using ZipFile's name index.
    if sum(info.filename == MANIFEST_NAME for info in archive.infolist()) > 1:
        raise BackupError("Duplicate backup manifest")
    manifest = read_manifest(archive, allow_legacy)
    root, entries = archive_layout(archive, manifest)
    if manifest is not None:
        bare = manifest["bare"]
    else:
        bare = (root, ".git", "HEAD") not in entries
    git_parts = (root,) if bare else (root, ".git")
    for required in ("HEAD", "config"):
        item = entries.get((*git_parts, required))
        if not item or item[1] != "file":
            raise BackupError("Archive does not contain a valid Git repository layout")
    objects = (*git_parts, "objects")
    if not any(parts[:len(objects)] == objects for parts in entries):
        raise BackupError("Archive is missing the Git objects directory")
    if any(parts[:len(git_parts)] == git_parts and kind == "symlink"
           for parts, (_, kind) in entries.items()):
        raise BackupError("Symbolic links inside Git metadata are not supported")
    for unsafe in ("commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates"):
        if (*git_parts, *unsafe.split("/")) in entries:
            raise BackupError(f"Git repository depends on external storage: {unsafe}")
    total = sum(info.file_size for parts, (info, _) in entries.items()
                if parts != (MANIFEST_NAME,))
    if stage is not None:
        # macOS temp paths (for example /var) can have a symbolic-link ancestor.
        # Canonicalize the private staging root before comparing lexical link targets.
        stage = stage.resolve()
        if shutil.disk_usage(stage).free < total:
            raise BackupError("Not enough free space for the uncompressed archive")
    done = 0
    links = []
    for parts, (info, kind) in sorted(entries.items(), key=lambda item: (len(item[0]), item[0])):
        if parts == (MANIFEST_NAME,):
            continue  # Already read and CRC-checked.
        output = stage.joinpath(*parts) if stage is not None else None
        digest = hashlib.sha256()
        if kind == "dir":
            if info.file_size != 0:
                raise BackupError(f"Directory member contains data: {info.filename}")
            with archive.open(info) as src:
                src.read()
            if output is not None:
                output.mkdir(mode=0o700, parents=True, exist_ok=True)
            continue
        if kind == "symlink" and info.file_size > 65536:
            raise BackupError(f"Symbolic link target is too long: {info.filename}")
        if output is not None:
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with archive.open(info) as src:
            if kind == "symlink":
                data = src.read()
                digest.update(data)
                done += len(data)
                if output is not None:
                    links.append((output, os.fsdecode(data)))
            else:
                dst = output.open("xb") if output is not None else None
                try:
                    for block in iter(lambda: src.read(CHUNK), b""):
                        digest.update(block)
                        done += len(block)
                        if dst:
                            dst.write(block)
                        bar.update("Restoring" if stage is not None else "Verifying", done, total)
                finally:
                    if dst:
                        dst.close()
                if output is not None:
                    mode = (info.external_attr >> 16) & 0o777
                    output.chmod(mode or 0o600)
        if manifest is not None and digest.hexdigest() != manifest["files"][info.filename]["sha256"]:
            raise BackupError(f"Manifest SHA-256 mismatch: {info.filename}")
    if stage is not None:
        # Never create links until every ordinary file has been written.
        repo_root = (stage / root).resolve()
        for path, target in links:
            if not target or "\x00" in target or "\\" in target or ":" in target or target.startswith("/"):
                raise BackupError(f"Unsafe symbolic link target: {path.name}")
            # Lexical check before creating a link; resolved check below catches chains.
            lexical = Path(os.path.abspath(path.parent / target))
            try:
                lexical.relative_to(repo_root)
            except ValueError:
                raise BackupError(f"Symbolic link escapes repository: {path.name}") from None
            path.symlink_to(target, target_is_directory=lexical.is_dir())
        for path, _ in links:
            try:
                path.resolve(strict=False).relative_to(repo_root)
            except (ValueError, RuntimeError, OSError):
                raise BackupError(f"Symbolic link escapes repository or forms a loop: {path.name}") from None
    bar.update("Restoring" if stage is not None else "Verifying", total, total)
    bar.close()
    return root, bare, manifest


def checked_digest(stream, expected):
    if expected is not None:
        expected = expected.lower()
        if not HEX_DIGEST.fullmatch(expected):
            raise BackupError("Expected SHA-256 must contain exactly 64 hexadecimal characters")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(CHUNK), b""):
            digest.update(block)
        stream.seek(0)
        if digest.hexdigest() != expected:
            raise BackupError("Archive SHA-256 does not match the expected digest")


def secret_passphrase(confirm=False, no_prompt=False):
    secret = os.environ.get("GHBACKUP_PASSPHRASE")
    if secret is None:
        if no_prompt or not sys.stdin.isatty():
            raise BackupError("Encryption requires GHBACKUP_PASSPHRASE or an interactive terminal")
        secret = getpass.getpass("Archive passphrase: ")
        if confirm and secret != getpass.getpass("Confirm archive passphrase: "):
            raise BackupError("Passphrases do not match")
    if not secret or any(c in secret for c in ("\n", "\r", "\x00")):
        raise BackupError("Passphrase must be nonempty and contain no newline or NUL")
    return secret


def gpg_transform(source, output, passphrase, encrypt):
    """Use GnuPG's integrity-protected OpenPGP encryption, never custom crypto."""
    if not shutil.which("gpg"):
        raise BackupError("GnuPG (gpg) is required for encrypted archives")
    if os.path.lexists(output):
        raise BackupError("Encryption/decryption output already exists")
    # Use a private, isolated home so config, keys and passphrase caching cannot
    # affect the operation. gpg reads the passphrase only from its private pipe.
    with tempfile.TemporaryDirectory(prefix="ghbackup-gpg-") as home:
        env = dict(os.environ)
        for key in ("GHBACKUP_PASSPHRASE", "GH_TOKEN", "GITHUB_TOKEN"):
            env.pop(key, None)
        cmd = ["gpg", "--no-options", "--homedir", home, "--batch", "--no-tty",
               "--pinentry-mode", "loopback", "--no-symkey-cache", "--passphrase-fd", "0",
               "--output", str(output)]
        if encrypt:
            cmd += ["--cipher-algo", "AES256", "--s2k-mode", "3", "--compress-algo", "none",
                    "--symmetric"]
        else:
            cmd += ["--decrypt"]
        proc = subprocess.run([*cmd, str(source)], input=(passphrase + "\n").encode("utf-8"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        # GnuPG may launch an agent using the temporary homedir; terminate it before cleanup.
        if shutil.which("gpgconf"):
            subprocess.run(["gpgconf", "--homedir", home, "--kill", "gpg-agent"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        if proc.returncode:
            raise BackupError("GnuPG encryption failed" if encrypt else
                              "GnuPG decryption or integrity verification failed (wrong passphrase or damaged archive)")
    os.chmod(output, 0o600)


def is_encrypted(path):
    return str(path).lower().endswith(".gpg")


def archive_sidecar(path):
    return Path(str(path) + ".manifest.json" + (".gpg" if is_encrypted(path) else ""))


@contextmanager
def plaintext_file(path, passphrase=None, expected=None, workspace=None):
    """Decrypt only into a private, short-lived workspace; check ciphertext digest first."""
    if not is_encrypted(path):
        with path.open("rb") as stream:
            checked_digest(stream, expected)
            yield stream
        return
    if passphrase is None:
        raise BackupError("Encrypted archive requires a passphrase")
    # Work with a stable, private ciphertext copy to avoid checking a different
    # file from the one handed to GnuPG. Copy and hash in one pass.
    with tempfile.TemporaryDirectory(prefix=".ghbackup-decrypt-", dir=workspace) as tmp:
        ciphertext = Path(tmp) / "ciphertext.gpg"
        digest = hashlib.sha256()
        with path.open("rb") as src, ciphertext.open("xb") as dst:
            for block in iter(lambda: src.read(CHUNK), b""):
                digest.update(block)
                dst.write(block)
        if expected is not None:
            if not HEX_DIGEST.fullmatch(expected.lower()):
                raise BackupError("Expected SHA-256 must contain exactly 64 hexadecimal characters")
            if digest.hexdigest() != expected.lower():
                raise BackupError("Archive SHA-256 does not match the expected digest")
        plain = Path(tmp) / "plaintext"
        gpg_transform(ciphertext, plain, passphrase, False)
        with plain.open("rb") as stream:
            yield stream


def git_lfs_cmd(gitdir):
    bare = git_capture(["--git-dir", str(gitdir), "rev-parse", "--is-bare-repository"]) == "true"
    cmd = ["-C", str(gitdir if bare else gitdir.parent)]
    env = git_capture([*cmd, "lfs", "env"])
    media = next((line.split("=", 1)[1] for line in env.splitlines()
                  if line.startswith("LocalMediaDir=")), None)
    if not media or Path(media).resolve() != (gitdir / "lfs" / "objects").resolve():
        raise BackupError("Custom Git LFS storage is not supported; use repository-local storage")
    return cmd


def lfs_inventory(gitdir, bar):
    """Download all LFS objects reachable from refs and verify content IDs."""
    cmd = git_lfs_cmd(gitdir)
    # Do not let a repository-supplied .lfsconfig redirect the download to a
    # different endpoint. User-controlled Git configuration remains trusted.
    if git_snapshot(gitdir)["head"]["oid"]:
        if git_capture([*cmd, "ls-tree", "HEAD", ".lfsconfig"]):
            raise BackupError("Repository contains .lfsconfig; custom LFS endpoint configuration is not supported")
    try:
        info = json.loads(git_capture([*cmd, "lfs", "ls-files", "--all", "--json"]))
    except (ValueError, UnicodeError) as error:
        raise BackupError("Git LFS returned an invalid object inventory") from error
    if not isinstance(info, dict) or "files" not in info or (
            info["files"] is not None and not isinstance(info["files"], list)):
        raise BackupError("Unsupported Git LFS inventory (Git LFS 3.x with JSON support required)")
    objects = {}
    for item in info["files"] or []:
        if (not isinstance(item, dict) or item.get("oid_type") != "sha256"
                or not isinstance(item.get("oid"), str) or not HEX_DIGEST.fullmatch(item["oid"])
                or type(item.get("size")) is not int or item["size"] < 0):
            raise BackupError("Invalid Git LFS object inventory")
        oid, size = item["oid"], item["size"]
        if oid in objects and objects[oid] != size:
            raise BackupError("Conflicting Git LFS object sizes")
        objects[oid] = size
    if objects:
        print(f"Downloading {len(objects)} Git LFS objects...", file=sys.stderr)
        run_git([*cmd, "lfs", "fetch", "--all", "origin"], bar)
    result = {"objects": objects, "count": len(objects), "bytes": sum(objects.values())}
    check_lfs_objects(gitdir, result)
    return result


def checkout_lfs_local(gitdir):
    cmd = git_lfs_cmd(gitdir)
    # Configure the restored repository only, without installing hooks or
    # enabling automatic network smudging. Git LFS checkout needs filters.
    run_git([*cmd, "lfs", "install", "--local", "--skip-repo", "--skip-smudge"])
    run_git([*cmd, "lfs", "checkout"])
    listing = json.loads(git_capture([*cmd, "lfs", "ls-files", "--json"]))
    if not isinstance(listing, dict) or "files" not in listing or (
            listing["files"] is not None and not isinstance(listing["files"], list)):
        raise BackupError("Invalid LFS working-tree inventory")
    for record in listing["files"] or []:
        path = record.get("name")
        oid = record.get("oid")
        size = record.get("size")
        if not isinstance(path, str) or not isinstance(oid, str) or not HEX_DIGEST.fullmatch(oid):
            raise BackupError("Invalid LFS working-tree inventory record")
        target = gitdir.parent.joinpath(*member_parts(path))
        if (target.is_symlink() or not target.is_file() or target.stat().st_size != size
                or sha256_file(target) != oid):
            raise BackupError(f"Git LFS checkout did not materialize: {path}")


def check_lfs_objects(gitdir, inventory):
    if not isinstance(inventory, dict) or not isinstance(inventory.get("objects"), dict):
        raise BackupError("Invalid LFS manifest inventory")
    objects = inventory["objects"]
    if (inventory.get("count") != len(objects) or
            any(not HEX_DIGEST.fullmatch(oid) or type(size) is not int or size < 0
                for oid, size in objects.items()) or inventory.get("bytes") != sum(objects.values())):
        raise BackupError("Invalid LFS manifest totals or object IDs")
    for oid, size in objects.items():
        path = gitdir / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size or sha256_file(path) != oid:
            raise BackupError(f"Git LFS object missing or corrupt: {oid}")


def gitlinks(gitdir, commit):
    raw = git_capture(["--git-dir", str(gitdir), "ls-tree", "-r", "-z", commit])
    result = {}
    for line in raw.split("\x00"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, kind, oid = meta.split(" ")
        if mode == "160000":
            if kind != "commit" or not OBJECT_ID.fullmatch(oid):
                raise BackupError("Invalid Git submodule reference")
            parts = member_parts(path)
            if any(part.casefold() == ".git" for part in parts):
                raise BackupError("Invalid submodule path")
            result[path] = oid
    return result


def submodule_sources(gitdir, commit, links):
    if not links:
        return {}
    cmd = ["--git-dir", str(gitdir)]
    # Read configuration from the pinned Git object, never from a working-tree file.
    raw = git_capture([*cmd, "config", "-z", "--blob", f"{commit}:.gitmodules",
                       "--get-regexp", r"^submodule\..*\.path$"], optional=True)
    found = {}
    for part in (raw or "").split("\x00"):
        if not part:
            continue
        key, path = part.split("\n", 1)
        if path not in links:
            continue
        if path in found:
            raise BackupError(f"Duplicate submodule path in .gitmodules: {path}")
        value = git_capture([*cmd, "config", "--blob", f"{commit}:.gitmodules",
                             "--get-all", key[:-5] + ".url"], optional=True)
        if not value or "\n" in value or "\r" in value:
            raise BackupError(f"Invalid or missing URL for submodule: {path}")
        found[path] = value
    if set(found) != set(links):
        raise BackupError("Gitlinks do not match .gitmodules paths")
    return found


def submodule_url(parent, raw, ssh=False):
    """Accept only explicit GitHub HTTPS/SSH or relative GitHub URLs."""
    if raw.startswith(("./", "../")):
        owner, name, _, clean = parse_repo(parent, False)
        relative = posixpath.normpath(f"/{owner}/{name}.git/{raw}")
        raw = ("git@github.com:" if clean.startswith("git@") else
               "https://github.com/") + relative.lstrip("/")
    if not raw.startswith(("https://", "git@github.com:", "ssh://git@github.com/")):
        raise BackupError("Only GitHub HTTPS/SSH submodule URLs and relative GitHub URLs are supported")
    return parse_repo(raw, ssh)


def backup_submodules(gitdir, source, root_commit, bar, lfs=False, ssh=False, check=True):
    """Mirror recursive gitlinks of the pinned default HEAD only."""
    result = []
    if root_commit is None:
        return result
    storage = gitdir / "ghbackup-data" / "submodules"
    storage.mkdir(mode=0o700, parents=True, exist_ok=False)
    owner, name, _, _ = parse_repo(source, False)

    def visit(parent_git, parent_source, commit, prefix, ancestry):
        if len(ancestry) > 20:
            raise BackupError("Submodule recursion exceeds the depth limit (20)")
        links = gitlinks(parent_git, commit)
        urls = submodule_sources(parent_git, commit, links)
        for path, oid in sorted(links.items()):
            if len(result) >= 500:
                raise BackupError("Submodule count exceeds the limit (500)")
            full_path = prefix + "/" + path if prefix else path
            sub_owner, sub_name, remote, clean = submodule_url(parent_source, urls[path], ssh)
            key = (f"{sub_owner}/{sub_name}".lower(), oid)
            if key in ancestry:
                raise BackupError("Recursive submodule cycle detected")
            # A unique mirror for every path keeps each pinned HEAD independent.
            mirror_name = hashlib.sha256(full_path.encode("utf-8", "surrogateescape")).hexdigest() + ".git"
            mirror = storage / mirror_name
            print(f"Backing up submodule: {full_path}", file=sys.stderr)
            clone(remote, clean, mirror, bar, bare=True, check=False)
            cmd = ["--git-dir", str(mirror)]
            if git_capture([*cmd, "rev-parse", "--verify", "-q", oid + "^{commit}"], optional=True) != oid:
                run_git([*cmd, "fetch", "--no-tags", "origin", oid], bar)
            if git_capture([*cmd, "rev-parse", "--verify", oid + "^{commit}"]) != oid:
                raise BackupError("Submodule pinned commit missing")
            pin = f"refs/ghbackup/pinned/{oid}"
            existing = git_capture([*cmd, "rev-parse", "--verify", "-q", pin], optional=True)
            if existing is not None and existing != oid:
                raise BackupError("Reserved submodule pin ref conflicts with a source ref")
            run_git([*cmd, "update-ref", pin, oid])
            run_git([*cmd, "update-ref", "--no-deref", "HEAD", oid])
            if check:
                run_git([*cmd, "fsck", "--full"])
            item = {"path": full_path, "parent": prefix, "gitlink": path,
                    "source": clean, "commit": oid, "mirror": mirror_name}
            if lfs:
                item["lfs"] = lfs_inventory(mirror, bar)
            result.append(item)
            visit(mirror, clean, oid, full_path, ancestry | {key})
    visit(gitdir, source, root_commit, "", {(f"{owner}/{name}".lower(), root_commit)})
    return result


def verify_extended_restore(repo, gitdir, manifest, check, checkout_submodules=False, checkout_lfs=False):
    features = manifest.get("extensions", {}) if manifest else {}
    if not isinstance(features, dict):
        raise BackupError("Invalid manifest extensions")
    if checkout_lfs and "lfs" not in features:
        raise BackupError("Archive has no LFS object inventory")
    if checkout_submodules and "submodules" not in features:
        raise BackupError("Archive has no submodule inventory")
    if checkout_lfs or checkout_submodules:
        if manifest["bare"]:
            raise BackupError("Checkout options need a non-bare backup; bare mirrors are restored with their objects")
    if "lfs" in features:
        check_lfs_objects(gitdir, features["lfs"])
    if checkout_lfs:
        # checkout uses local object storage only, unlike git lfs pull.
        checkout_lfs_local(gitdir)
    if "github_metadata" in features:
        meta = features["github_metadata"]
        if (not isinstance(meta, dict) or meta.get("directory") != "ghbackup-data/github"
                or not isinstance(meta.get("counts"), dict)
                or set(meta["counts"]) != {"issues", "pull-requests", "releases"}):
            raise BackupError("Invalid GitHub metadata manifest")
        for name, count in meta["counts"].items():
            file = gitdir / "ghbackup-data" / "github" / (name + ".json")
            try:
                records = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError) as error:
                raise BackupError(f"Invalid restored GitHub metadata: {name}") from error
            if type(count) is not int or not isinstance(records, list) or len(records) != count:
                raise BackupError(f"GitHub metadata count mismatch: {name}")
    items = features.get("submodules", [])
    if not isinstance(items, list) or len(items) > 500:
        raise BackupError("Invalid submodule manifest")
    parents = {"": (gitdir, manifest["head"]["oid"] if manifest else None)}
    for item in items:
        if not isinstance(item, dict):
            raise BackupError("Invalid submodule record")
        path, parent, link, oid, name = (item.get(k) for k in ("path", "parent", "gitlink", "commit", "mirror"))
        if (not all(isinstance(v, str) for v in (path, parent, link, oid, name))
                or not OBJECT_ID.fullmatch(oid) or not re.fullmatch(r"[0-9a-f]{64}\.git", name)
                or path != (parent + "/" + link if parent else link)
                or path in parents or parent not in parents):
            raise BackupError("Invalid submodule manifest path or parent")
        parts = member_parts(path)
        if any(part.casefold() == ".git" for part in parts):
            raise BackupError("Invalid submodule checkout path")
        parent_git, parent_commit = parents[parent]
        if not parent_commit or gitlinks(parent_git, parent_commit).get(link) != oid:
            raise BackupError(f"Submodule pin does not match parent Gitlink: {path}")
        mirror = gitdir / "ghbackup-data" / "submodules" / name
        if (not mirror.is_dir() or mirror.is_symlink() or
                any((mirror / unsafe).exists() for unsafe in
                    ("commondir", "gitdir", "objects/info/alternates", "objects/info/http-alternates"))):
            raise BackupError("Invalid or external submodule mirror")
        cmd = ["--git-dir", str(mirror)]
        if git_capture([*cmd, "rev-parse", "--verify", "HEAD^{commit}"]) != oid:
            raise BackupError(f"Submodule mirror HEAD does not match recorded commit: {path}")
        if check:
            run_git([*cmd, "fsck", "--full"])
        if "lfs" in item:
            check_lfs_objects(mirror, item["lfs"])
        parents[path] = (mirror, oid)
        if checkout_submodules:
            target = repo.joinpath(*parts)
            # Do not allow previously restored symlinks or existing files to redirect clone.
            if target.resolve() != repo.resolve().joinpath(*parts):
                raise BackupError(f"Unsafe submodule checkout destination: {path}")
            if target.exists():
                if not target.is_dir() or any(target.iterdir()):
                    raise BackupError(f"Submodule checkout would overwrite files: {path}")
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
            run_git(["clone", "--no-local", "--no-checkout", "--", mirror.resolve().as_uri(), str(target)])
            clean = parse_repo(item["source"], False)[3]
            run_git(["-C", str(target), "config", "remote.origin.url", clean])
            with tempfile.TemporaryDirectory(prefix="hooks-", dir=repo.parent) as hooks:
                run_git(["-C", str(target), "-c", f"core.hooksPath={hooks}", "checkout", "--detach", oid])
            if "lfs" in item and item["lfs"]["count"]:
                shutil.copytree(mirror / "lfs" / "objects", target / ".git" / "lfs" / "objects",
                                dirs_exist_ok=True)
                if checkout_lfs:
                    checkout_lfs_local(target / ".git")
    if "submodules" in features:
        for parent, (parent_git, parent_commit) in parents.items():
            actual_links = gitlinks(parent_git, parent_commit) if parent_commit else {}
            recorded_links = {r["gitlink"]: r["commit"] for r in items if r["parent"] == parent}
            if actual_links != recorded_links:
                raise BackupError(f"Submodule inventory incomplete for {parent or 'root'}")


def metadata_api_list(endpoint, params, token):
    """Paginate only a fixed GitHub API endpoint; no redirects or linked URLs."""
    result = []
    for page in range(1, 10001):
        query = urllib.parse.urlencode({**params, "per_page": 100, "page": page})
        url = f"https://api.github.com{endpoint}?{query}"
        items, more = github_api_request(url, token)
        if more and not items:
            raise BackupError("GitHub metadata API returned an empty page with a next link")
        if any(not isinstance(item, dict) for item in items):
            raise BackupError("Invalid GitHub metadata item")
        result.extend(items)
        if not more:
            return result
    raise BackupError("GitHub metadata pagination safety limit reached")


def metadata_export(gitdir, owner, name):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    base = f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"
    storage = gitdir / "ghbackup-data" / "github"
    storage.mkdir(mode=0o700, parents=True, exist_ok=False)
    params = {"state": "all", "sort": "created", "direction": "asc"}
    print("Exporting GitHub issues, pull requests and releases...", file=sys.stderr)
    issues = [i for i in metadata_api_list(base + "/issues", params, token) if "pull_request" not in i]
    pulls = metadata_api_list(base + "/pulls", params, token)
    releases = metadata_api_list(base + "/releases", {}, token)

    def id_field(item, field):
        value = item.get(field)
        if type(value) is not int or value < 1:
            raise BackupError(f"Invalid GitHub metadata {field}")
        return value

    for issue in issues:
        number = id_field(issue, "number")
        issue["ghbackup_comments"] = metadata_api_list(f"{base}/issues/{number}/comments", {}, token)
    for pull in pulls:
        number = id_field(pull, "number")
        pull["ghbackup_comments"] = metadata_api_list(f"{base}/issues/{number}/comments", {}, token)
        pull["ghbackup_reviews"] = metadata_api_list(f"{base}/pulls/{number}/reviews", {}, token)
        pull["ghbackup_review_comments"] = metadata_api_list(f"{base}/pulls/{number}/comments", {}, token)
    for release in releases:
        number = id_field(release, "id")
        release["ghbackup_assets"] = metadata_api_list(f"{base}/releases/{number}/assets", {}, token)
    counts = {}
    for filename, records in (("issues", issues), ("pull-requests", pulls), ("releases", releases)):
        (storage / (filename + ".json")).write_text(json.dumps(records, ensure_ascii=True, indent=2) + "\n",
                                                    encoding="utf-8")
        counts[filename] = len(records)
    return {"directory": "ghbackup-data/github", "counts": counts,
            "exported_utc": datetime.now(timezone.utc).isoformat()}


def restore_archive(path, dest, bar, allow_legacy=False, expected=None, check=True,
                    passphrase=None, checkout_submodules=False, checkout_lfs=False):
    """Restore a trusted archive, staging and verifying before reserving the destination."""
    if os.path.lexists(dest):
        raise BackupError(f"{dest} already exists; refusing to overwrite")
    if not shutil.which("git"):
        raise BackupError("Git not found; install Git first")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ghbackup-restore-", dir=dest.parent) as tmp:
        stage = Path(tmp)
        with plaintext_file(path, passphrase, expected, workspace=stage) as src:
            with zipfile.ZipFile(src) as archive:
                root, bare, manifest = inspect_archive(archive, bar, allow_legacy, stage)
        repo = stage / root
        gitdir = repo if bare else repo / ".git"
        cmd = ["--git-dir", str(gitdir)]
        if check:
            print("Checking restored Git objects and references...", file=sys.stderr)
            run_git([*cmd, "fsck", "--full"])
        if manifest is not None:
            actual = git_snapshot(gitdir)
            if actual["head"] != manifest["head"] or actual["refs"] != manifest["refs"]:
                raise BackupError("Restored Git refs or HEAD do not match manifest")
        verify_extended_restore(repo, gitdir, manifest, check, checkout_submodules, checkout_lfs)
        # Reserve a new wrapper directory atomically; never replace an existing one.
        try:
            dest.mkdir(mode=0o700)
        except FileExistsError:
            raise BackupError(f"{dest} already exists; refusing to overwrite") from None
        try:
            os.rename(repo, dest / root)
        except BaseException:
            dest.rmdir()  # A failed move should leave the new wrapper empty.
            raise
    return dest / root


def archive_command(command, argv):
    parser = argparse.ArgumentParser(prog=f"ghbackup.py {command}")
    parser.add_argument("archive", help="path to a ghbackup ZIP")
    if command == "restore":
        parser.add_argument("destination", help="new directory in which to restore the repository")
        parser.add_argument("--skip-git-check", action="store_true", help="skip restored git fsck")
        parser.add_argument("--checkout-submodules", action="store_true", help="populate pinned submodule working trees offline")
        parser.add_argument("--checkout-lfs", action="store_true", help="hydrate checked-out LFS files from stored objects offline")
    if command != "manifest":
        parser.add_argument("--allow-legacy", action="store_true", help="accept earlier ZIPs without a manifest")
    parser.add_argument("--sha256", metavar="DIGEST", help="require the expected archive SHA-256")
    parser.add_argument("--quiet", action="store_true", help="hide progress bars")
    args = parser.parse_args(argv)
    path = Path(args.archive).expanduser().absolute()
    passphrase = secret_passphrase() if is_encrypted(path) else None
    bar = Bar(enabled=not args.quiet)
    try:
        if command == "restore":
            dest = Path(args.destination).expanduser().absolute()
            restored = restore_archive(path, dest, bar, args.allow_legacy, args.sha256,
                                       not args.skip_git_check, passphrase, args.checkout_submodules, args.checkout_lfs)
            print(f"Restore complete: {restored}", file=sys.stderr)
            print(restored)
        else:
            with plaintext_file(path, passphrase, args.sha256) as src:
                with zipfile.ZipFile(src) as archive:
                    root, bare, manifest = inspect_archive(archive, bar, getattr(args, "allow_legacy", False))
            if command == "manifest":
                print(json.dumps(manifest, indent=2, sort_keys=True))
            else:
                print(f"Archive verified: {path}", file=sys.stderr)
                print(path)
    finally:
        bar.close()


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def add_retention_options(parser, automatic=True):
    parser.add_argument("--keep", type=positive_int, metavar="N",
                        help="keep the newest N verified, managed snapshots per repository")
    parser.add_argument("--retention-days", type=positive_int, metavar="DAYS",
                        help="expire verified managed snapshots older than DAYS")
    if automatic:
        parser.add_argument("--retention-dry-run", action="store_true",
                            help="report proposed retention deletions without deleting")


def validate_backup_options(parser, args):
    if args.cache_dir and not args.incremental:
        parser.error("--cache-dir requires --incremental")
    if args.retention_dry_run and not (args.keep or args.retention_days):
        parser.error("--retention-dry-run requires --keep or --retention-days")
    if args.skip_git_check and (args.keep or args.retention_days):
        parser.error("automatic retention requires Git integrity checks")
    if args.no_prompt:
        os.environ["GIT_TERMINAL_PROMPT"] = "0"


def add_backup_options(parser):
    parser.add_argument("--ssh", action="store_true", help="clone via SSH")
    parser.add_argument("--bare", action="store_true", help="bare Git mirror only, without checked-out files")
    parser.add_argument("--store", action="store_true", help="store files without compression (faster)")
    parser.add_argument("--sha256", action="store_true", help="print the ZIP SHA-256 digest on stderr")
    parser.add_argument("--skip-git-check", action="store_true", help="skip git fsck (manifest and ZIP integrity still verified)")
    parser.add_argument("--quiet", action="store_true", help="hide progress bars")
    parser.add_argument("--no-prompt", action="store_true", help="disable Git terminal authentication prompts")
    parser.add_argument("--incremental", action="store_true", help="reuse a persistent mirror for network-efficient backups")
    parser.add_argument("--cache-dir", help="mirror cache directory")
    parser.add_argument("--manifest-sidecar", action="store_true", help="write JSON manifest with final ZIP SHA-256 and size")
    parser.add_argument("--lfs", action="store_true", help="fetch and verify reachable Git LFS binary objects")
    parser.add_argument("--submodules", action="store_true", help="back up recursive submodules pinned by default HEAD")
    parser.add_argument("--metadata", action="store_true", help="export GitHub issues, pull requests and release metadata")
    parser.add_argument("--encrypt", action="store_true", help="encrypt the ZIP using GnuPG AES-256")
    add_retention_options(parser)
    parser.add_argument("--version", action="version", version=f"ghbackup {VERSION}")


AUTO_NAME = re.compile(r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)_(?P<repo>[A-Za-z0-9._-]+)_"
                       r"(?P<stamp>\d{4}-\d{2}-\d{2}_\d{6}Z)(?:-\d{3,})?\.zip(?:\.gpg)?\Z")


def generated_target(directory, owner, name, encrypt=False):
    """Choose a fresh managed filename; callers hold the directory lock."""
    prefix = f"{owner}_{name}_{datetime.now(timezone.utc):%Y-%m-%d_%H%M%S}Z"
    i = 0
    while True:
        target = directory / (prefix + (f"-{i:03d}" if i else "") + (".zip.gpg" if encrypt else ".zip"))
        if not os.path.lexists(target) and not os.path.lexists(archive_sidecar(target)):
            return target
        i += 1


def file_identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise BackupError(f"Not a regular file: {path.name}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def retained_candidate(path, match, now, passphrase=None):
    """Return a verified managed record; never consider arbitrary ZIPs deletable."""
    identity = file_identity(path)
    with plaintext_file(path, passphrase) as stream, zipfile.ZipFile(stream) as archive:
        manifest = read_manifest(archive, False)
        if (manifest.get("retention_managed") is not True
                or manifest.get("managed_filename") != path.name):
            raise BackupError("not an automatically managed archive")
        claimed = manifest.get("repository")
        expected = f"{match['owner']}/{match['repo']}"
        if not isinstance(claimed, str) or claimed.casefold() != expected.casefold():
            raise BackupError("repository identity does not match managed filename")
        # Reject malformed dates, future snapshots, skipped Git checks.
        datetime.strptime(match["stamp"], "%Y-%m-%d_%H%M%SZ")
        if manifest.get("git_check") != "passed":
            raise BackupError("Git check was not recorded as passed")
        value = manifest.get("created_utc")
        if not isinstance(value, str):
            raise BackupError("missing creation time")
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if created.tzinfo is None or created > now:
            raise BackupError("invalid or future creation time")
        inspect_archive(archive, Bar(enabled=False))
    if file_identity(path) != identity:
        raise BackupError("archive changed during verification")
    sidecar = archive_sidecar(path)
    side_identity = None
    if os.path.lexists(sidecar):
        side_identity = file_identity(sidecar)
        if side_identity[2] > MANIFEST_LIMIT + 65536:
            raise BackupError("sidecar too large")
        with plaintext_file(sidecar, passphrase) as src:
            payload = src.read(MANIFEST_LIMIT + 4097)
            if len(payload) > MANIFEST_LIMIT + 4096:
                raise BackupError("sidecar too large")
            metadata = json.loads(payload, object_pairs_hook=unique_json)
        if not isinstance(metadata, dict):
            raise BackupError("invalid sidecar")
        final = metadata.pop("archive", None)
        if (metadata != manifest or not isinstance(final, dict)
                or final.get("filename") != path.name
                or final.get("size") != identity[2]
                or final.get("sha256") != sha256_file(path)):
            raise BackupError("sidecar does not match this archive")
        if file_identity(sidecar) != side_identity or file_identity(path) != identity:
            raise BackupError("archive or sidecar changed during verification")
    return {"path": path, "identity": identity, "sidecar": sidecar,
            "side_identity": side_identity, "repository": expected.lower(),
            "created": created.astimezone(timezone.utc)}


def retention_plan(directory, keep, days, repo_filter=None, *, now=None, current=None, passphrase=None):
    """Only verified, explicitly managed snapshots become deletion candidates."""
    now = now or datetime.now(timezone.utc)
    groups = {}
    skipped = []
    for path in sorted(directory.iterdir()):
        match = AUTO_NAME.fullmatch(path.name)
        if not match:
            continue
        slug = f"{match['owner']}/{match['repo']}".lower()
        if repo_filter and slug != repo_filter:
            continue
        try:
            candidate = retained_candidate(path, match, now, passphrase)
        except (BackupError, OSError, ValueError, UnicodeError, zipfile.BadZipFile,
                RuntimeError, NotImplementedError, OverflowError) as error:
            skipped.append({"path": str(path), "reason": str(error)})
            continue
        groups.setdefault(candidate["repository"], []).append(candidate)
    if current is not None and not any(r["path"] == current for group in groups.values() for r in group):
        raise BackupError("New backup was not eligible for retention; no archives deleted")
    kept, remove = [], []
    for records in groups.values():
        records.sort(key=lambda r: (r["created"], r["path"].name), reverse=True)
        for i, record in enumerate(records):
            reasons = []
            if keep is not None and i >= keep:
                reasons.append(f"outside newest {keep}")
            if days is not None and (now - record["created"]).total_seconds() > days * 86400:
                reasons.append(f"older than {days} days")
            if i == 0 or record["path"] == current or not reasons:
                kept.append(record)
            else:
                record["reasons"] = reasons
                remove.append(record)
    return kept, remove, skipped


def execute_retention(directory, keep, days, apply, repo_filter=None, current=None, now=None, passphrase=None):
    kept, remove, skipped = retention_plan(directory, keep, days, repo_filter,
                                           now=now, current=current, passphrase=passphrase)
    report = {
        "directory": str(directory), "applied": apply, "keep": keep,
        "retention_days": days, "kept": [str(r["path"]) for r in kept],
        "candidates": [{"path": str(r["path"]), "reasons": r["reasons"],
                        "sidecar": str(r["sidecar"]) if r["side_identity"] else None}
                       for r in remove], "skipped": skipped, "deleted": [], "errors": [],
    }
    if apply:
        # Validate all planned deletions and survivors again before deleting anything.
        try:
            for record in kept + remove:
                if file_identity(record["path"]) != record["identity"]:
                    raise BackupError("A verified archive changed after planning; no deletions performed")
                if record["side_identity"]:
                    if file_identity(record["sidecar"]) != record["side_identity"]:
                        raise BackupError("A verified sidecar changed after planning; no deletions performed")
                elif os.path.lexists(record["sidecar"]):
                    raise BackupError("A sidecar appeared after planning; no deletions performed")
        except (BackupError, OSError) as error:
            report["errors"].append(str(error))
            return report
        for record in remove:
            try:
                # The directory lock serializes cooperating ghbackup processes.
                if file_identity(record["path"]) != record["identity"]:
                    raise BackupError("archive changed; refusing to delete")
                if record["side_identity"]:
                    if file_identity(record["sidecar"]) != record["side_identity"]:
                        raise BackupError("sidecar changed; refusing to delete")
                elif os.path.lexists(record["sidecar"]):
                    raise BackupError("sidecar appeared; refusing to delete")
                record["path"].unlink()
                report["deleted"].append(str(record["path"]))
                if record["side_identity"]:
                    # Do not silently remove a replacement sidecar.
                    if file_identity(record["sidecar"]) != record["side_identity"]:
                        raise BackupError("ZIP deleted, but sidecar changed; leaving sidecar")
                    record["sidecar"].unlink()
                    report["deleted"].append(str(record["sidecar"]))
            except (BackupError, OSError) as error:
                report["errors"].append(f"{record['path']}: {error}")
                break
    return report


def print_retention(report):
    print(f"Retention {'applied' if report['applied'] else 'dry run'}: "
          f"{len(report['kept'])} kept, {len(report['candidates'])} candidates, "
          f"{len(report['skipped'])} skipped", file=sys.stderr)
    for item in report["candidates"]:
        print(f"  {'Candidate' if report['applied'] else 'Would delete'}: {item['path']}",
              file=sys.stderr)
    for item in report["skipped"]:
        print(f"  Skipped: {item['path']} ({item['reason']})", file=sys.stderr)
    for error in report["errors"]:
        print(f"  Retention error: {error}", file=sys.stderr)


def prune_command(argv):
    parser = argparse.ArgumentParser(prog="ghbackup.py prune",
                                     description="Plan retention (dry run unless --apply)")
    parser.add_argument("directory", help="directory containing managed ZIP archives")
    parser.add_argument("--repo", help="restrict retention to one owner/repository")
    parser.add_argument("--batch", action="store_true", help="scan immediate batch repository subdirectories")
    parser.add_argument("--apply", action="store_true", help="actually delete eligible snapshots")
    add_retention_options(parser, automatic=False)
    args = parser.parse_args(argv)
    if not (args.keep or args.retention_days):
        parser.error("specify --keep and/or --retention-days")
    repo_filter = None
    if args.repo:
        owner, name, _, _ = parse_repo(args.repo, False)
        repo_filter = f"{owner}/{name}".lower()
    directory = Path(args.directory).expanduser().absolute()
    if not directory.is_dir():
        raise BackupError("Retention directory does not exist")
    dirs = [directory]
    if args.batch:
        dirs = [p for p in sorted(directory.iterdir()) if not p.is_symlink() and p.is_dir()
                and re.fullmatch(r"[a-z0-9][a-z0-9-]*_[a-z0-9._-]+", p.name)]
    reports = []
    for folder in dirs:
        try:
            with cache_lock(folder / ".ghbackup-retention.lock", "Backup directory"):
                report = execute_retention(folder, args.keep, args.retention_days,
                                           args.apply, repo_filter, passphrase=(secret_passphrase(no_prompt=True) if os.environ.get("GHBACKUP_PASSPHRASE") else None))
        except (BackupError, OSError) as error:
            report = {"directory": str(folder), "applied": args.apply, "keep": args.keep,
                      "retention_days": args.retention_days, "kept": [], "candidates": [],
                      "skipped": [], "deleted": [], "errors": [str(error)]}
        reports.append(report)
        print_retention(report)
    print(json.dumps({"reports": reports}, indent=2))
    return int(any(report["errors"] for report in reports))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward API credentials to another location."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_page(org, page, token):
    """Read one GitHub organization repo page; no redirects or environment URL overrides."""
    query = urllib.parse.urlencode({"type": "all", "sort": "full_name",
                                   "direction": "asc", "per_page": 100, "page": page})
    url = f"https://api.github.com/orgs/{urllib.parse.quote(org, safe='')}/repos?{query}"
    return github_api_request(url, token)


def github_api_request(url, token):
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": f"ghbackup/{VERSION}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            payload = response.read(32 * 1024 * 1024 + 1)
            if len(payload) > 32 * 1024 * 1024:
                raise BackupError("GitHub repository listing response exceeds size limit")
            items = json.loads(payload)
            link = response.headers.get("Link", "")
    except urllib.error.HTTPError as error:
        raise BackupError(f"GitHub API listing failed (HTTP {error.code}); "
                          "check access, organization name and API rate limits") from None
    except (urllib.error.URLError, TimeoutError, ValueError, UnicodeError):
        raise BackupError("GitHub API listing failed (network or invalid response)") from None
    if not isinstance(items, list):
        raise BackupError("Unexpected GitHub repository listing response")
    # Use the existence of the next link but construct the next page ourselves:
    # never forward the Authorization header to a supplied Link URL.
    has_next = bool(re.search(r'<[^>]+>\s*;\s*rel="next"', link, re.I))
    return items, has_next


def organization_repos(org, exclude_forks=False, exclude_archived=False):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", org):
        raise BackupError("Invalid GitHub organization name")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    result = []
    page = 1
    while True:
        items, more = api_page(org, page, token)
        if more and not items:
            raise BackupError("GitHub returned an empty page with a next link")
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get("full_name"), str)
                    or not isinstance(item.get("fork"), bool)
                    or not isinstance(item.get("archived"), bool)):
                raise BackupError("Unexpected GitHub repository metadata")
            owner, name, _, _ = parse_repo(item["full_name"], False)
            if owner.lower() != org.lower():
                raise BackupError("GitHub returned a repository outside the requested organization")
            if (exclude_forks and item["fork"]) or (exclude_archived and item["archived"]):
                continue
            result.append(f"{owner}/{name}")
        if not more:
            return result
        page += 1
        if page > 10000:
            raise BackupError("Organization pagination safety limit reached")


def batch_repositories(args):
    """Validate all inputs and complete discovery before any backups are started."""
    raw = list(args.repo)
    for filename in args.repo_file:
        try:
            for line in Path(filename).expanduser().read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    raw.append(line)
        except (OSError, UnicodeError) as error:
            raise BackupError(f"Cannot read repository list: {error}") from None
    # Validate explicit inputs first, then discover organizations.
    parsed = [parse_repo(value, args.ssh) for value in raw]
    for org in dict.fromkeys(name.lower() for name in args.organization):
        parsed.extend(parse_repo(value, args.ssh) for value in
                      organization_repos(org, args.exclude_forks, args.exclude_archived))
    unique = {}
    for item in parsed:
        key = (item[0].lower(), item[1].lower())
        unique.setdefault(key, item)
    if not unique:
        raise BackupError("No accessible repositories selected")
    return list(unique.values())


def batch_command(argv):
    parser = argparse.ArgumentParser(prog="ghbackup.py batch",
                                     description="Back up multiple repositories and organizations")
    parser.add_argument("destination", help="root directory for per-repository backup folders")
    parser.add_argument("--repo", action="append", default=[], help="repository or GitHub URL (repeatable)")
    parser.add_argument("--repo-file", action="append", default=[], help="UTF-8 repository list (repeatable)")
    parser.add_argument("--organization", "--org", action="append", default=[],
                        help="discover repositories in a GitHub organization (repeatable)")
    parser.add_argument("--exclude-forks", action="store_true", help="exclude forks from organization discovery")
    parser.add_argument("--exclude-archived", action="store_true", help="exclude archived repos from organization discovery")
    parser.add_argument("--fail-fast", action="store_true", help="stop after the first failed repository")
    parser.add_argument("--dry-run", action="store_true", help="show selected repos and folders; do not write backups")
    add_backup_options(parser)
    args = parser.parse_args(argv)
    if not (args.repo or args.repo_file or args.organization):
        parser.error("specify --repo, --repo-file or --organization")
    validate_backup_options(parser, args)
    repos = batch_repositories(args)
    destination = Path(args.destination).expanduser().absolute()
    if os.path.lexists(destination) and not destination.is_dir():
        raise BackupError("Batch destination must be a directory")
    if args.incremental and not args.cache_dir:
        args.cache_dir = str(destination / ".ghbackup-cache")
    results = []
    failed = False
    if not args.dry_run and not shutil.which("git"):
        raise BackupError("Git not found; install Git first")
    for item in repos:
        owner, name, _, _ = item
        folder = destination / f"{owner.lower()}_{name.lower()}"
        record = {"repository": f"{owner}/{name}", "directory": str(folder)}
        if args.dry_run:
            record["status"] = "planned"
        elif failed and args.fail_fast:
            record["status"] = "skipped"
        else:
            try:
                if folder.is_symlink():
                    raise BackupError("Batch repository directory is a symbolic link")
                target, report = run_backup(item, folder, args, force_directory=True)
                record.update(status="success", archive=str(target))
                if report:
                    record["retention"] = report
                    if report["errors"]:
                        record["status"] = "failed"
                        record["error"] = "Backup published but retention failed"
                        failed = True
            except (BackupError, OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
                record.update(status="failed", error=str(error))
                print(f"{record['repository']}: {error}", file=sys.stderr)
                failed = True
        results.append(record)
    summary = {k: sum(r["status"] == k for r in results)
               for k in ("planned", "success", "failed", "skipped")}
    print(json.dumps({"dry_run": args.dry_run, "summary": summary, "results": results}, indent=2))
    return int(failed)


def create_backup(parsed, target, args, generated):
    owner, name, source, clean = parsed
    if os.path.lexists(target):
        raise BackupError(f"{target} already exists; refusing to overwrite")
    sidecar = archive_sidecar(target)
    if args.manifest_sidecar and os.path.lexists(sidecar):
        raise BackupError(f"{sidecar} already exists; refusing to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).isoformat()
    cache_dir = (Path(args.cache_dir).expanduser().absolute() if args.cache_dir
                 else target.parent / ".ghbackup-cache")

    print(f"Repository  : {owner}/{name}\nDestination : {target}\n", file=sys.stderr)
    bar = Bar(enabled=not args.quiet)
    # Work beside the target, on the same filesystem, without filling /tmp.
    with tempfile.TemporaryDirectory(prefix=".ghbackup-", dir=target.parent) as tmp:
        # Keep the manifest filename distinct from the top-level repository directory.
        root_name = name + "-repository" if name.casefold() == MANIFEST_NAME.casefold() else name
        workdir = Path(tmp) / "repo" / root_name
        workdir.mkdir(parents=True)
        partial = Path(tmp) / "partial.zip.tmp"
        try:
            reused = False
            if args.incremental:
                reused = incremental_clone(source, clean, owner, name, cache_dir, workdir, bar,
                                           bare=args.bare, check=not args.skip_git_check)
            else:
                clone(source, clean, workdir, bar, bare=args.bare,
                      check=not args.skip_git_check)
            gitdir = workdir if args.bare else workdir / ".git"
            manifest = {
                "format": "ghbackup", "schema_version": 1, "tool_version": VERSION,
                "repository": f"{owner}/{name}", "source": clean,
                "root": root_name, "bare": args.bare, "started_utc": started,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "transfer_mode": "incremental" if args.incremental else "full",
                "cache_reused": reused, "git_check": "skipped" if args.skip_git_check else "passed",
                "retention_managed": generated, "managed_filename": target.name if generated else None,
                **git_snapshot(gitdir),
            }
            extensions = {}
            if args.lfs:
                extensions["lfs"] = lfs_inventory(gitdir, bar)
            if args.submodules:
                extensions["submodules"] = backup_submodules(gitdir, clean, manifest["head"]["oid"], bar,
                                                             args.lfs, args.ssh, not args.skip_git_check)
            if args.metadata:
                extensions["github_metadata"] = metadata_export(gitdir, owner, name)
            if extensions:
                manifest["extensions"] = extensions
            if args.encrypt:
                manifest["encrypted"] = "openpgp-aes256"
            make_zip(workdir, partial, bar, store=args.store, manifest=manifest)
            with zipfile.ZipFile(partial) as archive:
                inspect_archive(archive, bar)
            if args.encrypt:
                cipher = Path(tmp) / "partial.gpg"
                gpg_transform(partial, cipher, args._passphrase, True)
                # Round-trip verify encryption before publication.
                with plaintext_file(cipher, args._passphrase, workspace=tmp) as stream:
                    digest_plain = hashlib.sha256()
                    for block in iter(lambda: stream.read(CHUNK), b""):
                        digest_plain.update(block)
                    if digest_plain.hexdigest() != sha256_file(partial):
                        raise BackupError("Encryption round-trip did not reproduce the verified ZIP")
                partial.unlink()
                partial = cipher
            digest = sha256_file(partial) if args.sha256 or args.manifest_sidecar else None
            if args.manifest_sidecar:
                metadata = dict(manifest, archive={"filename": target.name,
                                                  "size": partial.stat().st_size,
                                                  "sha256": digest})
                partial_manifest = Path(tmp) / "manifest.json.tmp"
                partial_manifest.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n",
                                            encoding="utf-8")
                if args.encrypt:
                    encrypted_manifest = Path(tmp) / "manifest.gpg"
                    gpg_transform(partial_manifest, encrypted_manifest, args._passphrase, True)
                    partial_manifest.unlink()
                    partial_manifest = encrypted_manifest
            publish(partial, target)
            if args.manifest_sidecar:
                try:
                    publish(partial_manifest, sidecar)
                except (BackupError, OSError) as error:
                    raise BackupError(f"ZIP was published successfully at {target}, but sidecar failed: {error}") from error
        finally:
            bar.close()

    print(f"\nBackup complete ({human(target.stat().st_size)})", file=sys.stderr)
    if args.sha256:
        print(f"SHA-256: {digest}", file=sys.stderr)
    if args.manifest_sidecar:
        print(f"Manifest: {sidecar}", file=sys.stderr)
    return target


def run_backup(parsed, dest, args, force_directory=False):
    owner, name, _, _ = parsed
    target = Path(os.path.abspath(os.path.expanduser(dest)))
    if not force_directory and not target.is_dir() and is_encrypted(target) and not args.encrypt:
        raise BackupError("An explicit .gpg filename requires --encrypt")
    explicit = target.name.lower().endswith((".zip", ".zip.gpg"))
    generated = force_directory or target.is_dir() or not explicit
    if args.encrypt and not generated and not is_encrypted(target):
        target = Path(str(target) + ".gpg")
    if args.encrypt and not getattr(args, "_passphrase", None):
        args._passphrase = secret_passphrase(confirm=True, no_prompt=args.no_prompt)
    policy = args.keep is not None or args.retention_days is not None
    if policy and not generated:
        raise BackupError("Automatic retention requires a destination directory, not an explicit ZIP filename")
    if generated:
        target.mkdir(parents=True, exist_ok=True)
        lock = cache_lock(target / ".ghbackup-retention.lock", "Backup directory")
    else:
        lock = nullcontext()
    with lock:
        if generated:
            target = generated_target(target, owner, name, args.encrypt)
        create_backup(parsed, target, args, generated)
        report = None
        if policy:
            try:
                report = execute_retention(target.parent, args.keep, args.retention_days,
                                           not args.retention_dry_run,
                                           f"{owner}/{name}".lower(), current=target, passphrase=getattr(args, "_passphrase", None))
            except (BackupError, OSError) as error:
                report = {"directory": str(target.parent), "applied": not args.retention_dry_run,
                          "kept": [], "candidates": [], "skipped": [], "deleted": [],
                          "errors": [str(error)]}
            print_retention(report)
        return target, report


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("restore", "verify", "manifest"):
        return archive_command(argv[0], argv[1:])
    if argv and argv[0] == "batch":
        return batch_command(argv[1:])
    if argv and argv[0] == "prune":
        return prune_command(argv[1:])
    if argv and argv[0] == "backup":
        argv.pop(0)
    parser = argparse.ArgumentParser(
        description="Back up accessible Git references and objects to a ZIP.",
        epilog=("Other commands: batch, prune, restore, verify, manifest (each supports --help). "
                "Optional LFS, submodule and GitHub metadata backups and archive encryption are available."),
    )
    parser.add_argument("repo", nargs="?", help="owner/repository or GitHub URL")
    parser.add_argument("dest", nargs="?", help="destination directory or .zip filename")
    add_backup_options(parser)
    args = parser.parse_args(argv)
    validate_backup_options(parser, args)
    if args.no_prompt and (not args.repo or not args.dest):
        parser.error("--no-prompt requires repo and dest")
    if not shutil.which("git"):
        raise BackupError("Git not found; install Git first")
    repo = args.repo or input("GitHub repository (owner/repository or URL): ")
    parsed = parse_repo(repo, args.ssh)
    dest = args.dest or input("Backup destination: ").strip()
    if not dest:
        raise BackupError("No destination path provided")
    target, report = run_backup(parsed, dest, args)
    print(target)
    return int(bool(report and report["errors"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except (BackupError, OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        sys.exit(f"Error: {error}")
