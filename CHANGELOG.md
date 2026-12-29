# Changelog

## 1.4.0 — Extended backups and encryption

- Added optional Git LFS history object capture, OID/size verification and offline working-tree hydration.
- Added recursive default-HEAD GitHub submodule mirrors, pinned commit validation and offline working-tree restoration for non-bare backups.
- Added paginated GitHub metadata export: issues and comments, PR conversations, reviews and review comments, releases and asset metadata.
- Added GnuPG AES-256 symmetric encryption, encrypted sidecars, ciphertext SHA-256, transparent verify/manifest/restore and encrypted retention.
- Extended manifest schema 1 with optional LFS, submodule, GitHub metadata and encryption fields; existing backups remain readable.
- Added eleven optional-feature tests and required real LFS/GnuPG integration tests on Linux CI.

## 1.3.0 — Batch backups, organization discovery and retention

- Added `batch` command with repeatable explicit repositories, UTF-8 repo lists, and paginated GitHub organization discovery via the standard library.
- Added organization fork/archive filters, case-insensitive deduplication, dry-run selection, isolated repository directories and JSON per-repository reports.
- Added per-repository count and age retention after successful backups, plus a standalone dry-run-by-default `prune` command.
- Added managed filename and manifest eligibility markers, retention directory locks, verified-only deletion, sidecar checks, and same-second filename collision suffixes.
- Added 15 offline batch/retention tests and a cross-platform GitHub Actions CI workflow. Fixed restore path canonicalization for symlinked temporary directory ancestors and added a regression test (35 total). Source/cache unavailability fixtures use directory renames so read-only Windows Git objects do not obstruct test setup.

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
