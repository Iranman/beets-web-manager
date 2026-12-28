# Beets Web Manager

Beets Web Manager is a self-hosted web application for managing a Beets music library, import review, playlist repair, acquisition queues, cleanup jobs, metadata verification, and media-server synchronization from one operator-focused interface.

The app is designed for local or self-hosted deployments where the music library, download staging folders, Beets database, Plex, downloader services, MusicBrainz, AcoustID, and optional AI providers are controlled by the administrator.

This project exists because the Beets web plugin didn't cover enough on its own: a full UI, import review, playlist repair, acquisition queues, cleanup jobs, and metadata verification on top of Beets. Issues and improvement suggestions are welcome.

## Features

- Beets runs inside Web Manager: one container, Beets 2.14.1 as a pinned library, your existing `config.yaml`, `musiclibrary.blb` and music folder, and a startup self-test that names what is wrong ([ADR 0006](docs/adr/0006-embedded-beets.md)). There is no separate Beets container.
- React and Next.js static frontend served by the backend.
- Import review queue with evidence-driven accept, reject, and cleanup actions.
- Playlist ingestion from files, URLs, pasted tracks, and saved playlist manifests.
- Missing-track acquisition through SLSKD/Soulseek and configured direct-source helpers.
- MusicBrainz release, release-group, recording, and tracklist matching.
- AcoustID fingerprint checks for track verification and destructive cleanup safeguards.
- AI-assisted metadata suggestions with deterministic validation before mutation.
- Background job system with logs, retry state, cancellation, and cleanup workflows.
- Library cleanup for duplicates, artist folders, album folders, placeholders, and missing metadata.
- Plex synchronization for playlists and library refresh workflows.
- Security hardening around authentication, CSRF, secret redaction, outbound URL validation, and Docker deployment defaults.

## Screenshots

See [SCREENSHOTS.md](SCREENSHOTS.md) for a tour of the app (Library, Workbench with its Library Changes and Missing IDs tabs, Playlists, Jobs & Cleanup, Submissions, Settings).

## Installation & Deployment

