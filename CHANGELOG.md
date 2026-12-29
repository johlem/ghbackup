# Changelog

## 1.2.0 — Incremental backups, restoration and manifests

- Added `--incremental` persistent mirror caching, `--cache-dir`, per-repository locking, pruning and remote HEAD refresh. Every backup is still a self-contained snapshot.
- Added embedded schema-1 JSON manifest with sanitized source, UTC timestamps, Git refs/HEAD, backup mode and per-entry SHA-256 inventory.
- Added `--manifest-sidecar` for final archive size and digest.
- Added `restore`, `verify` and `manifest` commands and optional explicit `backup` command, while keeping positional usage unchanged.
- Added staged restore, no-clobber destination reservation, CRC/hash, path, case collision and symlink validation; Git integrity and ref/HEAD checks.
- Added explicit legacy ZIP compatibility via `--allow-legacy`.
- Added 12 feature tests, bringing the offline test suite to 19.
- Updated usage, troubleshooting, manifest specification and roadmap.

## 1.1 — Initial documented version

- Dependency-free Python command-line utility with English prompts.
- Git mirror backup with optional default-branch checkout or bare mode.
- Git integrity checking, ZIP CRC verification and optional SHA-256 digest.
- Explicit ZIP64 handling, symbolic link metadata and executable file modes.
- Atomic no-clobber archive publication with restricted POSIX permissions.
- Credential-containing URLs rejected, SSH and Git credential helpers supported.
- UTC archive filenames; optional quiet, store and no-prompt modes.
- Seven offline regression tests, an illustrative terminal preview and English documentation.

See the README for limitations; versions describe the code, not published GitHub releases.
