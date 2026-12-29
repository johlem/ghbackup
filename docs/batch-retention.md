# Batch backups and retention

This guide covers multiple repository selection, organization discovery, a JSON batch report, and safe retention. See [the main README](../README.md) for ordinary backups, restore, verification, manifests and prerequisites.

## 1. Select repositories

Supply any combination of repeatable `--repo`, `--repo-file` and `--organization` selectors; at least one selector is required.

```bash
python3 ghbackup.py batch ~/backups \
  --repo owner/project-a \
  --repo https://github.com/owner/project-b.git \
  --repo-file repos.txt \
  --organization my-org \
  --incremental --bare --manifest-sidecar --no-prompt
```

A repository file is UTF-8 (a BOM is accepted). Each nonblank, non-comment line is one repository slug or GitHub HTTPS/SSH clone URL. Whole-line comments start with `#`; inline comments are not supported.

```text
# Main projects
owner/project-a
owner/project-b
git@github.com:another-owner/project-c.git
```

Explicit inputs are validated first, then organization listings are completed. If the selection fails, no backups run. Duplicate GitHub slugs are merged case-insensitively; the first occurrence determines transport, unless `--ssh` forces SSH for all.

### Organization discovery and authentication

`--organization ORG` (alias `--org`) calls GitHub's [List organization repositories REST endpoint](https://docs.github.com/en/rest/repos/repos#list-organization-repositories). It requests all repository types, up to 100 per page, and follows the pagination indicator using successive page numbers. Only repositories visible to the API credentials are listed. Without a token, organization discovery is limited to public repositories.

The API token is read from the `GH_TOKEN` environment variable, or `GITHUB_TOKEN` if GH_TOKEN is unset/empty. The token must have access to the requested organization and its relevant repository metadata. Organization policies, SSO authorization and token scope may limit visibility. Repository clones still use the configured Git credential helper or SSH independently. The script does **not** substitute the API token into clone URLs or install credentials. Supply tokens through your scheduler's secret mechanism or configured environment, not as command-line flags or committed files.

```bash
# With GH_TOKEN already set securely, and Git credentials independently configured:
python3 ghbackup.py batch /srv/backups --organization my-org \
  --ssh --incremental --bare --exclude-forks --exclude-archived --no-prompt
```

Forks and archived repositories are included by default. `--exclude-forks` and `--exclude-archived` filter only organization-discovered entries, not explicitly listed repositories. Disabled or otherwise inaccessible repositories may fail to clone and appear in the report. An organization's repository list may change during pagination; the listing is not a transaction or guarantee of complete organization access. Rate limits, invalid responses and authorization errors fail discovery rather than backing up only an incomplete set. API requests have a 30-second network timeout and redirects are refused; tokens are never forwarded to redirect or pagination URLs.

The program cannot enumerate every repository across GitHub Enterprise servers or personal user accounts automatically. Explicit user-owned repository slugs still work.

## 2. Batch layout and reporting

Each selected repository has a dedicated lowercased `owner_repository` directory. The owner separator is unambiguous (GitHub owner names do not contain underscores). The shared incremental cache defaults to `.ghbackup-cache` under the batch root; override it with `--cache-dir`.

```text
backups/
├── .ghbackup-cache/
├── owner_project-a/
│   ├── owner_project-a_2026-12-29_120000Z.zip
│   └── owner_project-a_2026-12-29_120000Z.zip.manifest.json
└── owner_project-b/
    └── owner_project-b_2026-12-29_120001Z.zip
```

A generated archive name uses UTC seconds; subsequent same-second backups may add a numeric suffix (`-001`, etc.). No existing files are overwritten.

Preview the list without creating any backup directories or files (organization discovery still calls the API):

```bash
python3 ghbackup.py batch /srv/backups --org my-org --dry-run
```

By default, the batch continues after an individual repository fails. Add `--fail-fast` to skip remaining backups. Output on stdout is a JSON report containing counts and per-repository records with `status` (planned, success, failed or skipped), directory, archive path when available, any retention report and error details. Progress and diagnostics remain on stderr. A batch with any failure exits nonzero. Discovering repositories does not guarantee their Git clone permissions.

Example scheduler invocation:

```bash
python3 ghbackup.py batch /srv/backups \
  --repo-file /etc/ghbackup/repositories.txt \
  --organization my-org --incremental --bare --manifest-sidecar \
  --keep 7 --retention-days 30 --quiet --no-prompt
```

This runs one batch. Configure cron, a systemd timer or another scheduler to repeat it. The CLI does not create background jobs or schedules itself.

