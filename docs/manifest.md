# Backup manifest format — schema 1

Every ghbackup 1.2+ ZIP includes a UTF-8 JSON file at its top level named `ghbackup-manifest.json`. This is a standalone schema-versioned inventory, not a signature, and not a delta incremental format.

Retrieve it with `python3 ghbackup.py manifest archive.zip` (the command first validates ZIP contents). The manifest is limited to 64 MiB uncompressed.

## Fields

The schema remains version 1. Version 1.4 adds optional extension and encryption fields; older manifests remain readable. Version 1.3 adds optional retention management fields; v1.2 manifests without these fields still verify and restore but never become automated retention candidates.

| Field | Type | Meaning |
| --- | --- | --- |
| `format` | string | Always `ghbackup`. |
| `schema_version` | integer | Currently `1`. Unknown versions are rejected. |
| `tool_version` | string | Producer version, e.g. `1.2.0`. |
| `repository` | string | GitHub owner/repository. |
| `source` | string | Canonical HTTPS or SSH GitHub clone URL, without embedded credentials. |
| `root` | string | Top-level directory containing the recovered repository. |
| `bare` | boolean | Whether the repository is a bare mirror. |
| `started_utc` | ISO 8601 string | Backup start timestamp. |
| `created_utc` | ISO 8601 string | Snapshot metadata creation time, before compression. |
| `transfer_mode` | string | `full` or `incremental`. |
| `cache_reused` | boolean | True when a previously initialized incremental mirror was reused. |
| `git_check` | string | `passed` or `skipped`. |
| `retention_managed` | boolean (v1.3+) | True only for automatically named archives. Absent in older versions. |
| `managed_filename` | string/null (v1.3+) | Exact automatic ZIP basename for managed backups; null for explicit filenames. |
| `head` | object | `ref`: symbolic HEAD ref (or null); `oid`: HEAD commit ID (or null for empty/unresolved HEAD). |
| `refs` | object | Mapping from full Git reference name to object ID (40 or 64 lowercase hex characters); annotated tags record the tag object's ID. |
| `files` | object | Mapping from archive member path to a file/symlink integrity record; directories and the manifest itself are excluded. |
| `extensions` | object (v1.4+) | Optional LFS inventories, recursive pinned submodule records and GitHub metadata export descriptors. |
| `encrypted` | string (v1.4+) | `openpgp-aes256` for encrypted archives (field is inside the encrypted ZIP). |
| `file_count` | integer | Number of file/symlink records. |
| `uncompressed_bytes` | integer | Sum of the file/symlink record sizes; excludes manifest metadata and directories. |

Each record in `files` has the following fields:

- `kind`: `file` or `symlink`.
- `size`: uncompressed byte length. For links, the byte length of the stored target.
- `sha256`: lowercase 64-character SHA-256 of exact stored bytes; for links, the link target bytes rather than the target file's contents.
- `mode`: ordinary permission bits, as a decimal integer (e.g. 420 = octal 0644; 493 = octal 0755).

Illustrative excerpt (values are fictitious; the complete inventory is omitted):

```json
{
  "format": "ghbackup",
  "schema_version": 1,
  "tool_version": "1.3.0",
  "repository": "example/project",
  "source": "https://github.com/example/project.git",
  "root": "project",
  "bare": false,
  "started_utc": "2026-12-29T11:45:00+00:00",
  "created_utc": "2026-12-29T11:45:01+00:00",
  "transfer_mode": "incremental",
  "cache_reused": true,
  "git_check": "passed",
  "retention_managed": true,
  "managed_filename": "example_project_2026-12-29_114500Z.zip",
  "head": {
    "ref": "refs/heads/main",
    "oid": "0123456789abcdef0123456789abcdef01234567"
  },
  "refs": {
    "refs/heads/main": "0123456789abcdef0123456789abcdef01234567"
  },
  "files": {
    "project/file.txt": {
      "kind": "file",
      "size": 6,
      "sha256": "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
      "mode": 420
    }
  },
  "file_count": 1,
  "uncompressed_bytes": 6
}
```

## Optional extension fields (v1.4)

- `extensions.lfs`: `objects` maps SHA-256 OID strings to byte sizes; `count` and `bytes` are aggregate values. Objects live in repository-local LFS storage.
- `extensions.submodules`: ordered parent-first array of records: `path` (relative to root), `parent` (empty for root), `gitlink` (relative to parent), `source` (canonical GitHub URL), `commit` (pinned Git object ID), `mirror` (SHA-256 of path plus `.git`), and optional `lfs` inventory. Mirrors reside in `ghbackup-data/submodules` within the root Git metadata directory.
- `extensions.github_metadata`: `directory` (`ghbackup-data/github`), `counts` for `issues`, `pull-requests` and `releases`, and `exported_utc` timestamp.
- `encrypted`: `openpgp-aes256` only for encrypted output. All embedded metadata and hashes are themselves within the encrypted archive.

See [extended backups](extended-backups.md).

## External manifest sidecar

With `--manifest-sidecar`, ghbackup writes `archive.zip.manifest.json`, which copies the entire embedded manifest and adds an `archive` object:

| Field | Type | Meaning |
| --- | --- | --- |
| `archive.filename` | string | Final ZIP basename. |
| `archive.size` | integer | Final ZIP size in bytes. |
| `archive.sha256` | string | SHA-256 of every byte of the final ZIP. |

The full archive digest cannot be embedded inside the same ZIP because adding it would change the ZIP's bytes and digest. For encrypted archives, the separately encrypted sidecar is named `.zip.gpg.manifest.json.gpg` and its archive digest covers the ciphertext. Use GnuPG or the built-in manifest command to inspect metadata securely. The sidecar is not required for restore. It is published separately, so a failed sidecar write can leave a valid ZIP (the CLI reports that explicitly).

Example of getting the expected ZIP hash from a sidecar:

```bash
python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["archive"]["sha256"])' project.zip.manifest.json
```

Use the printed value as the `--sha256 DIGEST` argument to `verify` or `restore`. Keep the expected digest in independent, trusted storage.

## Retention eligibility

The new management fields are necessary but not sufficient for automated deletion. Retention also checks filename/repository identity, creation date, Git-check status, CRC and manifest content, and sidecar integrity if present. See [retention safeguards](batch-retention.md#5-retention-safeguards).

## Assurance model

- ZIP CRCs detect accidental corruption.
- Manifest SHA-256 records detect member content changes relative to the embedded manifest; inventory, member kind, byte size and stored permissions are also checked.
- Restore verifies actual Git refs and HEAD against manifest values and runs Git object validation by default.
- An independently trusted ZIP SHA-256 protects the complete archive, including its manifest and metadata.
- None of these checks authenticate who generated the archive. A malicious actor who can rewrite both archive and expected digest can produce a self-consistent archive. Treat archives and manifests as sensitive, trusted inputs, not as signed attestations.
- The verifier rejects missing/unsupported manifests by default. Legacy mode permits earlier archives without a manifest, with CRC and layout checks only; restore adds Git validation.