> [!IMPORTANT]
> **Beets runs inside Web Manager.** One container holds the web app and Beets itself (a pinned Beets 2.14.1). It uses the same Beets `config.yaml`, `musiclibrary.blb` and music folder a Beets container would. You do **not** need to install Python, Beets, `pip`, or `uv` on your host machine.
>
> Coming from the old two-container setup (a separate `beets` container)? Follow [Upgrading from two containers](docs/INSTALLATION.md#upgrading-from-two-containers): back up, then stop and remove the `beets` service.

### Quick Start

#### 1. Create a project directory with a Beets config
```bash
mkdir beets-stack && cd beets-stack
mkdir beets web-manager
curl -fsSL -o beets/config.yaml https://raw.githubusercontent.com/Iranman/beets-web-manager/main/config.yaml.example
```

Already have a Beets `/config` folder (with `config.yaml` and `musiclibrary.blb`)? Use that folder instead of `./beets`. Without a `config.yaml`, Beets starts with its defaults (library `/config/musiclibrary.blb`, music `/music`) and reports `config_missing`.

#### 2. Create `docker-compose.yml`
```yaml
services:
  beets-web-manager:
    image: ghcr.io/iranman/beets-web-manager:latest
    container_name: beets-web-manager
    restart: unless-stopped
    ports:
      - "8337:8337"
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Etc/UTC
      - MUSIC_ROOT=/music
      - DOWNLOADS_ROOT=/downloads
      - BEETS_CONFIG=/config/config.yaml
    volumes:
      - ./beets:/config
      - /path/to/music:/music
      - /path/to/downloads:/downloads
      - ./web-manager:/web-manager-data
    healthcheck:
      # Unhealthy while Beets' self-test fails (beets.ok false).
      test: ["CMD", "python", "-c", "import json, sys, urllib.request; d = json.load(urllib.request.urlopen('http://127.0.0.1:8337/api/health', timeout=5)); sys.exit(0 if d.get('beets', {}).get('ok') else 1)"]
      interval: 10s
      timeout: 5s
      retries: 5
      start_period: 30s
```

`/music` is mounted read-write: Beets moves, tags and imports files from inside this container. The repository's [`docker-compose.yml`](docker-compose.yml) is the full, commented file with every optional integration variable and the container hardening.

*(Adjust `/path/to/music` and `/path/to/downloads` to match your media storage folders).*

#### 3. Start it
```bash
docker compose up -d
```

#### 4. Check Beets and open Beets Web Manager
```bash
curl -s http://127.0.0.1:8337/api/health
```

`"beets": {"engine": "embedded", "ok": true, ...}` means Beets started. If `ok` is false, `codes` names the problem; [Troubleshooting](docs/TROUBLESHOOTING.md#embedded-beets-self-test-codes) has the fix for each code. A new, empty library reports `library_created`, which is expected on a fresh install.

Open **`http://<server-ip>:8337`** in your browser. On your first visit, you will be guided through a simple setup wizard to create your administrator username and password.

---

### Running Beets CLI Commands

`beet` runs inside the Web Manager container. Run it as the app's user, and keep to read-only commands; library changes go through the Web Manager UI so they get a preview, an audit entry and a rollback:

```bash
docker compose exec -u 1000:1000 beets-web-manager beet version
docker compose exec -u 1000:1000 beets-web-manager beet ls artist:311
```

---

### Beets on another server
Web Manager no longer talks to a Beets instance over the network. Mount that server's Beets `/config` and music folders into the Web Manager container instead, and stop the Beets there: two programs must never write one library.

Not every other writer is detected: only a server at `BEETS_WEB_URL` (default `http://beets:8337`), a library-changing `beet` command inside the Web Manager container, and a second Web Manager. Stop any other Beets container, host `beet` CLI or cron import yourself ([details](docs/TROUBLESHOOTING.md#other-programs-writing-the-library)).

### Development Installation (Source Builds)
To build the image from local source code:
```bash
docker compose -f docker-compose.dev.yml up -d --build
```

For backend tests:

```bash
python -m unittest discover -s tests -p "test_*.py"
```

For frontend development:

```bash
cd frontend
npm ci
npm run typecheck
npm run lint
npm run build
```

## Configuration

Most runtime configuration comes from environment variables and `/config/config.yaml` inside the container. Secrets can be provided through `.env`, Docker Compose environment variables, or configured directly in the web UI.

The Web Manager container mounts `/config` (Beets `config.yaml` and `musiclibrary.blb`), `/music` (read-write), `/downloads`, and `/web-manager-data` (Web Manager's own state). Web Manager changes `config.yaml` only when you ask it to (the Config page or the opt-in plugin edit), with a backup.

## Environment Variables

Key variables include:

- `PUID` / `PGID`: user and group IDs for file permissions (defaults to `1000`).
- `TZ`: time zone (defaults to `Etc/UTC`).
- `WEBCONTROL_PORT`: web UI port (defaults to `8337`).
- `BEETS_WEB_PASSWORD` / `BEETS_WEB_USERNAME`: administrator credentials for browser access (created via the browser setup wizard on first visit).
- `OPENAI_API_KEY` or compatible provider key: **optional** AI metadata features — see [How AI Matching Works](#how-ai-matching-works).
- `PLEX_URL` and `PLEX_TOKEN`: Plex sync and refresh integration (optional).
- `LIDARR_URL` and `LIDARR_API_KEY`: wanted-music and Arr integration (optional).
- `ACOUSTID_API_KEY` / `ACOUSTID_KEY`: your own AcoustID application key (https://acoustid.org/new-application). Required for fingerprint lookups; without it AcoustID is reported as not configured and fingerprint evidence is unavailable.
- `SLSKD_SLSK_USERNAME` and `SLSKD_SLSK_PASSWORD`: Soulseek client credentials (optional, required only for SLSKD-based acquisition).

### Required vs. optional integrations

| Integration | Requirement | Notes |
| ----------- | ----------- | ----- |
| Beets | Built-in | Core music library engine; runs inside the Web Manager container |
| MusicBrainz | Built-in | Public metadata API used for release and recording matching |
| AcoustID | Recommended (needs your own application key) | Audio fingerprint matching and safety verification |
| Plex | Optional | Media server sync and playlist synchronization |
| SLSKD | Optional | Missing-track acquisition via Soulseek |
| AI (OpenAI / OpenRouter) | Optional | Enhancement for candidate metadata ranking |

## Authentication

The app provides separate authentication for human browser operators and API/script clients.

### 1. Web Browser Login
On your first visit to `http://<server-ip>:8337`, the setup wizard will guide you to choose your administrator username and password.

### 2. API / Scripts (`BEETS_WEB_AUTH_TOKEN`)
For automated scripts or API clients, use `Authorization: Bearer <token>`. An API token is generated on first start from the operating system's secure random source and saved to `/web-manager-data/.auth_token` (mode `0600`). You never have to invent `BEETS_WEB_AUTH_TOKEN` yourself. Copy it from **Settings → Security**, or read the file as the app user: `docker exec -u <PUID>:<PGID> beets-web-manager cat /web-manager-data/.auth_token`.

### Password and Token Requirements

The server enforces these rules. There are no others:

| | Browser password | API token (`BEETS_WEB_AUTH_TOKEN`) |
|---|---|---|
| Minimum length | 16 characters (`BEETS_WEB_PASSWORD_MIN_LENGTH`, 12–256) | 32 characters (`BEETS_WEB_AUTH_MIN_LENGTH`, 24–256) |
| Upper case, digits, symbols | Allowed, not required. A long passphrase of plain words is fine. | Allowed, not required |
| Refused | Any `?` or `${`; placeholder words such as `password`, `changeme`, `admin`, `example`, `placeholder` | Same |
| Stored as | A one-way scrypt hash, never plaintext | Plaintext in a `0600` file (it must stay usable) |

Both are optional in Compose. Leave them blank, choose the password in the setup wizard, and use the generated token. A password or token set in the stack `.env` wins over the Settings page at every start. A token there that breaks the rules is replaced by a generated one. Change the password in **Settings → Account**, which signs out every other session. See [Credential requirements](docs/CONFIGURATION.md#credential-requirements) for the full rules, how to generate values without printing them, rotation, and common errors.

Do not expose port 8337 to the internet; use a VPN or an HTTPS reverse proxy. Set `BEETS_WEB_AUTH_DISABLED=1` only for isolated local development with no network exposure.

## How Imports Work

Downloaded or staged files enter an import-review flow. The backend compares filenames, tags, MusicBrainz release evidence, track counts, durations, and fingerprints where available before importing into Beets. Failed or ambiguous imports remain visible for review instead of being silently deleted.

## How AI Matching Works

AI can suggest metadata or cleanup candidates, but model output is treated as untrusted. Application code validates structured output, checks identifiers and paths, and requires deterministic evidence before destructive actions.

**AI is an enhancement, not a requirement.** MusicBrainz search and AcoustID fingerprinting always run first and are what actually identify a release or recording; the AI call, when configured, only ranks/adjudicates between the candidates that search and fingerprinting already found. If the configured AI provider is unreachable or rejects the request for any reason — no API key, an invalid key, an HTTP 401/403, a timeout, a rate limit, an unavailable provider, or an invalid model — the app does not stop or fail the import. It logs the reason, marks that suggestion as `ai_available: false` with a human-readable `ai_unavailable_reason`, and falls back to the top-ranked MusicBrainz/AcoustID candidate with a downgraded confidence tier and a reason string of the form:

> Matched using MusicBrainz and AcoustID (AI unavailable: the AI provider rejected the API key (invalid or unauthorized)).

Import Review and the Library repair flows surface this exactly like any other match — nothing is silently skipped, and nothing requires a working AI key to complete. Batch import (Import All) never calls AI at all.

**Running without AI.** Leave `OPENAI_API_KEY`, `OPENROUTER_API_KEY` and `AI_API_KEY` blank. Don't enter a placeholder key: it only makes every AI request fail with HTTP 401 (which is then ignored, so matching still works, just with a wasted request).

## How AcoustID Is Used

AcoustID fingerprints are used as evidence for track identity, duplicate review, replacement safety, and MusicBrainz recording checks. Fingerprinting is part of the safety model for track verification and destructive cleanup workflows.

## How MusicBrainz Is Used

MusicBrainz release, release-group, recording, medium, and tracklist data are used to validate album editions, missing tracks, replacement candidates, folder placement, and metadata corrections.

## Playlist Support

Saved playlist manifests track desired entries, removed/excluded tombstones, staged files, import status, Plex sync status, and retry state. Playlist deletion removes playlist artifacts, not Beets library audio.

## Library Cleanup

Cleanup jobs cover duplicates, folder placeholders, artist-folder MBID stamping, album-track repair, missing metadata, and controlled replacement workflows. Destructive operations must remain constrained to approved library or staging roots.

## Jobs System

Long-running operations are represented as jobs with status, logs, cancellation, and bounded retry behavior. The Jobs page is the operator surface for acquisition, import, cleanup, playlist, and maintenance work.

## Technology Stack

- Python and Flask backend
- Beets (pinned) running inside the Web Manager process; library changes go through the webmanager plugin's preview/apply/audit workflow
- React, Next.js static export, TypeScript
- Tailwind CSS, MUI, Headless UI, TanStack Query
- Docker Compose deployment
- MusicBrainz, AcoustID, Plex, SLSKD, yt-dlp-compatible helper tooling

## Roadmap

- Expand destructive-workflow race-condition tests.
- Improve SBOM and container scan publishing in CI.
- Add public screenshots and deployment diagrams.
- Continue narrowing service credentials and mounts for multi-service stacks.
- Improve release automation and signed provenance.

## Network Access

By default, `docker-compose.yml` publishes port `8337` on all interfaces (`0.0.0.0:8337`). You can access Beets Web Manager from any browser on your network at:

```text
http://<server-ip>:8337
```

To restrict access to the local machine only, set `WEBCONTROL_PORT=127.0.0.1:8337` or adjust the ports mapping in `docker-compose.yml`.

## Troubleshooting

**`pull access denied for beets-web-manager`**
Compose is attempting to use a local-only image name instead of the published registry image. Make sure your Compose file uses `image: ghcr.io/iranman/beets-web-manager:latest` or run `docker compose -f docker-compose.dev.yml up -d --build` for local source builds.

**`failed to read dockerfile`**
A development Compose file or `build: .` block is being run outside the repository root directory. Production Compose files use published images and do not require a local Dockerfile. See [docs/EXAMPLES.md](docs/EXAMPLES.md) for existing stack snippets.

**`/api/health` shows `"beets": {"ok": false, "codes": [...]}`**
Beets failed a startup check. Each code and its fix is in [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md#embedded-beets-self-test-codes). While a check fails, reads keep working but library changes are refused with the reason.

**`separate_beets_running` or `beet_command_running`**
Another program is writing the same library: the old `beets` container, or a `beet` command run by hand. Library changes are refused until it stops. Remove the old service ([Upgrading from two containers](docs/INSTALLATION.md#upgrading-from-two-containers)).

**The app returns 503 "Authentication is required" and I can't reach the UI at all.**
This means neither `BEETS_WEB_AUTH_TOKEN` nor `BEETS_WEB_PASSWORD` resolved to a usable value when the process started. On a fresh install, read the auto-generated API token from the file it was persisted to (it is never printed to logs). Run the command as the app user: `docker exec -u <PUID>:<PGID> <container> cat /web-manager-data/.auth_token`. A plain `docker exec` runs as root, and the shipped Compose files drop the capabilities root needs to read that folder, so it fails with `Permission denied`. The provided Compose files persist that generated token to `/web-manager-data/.auth_token` (via `BEETS_WEB_AUTH_TOKEN_FILE`) so it survives a restart — make sure the mounted `./web-manager` host directory (mounted at `/web-manager-data`) is writable, or startup will fail closed rather than run with an unrecoverable, unpersisted token.

**"AI authentication failed" / no OpenAI key configured — will my imports still work?**
Yes. AI is optional everywhere it's used for matching. A missing/invalid AI key, an HTTP 401/403 from the provider, a timeout, or a rate limit never stops MusicBrainz or AcoustID matching — those run unconditionally and are what actually identify releases and recordings.

**I set `BEETS_WEB_PASSWORD` but saving it was rejected.**
Passwords must be at least 16 characters by default (`BEETS_WEB_PASSWORD_MIN_LENGTH`), must not contain `?` or `${`, and must not be placeholders such as `changeme`. Long passphrases are supported; uppercase letters, numbers, and symbols are allowed but not mandatory. A password set in the stack `.env` wins at every start, so change it there and recreate the container; a change made in the app is undone at the next restart. See [Common authentication errors](docs/CONFIGURATION.md#common-authentication-errors).

**Where do I check whether MusicBrainz, AcoustID, AI, and Plex are actually reachable right now?**
`GET /api/setup/status` asks Beets' `webmanager` plugin for readiness. Use `POST /api/setup/test/{ai,musicbrainz,acoustid,plex}` or the System page connection tests for live provider connectivity, and `GET /api/plex/status` for the Plex library. A failed test returns a `reason`: `outbound_not_allowlisted` means Web Manager's outbound network policy refused the address (the message names the `host:port` to set or allow), while `unreachable`, `timeout` and `auth_failed` are real network or credential problems. See [Troubleshooting](docs/TROUBLESHOOTING.md) sections 15 and 16.

## Demo Mode

Try the app without your own music library or paid AI credentials:

```bash
python scripts/seed_demo_library.py
```

Generates a few short, self-synthesized sine-wave WAV files (not copies of any real recording — zero copyright concern) tagged as "Demo Artist / Beets Web Manager Demo Album" under your music path. Set `DEMO_MODE=1` in `.env` so `/api/setup/status` flags it clearly as demo data. Fully removable: delete the generated folder and unset `DEMO_MODE`.

## Backups

`scripts/backup.sh` and `scripts/restore.sh` are plain bash scripts you run on the Docker host. Copy them into your stack directory (the one with `docker-compose.yml`), or run them from a clone of this repository and pass the folders explicitly.

```bash
# From the stack directory: backs up ./beets and ./web-manager into ./backups/
./backup.sh

# Or name the folders (the host folders mounted at /config and /web-manager-data)
./backup.sh --beets-config /srv/stack/beets --web-manager-data /srv/stack/web-manager --out /srv/backups
```

A backup holds:

- the Beets library database (`musiclibrary.blb`), copied with SQLite's online backup API so it is consistent while Beets runs. This needs the `sqlite3` command or `python3` on the host. Without either, stop Web Manager first (`docker compose stop`) and pass `--beets-stopped`.
- Beets `config.yaml` (and `beetsplug/`, if you keep your own plugins there);
- Web Manager's whole state folder (`/web-manager-data`): settings, login, API token, session key and the transaction audit trail. It is copied file by file while Web Manager runs: its own SQLite databases through the online backup API, every other file so that a record rewritten during the copy is never torn. Lock files, writers' `*.tmp` files and symbolic links are left out (links are counted in the output; `restore.sh` refuses archives holding links). Copying it while Web Manager runs needs `python3` on the host; without it, stop Web Manager and pass `--beets-stopped`;
- the two trash folders of the metadata cache (`album-art-rebuild-trash/`, `album-folder-cleanup-trash/` under `/config/.cache/metadata`, or `--metadata-cache <host folder>` if you moved `METADATA_CACHE_DIR`). They hold real artwork and files that art rebuilds and folder cleanups moved aside. The rest of the metadata cache can be downloaded again and is not backed up.

Every backup checks itself before it counts: it extracts the finished archive into a private temporary folder, checks every file against `MANIFEST.txt`, compares the restored file lists with what was copied, and runs `PRAGMA integrity_check` on every restored database (printing the album and item counts of the Beets library). Any failure exits non-zero and removes the archive; the temporary folder is removed either way. The output has counts, `ok`/`FAILED` lines, names of missing files and `sha256:`-labelled digests of the archive, the database copy and `backup.sh` itself, never file contents.

It does **not** include your music files; back those up with your storage's snapshot tooling. The archive contains secrets and is written with mode 600.

To restore, stop the container, restore, and start them again. Files the restore replaces are moved to `.pre-restore-<timestamp>/` in the same folder, never deleted:

```bash
docker compose stop
./restore.sh backups/beets-backup-<timestamp>.tar.gz      # add --beets-config/--web-manager-data if not ./beets and ./web-manager
docker compose up -d
```

## Manual Beets CLI

`beet` runs inside the Web Manager container (see [Running Beets CLI Commands](#running-beets-cli-commands)). Read-only commands are always safe. Do library changes (`beet import`, `move`, `write`, ...) through the Web Manager UI/API, which runs them through its preview/apply/audit workflow; while a mutating `beet` command runs, Web Manager reports `beet_command_running` and refuses its own library changes.

## Upgrades

A Web Manager release that moves the pinned **Beets version** says so in its Upgrade Notes; follow the extra backup/verification steps in `docs/BEETS_ENGINE_MIGRATION.md` for it — newer Beets releases can perform an automatic, one-time, non-reversible database schema migration on first open.

Read the release's **Upgrade Notes** in [`CHANGELOG.md`](CHANGELOG.md) or on the GitHub release page first.

```bash
# 1. Back up the library database, Beets config and Web Manager state
./backup.sh

# 2. Pull the new image
docker compose pull

# 3. Re-create the stack
docker compose up -d

# 4. Verify
curl -s http://127.0.0.1:8337/api/health        # "beets": {"ok": true, ...}
curl -s http://127.0.0.1:8337/health/live      # reports the running Web Manager version
curl -s http://127.0.0.1:8337/health/ready
curl -s http://127.0.0.1:8337/api/setup/status  # "blocking_reasons" should be empty
```

### Rollback

Put the previous version back in the `image:` line of `beets-web-manager` (for example `ghcr.io/iranman/beets-web-manager:0.8.1` instead of `:latest`), restore the backup you made before upgrading, and start again:

```bash
docker compose stop
./restore.sh backups/beets-backup-<timestamp>.tar.gz
docker compose up -d --force-recreate
curl -s http://127.0.0.1:8337/health/live   # confirm the version
```

## Support Beets Web Manager

If this project helps your library, please consider supporting its future.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/K5G823CQ0S)

- ⭐ Leave a star on this project: One shines alone; together, they make it visible and keep it alive.
- Donate to support future development, AI licenses, homelab infrastructure, and ongoing maintenance.

Sponsor links are configured through GitHub's Sponsor button when available.

## Documentation

- [`docs/INSTALLATION.md`](docs/INSTALLATION.md) — detailed installation and deployment.
- [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) — configuration variables and integrations.
- [`docs/EXAMPLES.md`](docs/EXAMPLES.md) — embedding into an existing Compose stack.
- [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md) — common problems and fixes.
- [`docs/PERFORMANCE.md`](docs/PERFORMANCE.md) — measured speed and memory on 5k to 50k-track libraries, and how to reproduce.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — current system shape and non-negotiable product rules.
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — developer setup, validation commands, and engineering constraints.
- [`docs/TECHNICAL_DEBT.md`](docs/TECHNICAL_DEBT.md) — known open architecture work.
- [`SECURITY.md`](SECURITY.md) — supported versions and how to report a vulnerability.

## Contributing

See `CONTRIBUTING.md`. Commit messages should use concise conventional prefixes such as `feat:`, `fix:`, `docs:`, `test:`, `build:`, `ci:`, and `chore:`.

## License

MIT. See `LICENSE`.
