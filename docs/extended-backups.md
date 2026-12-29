# Extended backups (v1.4.0)

The default remains a dependency-free Git snapshot. Enable more coverage with `--lfs`, `--submodules`, `--metadata` and/or `--encrypt`; the same flags are accepted by `backup` and `batch`.

```bash
python3 ghbackup.py owner/repository ~/backups \
  --incremental --lfs --submodules --metadata --encrypt \
  --manifest-sidecar --sha256
```

All requested extension stages must succeed before the new archive is published. An error (missing object, inaccessible submodule, failed API request or encryption) leaves prior archives untouched. Git alone is still sufficient for a normal backup.

## Git LFS objects

**Requires:** Git LFS 3.x with `git lfs ls-files --all --json` support.

```bash
git lfs version
python3 ghbackup.py owner/repository ~/backups --lfs
python3 ghbackup.py restore project.zip ./restored --checkout-lfs
```

Git LFS uses small Git pointer files whose separately stored object bodies are not included in a normal Git mirror. With `--lfs`, ghbackup enumerates reachable LFS objects across mirrored refs, runs `git lfs fetch --all origin`, and checks that every enumerated object's byte size and SHA-256 match its OID. Object bytes reside in the copied repository's own `.git/lfs/objects/` directory, or `lfs/objects/` for a bare mirror. The manifest contains an OID-to-size map with count and byte total.

Default backup working trees continue to contain LFS pointers: automatic smudge downloads remain disabled. The `restore --checkout-lfs` option materializes checked-out LFS files from **local archived objects** rather than using `git lfs pull`. It configures local filters with smudge skipped and no installation of repository hooks. The checkout is independently checked against LFS file hashes.

Bare archives restore LFS storage as-is without working-tree checkout. To make a working copy from a restored bare archive, clone it locally with smudging disabled, copy its `lfs/objects` into the new working copy's `.git/lfs/objects`, run `git lfs install --local --skip-repo --skip-smudge` then `git lfs checkout`. The built-in checkout options accept only non-bare snapshots.

- Both historical versions and current versions of reachable LFS files are included, as enumerated by Git LFS.
- The LFS server must still retain each requested object and your Git credentials must permit reads.
- Only normal repository-local LFS object storage is supported. A repository with a `.lfsconfig` at its backed-up HEAD is rejected in LFS mode rather than allowing source-controlled alternate endpoints. Trusted user Git configuration remains your responsibility.
- Git LFS data can be large. Incremental Git caching optimizes Git object transfer only; LFS objects may be downloaded again each backup. No LFS lock service metadata is exported.
- Without `--lfs`, only LFS pointers in Git history are included.

## Recursive submodule mirrors

```bash
python3 ghbackup.py owner/repository ~/backups --submodules
python3 ghbackup.py restore project.zip ./restored --checkout-submodules
```

Submodules are separate repositories, referenced by gitlinks. This option follows the Gitlinks at the backed-up **default HEAD**, then recursively follows the gitlinks of each recorded submodule commit. It reads `.gitmodules` from the exact pinned commit, resolves relative GitHub URLs, and mirrors each accessible submodule into the archive. A detached mirror HEAD and a dedicated pin reference retain the exact gitlink commit, even if the submodule's current default branch has advanced. If needed, a fetch for the specific recorded commit is attempted.

Each embedded standalone bare mirror resides in:

- Standard snapshot: `<repository>/.git/ghbackup-data/submodules/<path-hash>.git/`
- Bare snapshot: `<repository>/ghbackup-data/submodules/<path-hash>.git/`

The manifest records relative submodule paths, parent paths, pinned commit IDs, sanitized source URLs and mirror names. The default restore retains these mirrors, checks parent gitlinks and pinned HEADs, verifies LFS inventories when present, and runs Git integrity checks on restored mirrors. `--checkout-submodules` additionally creates independent local working trees at the recorded paths, checked out at their pinned commits using the archived mirrors, **without contacting GitHub**. Nested paths are populated in parent-first order. Existing files are not overwritten. The copied mirrors remain available even after checkout.

Combine both features for LFS inside submodules:

```bash
python3 ghbackup.py owner/repository ~/backups --lfs --submodules
python3 ghbackup.py restore project.zip ./restored \
  --checkout-submodules --checkout-lfs
```

When a bare snapshot is restored, the mirrors can be inspected with standard Git commands such as `git --git-dir <mirror-directory> show-ref` and cloned locally. The checked-out restore options are unavailable for bare snapshots.

**Scope and limits:** This is the recursive tree at the current default HEAD, not every gitlink from every historical commit or branch. No default HEAD means no recursive submodule inventory. Each captured submodule mirror also contains its accessible refs and the explicitly pinned commit. Only GitHub HTTPS/SSH clone URLs or relative URLs resolved on GitHub are supported; file URLs, third-party hosts, and other protocols in repository-controlled `.gitmodules` are rejected. A user-configured Git URL rewrite is trusted. The recursion rejects cycles and is limited to 20 levels and 500 submodule records. Private submodule access must be configured separately. The resulting nested working trees are standalone Git repositories; do not assume normal `git submodule update` is an offline restore command.

## GitHub metadata export

```bash
# GH_TOKEN or GITHUB_TOKEN should already be set securely, if needed.
python3 ghbackup.py owner/repository ~/backups --metadata
```

The program uses paginated GitHub REST API requests. Each export is stored as UTF-8 JSON within the snapshot's Git metadata directory:

