# Roadmap

These are proposals, not implemented or scheduled features.

## Priority 1 — Backup and restore reliability

- [ ] Persistent local mirrors and incremental fetches; retain independent verified snapshots.
- [ ] Restore/verify subcommands with safe extraction, path checks, symlink handling and Git validation.
- [ ] JSON manifest containing source URL (without credentials), refs, default HEAD, timestamp, archive size and checksum.
- [ ] Disk-space preflight and optional checksum sidecar.
- [ ] CI across supported Python versions, Linux, macOS and Windows; test removable filesystem behavior.

## Priority 2 — Automation

- [ ] Multi-repository input from a config file or a GitHub organization.
- [ ] Retention policies with dry-run and safe deletion of verified, managed archives only.
- [ ] Retry policy, timeouts and structured logs.
- [ ] Scheduled backups and notifications.

## Priority 3 — Expanded coverage

- [ ] Explicit Git LFS object backup and restoration.
- [ ] Recursive submodule backup and restoration at recorded commits.
- [ ] GitHub API exports for issues, pull request metadata, release assets and settings; clearly document permission/rate-limit requirements.
- [ ] Optional archive encryption using established tools.
- [ ] Upload verified archives to remote storage with integrity checks.

Contributions and feature proposals are welcome through GitHub issues. Keep the basic backup path dependency-free where possible.