## 3. Automatic retention after successful backup

To retain the three newest eligible backups for each repository:

```bash
python3 ghbackup.py owner/project ~/backups --incremental --keep 3
```

For age-based retention:

```bash
python3 ghbackup.py owner/project ~/backups --retention-days 30
```

The two rules may be combined. **Either** being outside the newest N or being older than DAYS makes a verified managed snapshot a deletion candidate, but at least the newest verified snapshot for each repository is always preserved. The just-created archive is also always preserved. Positive integers only are accepted; `0` is never valid.

Add `--retention-dry-run` to still create the backup but only preview retention deletions:

```bash
python3 ghbackup.py owner/project ~/backups --keep 3 --retention-dry-run
```

With automatic retention, give a destination directory rather than an explicit ZIP filename. A backup that fails before publishing does not trigger deletion. Automatic retention requires the Git integrity check and will not run if the new ZIP is ineligible. Batch retention is applied per successful repository, not across unrelated repositories. A backup may succeed but retention may fail: the ZIP remains available and the program reports an error.

## 4. Standalone retention (dry run by default)

Preview a directory containing automatically named ghbackup archives:

```bash
python3 ghbackup.py prune /srv/backups --keep 3
```

Narrow to a single repository in a shared directory:

```bash
python3 ghbackup.py prune /srv/backups --repo owner/project --retention-days 30
```

Apply exactly the current verified policy when ready:

```bash
python3 ghbackup.py prune /srv/backups --keep 3 --apply
```

For a batch root, add `--batch` to inspect immediate repository subdirectories (not arbitrary recursive discovery):

```bash
python3 ghbackup.py prune /srv/backups --batch --keep 7 --retention-days 30
python3 ghbackup.py prune /srv/backups --batch --keep 7 --retention-days 30 --apply
```

Re-running with `--apply` recalculates the plan; review the reported candidates and kept snapshots. For dry runs, no archive is removed. A temporary directory lock is used during scan. The JSON report on stdout identifies kept files, deletion candidates and reasons, deleted files, skipped archives and errors. A failure during deletion may leave a partially executed plan; affected directories report errors and exit nonzero.

## 5. Retention safeguards

Retention is deliberately conservative. A deletion candidate must:

1. Match the automatically generated filename pattern and the repository identity recorded in the manifest.
2. Have `retention_managed: true` and a matching `managed_filename` in the embedded manifest (introduced in v1.3).
3. Record a passed Git integrity check and a valid UTC-aware, non-future creation timestamp.
4. Pass ZIP CRC, member path/layout, and manifest inventory/hash checks.
5. Have a matching verified sidecar if one exists (it is removed only alongside the ZIP).
6. Be outside the count or age policy and not be the newest verified snapshot or the just-created archive.

**Not eligible:** v1.1/v1.2 archives (they lack the management fields), manually named ZIPs, renamed archives, unrelated files, symlinks, invalid checksums, malformed manifests, mismatched sidecars and archives whose Git check was skipped. Such files remain on disk and do not count toward the retention limits; name-matching invalid files are reported as skipped. Manage earlier backups manually after verifying their contents. Cache mirrors and temporary directories are not retention targets.

Creation timestamps from the manifest, not file modification times, determine age and order. The directory lock `.ghbackup-retention.lock` serializes cooperating managed backup and prune processes; a stale lock after abrupt termination can be removed only when no backup/prune job is using the directory. File identities are checked after verification and immediately before removal to avoid deleting changed/replaced files. ZIP and sidecar deletion is sequential, not a single filesystem transaction.

Use an access-restricted, trusted directory and review a dry run before setting automatic deletion. Retention verifies archive contents against the embedded manifest and recorded Git-check status, not a freshly extracted Git repository or independent signature. A malicious writer with directory access can create self-consistent archives or race external filesystem changes. The locks do not prevent arbitrary external programs from modifying the files. There is no recycle bin or undo; maintain independent copies for disaster recovery.

## Encrypted archives (v1.4)

Batch accepts `--lfs`, `--submodules`, `--metadata` and `--encrypt`. When encrypting, all published `.zip.gpg` archives and optional `.zip.gpg.manifest.json.gpg` sidecars are encrypted using GnuPG. Automatic retention verifies existing archives using the current passphrase; standalone `prune` reads `GHBACKUP_PASSPHRASE` from the environment, without prompting. Unreadable encrypted archives are skipped and preserved. When both plaintext and encrypted archives are eligible for a repository, they share the retention policy. The incremental cache is not encrypted. See [extended backups](extended-backups.md) for full security and restore details.
