# Roadmap

Done items are implemented in v1.4.0; remaining items are proposals, not scheduled releases.

## Completed — Backup reliability

- [x] Persistent mirror and incremental fetches, retaining independent verified snapshots.
- [x] Restore and verify commands with staged extraction, path checks, symlink handling and Git validation.
- [x] Schema-versioned JSON manifest containing repository, refs, default HEAD, timestamps, modes and per-file SHA-256.
- [x] Optional sidecar with archive filename, size and digest.
- [x] Restore free-space check.
- [ ] Backup disk-space estimation/preflight.
- [x] GitHub Actions matrix across selected Python versions, Linux, macOS and Windows.
- [ ] Validate removable filesystem behavior.

## Next — Automation and management

- [x] Multiple repositories from explicit input, repository lists or GitHub organization.
- [x] Retention policies with dry run and safe deletion of verified, managed archives only.
- [ ] Retry policy, timeouts and structured logs.
- [ ] Scheduled backups and notifications.
- [ ] Manifest filtering or summary output for very large archives.

## Future — Expanded coverage

- [x] Explicit Git LFS object backup and offline restoration.
- [x] Recursive default-HEAD submodule backup and offline restoration at recorded commits.
- [ ] Historical submodule graph capture across all branches and tags.
- [x] GitHub API exports for issues, pull requests, discussions/reviews, releases and asset metadata.
- [ ] Release asset binary downloads, repository settings and metadata reimport tooling.
- [x] Optional GnuPG archive encryption (AES-256).
- [ ] Public-key encryption mode and archive signing.
- [ ] Upload verified archives to remote storage with integrity checks.
- [ ] Optional content-addressed or deduplicated local storage (distinct from incremental network fetch).

Contributions and feature proposals are welcome through GitHub issues. Keep the basic backup path dependency-free where possible.
