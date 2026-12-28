# TrueNAS Rollout: Beets Web Manager

Guarded rollout procedure for deploying Beets Web Manager onto a TrueNAS
Docker Compose stack, and for cleaning up the stale, web-manager-created
SQLite database left behind by pre-#64 installs. The tooling for this is
`scripts/deploy_truenas_web_manager.sh` -- reusable across releases via its
`VERSION` env var, not tied to one release in its filename.

## Stack layouts

The script detects the layout from `docker compose config`; there is nothing
to configure.

- **Single container (the shipped layout, primary).** Beets runs inside
  Web Manager (`docs/adr/0006-embedded-beets.md`); the Compose file has no
  `beets` service. The library is located through the `beets-web-manager`
  container's `/config` mount (`config.yaml`, `musiclibrary.blb`), the
  online semantic snapshot is read through that same container (Web
  Manager's own `/api/health`, `/api/stats` and `/api/library`, which answer
  from embedded Beets), and only `beets-web-manager` is recreated
  (`--no-deps`). There is no separate Beets restart: recreating
  `beets-web-manager` restarts embedded Beets with it.
- **Two containers (legacy).** A separate `beets` service (`ENGINE_SERVICE`)
  owns the library. The library is resolved from that container's `/config`,
  the snapshot is read through its web API with `docker exec`, and it is
  restarted (never recreated) only when its loaded webmanager plugin is
  stale. Moving a two-container stack to one container is a manual,
  one-time change: follow `docs/INSTALLATION.md`, "Upgrading from two
  containers" (back up first, then remove the `beets` service).

Before any deploy that can touch the library, also take the database copy
`scripts/backup.sh` makes (online SQLite backup of `musiclibrary.blb`): the
rollout backup below deliberately never copies the library database.

### `backup.sh` self-verification and pinned copies

`backup.sh` verifies every archive it writes before it exits 0: it extracts
the archive into a private `mktemp` folder next to it, checks every file
against `MANIFEST.txt` (and that no file is missing or extra), compares the
restored `web-manager-data` and metadata trash name lists with what was
copied, and runs `PRAGMA integrity_check` on the restored `musiclibrary.blb`
(with album/item counts) and on every restored Web Manager SQLite database. A
failed check is a failed backup: non-zero exit and no archive left behind.
The temporary folder is removed on success and on failure. It never accepts
tar's exit status 1 and never silences tar's file-changed warning (a CI test
fails if either comes back): Web Manager's folder is copied file by file
instead (by `python3`, every folder and file opened relative to its parent
without following links; links are skipped and counted, and an archive that
would hold one fails), so a busy instance (running jobs, lock heartbeats, WAL
databases) backs up cleanly. Peak disk use is about twice the uncompressed
backup size (staging copy, archive and verification copy at once).

A successful run ends with lines like:

```
verify beets/musiclibrary.blb: integrity_check ok albums=<n> items=<n>
verify archive: sha256:<64 hex>
verify beets/musiclibrary.blb copy: sha256:<64 hex>
backup.sh script: sha256:<64 hex>
verify: ok
```

If you run a pinned copy of `backup.sh` (for example from a restricted
wrapper that checks a `sha256sum -c` list), update it after every release
that changes `scripts/backup.sh`, and check drift on every run: the
`backup.sh script: sha256:` line must equal
`git show vX.Y.Z:scripts/backup.sh | sha256sum` for the release you run. Copy
the exact blob of the tag (not a working-tree file), confirm its sha256
before installing it, install it with `install -o root -g root -m 0644`, then
regenerate the checksum list from the installed files and verify it with
`sha256sum -c`. Never re-install an older `backup.sh` from an earlier note:
the release blob is the only source.

## Which version to deploy

Always deploy a tagged, published release of `beets-web-manager` (e.g. `0.1.5`, `0.1.6`, `1.0.0`).

```bash
docker pull ghcr.io/iranman/beets-web-manager:<VERSION>
docker image inspect ghcr.io/iranman/beets-web-manager:<VERSION> \
  --format '{{json .Config.Labels}}'
# org.opencontainers.image.revision must equal the release commit you expect
# org.opencontainers.image.version  must equal <VERSION>
```

`VERSION` must be an explicit numbered release, never `latest`, `stable` or `edge`.

### Compose image line

The shipped Compose files use the literal `image: ghcr.io/iranman/beets-web-manager:latest`,
and the script never edits that line or the stack `.env`. It accepts four layouts:

