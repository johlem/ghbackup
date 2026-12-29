#!/usr/bin/env python3
"""ghbackup - back up a GitHub repository to a verified ZIP.

Usage:
  ghbackup.py owner/repository /path/to/backups
  ghbackup.py https://github.com/owner/repository /path/archive.zip
  ghbackup.py git@github.com:owner/repository.git ~/backups
  ghbackup.py                      (interactive mode)
  ghbackup.py backup owner/repository /path --incremental
  ghbackup.py verify archive.zip
  ghbackup.py manifest archive.zip
  ghbackup.py restore archive.zip /path/to/new-directory

The ZIP contains accessible Git references and their objects, plus the
default branch working tree (unless --bare is used).
Git LFS content, submodule repositories and GitHub-specific data
(issues, PRs, release assets, settings, etc.) are not included.
For private repositories, use SSH or a Git credential manager.
Requirements: Python 3.8+ and Git. No pip dependencies.
"""
import argparse
import hashlib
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
import zipfile
from collections import deque
from contextlib import contextmanager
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
VERSION = "1.2.0"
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
def cache_lock(lock):
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise BackupError(f"Cache is locked: {lock}. Remove a stale lock only when no backup is running.") from None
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
    if stage is not None and shutil.disk_usage(stage).free < total:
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


def restore_archive(path, dest, bar, allow_legacy=False, expected=None, check=True):
    """Restore a trusted archive, staging and verifying before reserving the destination."""
    if os.path.lexists(dest):
        raise BackupError(f"{dest} already exists; refusing to overwrite")
    if not shutil.which("git"):
        raise BackupError("Git not found; install Git first")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ghbackup-restore-", dir=dest.parent) as tmp:
        stage = Path(tmp)
        with path.open("rb") as src:
            checked_digest(src, expected)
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
    if command != "manifest":
        parser.add_argument("--allow-legacy", action="store_true", help="accept earlier ZIPs without a manifest")
    parser.add_argument("--sha256", metavar="DIGEST", help="require the expected archive SHA-256")
    parser.add_argument("--quiet", action="store_true", help="hide progress bars")
    args = parser.parse_args(argv)
    path = Path(args.archive).expanduser().absolute()
    bar = Bar(enabled=not args.quiet)
    try:
        if command == "restore":
            dest = Path(args.destination).expanduser().absolute()
            restored = restore_archive(path, dest, bar, args.allow_legacy, args.sha256,
                                       not args.skip_git_check)
            print(f"Restore complete: {restored}", file=sys.stderr)
            print(restored)
        else:
            with path.open("rb") as src:
                checked_digest(src, args.sha256)
                with zipfile.ZipFile(src) as archive:
                    root, bare, manifest = inspect_archive(archive, bar, getattr(args, "allow_legacy", False))
            if command == "manifest":
                print(json.dumps(manifest, indent=2, sort_keys=True))
            else:
                print(f"Archive verified: {path}", file=sys.stderr)
                print(path)
    finally:
        bar.close()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("restore", "verify", "manifest"):
        return archive_command(argv[0], argv[1:])
    if argv and argv[0] == "backup":
        argv.pop(0)
    parser = argparse.ArgumentParser(
        description="Back up accessible Git references and objects to a ZIP.",
        epilog=("LFS content, submodules and non-Git GitHub data are excluded. "
                "The destination must support hard links; automatically generated "
                "filenames use UTC timestamps. Other commands: restore, verify, manifest (each supports --help)."),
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
    parser.add_argument("--incremental", action="store_true", help="reuse a persistent mirror for network-efficient backups")
    parser.add_argument("--cache-dir", help="mirror cache directory (default: .ghbackup-cache beside output)")
    parser.add_argument("--manifest-sidecar", action="store_true", help="write a separate JSON manifest with final ZIP SHA-256 and size")
    parser.add_argument("--version", action="version", version=f"ghbackup {VERSION}")
    args = parser.parse_args(argv)
    if args.cache_dir and not args.incremental:
        parser.error("--cache-dir requires --incremental")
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
    sidecar = Path(str(target) + ".manifest.json")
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
                **git_snapshot(gitdir),
            }
            make_zip(workdir, partial, bar, store=args.store, manifest=manifest)
            with zipfile.ZipFile(partial) as archive:
                inspect_archive(archive, bar)
            digest = sha256_file(partial) if args.sha256 or args.manifest_sidecar else None
            if args.manifest_sidecar:
                metadata = dict(manifest, archive={"filename": target.name,
                                                  "size": partial.stat().st_size,
                                                  "sha256": digest})
                partial_manifest = Path(tmp) / "manifest.json.tmp"
                partial_manifest.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n",
                                            encoding="utf-8")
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
    print(target)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except (BackupError, OSError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        sys.exit(f"Error: {error}")
