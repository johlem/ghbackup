<div align="center">

# ghbackup

**Verified, portable GitHub repository backups — full or incremental.**

![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/pip%20dependencies-none-22a06b)
![Version](https://img.shields.io/badge/version-1.4.0-5865f2)
![License](https://img.shields.io/badge/license-MIT-blue)

[Quick start](#quick-start) · [Incremental backups](#incremental-backups) · [Batch backups](#batch-backups) · [Retention](#retention-policies) · [Extended backups](#extended-backups) · [Restore](#restore-a-backup) · [Manifests](#backup-manifests) · [CLI reference](#command-line-reference)

</div>

`ghbackup` is a single-file Python utility that backs up the **accessible Git references and history** of a GitHub repository to a verified ZIP. Choose a full network clone or a reusable incremental mirror. Every ZIP is a **standalone snapshot**, not a delta that depends on previous backups or the cache.

![Illustrative terminal session showing a ghbackup run in English](docs/terminal-preview.png)

*Illustrative screenshot with dummy repository, archive size and checksum; not an actual GitHub backup run.*

## Features

- Mirror clone of accessible Git references, including branches, tags and custom refs.
- Optional persistent mirror for network-efficient incremental fetches; independent ZIPs on every successful run.
- Batch backups from repeated repository selectors, UTF-8 repository lists, and paginated GitHub organization discovery.
- Verified, per-repository retention by count or age, with dry-run preview and no implicit deletion of unrelated archives.
- GitHub Actions CI matrix for Linux, macOS and Windows.
- Default-branch working tree plus the `.git` directory, or bare mirror with `--bare`.
- Public/private repositories via HTTPS or SSH using configured Git credentials.
- Versioned JSON manifest in every new archive, including Git refs, HEAD and per-file SHA-256 hashes.
- Optional JSON sidecar containing the final ZIP size and SHA-256 digest.
- Dedicated `verify`, `manifest` and `restore` commands, with CRC and manifest checks.
- Staged restore with traversal, duplicate-path, symlink and overwrite protections; restored Git integrity checks.
- ZIP64, executable bits and supported symbolic link metadata.
- Optional Git LFS binary objects, recursive pinned submodule mirrors, GitHub issue/PR/release metadata, and GnuPG AES-256 archive encryption.
- Temporary workspace on the output filesystem, no-clobber publication, English progress and error messages.

## Requirements

- Python 3.8 or newer (tested on Python 3.12).
- Modern Git installed and on your `PATH` (tested with Git 2.56).
- Network access to GitHub and permission to read the repository for backup. Restore and verify can be performed offline.
- Enough disk space for the clone, optional checkout, temporary ZIP and persistent mirror (if incremental).
- A destination filesystem supporting **hard links** for backup publication (typical ext4/APFS/NTFS volumes; FAT/exFAT are not supported for final ZIP publication).

No pip packages need to be installed. Optional features require Git LFS 3.x (for `--lfs`) or GnuPG 2.2+ with working agent IPC (for `--encrypt`). The offline CI suite has passed on Linux, macOS and Windows. Filesystem semantics can differ; POSIX-only symlink and permission tests are skipped on Windows, and live GitHub authentication and removable filesystems have not been validated.

## Quick start

Clone this repository (access is required if it is private):

```bash
git clone https://github.com/johlem/ghbackup.git
cd ghbackup
python3 ghbackup.py owner/repository ~/backups
```

On Windows, use `py -3` if needed:

```powershell
py -3 ghbackup.py owner/repository C:\Backups
```

A destination directory is created if needed. Generated ZIP names use UTC: `owner_repository_YYYY-MM-DD_HHMMSSZ.zip` (a numeric suffix is added for same-second collisions). An explicit `.zip` filename is also accepted. Existing archives are never overwritten.

### Interactive mode

```bash
python3 ghbackup.py
```

You will be prompted for the repository and destination. The original positional command is unchanged; `backup` is an optional explicit subcommand.

### Examples

```bash
# Explicit output filename
python3 ghbackup.py owner/repository ~/backups/project.zip

# HTTPS URL
python3 ghbackup.py https://github.com/owner/repository.git ~/backups

# Private repository using SSH
python3 ghbackup.py owner/repository ~/backups --ssh

# Equivalent SSH URL
python3 ghbackup.py git@github.com:owner/repository.git ~/backups

# Bare mirror to avoid duplicating checked-out files
python3 ghbackup.py owner/repository ~/backups --bare

# Uncompressed ZIP
python3 ghbackup.py owner/repository ~/backups --bare --store

# Incremental mirror, verified ZIP, external manifest
python3 ghbackup.py backup owner/repository ~/backups \
  --incremental --bare --manifest-sidecar --sha256
```

## Incremental backups

The first run initializes a **persistent bare mirror**:

```bash
python3 ghbackup.py owner/repository ~/backups --incremental
```

Run the same command later. Git fetches changed refs and transfers missing objects rather than downloading a new complete clone from GitHub. Ref deletions and force-updates are reflected in the **new** snapshot; earlier ZIPs are never modified. The mirror HEAD is refreshed to reflect the remote default branch. If a later fetch finds no advertised HEAD, the snapshot may use a synthetic, unresolved local HEAD ref to avoid checking out an outdated default branch.

By default, the mirror lives in a hidden `.ghbackup-cache/` directory beside the generated ZIP. The cache uses a SHA-256 key derived from the lowercase `owner/repository`; the mirror is stored as `<key>.git`. To place it on another disk:

```bash
python3 ghbackup.py owner/repository ~/backups \
    --incremental --cache-dir ~/.cache/ghbackup --bare
```

| Mode | Network transfer | Local cache | New ZIP |
| --- | --- | --- | --- |
| Standard | Fresh mirror clone | None | Complete |
| First incremental | Fresh mirror clone | Created | Complete |
| Later incremental | Git fetch of missing objects and ref changes | Reused | Complete |

The local cache is cloned using `--mirror --no-local` into a temporary independent snapshot. No external alternates or cache dependencies are included. The script compares the snapshot's refs and HEAD to the cache before archiving.

**Important:** this is incremental *network transfer*, not an incremental ZIP format or a block-level deduplicating storage system. Each run still creates and verifies a complete archive. If a repository is unchanged, it still produces a new ZIP. The cache requires extra disk space; Git may retain unreachable objects until ordinary Git maintenance. Preserve multiple ZIP snapshots to recover refs deleted upstream.

### Cache safety and recovery

- A per-repository lock prevents simultaneous ghbackup processes from updating the same mirror.
- A failed fetch does not produce a new archive; earlier archives remain usable.
- If the cache is missing, a new mirror is created. If damaged or misassociated, the tool errors rather than silently discarding it.
- Rebuild by stopping all jobs, moving the old cache directory to a safe location, then rerunning with `--incremental`. Do not delete the only copy of unbacked-up objects.
- Abrupt termination may leave a `<key>.lock` directory. Remove that specific empty lock only after confirming no job is using the mirror. Temporary cache/backup directories may also remain after a forced kill or power loss.
- Use a trusted, access-restricted cache directory. Newly created cache directories use private permissions on POSIX; pre-existing directories and non-POSIX ACLs are your responsibility.
- Git fetch and the remote HEAD query are not a transactional GitHub-wide snapshot. If the default branch changes during fetch, ghbackup may ask you to retry.

## Batch backups

Back up multiple repositories with one command:

```bash
python3 ghbackup.py batch ~/backups --repo owner/project-a \
  --repo owner/project-b --incremental --bare
```

Or combine repository lists and organization discovery:

```bash
python3 ghbackup.py batch ~/backups \
  --repo-file repos.txt --organization my-org \
  --incremental --manifest-sidecar --no-prompt
```

Organization discovery lists repositories accessible to `GH_TOKEN` or `GITHUB_TOKEN` (public only without a token). Git authentication is independently configured. Forks and archived repositories are included unless excluded with the flags below. The batch validates and deduplicates all inputs before running, uses one directory per repository and produces a JSON result report. It continues on individual failures by default and exits nonzero if any fail; use `--fail-fast` to stop. The `--dry-run` switch previews repository selection and output directories without writing backups.

See [Batch backups and retention](docs/batch-retention.md) for full API authentication, pagination, output layout and reporting details.

## Retention policies

After a successful automatically named backup, keep the newest eligible snapshots or remove old ones:

```bash
python3 ghbackup.py owner/repository ~/backups \
  --incremental --keep 7 --retention-days 30
```

A candidate outside either limit can be removed; the newest verified snapshot per repository and current backup are always protected. Add `--retention-dry-run` to preview deletions while still running a backup. Batch backups apply retention separately per successful repository.

Use standalone pruning to inspect saved backups before deleting anything. Dry-run is the default:

```bash
python3 ghbackup.py prune ~/backups --keep 7
python3 ghbackup.py prune ~/backups --keep 7 --apply
# For batch roots:
python3 ghbackup.py prune ~/backups --batch --retention-days 30
```

Only automatically named v1.3+ archives explicitly marked as managed, whose manifest and ZIP contents verify and whose recorded Git check passed, are eligible. Earlier versions, explicit filenames, symlinks, corrupt files and mismatched sidecars are not deleted or counted toward policy limits. A matching sidecar is deleted alongside its ZIP. Retention is local, permanent deletion — review a dry run first. See the [retention safety rules](docs/batch-retention.md#5-retention-safeguards).

## Extended backups

Opt in to additional Git and GitHub content:

```bash
python3 ghbackup.py owner/repository ~/backups \
  --incremental --lfs --submodules --metadata \
  --encrypt --manifest-sidecar
```

- **LFS:** fetch all reachable binary objects and verify content IDs; restore a non-bare working tree with `--checkout-lfs`.
- **Submodules:** archive standalone recursive mirrors at the exact gitlinks recorded by default HEAD. Restore non-bare pinned working trees offline using `--checkout-submodules`. Historical gitlinks from other refs are not recursively captured.
- **Metadata:** paginated exports of API-visible issues, comments, pull requests, conversations, reviews, review comments, releases and release asset metadata into JSON. Release binaries and automatic GitHub reimport are not included.
- **Encryption:** GnuPG AES-256 symmetric OpenPGP output `.zip.gpg` with an encrypted optional sidecar. Prompt securely for a passphrase or provide `GHBACKUP_PASSPHRASE` via a trusted secret environment. Restore, verify and manifest commands accept encrypted archives.

```bash
python3 ghbackup.py restore project.zip.gpg ./restored \
  --checkout-submodules --checkout-lfs
```

See the [complete extended backup guide](docs/extended-backups.md) for requirements, authentication, archive layout, retention, safe restoration and limitations.

## Backup manifests

Every new archive contains `ghbackup-manifest.json` at its top level, beside the repository directory. It records:

- Schema version, tool version, sanitized source, repository name, UTC timestamps and mode.
- Whether an incremental mirror was reused and whether Git checks ran.
- Retention management marker and exact managed filename (v1.3+).
- Optional LFS object inventories, recursive submodule pins, GitHub metadata export counts and encryption marker (v1.4+).
- HEAD ref and commit, plus all mirrored ref names and object IDs.
- The complete file/symlink inventory, uncompressed sizes, modes, per-entry SHA-256 checksums, and aggregate counts.

Print a verified embedded manifest:

```bash
python3 ghbackup.py manifest project.zip
```

Or generate an external sidecar with the final ZIP size and SHA-256:

```bash
python3 ghbackup.py owner/repository ~/backups/project.zip \
    --manifest-sidecar --sha256
# Outputs project.zip and project.zip.manifest.json
```

The embedded manifest cannot contain the final archive hash without a circular dependency. The optional sidecar contains the full embedded manifest plus an `archive` object with the filename, exact byte size and final SHA-256; keep it separately from the ZIP when possible. The `--sha256` option prints the digest on stderr. No sidecar is generated unless requested. For `--encrypt` the sidecar is also encrypted (`.zip.gpg.manifest.json.gpg`) and the whole-archive checksum refers to the ciphertext.

The ZIP and optional sidecar are individually published without overwriting existing files. They are **not a single atomic transaction**. If the ZIP succeeds but the sidecar cannot be published, the script returns an error identifying the already-created ZIP. The embedded manifest is still available.

See [the manifest specification](docs/manifest.md) for all fields and assurance limits.

## Verify a backup

```bash
python3 ghbackup.py verify project.zip
```

The verification command checks ZIP CRCs, archive paths and layout, file inventory, manifest sizes, modes and SHA-256 hashes. Supply an independently trusted archive digest to verify the whole ZIP:

```bash
python3 ghbackup.py verify project.zip --sha256 YOUR_64_HEX_SHA256
```

It does not execute Git or extract files. To independently validate actual Git refs and objects or check resolution of symbolic-link chains, use `restore` into a disposable new directory; the restore command runs those additional checks.

Version 1.1 archives did not have manifests. They require explicit legacy opt-in:

```bash
python3 ghbackup.py verify old.zip --allow-legacy
```

Legacy verification checks ZIP CRC and safe layout but cannot compare the content to a manifest. Unsupported manifest versions are rejected, not treated as legacy.

## Restore a backup

Restore only archives from trusted sources. The restore command creates a new wrapper directory and places the recovered repository inside. It **refuses an existing destination**, even an empty directory.

```bash
python3 ghbackup.py restore project.zip ~/restored-project
```

The process validates the entire archive and restores it in a private temporary directory. It does not use unrestricted ZIP extraction. It validates paths and metadata before writing, rejects duplicates, checks CRC and manifest SHA-256, preserves safe symlinks and ordinary permission bits, runs `git fsck --full` and compares actual refs and HEAD to the manifest. Only after these checks does it reserve the new destination and move the staged repository into it.

If a separately trusted final ZIP digest is available:

```bash
python3 ghbackup.py restore project.zip ~/restored-project \
    --sha256 YOUR_64_HEX_SHA256
```

### Standard backup

```bash
python3 ghbackup.py restore project.zip ./restored
git -C restored/repository branch -a
git -C restored/repository tag
git -C restored/repository log --all --oneline -n 10
```

The top-level repository directory usually matches the original repository name. It contains the default-branch files (when present) and `.git/`. Restores are local only and do not push anything to GitHub. The manifest filename is reserved; a repository with that exact case-insensitive name uses a `-repository` suffix for its root.

### Bare mirror backup

```bash
python3 ghbackup.py restore mirror.zip ./restored-mirror
git -C restored-mirror/repository show-ref
git clone restored-mirror/repository working-copy
```

The recovered directory is a bare Git repository. The final clone makes a new local working copy. Keep the mirror if you need custom refs a normal clone may not copy.

### Older archives

```bash
python3 ghbackup.py restore old.zip ./restored-legacy --allow-legacy
```

Legacy ZIPs still undergo CRC, structural and Git integrity checks, but no manifest hash or ref comparison is possible.

### Restore limitations and safety

- Absolute and traversal paths, ambiguous Windows names, backslashes, case/Unicode-normalization collisions, duplicate entries and entries nested beneath files or links are rejected. A full checkout with non-portable filenames may fail backup validation; try `--bare` to preserve the Git history without extracting such files.
- Symbolic links are created only after ordinary files are extracted. Targets must be relative and stay inside the recovered repository, including after following link chains. Links escaping the repository, loops or symlinks inside Git metadata are rejected on restore. If your repository intentionally contains external links, its Git objects can still be recovered using a bare backup. `verify` does not resolve link targets.
- External Git object storage (alternates or separate Git metadata directories) is not supported. The restore is designed for standalone ghbackup archives.
- POSIX file permission bits are restored where the OS supports them; ownership, ACLs, extended attributes and directory timestamps are not restored. Windows symlink creation may require appropriate privileges and is not yet validated.
- An archive with a self-consistent manifest is not necessarily trustworthy. A malicious archive can contain malicious Git configuration or source files. Use independently trusted ZIP digests and restore only archives you trust. Git validation is not a sandbox.
- Do not use `git push --mirror` against an existing remote as a routine restore operation: it may overwrite or remove remote references. If publishing a restored repository, start with a separate empty destination and decide which refs to push.

## Command-line reference

```text
ghbackup.py [backup] [repo] [dest] [options]
ghbackup.py restore ARCHIVE DESTINATION [--sha256 DIGEST] [--allow-legacy] [--skip-git-check] [--checkout-submodules] [--checkout-lfs] [--quiet]
ghbackup.py verify ARCHIVE [--sha256 DIGEST] [--allow-legacy] [--quiet]
ghbackup.py manifest ARCHIVE [--sha256 DIGEST] [--quiet]
ghbackup.py batch DESTINATION [--repo REPO | --repo-file FILE | --organization ORG] [backup options]
ghbackup.py prune DIRECTORY [--keep N] [--retention-days DAYS] [--repo REPO] [--batch] [--apply]
```

### Backup arguments

| Argument | Description |
| --- | --- |
| `repo` | `owner/repo`, HTTPS GitHub URL or SSH GitHub URL. Prompts if omitted. |
| `dest` | Destination directory or explicit ZIP filename. Prompts if omitted. |
| `--incremental` | Initialize or reuse a persistent mirror for network-efficient backups. |
| `--cache-dir DIR` | Override the mirror cache directory; requires `--incremental`. |
| `--manifest-sidecar` | Publish an additional `.zip.manifest.json` with final ZIP SHA-256 and size. |
| `--keep N` | After successful managed backup, retain latest N eligible snapshots per repository. |
| `--retention-days DAYS` | After successful managed backup, expire eligible archives older than DAYS, protecting the newest. |
| `--retention-dry-run` | Preview automatic retention; still create the backup. |
| `--lfs` | Fetch and verify reachable Git LFS binary objects. Requires Git LFS. |
| `--submodules` | Mirror recursive submodules pinned by the default HEAD. |
| `--metadata` | Export GitHub issues, PR and releases JSON metadata. |
| `--encrypt` | Encrypt the verified ZIP and optional sidecar using GnuPG AES-256. |
| `--ssh` | Force SSH authentication. |
| `--bare` | Archive only the bare Git mirror, without a working tree. |
| `--store` | Create ZIP without compression. |
| `--sha256` | Print final archive digest on stderr. |
| `--skip-git-check` | Skip Git object validation; ZIP and manifest checks still run. |
| `--quiet` | Hide progress bars (summary, warnings and errors remain). |
| `--no-prompt` | Disable Git terminal credential prompts; both positional arguments are required. SSH agents/helpers can still behave independently. |
| `--version` | Show the version. |
| `-h`, `--help` | Print usage. |

### Batch arguments (in addition to backup options)

| Argument | Description |
| --- | --- |
| `DESTINATION` | Batch root; per-repository subdirectories are created beneath it. |
| `--repo REPO` | Explicit repository or GitHub URL (repeatable). |
| `--repo-file FILE` | UTF-8 list, one repo per line (repeatable). |
| `--organization ORG`, `--org ORG` | Discover an organization's accessible repositories (repeatable). |
| `--exclude-forks` | Exclude organization-discovered forks only. |
| `--exclude-archived` | Exclude organization-discovered archived repositories only. |
| `--fail-fast` | Stop processing after the first failed repository. |
| `--dry-run` | List selected repositories without creating backups (discovery still uses the API). |

### Prune arguments

| Argument | Description |
| --- | --- |
| `DIRECTORY` | Directory containing managed snapshots. |
| `--keep N` | Retain newest N verified eligible snapshots per repository. |
| `--retention-days DAYS` | Expire eligible snapshots older than DAYS. |
| `--repo REPO` | Restrict to a repository in a shared directory. |
| `--batch` | Scan immediate batch repository subdirectories instead of the flat directory. |
| `--apply` | Actually delete; default is dry run. |

Prune requires at least one positively valued policy. Count and age rules use OR semantics, while the newest verified snapshot is always retained.

### Restore, verify and manifest arguments

| Argument | Command | Description |
| --- | --- | --- |
| `ARCHIVE` | All three | Path to ghbackup ZIP. |
| `DESTINATION` | restore | New directory for recovered repository; must not exist. |
| `--sha256 DIGEST` | All three | Require a specific 64-character hexadecimal ZIP digest. |
| `--allow-legacy` | restore, verify | Accept v1.1 ZIPs without a manifest, with reduced assurance. |
| `--skip-git-check` | restore | Skip restored `git fsck`; manifest/content and ref comparisons still run. |
| `--checkout-submodules` | restore | Populate stored pinned submodule working trees offline (non-bare only). |
| `--checkout-lfs` | restore | Hydrate checked-out LFS pointer files from archived objects (non-bare only). |
| `--quiet` | All three | Hide progress bars. |
| `--help` | All three | Command-specific usage. |

## What is included?

| Data | Standard | Bare mode |
| --- | :---: | :---: |
| Accessible Git branches, tags and other refs | ✓ | ✓ |
| Git objects/history reachable through mirrored refs | ✓ | ✓ |
| Default-branch files (when HEAD resolves to a commit) | ✓ | — |
| Embedded JSON manifest | ✓ | ✓ |
| Git LFS pointer files in Git history | ✓ | ✓ |
| Git LFS binary objects | With `--lfs` | With `--lfs` |
| Recursive pinned default-HEAD submodule mirrors | With `--submodules` | With `--submodules` |
| Issues, PR discussions/reviews, release and asset metadata | With `--metadata` | With `--metadata` |
| Release asset binaries, Actions artifacts, settings, wikis | — | — |
| Unpushed local work or server-hidden/deleted refs | — | — |

This is a **Git backup with optional extensions**, not a complete export of the GitHub platform. The code intentionally skips automatic LFS smudge downloads. Empty repositories or unavailable default HEADs can produce backups without a checked-out working tree.

## Private repositories and security

Authenticate outside the program using a Git credential helper or an SSH key with read access to the repository. URLs containing usernames, passwords or tokens are deliberately rejected; do not put credentials on the command line.

For unattended SSH, configure a trusted known-host entry and appropriate SSH agent or batch-mode configuration. For HTTPS, ensure the credential helper works without terminal prompts.

Archives, manifests and mirror caches may contain secrets or confidential files committed anywhere in history. ZIPs and sidecars are assigned mode `0600` prior to publication on POSIX; Windows ACLs and network-share permissions are not managed by the script. Store backups in an access-restricted location. Archives are unencrypted unless `--encrypt` is specified; manifests are **not digitally signed**. Encryption protects the published archive and optional sidecar, not temporary plaintext copies or persistent mirror caches.

## How backup works

1. Validate source and destination; create a temporary workspace.
2. Clone a remote mirror, or lock and refresh the persistent mirror followed by an independent local clone.
3. Validate Git objects with `git fsck --full` unless explicitly skipped.
4. Optionally convert the mirror into a regular repository and check out the default branch; capture requested LFS, submodule and GitHub metadata extensions.
5. Collect Git refs and HEAD; write ZIP64-compatible contents and embedded manifest, hashing file data as it streams.
6. Read ZIP entries back, verify CRCs and manifest SHA-256 hashes; optionally compute whole-archive digest and prepare sidecar.
7. If requested, encrypt and round-trip verify the archive with GnuPG; encrypt the sidecar as well.
8. Atomically publish the archive via a hard link with no overwrite; optionally publish sidecar; remove temporary workspace.

## Automation

Run with `--no-prompt` and configured credentials. Successful backup, verify and restore commands write an absolute result path to stdout; messages and checksums are emitted on stderr. The manifest, batch and prune commands write JSON to stdout. Batch and prune exit nonzero if any repository or policy execution fails. Exit status zero means success; errors return nonzero (interrupts return 130, invalid CLI usage typically 2).

Example POSIX wrapper:

```bash
#!/bin/sh
set -eu
python3 /opt/ghbackup/ghbackup.py owner/repository /srv/backups \
  --incremental --cache-dir /srv/ghbackup-cache \
  --bare --manifest-sidecar --sha256 --quiet --no-prompt
```

Run from cron or another scheduler, with a restricted log destination. Ensure the scheduler has access to Git, credential helpers and a trusted cache. Prevent overlapping jobs targeting the same output path; the mirror lock protects one repository cache, not unrelated output paths. Retention is built in via `--keep` and `--retention-days`. Scheduling remains external (cron, systemd timer or another scheduler).

### GitHub Actions CI

The [CI workflow](.github/workflows/ci.yml) runs on pushes to `main`, pull requests and manual dispatch, using read-only content permissions. It compiles Python files, runs all offline unit and integration tests, and checks command help. The planned matrix:

| Runner | Python |
| --- | --- |
| Ubuntu 22.04 | 3.8 |
| Ubuntu latest | 3.12 |
| Ubuntu latest | 3.14 |
| Windows latest | 3.12 |
| macOS latest | 3.12 |

No real repository backup, retention operation on user files or GitHub API token is involved in CI. Tests create isolated local fixtures and mock API responses. Read the [successful v1.3.0 CI run](https://github.com/johlem/ghbackup/actions/runs/52519728297) (all five jobs passed, with six POSIX-only tests skipped on Windows), and the [Actions page](https://github.com/johlem/ghbackup/actions) for subsequent results. The workflow is not a scheduled backup service.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Git not found | Install Git and include it on your PATH. |
| Git authentication or clone fails | Confirm URL/access, Git credential helper or SSH key/agent. |
| Archive already exists | Choose another output name; automatic names have second-level UTC precision. |
| Cache is locked | Wait for the active job; manually remove a stale lock only if no job is running. |
| Remote default branch changed while fetching | Retry the backup; the mirror is refreshed again. |
| Publication impossible | Check free space, permissions and hard-link support. |
| ZIP published but sidecar failed | Keep the valid ZIP; extract its manifest with `manifest` and calculate the ZIP hash separately. |
| No checked-out files | Check whether origin is empty, HEAD is unresolved or `--bare` was used. |
| LFS files contain pointer text | Normal unless restored with `--checkout-lfs` from a backup created with `--lfs`. |
| Submodule directory is empty | Add `--checkout-submodules` when restoring a non-bare archive with embedded mirrors. |
| GnuPG decryption fails | Confirm passphrase and archive integrity; no recovery without the passphrase. |
| No backup manifest found | For an old ghbackup archive use `--allow-legacy`; otherwise do not bypass verification. |
| Manifest hash/ref mismatch | Do not restore or trust the archive; use a previously verified snapshot. |
| Non-portable names or escaping symlink | Use a bare backup where practical, and inspect/recover tracked files safely. |
| Restore destination exists | Choose a new directory; ghbackup does not merge or overwrite restores. |
| Organization listing failed | Check API token, permissions, SSO authorization, organization name and rate limits. Git cloning uses separate credentials. |
| Backup directory locked | Wait for the active managed backup or prune job; remove a stale retention lock only if no job is running. |
| Retention skipped an archive | Check management fields, naming, Git-check status, manifest/CRC and matching sidecar; older and manually named ZIPs are never auto-deleted. |

## Development and testing

The project remains a single script with standard library dependencies only. Tests use temporary local Git fixtures; no GitHub account or network is required.

```bash
python3 -m unittest -v
python3 -m py_compile ghbackup.py test_ghbackup.py test_features.py test_batch_retention.py test_extended.py
```

The original seven regression tests are supplemented by twelve feature tests covering incremental pruning and changed default branch, standalone recovery without cache/source, empty-to-populated increments, mirror locking/fetch failure, sidecars and ZIP hashes, manifest tampering and ref mismatch, legacy recovery, unsafe archive paths, duplicate manifests, symlink chains and destination overwrite protection.

Fifteen additional tests cover paginated organization discovery, token-safe API errors, input deduplication, batch failure behavior, managed retention across repositories, dry runs, age limits, sidecar handling, corrupt archives and symlink protection. A further regression test validates restores through a symbolic-link alias of a destination parent (as used by macOS temporary paths). All 35 tests passed locally on Linux with Python 3.12. Python 3.8 syntax was checked, and the full hosted CI matrix passed with Python 3.8/3.12/3.14 on Linux and Python 3.12 on macOS and Windows. Six POSIX-only tests were skipped on Windows. Live GitHub authentication and organization visibility are not covered by offline tests. v1.4 adds eleven tests for local Git LFS (including submodules), recursive pinned mirrors, mocked API metadata and GnuPG encryption/retention. Linux CI requires the real optional integrations; the local restricted executor cannot start the GnuPG agent, so encryption tests there are skipped. See current Actions results for hosted validation.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for scheduling, broader GitHub coverage, signing, remote storage and deduplication. See [CHANGELOG.md](CHANGELOG.md) for version history.

## License

Available under the [MIT License](LICENSE).