| Compose image line | What the rollout does |
|---|---|
| `...:latest` (shipped) | pulls `:latest` and deploys it only if its `org.opencontainers.image.version` label is `VERSION` (and its revision label is `EXPECTED_REVISION`, when set). If `:latest` does not carry `VERSION` yet, or already carries a newer release, it stops with reason code `latest_image_not_requested_version` before anything in the stack changes. |
| `...:edge` (main-branch channel) | see [Edge channel](#edge-channel) below: deploys `:edge` only when its revision label is `EXPECTED_REVISION` (required) and its registry digest is the one QA approved for that commit. |
| `...:<VERSION>` (pinned by you) | pulls and verifies that tag. A tag pinned to any other version is refused (`compose_image_mismatch`); change the line yourself. |
| `...:${BEETS_WEB_MANAGER_VERSION...}` (older stacks) | exports the variable for its own Compose calls and, after a verified deploy, rewrites that one line of the stack `.env` (see step 9). |

`BEETS_WEB_MANAGER_VERSION` is read **only** by the third layout. With `:latest`
or a pinned tag, a `BEETS_WEB_MANAGER_VERSION=` line left in the stack `.env`
by an older layout selects nothing and does not describe what runs; it just
keeps naming whatever release it was last set to. The script reports it as
`UNUSED VERSION VARIABLE` (dry run and deploy) and never edits it. Delete
the line yourself. The running version is the image's`
org.opencontainers.image.version` label, which the rollout verifies, and the
version that `/health/live` reports.

After the recreate, the rollout checks the running build itself: `/health/live`
must report `VERSION` (reason `running_version_mismatch` otherwise) and, when the
app reports a build revision (images that carry `/app/BUILD_INFO.json`, written
from the same build arguments as the OCI labels), the image's revision label`
(`running_revision_mismatch`). The `` layout still
works but is deprecated, and the run warns about it: it is the only layout in which
the script writes a version into `.env`. Switch the image line to `:latest`.

### Edge channel

`:edge` is rebuilt on every push to `main` and is labelled
`org.opencontainers.image.version=edge`, so a release number cannot identify
it. A stack that names `:edge` is deployed only on exact proof of which
build it gets:

1. `EXPECTED_REVISION` must be the full 40-hex commit (for a numbered
   release, the commit the `vX.Y.Z` tag points at). Without it the run stops
   at `compose-image-verification` (`edge_requires_revision`).
2. The pulled `:edge` image's `org.opencontainers.image.revision` label must be
   that commit (`image_revision_label_mismatch`). This is what refuses an
   `:edge` that has moved on to a newer `main` push.
3. Its registry digest (`RepoDigests`) must be the digest that passed QA for
   that commit (`image_digest_mismatch`), so a rebuild of the same commit is
   refused too. The approved digest comes from `EXPECTED_IMAGE_DIGEST`
   (`sha256:<64 hex>`, optionally prefixed with the repository and `@`), or,
   when that is unset, from the line for the commit in `EDGE_APPROVAL_FILE`
   (default `$STACK_DIR/_backups/edge-qa-approved.txt`):

   ```text
   # <revision> <digest>   -- one line per QA-approved edge build
   <40-hex release commit> sha256:<64-hex index digest QA tested>
   ```

   The file must be a regular file (not a link) owned by root or the user
   running the script, and not writable by group or others. A missing file,
   a missing line or a bad file stops the run with `edge_digest_not_approved`.
   Record the digest QA tested (`docker buildx imagetools inspect
   ghcr.io/iranman/beets-web-manager:edge` shows the index digest) only after
   QA passed on that exact digest.
4. The dry run makes all three checks and fails (`edge_image_unverified`) if
   it cannot pull or inspect `:edge`, so a passing dry run is proof.
5. The recreate runs `up --pull never` on the local `:edge` tag only after
   re-checking that it still names the verified image ID (`image_tag_moved`
   otherwise), then checks the running container's image ID
   (`recreated_image_unverified`) and that `/health/live` reports version
   `edge` and revision `EXPECTED_REVISION` (`running_version_mismatch`,
   `running_revision_mismatch`). The Compose file and `.env` are not edited.
6. Any stop before the recreate, and every dry run, points the local `:edge`
   back at the image it named before the pull. `--rollback` restores the
   previous image by its recorded image ID, re-pulling it by its recorded
   registry digest if it was pruned, and re-tags `:edge` to it. The backup's
   `deploy-image.txt` records the deployed ref, image ID, digest and revision.

## Expected host layout (verify, don't trust)

```text
$STACK_DIR                                                  stack directory
$STACK_DIR/beets/musiclibrary.blb                            authoritative DB (mounted at /config)
$STACK_DIR/beets-web-manager/                                web-manager state dir
$STACK_DIR/beets-web-manager/musiclibrary.blb                 stale DB (if present)
$STACK_DIR/beets-web-manager/.auth_token                      persistent web token
```

**These paths are never trusted as given.** The script resolves the real
bind-mount sources from `docker inspect` of the container that has the Beets
`/config` mount (`beets-web-manager` in the single-container layout, reason
code `beets_config_unmounted` if it has none; `beets` in the two-container
layout) and `docker inspect beets-web-manager` (the destination named by the container's
`WEB_MANAGER_DATA_DIR`; only when that is unset, `/data` and then
`/web-manager-data`, as the app itself falls back) before touching anything,
and refuses to continue if either source can't be determined, if they're the same path, or if the authoritative/stale DB paths
land somewhere unexpected relative to those sources.

## Dry run first, always

To execute on TrueNAS or any host with a `noexec` filesystem policy on `/tmp`, invoke the script explicitly via `/bin/bash`:

```bash
STACK_DIR=/path/to/docker-stack VERSION=<VERSION> EXPECTED_REVISION=<RELEASE_COMMIT_SHA> /bin/bash /path/to/deploy_truenas_web_manager.sh --dry-run
```

Performs every safety check (mount discovery, authoritative + stale DB
inspection, token inspection, Compose/image resolution and label
verification, backup-destination planning, endpoint reachability, and the
current `/api/setup/status` blocking reasons). It stops, recreates, moves,
copies and edits nothing in the stack: no container is stopped or
recreated, no file under `STACK_DIR` is written, and neither the Compose
file nor `.env` is touched. What it does do outside the stack:

- `docker compose pull` of the web-manager service, so the image's labels
  can be checked. The new image lands in the host's local image store.
- Short-lived `mktemp` files for HTTP probe bodies and the planned backup
  path. They are removed or left in the system temp directory, never in
  `STACK_DIR`.
- Read-only `docker exec` for the semantic snapshot (into
  `beets-web-manager` in the single-container layout, into `beets` in the
  two-container layout), and authenticated GETs against the web manager.

`tests/test_deploy_truenas_rollout.py` exercises it.

## Drain jobs before the container stops

Recreating the container kills every running job: after the restart a
read-only job is `failed` and anything else `recovery_required`, and nothing
is re-run. An idle check alone is not enough, because a job (manual or
scheduled) can start between the check and the stop. So a deploy drains job
admission first:

1. `POST /api/system/admission` with
   `{"accepting": false, "reason": "deploy <VERSION>", "ttl_seconds": 900}`
   (authenticated like any other `/api` write: `Authorization: Bearer
   <BEETS_WEB_AUTH_TOKEN>`; a request with an explicit Authorization header
   and no browser Origin passes the CSRF check). From now on new job
   starts answer `503 ADMISSION_DRAINING` and scheduled ticks are skipped;
   running jobs keep running.
2. Poll `GET /api/system/admission` until `running_count == 0`. `running`
   names what is still busy (jobs, scheduled ticks, in-flight mutating
   requests). Only a successful `200` with `accepting: false` and
   `running_count: 0` counts as idle: a failed, unauthorized, timed-out or
   unparseable answer is **not idle**, and the deploy stops (or keeps waiting)
   instead of recreating. If the wait outlives your limit, end the drain with
   `{"accepting": true}` and abort; do not recreate.
3. Back up, stop and recreate (below) while the drain is still in force.
   Re-POST the drain to extend it if the backup may outlast its TTL.
4. The new container starts accepting by itself (the drain is in memory
   only). If the deploy fails before the recreate, `{"accepting": true}` ends
   the drain; if nothing does, it ends at its TTL, so Web Manager can never
   be left refusing work.

On SIGTERM Web Manager also drains and waits up to 8 s for job threads to
write their final state before it exits, but that only covers jobs that are
about to finish; it does not protect a long job, which is why the deploy
waits for `running_count == 0`.

## Real rollout

```bash
STACK_DIR=/path/to/docker-stack VERSION=<VERSION> EXPECTED_REVISION=<RELEASE_COMMIT_SHA> /bin/bash /path/to/deploy_truenas_web_manager.sh
```

Order of operations -- nothing in the second half runs unless every check in
the first half passes:

1. **Pre-flight (read-only):** resolve Compose file and container mounts;
   verify Compose resolves the `beets-web-manager` service to
   `ghcr.io/iranman/beets-web-manager:latest` or exactly
   `ghcr.io/iranman/beets-web-manager:${VERSION}` (see "Compose image line");
   take the **online
   semantic snapshot** of the running library (see "Database integrity"
   below: counts not suspiciously low, identity digest, plugin healthy) and
   check the authoritative DB file is distinct in path/inode/checksum from
   any stale DB;
   inspect the stale DB if present (same checks, plus refusing anything that
   looks like real library data); inspect the persistent auth token; record
   `/api/setup/status` (status and `blocking_reasons`); plan (not create)
   the backup directory; **pull** the image the Compose file names and check
   its `org.opencontainers.image.{version,revision}` labels against
   `VERSION`/`EXPECTED_REVISION`, recording its image ID.
2. **Backup:** timestamped directory under
   `$STACK_DIR/_backups/web-manager-rollout-YYYYMMDD-HHMMSS/`. Directories
   are mode 700 and files mode 600. The directory must not exist yet: a
   second run in the same second is refused ("refusing to reuse it") instead
   of writing into another run's backup. See "Backup contents" below.
3. **Stop** only `beets-web-manager`, confirm it stopped, then copy its
   state files and the Beets config into the backup (they are quiescent now).
4. **Archive the stale DB** (only after confirming, via `lsof`/`fuser`, that
   the exact files `musiclibrary.blb`, `musiclibrary.blb-wal`,
   `musiclibrary.blb-shm` are not open by anything) -- moved into the backup
   directory's `stale-database/` subfolder. Never `rm`, never a
   `musiclibrary.blb*` wildcard. Missing WAL/SHM is fine.
5. **Migrate the auth token** only if the persistent token is missing *and*
   a legacy token is found under an old `/config`-style mount the
   web-manager container still has -- guarded: refuses to overwrite an
   existing destination, refuses if the legacy value equals
   `BEETS_API_TOKEN` (never uses the Beets engine's API token as the web
   auth token), copies atomically with a checksum check, `chmod 600`.
6. **Re-check the image:** the tag must still point at the image ID that
   was pulled and verified in pre-flight (a moving `:latest` that changed in
   between stops the rollout with `image_tag_moved`). It is not pulled again.
   With `:latest`, any stop before the recreate (and every dry run) points
   the local `:latest` back at the image it named before the pull, so a
   later plain `docker compose up -d` cannot start an image that was pulled
   but not deployed.
7. **Recreate only `beets-web-manager`** (`--no-deps --pull never
   --force-recreate`, so `up` cannot fetch a tag that moved, e.g. through a
   `pull_policy: always`); every other Compose service's container ID is
   snapshotted before and after and asserted unchanged -- Plex, Lidarr, etc.
   are never touched. If the recreated container still runs another image
   than the verified one, it is stopped and the rollout fails with
   `recreated_image_unverified`.
8. **Post-deploy verification:**
   - take the online semantic snapshot again and assert counts and the
     identity digest are unchanged (the live main-file hash is logged for
     reference only -- see below);
   - single-container layout: the snapshot also requires `/api/health`
     `beets.ok` to be true (reason `embedded_beets_unhealthy` otherwise), and
     there is no plugin refresh or separate Beets restart;
   - **plugin refresh (two-container layout only):** Web Manager has just copied its bundled webmanager
     plugin into the engine's `/config/beetsplug`, but the running Beets
     process still has the plugin it imported when it started. If
     `PLUGIN_VERSION` in the provisioned `beetsplug/webmanager/version.py`
     differs from the `plugin_version` the engine reports on
     `/webmanager/status`, the script restarts the `beets` service (same
     container, never recreated), waits for the plugin to answer again,
     asserts items, albums and the identity digest are unchanged and the
     engine now reports the provisioned version, and records it in
     `engine-plugin.txt`. If the versions match, Beets is not touched;
   - restart `beets-web-manager` a second time and confirm the token
     checksum survives the restart; confirm no `musiclibrary.blb*` file
     reappeared under `/web-manager-data`; run the endpoint checks below;
   - **setup readiness:** fetch `/api/setup/status` again. A blocking reason
     that was not there before the deploy fails the rollout (the new
     version is left running; the failure block prints the `--rollback`
     command). If the "before" status could not be read, any blocking
     reason fails it.
     Reasons are compared by their stable reason codes when both the
     previous and the new version report `blocking_reason_codes` (a list
     parallel to `blocking_reasons`), so rewording a message never trips the
     gate. Each new reason is printed as
     `NEW setup blocking reason after deploy: <message> (reason_code=<code>)`
     and the log says which comparison was used.
     *Fallback:* when either version does not report codes (versions from
     before they existed, or a malformed list), the comparison is an exact
     message match: a release that only rewords a reason, or embeds a
     changed path or number in it, reports it as NEW and fails the rollout.
     Compare `setup-status-before.json` with the printed "after" reasons; if
     only the wording changed, the failure is a false positive and the new
     version can stay; otherwise roll back.
9. **Persist the version** (only for a Compose file that uses
   `${BEETS_WEB_MANAGER_VERSION}`; with `:latest` or a pinned tag nothing is
   written): only after every check above passed, the
   script **edits the stack `.env`**: it rewrites the
   `BEETS_WEB_MANAGER_VERSION=` line to the deployed version (or appends
   one), leaving every other line as it was, and sets the file to mode 600.
   Without this, the next `docker compose up -d` that does not go through
   this script (a host reboot, a stack-wide refresh) would bring back the
   old version. A copy of the original `.env` is in the backup. With no
   `.env` next to the Compose file, nothing is written and a warning says so.

### Backup contents

| Path in the backup | What | Used by rollback |
|---|---|---|
| `docker-compose.yml.bak` | the Compose file | restored as-is |
| `.env.bak` | the stack `.env`, verbatim (contains secrets) | its `BEETS_WEB_MANAGER_VERSION` line |
| `previous-image.txt`, `previous-image-labels.json` | image ref, image ID, registry digest and labels that were running | the target and the proof |
| `auth_token.bak`, `token-metadata.txt` | the web auth token and its checksum metadata | guarded token restore |
| `web-manager-data/` | `.env` (Settings), `.browser_username`, `.browser_password`, `.flask_secret_key`, `.setup_complete`, `.browser_setup_state`, `transactions/` | restored (see Rollback) |
| `beets-config/` | Beets `config.yaml` and `beetsplug/` | restored |
| `state-manifest.txt` | `manifest_version=2`, then a sha256 for every file in the backup | verified before anything changes |
| `setup-status-before.json` | status and blocking reasons before the deploy | diagnostics |
| `authoritative-db-metadata.txt` | DB path, size, live main-file hash, counts | diagnostics |
| `container-inspect-before.json`, `resolved-compose-config.json` | `docker inspect` and `docker compose config` with every environment **value redacted** except a short allowlist of non-secret keys (`PUID`, `TZ`, `BEETS_WEB_URL`, ...); key names are kept | diagnostics only |
| `stale-database/` | archived pre-#64 database, if one existed | `RESTORE_STALE_DB=1` |
| `engine-plugin.txt` | written when Beets was restarted for a plugin change | diagnostics |

The authoritative library database (`musiclibrary.blb` and its `-wal`/`-shm`)
is **never** copied into the backup. Use `--offline-db-identity` for its byte
identity and `scripts/backup.sh` (or storage snapshots) for a copy.

## Database integrity: online semantics vs. offline bytes

Beets runs its SQLite library in WAL mode: committed changes can sit in
`musiclibrary.blb-wal` until a checkpoint copies them into
`musiclibrary.blb`. A hash of the main file taken while Beets runs therefore
proves nothing either way -- it can change with no logical change (a
checkpoint) and stay identical while the WAL holds new data. The rollout
never calls a live main-file hash "unchanged database"; it logs it as
informational only.

**Online semantic integrity, single-container layout** (every dry run and
deploy): inside the `beets-web-manager` container, through Web Manager's own
API (answered by embedded Beets, never by opening SQLite), the script reads
`/api/health` (`beets.ok` must be true), `/api/stats` (track and album
counts) and every page of `/api/library?limit=500` (an identity digest over
every item's id, album row, Recording ID and path; the item count must equal
the listed rows). The token is read inside the container the way the app
resolves it (`BEETS_WEB_AUTH_TOKEN`, `BEETS_WEB_AUTH_TOKEN_FILE`, else
`.auth_token` in the data folder) and never printed. Deploy fails if counts
or the digest change. The live `musiclibrary.blb` main-file sha256 is logged
before and after (informational, see above).

**Online semantic integrity, two-container layout**: inside the Beets
container, through its own web API and never by opening SQLite, the script
reads `/stats` (item/album counts), `/item/` and `/album/` (an identity
digest over every item's id, album row, Recording/Release/Release Group
IDs, disc, track and path, and every album's IDs), and `/webmanager/status`
(plugin health and Beets' library directory; the plugin key is read inside
the container and never printed). Item paths are hashed relative to that
library directory, so a plugin that serves them absolute instead of
library-relative does not change the digest, while a real path change
does. Deploy fails if counts or the digest change.

**Offline byte identity** (explicit, separate mode; briefly stops Beets):

```bash
STACK_DIR=/path/to/docker-stack /bin/bash deploy_truenas_web_manager.sh --offline-db-identity
# optionally BASELINE_DB_SHA256=<hex> to compare with an earlier run
```

It takes a semantic snapshot, stops only the service that runs Beets
(`beets-web-manager` in the single-container layout, `beets` otherwise) gracefully so
SQLite closes and settles its WAL, records whether `-wal`/`-shm` exist and
their sizes, and only when the WAL is absent or empty runs `PRAGMA
quick_check` and hashes `musiclibrary.blb` -- that hash is the database's
byte identity. If the WAL still holds data it refuses to claim identity.
Beets is always restarted (also on any failure) and the plugin health and
identity digest are verified again before it reports.

## Endpoint verification

Each of `/api/health`, `/api/setup/status`, `/api/library?limit=1`,
`/api/library?limit=50` is hit three times. Status, response time, and
response size are logged for every attempt -- slow responses are reported,
never hidden. `pagination.total` from `/api/library?limit=1` is compared
against the authoritative item count recorded in step 1 (never
hard-coded). The token is never put on a command line, where any local user
could read it in the process list: the `Authorization` header is written
(by the shell builtin `printf`) to a private `mktemp` file (mode 0600),
passed to curl as `-H @file`, and the file is removed as soon as curl
returns (or when the run is interrupted). The token is never written to
stdout, logs, or shell history. This needs curl 7.55 or newer. The token
file is read without following a symbolic link and must be a regular file
holding 16 to 512 characters from `A-Z a-z 0-9 _ -`; anything else (a
link, several lines, other characters) is not sent. The script then warns,
without printing the value, and calls the endpoints unauthenticated. These
calls never follow redirects, so the token cannot be sent to another host.

## Rollback

```bash
STACK_DIR=/path/to/docker-stack /bin/bash /path/to/deploy_truenas_web_manager.sh --rollback "$STACK_DIR/_backups/web-manager-rollout-YYYYMMDD-HHMMSS"
```

0. **Verifies the backup** before anything is stopped or changed. Every
   file listed in `state-manifest.txt` must match its sha256, and every file
   the rollback restores from (`web-manager-data/`, `beets-config/`,
   `stale-database/`, the Compose/`.env`/token/image records) must be
   listed, and no listed path may be empty, absolute or contain `..`.
   Otherwise it stops with `backup_manifest_mismatch`. A backup made
   by an older version of this script has no checksum list and is refused
   with `backup_manifest_missing`, unless you add `--allow-legacy-backup`:
   then it is restored unverified, with an `UNVERIFIED BACKUP` warning.
   `scripts/restore.sh` applies the same rule to old-layout archives
   without `MANIFEST.txt` (same reason code and flag).
   If a deploy fails after it started its backup (for example while copying
   state), it checksums what the backup holds at that moment and marks it
   `incomplete_backup_stage=<stage>`. The failure block says so, and
   `--rollback` accepts that backup with an `INCOMPLETE BACKUP` warning.
   Such a deploy failed before it deployed the new image, so it never
   changed the Compose file, `.env`, Web Manager state or Beets config:
   the rollback skips steps 1 (Compose file), 3 (state) and 4 (`.env`) and
   the stale-database restore, and only recreates `beets-web-manager` on
   the previous image (step 2's checksum-guarded token handling still
   runs). No live file is replaced from a backup that may hold partial
   copies; a copy cut off mid-write is never kept under its final name
   (it is written as `<name>.part` and deleted if the copy fails, or if
   the run is interrupted with Ctrl-C/SIGTERM, which ends it with exit
   130/143 after the same cleanup as a failure). A
   file changed after that is still refused.
1. Stops only `beets-web-manager` and restores the prior Compose file.
2. Restores or removes the persistent token according to the token
   migration metadata and recorded checksums.
3. Restores `web-manager-data/` and `beets-config/` from the backup. Every
   file it replaces is first kept under `<backup>/pre-rollback-<timestamp>/`.
   A state file that did not exist before the deploy is moved there, not
   deleted. `transactions/` is the mutation audit trail: missing records are
   added back, but records written after the deploy are never overwritten or
   removed. Backups made by older versions of this script have no state
   folders; the script warns and leaves the state as it is.

   The rollback resolves the data folder the same way the deploy does, from
   `WEB_MANAGER_DATA_DIR`, and restores `web-manager-data/` only into the
   folder the backup was taken from. That folder is recorded as
   `webmgr_data_src=` in `state-manifest.txt`. For a backup made before that
   line existed, it is the folder of `persistent_token_path` in
   `token-metadata.txt`. If the folder differs from the current one, the
   rollback stops with `backup_data_source_mismatch` before anything is
   stopped or changed, because restoring there would move that folder's live
   state aside. Recreate the service on the previous image by hand and restore
   files only after checking them. A backup that records neither line
   restores only the files it holds and moves nothing aside.
4. Only when the Compose file uses `${BEETS_WEB_MANAGER_VERSION}`: **edits
   the stack `.env`**, setting `BEETS_WEB_MANAGER_VERSION=` back to the value
   in `.env.bak` (or, if that had none, to the tag of the previous image). No
   other line changes. With `:latest` or a pinned tag the `.env` is left alone.
   **Re-tags the previous image:** if the previous image reference (for
   example `:latest`) now names a different image, the script points the
   local tag back at the recorded previous image ID (`docker tag`). If that
   image was pruned meanwhile, it is first pulled back by the registry digest
   recorded in `previous-image.txt` and must have the recorded ID. A later
   plain `docker compose up -d` then keeps the previous image; the next
   `docker compose pull` moves `:latest` forward again. When the old
   container was created from another reference (for example a pinned
   `:0.1.2`) and the Compose file now names `:latest`, `:latest` is re-tagged
   to the previous image as well; "durable" is checked by the image ID the
   Compose reference resolves to, not by the reference text.
5. Recreates `beets-web-manager` on the previous image reference through a
   temporary Compose override file (`.rollback-override.*`, written next to
   the Compose file and removed afterwards). A stopped service is still
   resolved. A failure here is fatal and printed.
6. **Proves the result**, failing loudly on any mismatch:
   - the container's running image ID equals the recorded previous image ID,
     and its configured image is the previous reference;
   - `docker compose config` (the files on disk, nothing exported) resolves
     the service to the previous reference, so a later plain
     `docker compose up -d` keeps it;
   - `/health/live` reports the previous image's version label.
7. Two-container layout only: runs the same plugin refresh as a deploy: if
   the engine still has the newer plugin loaded, `beets` is restarted (same
   container) with semantic snapshots before and after. In the
   single-container layout nothing else is restarted.

Stale database files are **left archived** by default -- current-architecture
code never reads them. Pass `RESTORE_STALE_DB=1` to restore them anyway (e.g.
rolling back to a pre-#64 image that still depends on the local-DB fallback).
The library database is never touched or recreated by rollback.

### Failure reason codes

When the script stops, the `ROLLOUT FAILED` block prints the failed stage
and, for the gates below, a stable `Reason code:` line. Automation and tests
match the code, never the message text. Codes are never renamed; a changed
meaning gets a new code.

| Reason code | Stage | Meaning |
| --- | --- | --- |
| `setup_status_unavailable` | `setup-status-after` | `/api/setup/status` did not answer 200 after the recreate |
| `setup_new_blocking_reason` | `setup-status-after` | the new version reports a blocking reason that was not there before |
| `compose_too_old` | `compose-version-check` | `docker compose up --help` does not list `--pull` (Docker Compose older than v2.22); checked before anything changes, in the deploy, the dry run and `--rollback` |
| `webmgr_data_dir_unmounted` | `mount-discovery` | the container sets `WEB_MANAGER_DATA_DIR`, but nothing is mounted at exactly that path (a mount of a parent folder does not count), or the value is empty, is not a plain absolute path, or contains `.` or `..` segments; checked before anything changes |
| `webmgr_data_source_without_token` | `token-inspection` | the resolved Web Manager data folder holds no `.auth_token` (and no legacy token to migrate) while an unauthenticated `/api/library` does not answer 200. Either this is not the folder the app uses, or the token comes from `BEETS_WEB_AUTH_TOKEN` / `BEETS_WEB_AUTH_TOKEN_FILE` (not supported by the rollout script), or the app is unreachable (HTTP 000); checked before anything changes |
| `backup_data_source_mismatch` | `rollback` | `--rollback`: the backup's Web Manager state came from another folder than the one the data folder resolves to now; nothing was stopped or changed |
| `compose_image_mismatch` | `compose-image-verification` | the Compose file names none of `:latest`, `:edge` or `:<VERSION>` |
| `edge_requires_revision` | `compose-image-verification` | the Compose file names `:edge` and `EXPECTED_REVISION` is not a full 40-hex commit |
| `edge_digest_not_approved` | `image-pull-verification` | `:edge`: no valid QA-approved digest for `EXPECTED_REVISION` (`EXPECTED_IMAGE_DIGEST` unset and `EDGE_APPROVAL_FILE` missing, unsafe, or without a line for the commit) |
| `image_digest_mismatch` | `image-pull-verification` | `:edge`: the pulled image's registry digest is not the QA-approved one |
| `edge_image_unverified` | dry run | `:edge` could not be pulled or inspected, so it was not verified |
| `latest_image_not_requested_version` | `image-pull-verification` | the pulled `:latest` image's version label is not `VERSION` |
| `image_version_label_mismatch` | `image-pull-verification` | the pulled `:<VERSION>` image's version label is not `VERSION` |
| `image_revision_label_mismatch` | `image-pull-verification` | the revision label is not `EXPECTED_REVISION` |
| `image_tag_moved` | `image-deployment` | the tag no longer points at the image verified in pre-flight |
| `backup_manifest_missing` | `backup-verification` | `--rollback`: the backup has no checksum manifest (older script) and `--allow-legacy-backup` was not given; nothing was stopped or changed |
| `backup_manifest_mismatch` | `backup-verification` | `--rollback`: a backup file is missing, changed or not listed in `state-manifest.txt`, or a listed path is outside the backup; nothing was stopped or changed |
| `recreated_image_unverified` | `image-deployment` / `rollback-recreate` | the recreated container runs another image than the verified (or recorded previous) one; it was stopped |
| `beets_config_unmounted` | `mount-discovery` | single-container layout: `beets-web-manager` has no mount at `/config`, so the library cannot be located; checked before anything changes |
| `embedded_beets_unhealthy` | any snapshot stage | single-container layout: `/api/health` does not report `beets.ok` true (before the deploy: nothing was changed) |

### Backup and restore safety

The rollback (and `scripts/restore.sh`) runs as root over folders the
containers can write to, so a path that passed a check could be swapped for
a symbolic link before the copy runs. Neither tool writes a restored file
through its final path:

- each file or folder is copied with links never followed (`cp -P`) into a
  fresh `mktemp -d` staging folder (mode 0700, owned by the restoring user)
  inside the target folder, re-checked there (only regular files and
  folders are accepted), and then renamed onto the target path. A rename
  replaces a link planted at the target instead of writing through it;
- `beetsplug/` is restored the same way: the backed-up tree is staged, the
  current folder is kept under `pre-rollback-*/` and renamed out of the way,
  and the staged tree is renamed in;
- `restore.sh` first copies the archive into its own private temporary
  folder and lists, verifies and extracts only that copy, so the archive it
  checked is the archive it restores. If anything appears at a restored path
  during the restore, or a `.pre-restore-<timestamp>` folder it did not
  create already exists, it stops and says so;
- a staging or keep folder sits in a folder the containers can write to, so
  its name could be swapped for a link right after it is created. Both
  tools `cd` into the folder, check that `pwd -P` is still the folder they
  created and that they own it, and then copy, chmod and rename only
  through `./` paths: the working directory is the folder itself, so a
  later rename of its name cannot redirect anything. The rollback also
  creates and removes the staging folder from inside the target folder
  after the same `pwd -P` check, so a target folder (for example
  `transactions/`) swapped for a link never gets a staging folder made or
  left in the link's target;
- every rename is GNU `mv -T`; `restore.sh` refuses to run on a system
  whose `mv` lacks `-T`;
- a file restored by `restore.sh` keeps the owner (uid:gid) of the file it
  replaces, or of its folder when it is new, so the containers' `PUID`/`PGID`
  can still read it (they also re-own their folders on start);
- text from `/api/setup/status` (blocking reasons, reason codes, status) is
  logged with control characters escaped (`\u000a` etc.), so it cannot
  forge log lines.

Someone who can rename entries in the target folder itself can still
replace files there after the restore; the tools only guarantee that they
never write through such a change.

**Backups are not signed.** `MANIFEST.txt` in a `scripts/backup.sh` archive
(and `state-manifest.txt` in a rollout backup) lists sha256 checksums that
detect damage, but nothing authenticates them: anyone who can write the
backup can change a file and its checksum together. The manifest proves
integrity, not authenticity, and the backup location is therefore a trust
root. Both tools refuse a backup without a manifest unless
`--allow-legacy-backup` is given (see Rollback). Keep backup folders owned by root, not writable by
the containers or their `PUID`/`PGID` user, and never mounted into a
container.

## Backup retention (opt-in)

Rollout backups are never deleted automatically. To delete this script's own
backup directories older than a number of days:

```bash
STACK_DIR=/path/to/docker-stack /bin/bash deploy_truenas_web_manager.sh --prune-backups-older-than 90 --dry-run   # list only
STACK_DIR=/path/to/docker-stack /bin/bash deploy_truenas_web_manager.sh --prune-backups-older-than 90
```

Only directories named exactly `web-manager-rollout-YYYYMMDD-HHMMSS` under
`BACKUP_ROOT` are candidates, and their age comes from the timestamp in the
name. The newest backup is always kept, and a backup that holds an archived
stale database (`stale-database/`) is never deleted by this command (review
and remove it by hand). These backups contain `.env.bak` and token copies, so
pruning old ones also limits how long old secrets stay on disk.

## Configuration knobs

`STACK_DIR` is required for every mode except `--help`. `VERSION` is required and validated only for `--dry-run` and the real rollout -- `--rollback` restores whatever image reference the backup itself recorded, so it never needs one. All other environment variables are optional:

```text
STACK_DIR              required (your deployment's stack directory), no default
VERSION                required for --dry-run/rollout only, no default (e.g. 1.0.0)
EXPECTED_REVISION       required for :edge; strongly recommended otherwise; when set, validates exact Git commit revision label
EXPECTED_IMAGE_DIGEST   :edge only: the QA-approved registry digest (sha256:<64 hex>); else read from EDGE_APPROVAL_FILE
EDGE_APPROVAL_FILE      :edge only: default $STACK_DIR/_backups/edge-qa-approved.txt ("<revision> <digest>" lines)
SERVICE                default beets-web-manager
ENGINE_SERVICE          default beets; only used when the Compose file has that service (two-container layout)
COMPOSE_FILE            auto-detected: tries a legacy `docker-compose.arrs.yml` name first (a combined-stack convention from one earlier deployment, not a Beets Web Manager requirement), then `docker-compose.yml`. Set this explicitly -- to whatever your own Compose file is actually named -- rather than relying on auto-detection.
MIN_ITEM_COUNT          default 10 -- raise to your real library size
STALE_DB_MAX_ITEMS      default 100000
HEALTH_TIMEOUT_SECONDS  default 120
ENDPOINT_BASE_URL       default http://127.0.0.1:8337
BACKUP_ROOT             default $STACK_DIR/_backups
RESTORE_STALE_DB        rollback only, default 0
```

The Compose image line may be the shipped `ghcr.io/iranman/beets-web-manager:latest`,
an exact `:<VERSION>`, or use the `BEETS_WEB_MANAGER_VERSION` variable (see
"Compose image line").

## Testing

```bash
/bin/bash -n scripts/deploy_truenas_web_manager.sh
python -m unittest tests.test_deploy_truenas_rollout -v
```

`tests/test_deploy_truenas_rollout.py` covers safety checks directly
(by sourcing the script's functions against real temp SQLite files) and
end-to-end dry-run/deploy/rollback flows against a fake `docker`/`docker compose`/`curl`
(`tests/deploy/fake_docker.py`, `tests/deploy/fake_curl.py`) driven by a JSON world-state file. No real Docker daemon or TrueNAS host is used. Passing these tests is necessary but not sufficient for production confidence -- validate against a disposable Compose environment of the same layout before touching the real stack.
