<div align="center">

# ghbackup

**Back up a GitHub repository to a single, verified ZIP.**

![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/pip%20dependencies-none-22a06b)
![License](https://img.shields.io/badge/license-MIT-blue)

[Quick start](#quick-start) · [CLI reference](#command-line-reference) · [Restore](#restore-a-backup)

</div>

`ghbackup` is a small, single-file Python utility for backing up the **Git history and accessible references** of a GitHub repository. By default, the ZIP also contains the checked-out files of the default branch. The tool uses Git itself, needs no pip packages, and verifies the archive before publishing it.

![Illustrative terminal session showing a ghbackup run in English](docs/terminal-preview.png)

*Illustrative screenshot with dummy repository, archive size and checksum; not an actual GitHub backup run.*

## Features

- Mirror clone of accessible Git references, including branches and tags.
- Default-branch working tree plus the `.git` directory, or a smaller bare mirror with `--bare`.
- Public and private repositories over HTTPS or SSH, using your configured Git credentials.
- Git object integrity validation (`git fsck --full`) and ZIP CRC verification.
- ZIP64 support, preservation of Unix executable bits and symbolic link metadata where available.
- Progress indicators, timestamped filenames, optional SHA-256 checksum.
- Temporary files on the destination filesystem, with cleanup on ordinary errors and cancellation.
- Publication of the completed ZIP without replacing an existing backup.
- Interactive or command-line usage, with English messages.

## Requirements

- Python 3.8 or newer (tested on Python 3.12).
- Git installed and on your `PATH`.
- Network access to GitHub and permission to read the repository.
- Enough destination disk space for the clone, optional checkout and final archive.
- A destination filesystem supporting **hard links** (e.g. typical ext4/APFS/NTFS volumes). Filesystems without hard-link support, such as FAT/exFAT, are not supported for final publication.

No Python packages need to be installed. Linux has been tested; macOS and Windows are intended targets but have not yet been validated. Filesystem semantics can differ.

## Quick start

Clone this repository (you will need access if it is private):

```bash
git clone https://github.com/johlem/ghbackup.git
cd ghbackup
python3 ghbackup.py owner/repository ~/backups
```

On Windows, use `py -3` instead of `python3` if needed:

```powershell
py -3 ghbackup.py owner/repository C:\Backups
```

A directory is created if needed. If the destination is a directory, the generated archive name follows the UTC format `owner_repository_YYYY-MM-DD_HHMMSSZ.zip`. If it is an explicit filename ending in `.zip`, that filename is used. Existing archives are never overwritten.

### Interactive mode

```bash
python3 ghbackup.py
```

The program prompts for a GitHub repository and a destination. To show all options, run `python3 ghbackup.py --help`.

### More examples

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

# Faster archive creation without ZIP compression
python3 ghbackup.py owner/repository ~/backups --bare --store

# Automation with checksum; result path on stdout, messages on stderr
python3 ghbackup.py owner/repository ~/backups --bare --sha256 --quiet --no-prompt
```

## Command-line reference

```text
ghbackup.py [repo] [dest] [--ssh] [--bare] [--store] [--sha256]
            [--skip-git-check] [--quiet] [--no-prompt]
```

| Argument | Description |
| --- | --- |
| `repo` | `owner/repo`, HTTPS GitHub URL, or SSH GitHub URL. Prompts if omitted. |
| `dest` | Destination directory or explicit ZIP filename. Prompts if omitted. |
| `--ssh` | Force SSH authentication. |
| `--bare` | Archive only the bare Git mirror, without a working tree. |
| `--store` | Use ZIP storage without compression. |
| `--sha256` | Print the completed archive's SHA-256 digest on stderr. |
| `--skip-git-check` | Skip Git object validation; ZIP CRC checking still runs. |
| `--quiet` | Hide progress bars (summary, warnings and errors remain). |
| `--no-prompt` | Disable Git terminal credential prompts; both positional arguments are required. SSH agents/helpers can still behave independently. |
| `-h`, `--help` | Print usage. |

Repository URLs with embedded usernames, passwords or tokens are deliberately rejected.

## What is included?

| Data | Default | Bare mode |
| --- | :---: | :---: |
| Accessible Git branches, tags and other refs | ✓ | ✓ |
| Git objects/history reachable through the mirrored refs | ✓ | ✓ |
| Checked-out default-branch files (when HEAD resolves to a commit) | ✓ | — |
| Git LFS pointer files in Git history | ✓ | ✓ |
| Git LFS binary objects | — | — |
| Contents of submodule repositories | — | — |
| Issues, PR discussions, release assets, Actions artifacts, settings, wikis | — | — |
| Unpushed local work or server-hidden/deleted refs | — | — |

This is a **Git backup**, not a full export of the GitHub platform. The code intentionally skips LFS smudge downloads. An empty repository or invalid remote default HEAD may produce a backup without a checked-out working tree.

## Private repositories and security

Authenticate outside the program using a Git credential helper or an SSH key with read access to the repository. Avoid putting tokens on the command line. An existing SSH configuration is respected.

For unattended SSH, configure a trusted known-host entry and an appropriate SSH agent or batch-mode configuration before running. For HTTPS, ensure the credential helper works without terminal prompts.

Archives may contain sensitive files or secrets committed anywhere in history. On POSIX, the archive is assigned mode `0600` prior to publication, but Windows ACLs and network-share permissions are not managed by the script. Store backups in a restricted location; the ZIP is **not encrypted**. Verify the archive before restoring and extract only trusted archives.

## How backup works

1. Validate repository and output path; create a temporary workspace beside the destination.
2. Run `git clone --mirror --no-local` to capture accessible references and objects.
3. Validate Git objects with `git fsck --full` unless explicitly skipped.
4. In default mode, convert the mirror into a regular repository and check out the default branch, if available.
5. Write a ZIP with ZIP64 support and preserve file/symlink metadata.
6. Read all entries back to verify their CRCs; optionally compute SHA-256.
7. Publish the completed ZIP via an atomic hard link without overwriting an existing file; remove the temporary workspace.

The archive is not made visible at the final path until the checks succeed. A process killed abruptly or a power loss can leave a hidden `.ghbackup-*` temporary directory; remove it only after confirming no backup is still running.

## Restore a backup

> Restore into a new directory first. Never extract an unknown archive into an existing project. Use a ZIP extraction tool that preserves Unix permissions and symlinks if those are important (e.g. `unzip` on Linux).

List the archive and confirm it is the one you want:

```bash
unzip -l project.zip
unzip -t project.zip
```

### Standard backup

```bash
mkdir restored
unzip project.zip -d restored
git -C restored/repository fsck --full
git -C restored/repository branch -a
git -C restored/repository tag
git -C restored/repository log --all --oneline -n 10
```

The top-level directory matches the original repository name. An ordinary archive contains both the working tree and `.git/`. You can open the restored directory, inspect historical versions and switch branches locally.

### Bare mirror backup

```bash
mkdir restored-mirror
unzip project.zip -d restored-mirror
git -C restored-mirror/repository fsck --full
git -C restored-mirror/repository show-ref
git clone restored-mirror/repository working-copy
```

The extracted directory is a bare Git repository. The final clone makes a new local working copy. Keep the original mirror archive if you need custom refs that a normal clone may not copy.

### Check the optional SHA-256

Compare a digest calculated from the downloaded archive with the digest saved from the original backup run:

```bash
sha256sum project.zip
# macOS equivalent:
shasum -a 256 project.zip
```

PowerShell:

```powershell
Get-FileHash project.zip -Algorithm SHA256
```

The `--sha256` switch prints the digest; it does not automatically create a sidecar .sha256 file. A digest only detects modification if the expected value is stored separately and trusted.

Do not run `git push --mirror` against an existing remote as a routine restore step: it may overwrite or remove remote references. If publishing a restored repository, first create a separate empty destination and decide which refs you intend to push.

## Automation

Run with `--no-prompt` and configured credentials. On success stdout contains the absolute archive path; progress, status, checksum and errors are on stderr. A zero exit status indicates success; errors return nonzero (interrupts return 130, invalid CLI usage typically 2).

Example POSIX shell wrapper:

```bash
#!/bin/sh
set -eu
python3 /opt/ghbackup/ghbackup.py owner/repository /srv/backups \
  --bare --sha256 --quiet --no-prompt
```

Call the wrapper from cron or a scheduler with a restricted log destination. Ensure the scheduler has access to Git and authentication; prevent overlapping jobs if they use the same target. Built-in scheduling, incremental fetch and retention are not implemented yet.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `Git not found` | Install Git and include it on your PATH. |
| Git authentication or clone fails | Confirm repository URL/access, Git credential helper or SSH key/agent. |
| Archive already exists | Choose another output name or directory. Automatic names have second-level UTC precision. |
| Publication impossible | Check free space, permissions and hard-link support of the destination filesystem. |
| No checked-out files | Check whether the origin is empty, HEAD is unresolved or `--bare` was used. |
| LFS files contain pointer text | Expected behavior; LFS binary objects require a separate backup. |
| ZIP or Git integrity check fails | Keep the prior backup, inspect the error and retry after correcting the source/storage issue. |

## Development and testing

The project is intentionally dependency-free. The local test suite creates temporary Git repositories and exercises full and bare backup/restore, reference and history preservation, URL validation, no-clobber publication, ZIP64 (with a lowered test threshold), CRC failures, link/permission metadata and cleanup.

```bash
python3 -m unittest -v test_ghbackup.py
python3 -m py_compile ghbackup.py test_ghbackup.py
```

Seven tests passed in the development environment (Python 3.12 on Linux). Python 3.8 syntax was checked, but older interpreters and live GitHub authentication have not been tested end-to-end. The tests use local Git fixtures and do not require a GitHub account or network access.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for proposed incremental backup, restore commands, manifests, multi-repository support, Git LFS, submodules, encryption and GitHub metadata export. See [CHANGELOG.md](CHANGELOG.md) for the initial implementation details.

## License

Available under the [MIT License](LICENSE).