| File | Included records |
| --- | --- |
| `ghbackup-data/github/issues.json` | Open and closed issues, including conversation comments; pull-request entries are filtered out. |
| `ghbackup-data/github/pull-requests.json` | Open and closed PRs, conversation comments, reviews and inline review comments. |
| `ghbackup-data/github/releases.json` | API-visible releases and paginated release asset **metadata**, not binary asset contents. |

The primary API records are retained, with extra arrays named `ghbackup_comments`, `ghbackup_reviews`, `ghbackup_review_comments` or `ghbackup_assets` attached to the appropriate entries. The extension records category counts and export timestamp in the archive manifest. Restoring a backup restores these files, validates the declared counts and does not create, edit or replay GitHub records.

The API token is read from `GH_TOKEN` (preferred) or `GITHUB_TOKEN`. No token means public data only. Private metadata requires an appropriate token with repository read access (Issues, Pull requests and Contents permissions as applicable). Git clone credentials are independent. Organization policies, SSO authorization and token scope may restrict visibility. A public API response can omit private resources or drafts as dictated by access. API rate limits, unavailable repositories and errors abort the backup. Requests are paginated, with 30-second per-request timeout and a maximum 10,000 pages per listing; redirects and linked pagination URLs are not followed.

This is an API export, **not an exact point-in-time GitHub disaster-recovery transaction**. Records may change during export. It does not include release asset binaries, Actions artifacts, issue event history, reactions, full PR patches, wiki content, project boards, secrets, repository settings, or automatic reimport. A large repository can require many API requests (including comments, reviews and assets); prepare adequate quota and secure storage.

## Encrypt an archive

**Requires:** GnuPG 2.2+ with loopback pinentry and working agent IPC (`gpg` on PATH). The ordinary Python script still requires no pip dependencies.

```bash
gpg --version
python3 ghbackup.py owner/repository ~/backups \
  --encrypt --manifest-sidecar --sha256
```

Enter a strong, unique passphrase into the hidden prompt and confirm it. For automated use, configure the environment variable `GHBACKUP_PASSPHRASE` using a restricted secret manager or scheduler. Do not write it in command history, repository files, or command-line arguments. Non-interactive encryption requires the environment variable. The script uses a private pipe to pass it to GnuPG, removing the variable from Git and GnuPG subprocess environments; it is not included in logs, ZIP manifests or filenames.

GnuPG encrypts the completed verified ZIP with symmetric AES-256 and iterated/salted OpenPGP S2K. Its integrity-protected OpenPGP output is verified by decrypting it and comparing the resulting ZIP hash before publication. This does not invent a proprietary encryption format and does not use ZIP passwords or unauthenticated encryption.

- Generated archive: `owner_repository_YYYY-MM-DD_HHMMSSZ.zip.gpg`.
- Explicit `project.zip` with `--encrypt` becomes `project.zip.gpg`; an explicit `project.zip.gpg` is also accepted.
- Optional sidecar: `project.zip.gpg.manifest.json.gpg`. It is encrypted too, so no plaintext JSON manifest is published.
- The archive SHA-256 is calculated over the **ciphertext**. The encrypted sidecar contains the ciphertext filename, size and digest.
- `verify`, `manifest` and `restore` auto-detect a `.gpg` suffix and prompt for the passphrase (or use the environment variable). `--sha256 DIGEST` is checked against ciphertext before decryption. Wrong passwords or failed integrity checks do not publish restored content.

```bash
python3 ghbackup.py verify project.zip.gpg
python3 ghbackup.py manifest project.zip.gpg
python3 ghbackup.py restore project.zip.gpg ./restored
```

The manifest command writes decrypted JSON to stdout; protect its destination/logs. You can also use standard GnuPG independently: `gpg --output project.zip --decrypt project.zip.gpg` on a trusted device.

**Retention:** encrypted managed backups work with the same count/age controls. Automatic retention can verify existing encrypted archives using the current backup passphrase; standalone `prune` obtains the passphrase only from `GHBACKUP_PASSPHRASE`. Encrypted archives that cannot be decrypted/verified, including archives under different keys, are skipped and never automatically deleted. Matching encrypted sidecars are verified and removed alongside their ZIP. If a valid passphrase is provided, both eligible encrypted and plaintext snapshots for the same repository are counted together.

**Security boundaries:** Keep the passphrase in independent secure storage — there is no recovery if lost. A temporary plaintext clone, ZIP and (on decryption) extracted files exist on disk during operation. The persistent incremental mirror is **not encrypted** by this archive flag. Use an encrypted, access-restricted filesystem and trusted temporary directory; normal cleanup is not secure erasure. abrupt process termination can leave hidden temporary files. Archive names, ciphertext sizes and timestamps remain visible, and encryption is not a digital signature or authentication of the archive creator. Avoid weak or reused passphrases; an environment variable can be accessed by sufficiently privileged local processes. Use only a trusted archive and trusted local Git/GnuPG configuration.

## Testing

```bash
python3 -m unittest -v test_extended.py
python3 -m unittest -v
```

The suite uses local Git repositories, actual local file-based LFS objects, nested gitlinks, mocked paginated GitHub API calls, and real GnuPG encryption/decryption when agent IPC is available. Linux CI explicitly requires both Git LFS and GnuPG integration tests; other platforms may skip unavailable optional tools. No real GitHub credentials or repository mutations occur in CI.
