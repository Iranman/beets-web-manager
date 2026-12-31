# Configuration

Configuration is split between environment variables for Beets Web Manager, and `/config/config.yaml` for Beets itself, which runs inside Web Manager ([ADR 0006](adr/0006-embedded-beets.md)).

## Configuration ownership and precedence

Every setting in this app belongs to exactly one of four owners, each with its own lifecycle:

| Owner | Examples | Lifecycle | Where it lives |
|---|---|---|---|
| **Deployment (Docker/host)** | published port, bind address, UID/GID, bind mounts, service names | requires `docker compose up -d` / container recreation to change | Compose file `environment:`/`ports:`, host filesystem |
| **Web-manager application settings** | selected AI model, non-secret wizard choices | applied immediately, survives restart, does not require recreation | `/web-manager-data/app_settings.json` (`GET`/`POST /api/setup/settings`) |
| **Web-manager secrets** | administrator password hash, Flask/session secret, AI/Plex/AcoustID credentials | applied immediately to the running process; some (session secret) require a restart to rotate | dedicated files under `/web-manager-data/` (see below), never mixed into `app_settings.json` |
| **Beets configuration** | enabled plugins, plugin settings, importer behavior | owned and read directly by the Beets engine | `/config/config.yaml` in the `beets` container |

Precedence for any given web-manager value, highest first:

1. **Explicit Docker environment variable** (set in the Compose file or host environment). This is what an operator controls at deploy time and it wins over saved state under the same name. The exception is a deprecated name: a Docker `BEETS_WEB_TOKEN` loses to a saved `BEETS_WEB_AUTH_TOKEN`, because saved settings load into the canonical name and the canonical name wins over its [deprecated aliases](#deprecated-variable-names). Set the canonical name in Docker to be sure it wins.
2. **Persistent web-manager state** written by the app itself (`/web-manager-data/.env`, `.browser_password`, `.browser_username`, `app_settings.json`). This is what changes when you use the Settings/System UI.
3. **Built-in application default.**

Concretely: `_first_config_secret()`/`_security_auth_password()` and friends in `backend/auth_service.py` always check `os.environ` first. `/web-manager-data/.env` (see below) only ever *fills in* a variable that is still blank in the process environment -- it can never override a non-blank Docker-supplied value. This means a value pinned by an operator in `docker-compose.yml` cannot be silently overridden by a Settings-page save, and the System page reports each variable's `source` (`process` = Docker env, `file` = `.env`, `example` = default) so "why is this value X?" always has a concrete answer.

## I want to change X — where do I do it?

The precedence above is the full model; this table is the short answer for the common cases. "Applies" is how a change takes effect: **live** (running process picks it up), **restart** (restart Web Manager), **deploy** (edit Compose/`.env` and `docker compose up -d` to recreate the container). The System page shows the same label on each field.

| I want to change… | Do this | Applies |
|---|---|---|
| **Administrator password** | Set it in the first-run wizard on first visit. Later, change it in **Settings → Account**, which asks for the current password and signs out every other session. The environment editor does not accept `BEETS_WEB_PASSWORD` (#977). It is stored only as a hash in `/web-manager-data/.browser_password`, never in plaintext and never returned by any API. Rules: [Credential requirements](#credential-requirements). | live |
| **Administrator password — locked out / reset** | Set `BEETS_WEB_PASSWORD` in the stack `.env` (single-quoted) and recreate the container. That value now wins over the stored hash; it is not hashed or written to disk. Sign in with it, then set a new password in **Settings → Account** (the current password is the `.env` value), which stores the new hash. Finally blank `BEETS_WEB_PASSWORD` in the stack `.env` and recreate again; while it is set it wins at every start. Do not log or echo the value. See [Rotating credentials](#rotating-credentials). | deploy |
| **Administrator username** | **System → Settings** (`BEETS_WEB_USERNAME`), or set it in the Compose environment. Default `admin`. | live |
| **AcoustID application key** | **System → Settings** (`ACOUSTID_API_KEY`), or set it in the stack `.env`. If you set it in Compose, recreate the container. Register a free key at <https://acoustid.org/new-application>. | live |
| **Other provider keys / URLs** (AI, Plex, Lidarr, slskd, Discogs, qBittorrent, Spotify, ListenBrainz) | **System → Settings**, or the stack `.env`. These are application settings/secrets (see the tables under [Optional integrations](#optional-integrations)). A value pinned in the Compose environment wins; the field still looks editable, but the Settings page refuses to save it. | live (a few need restart — the field says which) |
| **Published web port** | Change the host side of `WEBCONTROL_PORT` in `ports:` (`"<host>:8337"`). The app always listens on `8337` inside the container. | deploy |
| **Host folders for music / downloads / Beets config / app data** | Change the **left** side of the matching volume (or its `*_PATH` variable: `MUSIC_PATH`, `DOWNLOADS_PATH`, `BEETS_CONFIG_PATH`, `WEB_MANAGER_DATA_PATH`). The right side is the container path and stays as is. | deploy |
| **Container-side paths** (`MUSIC_ROOT`, `DOWNLOADS_ROOT`, `BEETS_CONFIG`) | Change them in the Compose `environment:` block **together with** the matching volume target. `MUSIC_ROOT` must equal Beets' `directory:`. | deploy |
| **Enabled Beets plugins / importer behavior** | Edit `/config/config.yaml` (the Beets config), or the allowed subset via **System → Settings**' config editor, then restart Web Manager so Beets re-reads it. | restart |
| **Operator-only / security settings** (`BEETS_OUTBOUND_ALLOWLIST`, auth rate limits, quarantine dirs, yt-dlp runtimes, …) | Compose `environment:` only, then recreate. The System page shows them read-only and the Settings API refuses to save them (see [Operator-only settings](#operator-only-settings-compose-environment-only)). | deploy |

## Web-manager secrets: what's stored where

| File | Contents | Format |
|---|---|---|
| `/web-manager-data/.browser_password` | Administrator password | Werkzeug hash (`scrypt:...`) only, **never plaintext**. Mode `0600`. |
| `/web-manager-data/.browser_username` | Administrator username | Plaintext (not a secret). |
| `/web-manager-data/.browser_setup_state` | `fresh` / `claimed` / `legacy_established` | Canonical source of truth for whether first-run setup has been claimed. |
| `/web-manager-data/.setup_complete` | Presence = setup wizard finished | Empty marker file, created with `O_CREAT|O_EXCL` so only one completion request can ever win, even under concurrent requests. |
| `/web-manager-data/.auth_token` | Auto-generated `BEETS_WEB_AUTH_TOKEN` (only if the operator never set one) | Plaintext token, mode `0600` -- this is a bearer token, not a password, so it must remain reversible. |
| `/web-manager-data/.flask_secret_key` | Flask session-signing secret | Generated once, mode `0600`, never rotated automatically (rotating it invalidates all sessions). |
| `/web-manager-data/.env` | Runtime configuration this app itself has written (AI/Plex/AcoustID keys, etc.) | Plaintext, mode `0600`. `BEETS_WEB_PASSWORD` never goes in this file: `POST /api/setup/env` refuses it (and `BEETS_WEB_PASSWORD_FILE`) with HTTP 400, and only the password's hash goes to `.browser_password`. `BEETS_WEB_AUTH_TOKEN` is written here only by **Regenerate API token**; `POST /api/setup/env` refuses to set or clear it with HTTP 400 (`auth_token_managed`). |

A password hash is not a reusable API secret and is never returned by any API response. A saved API key/token is shown to the browser as `Configured` (masked), never as its literal value, except immediately after `POST /api/setup/auth-token/regenerate`, which returns the newly generated token's plaintext exactly once (by definition -- that is the only way to hand a freshly generated bearer token to its owner) and is never repeated in any later response.

### `/web-manager-data/.env` is not the Compose `.env`

Despite the filename, this file has nothing to do with `docker compose --env-file` or a `.env` sitting next to `docker-compose.yml`. It is application-owned runtime state, loaded by the web-manager process itself, that:

- only supplies a value when the process's actual environment variable is blank (see precedence above);
- is what `POST /api/setup/env` (the System page's environment editor) writes to (`GET /api/setup/env` shows every `*_URL` setting without `user:pass@`; saving that redacted URL back keeps the stored value, so re-saving the same plain URL does not remove credentials from a setting such as `PLEX_URL`: clear the field and save, then enter the URL again, or change the URL; `BEETS_WEB_URL` is the exception, where saving the plain URL replaces the stored one);
- takes effect for the *currently running* web-manager process without a container recreation;
- never affects the separate `beets` engine container;
- cannot override a non-blank Docker-supplied environment value, by design.

If this ambiguity trips you up, that's expected -- treat "Deployment setting" (Compose/host, needs recreation) and "Web Manager setting" (`.env`, applies live) as the two questions to ask before changing a value, and prefer the System page's UI, which labels each field with which one it is.

## Credential requirements

Web Manager has three credentials. None of them is needed in Compose for a normal install.

| Credential | Variable | Required? | Who uses it |
|---|---|---|---|
| Administrator password | `BEETS_WEB_PASSWORD` (or `BEETS_WEB_PASSWORD_FILE`) | Optional. Leave blank and choose it in the first-run wizard. | People signing in from a browser, and HTTP Basic auth. |
| API token | `BEETS_WEB_AUTH_TOKEN` | Optional. Generated on first start when unset or unusable. | Scripts and API clients: `Authorization: Bearer <token>`. It is not the browser password. |
| Session-signing key | `BEETS_WEB_SECRET_KEY` (or `BEETS_WEB_SECRET_KEY_FILE`) | Optional. Generated on first start when unset. | Signs browser session cookies. Nobody types it. |
| Username | `BEETS_WEB_USERNAME` | Optional, default `admin`. | Browser sign-in. Not a secret. |

**Which of these the stack `.env` can set.** Compose passes into the container only the variables listed under the service's `environment:`; the shipped Compose files have no `env_file:`. From this section, they forward `BEETS_WEB_USERNAME`, `BEETS_WEB_PASSWORD`, `BEETS_WEB_AUTH_TOKEN`, `BEETS_WEB_AUTH_DISABLED` and `BEETS_TRUSTED_PROXIES`. To use any other variable here (`BEETS_WEB_SECRET_KEY`, `BEETS_WEB_SESSION_COOKIE_SECURE`, `BEETS_WEB_PASSWORD_FILE`, `BEETS_WEB_PASSWORD_MIN_LENGTH`, `BEETS_WEB_AUTH_MIN_LENGTH`, the sign-in limits), add it under the `beets-web-manager` service's `environment:` and recreate the container (`docker compose up -d beets-web-manager`). A line for it in the stack `.env` alone does nothing.

### Rules the server enforces

These are all the rules; there are no others. The browser checks only the length, so the server's error message is the authority.

| Rule | Password | API token |
|---|---|---|
| Minimum length | 16 characters (`BEETS_WEB_PASSWORD_MIN_LENGTH`, accepted range 12–256) | 32 characters (`BEETS_WEB_AUTH_MIN_LENGTH`, accepted range 24–256) |
| Character classes | None required. Upper case, digits and symbols are allowed but optional, so a long passphrase of plain words is fine. | None required. |
| Leading/trailing spaces | Stripped before checking | Stripped before checking |
| Refused characters | `?` anywhere, and `${` (both are signs of an unfilled template) | Same |
| Refused values | After lower-casing and removing everything except `a-z0-9`: exactly one of `admin`, `password`, `password1`, `changeme`, `changeit`, `secret`, `token`, `default`, `example`, `letmein`, `beets`, `beetsweb`, `setinenv`, `setastrongownertoken`; or containing `changeme`, `placeholder`, `example` or `setinenv`; or containing `password` twice | Same, except the `password`-twice rule |
| Pre-hashed value | `BEETS_WEB_PASSWORD` may hold a Werkzeug hash (`scrypt:…` or `pbkdf2:…`) of at least 32 characters instead of the plaintext | Not applicable |

The two minimum lengths are set under the service's `environment:` (see above). The Settings page does not list them. The password minimum applies at once, and the token minimum is read at start.

The username may be up to 64 characters with no control characters or line breaks.

What happens when a value breaks the rules:

- **Password typed in the wizard or Settings → Account**: refused with `Password does not meet requirements: …`, naming what is missing.
- **Password set in the stack `.env`**: it still takes precedence over the stored password, but no password sign-in works until you fix or blank it (the API token keeps working).
- **API token set in the stack `.env`**: replaced. Startup uses the token in `/web-manager-data/.auth_token`, or generates a new one there, and your too-short value stops working. Check the container log for `No usable BEETS_WEB_AUTH_TOKEN`.

### How credentials are generated and stored

| Credential | Generated with | Stored in | Mode |
|---|---|---|---|
| Password | You choose it | `/web-manager-data/.browser_password`, as a Werkzeug scrypt hash only | `0600` |
| API token | `secrets.token_urlsafe(32)` (256 bits from the OS random source), 43 characters | `/web-manager-data/.auth_token`, plaintext (a bearer token must stay usable) | `0600` |
| Session key | `secrets.token_hex(32)` (256 bits), 64 characters | `/web-manager-data/.flask_secret_key` | `0600` |

`/web-manager-data` itself is kept at mode `0700`, owned by `PUID:PGID`. The token and session key are never printed to the log. Every write of these files uses mode `0600`. When startup reuses an existing `.auth_token` (no usable token in the environment), it also resets that file's mode to `0600` if it has drifted.

Which value wins, highest first:

- **Password**: `BEETS_WEB_PASSWORD` in the container environment (the stack `.env`), then `BEETS_WEB_PASSWORD_FILE`, then the stored hash from the wizard or Settings → Account.
- **API token**: `BEETS_WEB_AUTH_TOKEN` in the container environment, then the one **Regenerate** saved in `/web-manager-data/.env`, then `/web-manager-data/.auth_token`. An unusable value is skipped, and if none is usable a new token is generated.
- **Session key**: `BEETS_WEB_SECRET_KEY` (only if added under `environment:`), then `BEETS_WEB_SECRET_KEY_FILE` or `/web-manager-data/.flask_secret_key` (a stored key shorter than 32 characters is replaced). An environment value is used as given, with no length check, so make it at least 32 random characters. Most installs leave it unset and use the generated file.
- **Username**: the name saved by the wizard or Settings → Account, then `BEETS_WEB_USERNAME`, then `admin`. A saved name therefore wins over the stack `.env`.

The Settings environment editor never changes either credential. Both fields are read-only there (`editable: false` in `GET /api/setup/env`), and `POST /api/setup/env` refuses them with HTTP 400. The password changes only in **Settings → Account**, the token only with **Regenerate API token**.

A password or token set in the stack `.env` wins over the Settings page at every start:

- **Regenerate API token** is refused while `BEETS_WEB_AUTH_TOKEN` is set there (`… is set in the Docker/Compose environment …`);
- **Settings → Account** accepts a password change, but it lasts only until the next restart, when the stack `.env` value applies again.

Change these values in the stack `.env` and recreate the container.

### Generating values

Prefer a password manager for the browser password. Usually you need no token of your own, because one is generated. If you want to choose it, this command writes it straight into the stack `.env`, so it never appears on screen or in shell history. Run it next to `docker-compose.yml`:

```bash
# API token (43 characters). The leading \n keeps it on its own line even if .env lacks a final newline.
printf "\nBEETS_WEB_AUTH_TOKEN='%s'\n" "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
chmod 600 .env
docker compose up -d beets-web-manager   # recreate so the container gets the new value
```

Remove any older `BEETS_WEB_AUTH_TOKEN=` line first. Single quotes matter: Compose interpolates `$` in unquoted or double-quoted `.env` values. The session-signing key needs no manual value: it is generated into `/web-manager-data/.flask_secret_key`.

To keep only a hash of the password in the stack `.env`, generate it inside the container. The password is read without being shown, and only the hash is printed:

```bash
docker exec -it -u <PUID>:<PGID> beets-web-manager python -c \
  "import getpass; from werkzeug.security import generate_password_hash as h; print(h(getpass.getpass()))"
```

Put the output in the stack `.env` single-quoted (`BEETS_WEB_PASSWORD='scrypt:…'`), because the hash contains `$`.

### Rotating credentials

- **Password**: **Settings → Account**. It asks for the current password, stores the new hash and signs out every other session. If the password is set in the stack `.env`, change it there and recreate the container instead. Lost it? See *Administrator password — locked out / reset* above.
- **API token**: **Settings → Security → Regenerate API token** (`POST /api/setup/auth-token/regenerate`). It asks for the current browser password; on an install with no browser password, the current bearer token is enough. The new token is shown once; update your scripts. The old one stops working at once. This is refused while `BEETS_WEB_AUTH_TOKEN` is set in the stack `.env`; change it there and recreate the container.
- **Session key**: delete the generated key as the app user and restart. A new key is generated, and every browser session is signed out:

  ```bash
  docker exec -u <PUID>:<PGID> beets-web-manager rm /web-manager-data/.flask_secret_key
  docker compose restart beets-web-manager
  ```

  If you added `BEETS_WEB_SECRET_KEY` under `environment:`, change it there and recreate the container instead. The key is never rotated automatically.

### Sign-in limits

Failed sign-ins are limited per client IP (default 30 per 60 seconds) and across all IPs (default 100 per 300 seconds); see `BEETS_AUTH_RATE_LIMIT` and related settings under [Operator-only settings](#operator-only-settings-compose-environment-only). Over a limit, every attempt gets HTTP 429 with `Retry-After`, even with the right password. There is no permanent lockout: the counters live in memory and clear when the window passes or the container restarts. LAN clients get no exemption from these limits.

### Common authentication errors

| Message | Cause | Fix |
|---|---|---|
| `Password does not meet requirements: needs at least 16 characters` (or `not a placeholder password`) | The new password breaks a rule above. | Choose a longer password. Remove `?`, `${` and template words such as `changeme`. |
| HTTP 401 `Authentication required` | Wrong or missing credentials, or the session was signed out by a password change. | Sign in again. For scripts, check the token (it may have been replaced, see above). |
| HTTP 401 `First-run setup in progress` | Setup is not finished and the request is not signed in. | Open the UI and complete the wizard. |
| HTTP 503 `Authentication is required. Set a strong BEETS_WEB_AUTH_TOKEN or BEETS_WEB_PASSWORD.` | No usable token and no usable password (for example, the saved token file was removed by hand and no password exists). | Restart the container: startup generates a token. Then read it as shown under *Recommended deployment*. |
| Container exits with `Startup refused: no BEETS_WEB_AUTH_TOKEN is configured, and a newly generated token could not be persisted …` | `/web-manager-data` is not writable by `PUID:PGID`. | Fix the ownership of the host folder mounted there, or set a valid `BEETS_WEB_AUTH_TOKEN`. |
| HTTP 403 `CSRF check failed` | A browser-style request came from another origin or lacked `X-Beets-CSRF: 1`. | Scripts should send `Authorization: Bearer <token>`. Behind a reverse proxy, keep the `Host` header. |
| HTTP 429 `Rate limit exceeded; retry later` | Too many failed sign-ins. | Wait for the `Retry-After` seconds. |
| `… is set in the Docker/Compose environment …` (Settings environment editor, or **Regenerate API token**) | The stack `.env` sets this value, and it would override a saved one at every start. | Change it in the stack `.env` and recreate the container. |
| Password changed in **Settings → Account** goes back to the old one after a restart | `BEETS_WEB_PASSWORD` is set in the stack `.env`, which wins at every start. | Change it in the stack `.env`, or blank it there after following the reset procedure above. |
| `The new password was saved but is being overridden by an external BEETS_WEB_PASSWORD configuration` | `BEETS_WEB_PASSWORD_FILE` still supplies a password. | Remove `BEETS_WEB_PASSWORD_FILE` to manage the password in the app. |

### Recommended deployment

- Leave `BEETS_WEB_PASSWORD` and `BEETS_WEB_AUTH_TOKEN` blank. Choose the password in the wizard and copy the generated token from Settings or `/web-manager-data/.auth_token`.
- Keep the stack `.env` at mode `600` and out of version control.
- Do not publish port 8337 to the internet. For remote access, use a VPN, or a reverse proxy with HTTPS: set `BEETS_TRUSTED_PROXIES` to the proxy's address, and add `BEETS_WEB_SESSION_COOKIE_SECURE: "1"` under the service's `environment:` (the stack `.env` does not forward it), then recreate the container.
- Never set `BEETS_WEB_AUTH_DISABLED=1` on a reachable instance. It turns every check above off.
- To read a file in `/web-manager-data` from the host, run `docker exec` as the app user: `docker exec -u <PUID>:<PGID> beets-web-manager cat /web-manager-data/.auth_token`. The shipped Compose files drop the capabilities root would need to read that folder, so a plain `docker exec` fails with `Permission denied`. Running a command that writes there as root also leaves root-owned files.

### Where credentials are never shown

`GET /api/setup/env`, `GET /api/setup/status`, `GET /api/setup/diagnostics`, `GET /api/config`, the configuration overview and the logs show credentials as `Configured` or redacted, never their values. A token is shown in plaintext only by **Reveal** (which asks for the password again when one is set) and once in the response to **Regenerate**. The password, as plaintext or hash, is never returned by any API.

## Configuration layers

Every variable belongs to exactly one layer (`backend/config_layers.py`). The layer decides where you set it, whether Web Manager may read it, and whether the System page may save it. The System page shows each variable's layer and how a change applies: `live`, `restart` (restart Web Manager) or `deploy` (edit Compose and recreate the container).

### 1. Host (Compose interpolation only)

Values on the Docker host, used only to build the volume list in `docker-compose.yml`. They mean nothing inside a container and Web Manager never reads them (a test enforces this). The System page shows them read-only.

| Variable | Default | Meaning |
|---|---|---|
| `BEETS_CONFIG_PATH` | `./beets` | Host folder mounted at `/config` in both containers. |
| `MUSIC_PATH` | `./music` | Host library folder mounted at `/music` (read-only in Web Manager). The older name `MUSIC_LIBRARY_PATH` is accepted as a fallback. |
| `DOWNLOADS_PATH` | `./downloads` | Host downloads/staging folder mounted at `/downloads`. The older name `DOWNLOAD_PATH` is accepted as a fallback. |
| `WEB_MANAGER_DATA_PATH` | `./web-manager` | Host folder mounted at `/web-manager-data`. The older name `BEETS_WEB_MANAGER_DATA_PATH` is accepted as a fallback. |
| `BEETS_WEB_BIND_ADDRESS` | `127.0.0.1` | Published bind address (`docker-compose.full.yml`, `docker-compose.dev.yml`). |

The shipped Compose files use the literal image `ghcr.io/iranman/beets-web-manager:latest`. To pin a release, replace `latest` with an exact version such as `0.1.49`.

`docker-compose.yml` and `docker-compose.dev.yml` accept the older names through nested defaults, for example `${MUSIC_PATH:-${MUSIC_LIBRARY_PATH:-./music}}`.

### 2. Deployment (Compose `environment:`, pinned)

| Variable | Default | Meaning |
|---|---|---|
| `PUID`, `PGID` | `1000` | User and group the container runs as. With the hardened Compose files, changing them needs a one-time `chown` of the data folder; see [Troubleshooting §11](TROUBLESHOOTING.md#11-web-manager-stops-at-startup-with-cannot-take-ownership-of-web-manager-data-after-a-puidpgid-change). |
| `TZ` | `UTC` | Time zone. |
| `WEBCONTROL_PORT` | `8337` | In `ports:` it is the published host port. Inside the container the app always listens on 8337, which the shipped healthcheck expects. |

Every shipped Compose file sets these, so a value saved from the System page could never take effect. They are read-only in the app.

### 3. Container paths (Compose `environment:`)

Absolute paths inside the Web Manager container. They must match the mount targets, and `MUSIC_ROOT` must equal Beets' own `directory:` in `config.yaml` (both `/music` by default). Change one only together with the matching volume target, then recreate the container. A relative value is ignored with a warning.

| Variable | Default | Meaning |
|---|---|---|
| `MUSIC_ROOT` | `/music` | Library mount inside Web Manager. Deprecated aliases: `MUSIC_LIBRARY_PATH`, `BEETS_MUSIC_DIR`. |
| `DOWNLOADS_ROOT` | `/downloads` | Downloads/staging mount inside Web Manager. The setup "downloads" check tests this path, and the app uses it as its downloads root. It is also the default for `TORRENT_SOURCE_ROOTS` and `QBIT_REPAIR_ALLOWED_ROOTS`; `PLAYLIST_DOWNLOAD_ROOT` defaults to `DOWNLOADS_ROOT/music/Playlist Downloads`, which is also used when it is empty or relative. Because `TORRENT_SOURCE_ROOTS` defaults to it, a folder under it that the app did not create is a preserved torrent source (move imports are refused and imports copy; album rename and "move to library" hard link its tracks and cover into the library, or copy them when `/downloads` and `/music` are different filesystems or separate mounts, and never move them; a later tag write first gives the library file its own copy; the rule compares Beets' own paths, so mount the downloads folder at the same path in Web Manager and Beets; rejected downloads stay in place; all unless `ALLOW_TORRENT_SOURCE_MOVE=1`), and app-managed download folders under it are eligible for the "already in library" source cleanup. It must not be `/` or overlap `MUSIC_ROOT` (equal, inside or containing it): such a value is left out of every download, import and cleanup allowlist and blocks setup; album downloads then fail with that message instead of creating folders, and import sources are copied, never moved. The same rule drops matching `TORRENT_SOURCE_ROOTS` and `QBIT_REPAIR_ALLOWED_ROOTS` entries and an unsafe `PLAYLIST_DOWNLOAD_ROOT`. yt-dlp reads its output folder as a template, so a `DOWNLOADS_ROOT` or `PLAYLIST_DOWNLOAD_ROOT` that contains `$` makes yt-dlp downloads fail ("yt-dlp output folder must be an absolute path without '$'") instead of writing elsewhere. Deprecated alias: `DOWNLOAD_PATH`. |
| `BEETS_CONFIG` | `/config/config.yaml` | Beets `config.yaml` inside the container. The config editor reads and writes only this file. It refuses a relative path or a file outside the Beets config directory (`BEETSDIR`, default `/config`). |
| `WEB_MANAGER_DATA_DIR` | `/web-manager-data` | Web Manager's own durable state. Playlist job checkpoints go to `PLAYLIST_JOB_STATE_DIR` (default `WEB_MANAGER_DATA_DIR/playlists/jobs`, which is also used when it is empty or relative). The AI review/history state files (`ai_match_history.json`, `recent_imports.json`, `ai_review_decisions.json`) also live here, next to `ai_batch_jobs/`; there is no per-file override. Earlier releases wrote them under `/config` (the Beets config mount); on first start after upgrade each one is moved here once, without overwriting any file already present and without losing the old data (see the ARCH-034 upgrade note in the CHANGELOG). Keep it on the data volume, or interrupted playlist jobs cannot resume after the container is recreated. |
| `BEETS_TRANSACTION_DIR` | `/web-manager-data/transactions` | Transaction and audit records. |
| `JOB_STARTUP_LOAD_LIMIT` | `200` | How many of the most recent durable job records (`WEB_MANAGER_DATA_DIR/jobs`) are read at startup, so cold start stays fast and bounded no matter how much job history has accumulated. Older records stay on disk and load on demand by id, so the Jobs page shows the most recent runs while rollback-by-job and resume still resolve any non-pruned job. The long tail (recovering any interrupted job, pruning old records) is swept in the background after startup. `0` or less reads every record (the pre-0.13.2 behaviour). |
| `JOB_RETENTION_DAYS` | `7` | Terminal job records (`success`/`failed`/`cancelled`) older than this are pruned from the jobs directory by the background startup sweep, so it stays bounded. `recovery_required` records and anything still running are never auto-pruned. |
| `LIBRARY_SNAPSHOT_AUTO` | `1` | Keeps the Library snapshot current on its own: a full walk of the music folder once a day, a check of the top-level folder dates every `LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES`, and a read of Lidarr's import history every `LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES`. Set `0` to turn all three off. Changes Web Manager makes (imports, moves, deletes, tag edits) update the folders they touch either way. Read live, also editable in Settings. See "Library snapshot" in `docs/ARCHITECTURE.md`. |
| `LIBRARY_SNAPSHOT_FULL_TIME` | `04:00` | Server-local time (`HH:MM`) of the daily full walk. A walk missed while Web Manager was stopped runs at the next one; a start never walks the whole library while a snapshot exists. |
| `LIBRARY_SNAPSHOT_DEFER_MAX_HOURS` | `3` | A due full walk (scheduled or System > Maintenance > Rescan) waits while an import, Clean All or Find Music build runs, for at most this many hours, then runs anyway. |
| `LIBRARY_SNAPSHOT_FOLDER_CHECK_MINUTES` | `60` | Minutes between checks of the dates of the folders directly under `MUSIC_ROOT` (one directory read and one date per folder; nothing inside them is read). A folder whose date moved is rescanned. `0` turns the check off. A file replaced inside an existing album folder does not move the artist folder's date and shows at the next daily walk. |
| `LIBRARY_SNAPSHOT_LIDARR_POLL_MINUTES` | `5` | Minutes between reads of Lidarr's import history (`GET /api/v1/history/since`, with the configured Lidarr URL and key; nothing in Lidarr changes). The artist folders an import, delete, rename or retag touched are rescanned. A failed read (Lidarr down, rate-limited, unexpected answer) waits twice as long each time, up to an hour. `0` turns it off; with no Lidarr key it never runs. |
| `BEETS_LIBRARY` | | Deprecated. Web Manager does not open the Beets database. This variable will be removed. |

### Operator-only settings (Compose `environment:` only)

These run commands, name files the app reads or moves files into, or control a security boundary, so a web session must never be able to change them. Set them in the Web Manager service's `environment:` block (or the Compose `.env` when the Compose file forwards them) and recreate the container. The System page shows them read-only, and the Settings API refuses to save them. A value an earlier release saved to `/web-manager-data/.env` is removed by the startup settings migration (only the key name is logged; a `.env.bak-migration-*` backup is kept).

| Variable | Meaning |
|---|---|
| `BEETS_OUTBOUND_ALLOWLIST` | Extra non-public endpoints the operator path may contact, as comma-separated `host:port`, `IP:port`, `CIDR:port` or `[IPv6]:port` / `[IPv6-CIDR]:port` entries (for example `192.168.1.10:8080,10.0.0.0/24:8080,[fd00::5]:5030`). Default `127.0.0.1:8337,localhost:8337`; `docker-compose.full.yml` forwards `${BEETS_OUTBOUND_ALLOWLIST:-bgutil-provider:4416}`. You normally do **not** need an entry for Plex, Lidarr, slskd, qBittorrent, the yt-dlp PO provider or the AI endpoint: see *Configured service URLs are trusted* below. Every entry still requires every resolved address to be private (10/8, 172.16/12, 192.168/16), CGNAT (`100.64.0.0/10`), IPv6 ULA (`fc00::/7`) or loopback, so no entry can admit cloud-metadata (`169.254.169.254`, `fd00:ec2::254`, `100.100.100.200`), link-local, unspecified, multicast or reserved addresses. A CIDR entry wider than those ranges (`0.0.0.0/0`, `::/0`, `128.0.0.0/1`, ...) is ignored and logged at startup. A malformed entry is logged at startup, and every operator-path request is refused until it is fixed. It never applies to URLs a user pastes or a provider response supplies (reference URLs, artwork image URLs): those are fetched from public internet addresses only, with the connection pinned to the validated address. |
| `BEETS_ENGINE`, `BEETS_WEB_URL`, `BEETS_WEBMANAGER_API_KEY`, `BEETS_WEBMANAGER_API_KEY_FILE` | Retired with the two-container setup: Beets runs inside Web Manager and there is nothing to connect to. A value left set is ignored; startup reports `legacy_settings_ignored` naming it, and Beets starts normally. Delete them. `BEETS_WEB_URL`, if still set, only tells the second-writer check where the old `beets` service answered (default `http://beets:8337`). |
| `BEETS_TRUSTED_PROXIES` | Comma-separated proxy CIDRs whose forwarded client IP headers may be trusted. `X-Forwarded-For` is read right to left: entries added by trusted proxies are skipped and the first untrusted address is the client, so a client cannot spoof its address by sending its own `X-Forwarded-For`. Leave empty when the app is not behind a reverse proxy. |
| `BEETS_AUTH_RATE_LIMIT` / `BEETS_AUTH_RATE_WINDOW` | Failed sign-in attempts allowed per client IP per window (default 30 per 60 s). While a client is over the limit every attempt, including one with the correct password, gets HTTP 429 without the password being checked. |
| `BEETS_AUTH_ACCOUNT_RATE_LIMIT` / `BEETS_AUTH_ACCOUNT_RATE_WINDOW` | Failed password attempts allowed across all client IPs per window (default 100 per 300 s), so rotating IPs does not bypass the per-IP limit. Existing signed-in sessions and bearer-token clients are not affected while it is exhausted. |
| `BEETS_WEB_AUTH_DISABLED` | `1` turns authentication off. Only for isolated local development. |
| `BEETS_WEB_SESSION_COOKIE_SECURE` | Marks the session cookie `Secure`. |
| `SPOTIFLAC_CMD` | Command line used to run SpotiFLAC (split with shell rules and executed). |
| `SPOTIFLAC_SERVICES` | SpotiFLAC `--service` list in priority order (default `tidal,qobuz,deezer,amazon,soundcloud`). Only SpotiFLAC's own service names (`tidal`, `qobuz`, `deezer`, `amazon`, `soundcloud`, `apple`, `youtube`, `youtube-music`, `gdstudio`, `pandora`) and `ext:<extension id>` are accepted, on save and again before each run, so the value can never add other SpotiFLAC options. After a SpotiFLAC run, a symlink it left in the download folder is removed (the link only) and files reached through one are not counted or imported. |
| `YTDLP_JS_RUNTIMES` | JavaScript runtimes for yt-dlp's YouTube challenge solving, in order (default `deno,node,quickjs`); `name:/path` names an executable. The image ships Deno at `/usr/local/bin/deno`, so the default works without changes. |
| `YTDLP_REMOTE_COMPONENTS` | Comma-separated yt-dlp remote components (for example `ejs:github`) that yt-dlp may download and run for challenge solving. Leave it empty (the default): the image bundles the solver scripts (`yt-dlp-ejs`), so nothing is fetched at runtime. |
| `YTDLP_COOKIE_FILE`, `YTDLP_NETRC_FILE`, `YTDLP_ALLOW_BROWSER_COOKIES` | Credential files and browser cookie stores yt-dlp may read. |
| `SLSKD_API_KEY_FILE` | File whose first line is sent to `SLSKD_URL` as the slskd API key. |
| `IMPORT_REVIEW_QUARANTINE_DIR`, `MUSIC_FORMAT_QUARANTINE_DIR` | Directories that rejected or quarantined files are moved into. |

#### Configured service URLs are trusted

Each operator-hosted service trusts exactly the scheme, host and port of its own configured URL, only for its own calls, and only when every address that URL resolves to is private (RFC 1918), CGNAT (`100.64.0.0/10`) or IPv6 ULA (`fc00::/7`):

| Service | Setting |
|---|---|
| Plex | `PLEX_URL` (or the Beets `config.yaml` `plex:` stanza, as Plex itself resolves it) |
| Lidarr | `LIDARR_URL` (or `LIDARR_URL_FILE`) |
| slskd | `SLSKD_URL` |
| qBittorrent | `QBITTORRENT_URL` (or `QBITTORRENT_URL_FILE`) |
| yt-dlp PO token provider | `YTDLP_PO_PROVIDER_URL` |
| AI provider | `AI_BASE_URL` |

So `PLEX_URL=http://192.168.1.20:32400` lets Plex calls reach that address without an allowlist entry, and a Docker service name such as the default `SLSKD_URL=http://slskd:5030` works because it resolves to a Docker network (private) address. Loopback (`127.0.0.0/8`, `::1`) and cloud-metadata addresses are never trusted this way; a configured URL that resolves to a public address follows the normal public-internet rules. The trust does not extend to another service, port or scheme, nor to a URL typed into a setup connectivity test that differs from the configured one. A request it admits may not be redirected to another origin.

Every operator-path connection is pinned: the host is resolved once, every answer is checked, and the socket connects to a checked address (TLS still verifies the certificate for the hostname), so a DNS change between the check and the connection cannot redirect it. Each redirect hop is checked and pinned the same way. The operator path does not use `HTTP_PROXY`/`HTTPS_PROXY`.

When a request is refused, the error and the provider status name the entry that would admit it, for example `add 192.168.1.20:32400 to BEETS_OUTBOUND_ALLOWLIST or set PLEX_URL to it`.

### 4. Application settings and secrets (System page, `/web-manager-data/.env`)

Only these keys may be saved from the System page, and only these keys are loaded from `/web-manager-data/.env` at startup. A non-blank Docker value always wins, so the Settings API refuses to save a key the Docker/Compose environment set at startup (it would apply until the next restart and then silently revert); change it in Compose instead.

| Variable | Applies | Meaning |
|---|---|---|
| `BEETS_WEB_AUTH_TOKEN` | live | Owner API/script bearer token. Auto-generated if unset. The environment editor cannot set or clear it. Rotate it with **Regenerate API token** in Settings > Security, which asks for the current browser password; on an install with no browser password, the current bearer token is enough (`POST /api/setup/auth-token/regenerate`). If the token is set in the Docker/Compose environment, regenerate refuses, because that value wins at every restart: change it there. To choose your own value, or to remove a token saved by an earlier version, set or delete `BEETS_WEB_AUTH_TOKEN` in the stack `.env` (and in `/web-manager-data/.env`, where the app saves it) and recreate the container. A password change does not rotate the token. |
| `BEETS_WEB_PASSWORD` | live | Administrator password, stored only as a hash. Prefer the first-run wizard. |
| `BEETS_WEB_USERNAME` | live | Browser login username, default `admin`. |
| `BEETS_OUTBOUND_TOTAL_TIMEOUT_SECONDS` | restart | Wall-clock limit (default 60 s) for one fetch of a user-supplied or provider-supplied URL (reference URLs, artwork images). It covers trying each DNS answer, every redirect, and reading the whole body, so a server that sends data very slowly cannot hold a worker open. A value that is below 0.1 s, not a number, or infinite is ignored with a warning in the log, and 60 s is used. A value above the 600 s ceiling is capped to 600 s, with a warning. The other outbound limits have ceilings too, and a value above one is capped to it the same way: `BEETS_OUTBOUND_TIMEOUT_SECONDS` 300 s, `BEETS_OUTBOUND_MAX_RESPONSE_BYTES` 200 MiB, `BEETS_OUTBOUND_MAX_REDIRECTS` 20. |

The provider settings in the next section are application settings too.

### Saved-settings migration (upgrading from v0.1.49 or earlier)

Earlier releases copied the whole `.env.example` template into `/web-manager-data/.env` on the first Settings save. That included host-side values such as `DOWNLOADS_PATH=./downloads` and `BEETS_CONFIG_PATH=./beets`, which Web Manager then exported into its own environment. The result was a false "Cannot write to downloads/staging path downloads" warning, and a Beets config editor that showed an empty file and saved to the wrong place.

On startup Web Manager now removes host, deployment, container and retired keys from `/web-manager-data/.env`. It does this once, after saving a `.env.bak-migration-<timestamp>` backup next to the file (mode 0600). Only key names are logged. The System page and `/api/setup/status` (`settings_migration`) report how many keys were removed. Nothing else changes, and later starts do nothing.

Keys Web Manager does not recognise (for example a variable from a newer or older release, or a typo) are kept in `/web-manager-data/.env` but are not loaded into the environment. The log lists them at startup as "Ignored non-application key(s)". Remove them from the file if you no longer need them.

Files in `/web-manager-data` that can hold secrets are created at mode 0600: `.env`, each `.env.bak-<timestamp>` backup written when settings are saved, the `.env.bak-migration-<timestamp>` backup, and the `.env.migration.json` report (key names only). If the filesystem rejects the mode change, Web Manager logs a warning. API responses give the backup file name only, not its full path.

## Optional integrations

| Variable | Purpose |
|---|---|
| `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL` | Optional AI-assisted candidate ranking. No step of matching or import needs a key: leave them blank rather than entering a placeholder key (a placeholder only makes each AI request fail with HTTP 401, which is then ignored). Matching still uses MusicBrainz and AcoustID evidence without AI. A key is only sent to its own provider. With `AI_BASE_URL` blank, `OPENAI_API_KEY` goes to OpenAI, else `OPENROUTER_API_KEY` to `https://openrouter.ai/api/v1`, else `AI_API_KEY` to OpenAI. With `AI_BASE_URL` on `api.openai.com`, `OPENAI_API_KEY` or `AI_API_KEY` is used; on `openrouter.ai`, `OPENROUTER_API_KEY` or `AI_API_KEY`; on any other host, `AI_API_KEY`. `OPENAI_API_KEY` is never sent to any other host: a custom `AI_BASE_URL` needs `AI_API_KEY` (the key entered in the AI settings), and without it AI requests to that URL carry no key. |
| `ACOUSTID_API_KEY`, `ACOUSTID_KEY` | Your AcoustID **application** key (register one at https://acoustid.org/new-application); `ACOUSTID_KEY` is a legacy alias read only when `ACOUSTID_API_KEY` is empty. Required for fingerprint lookups: there is no built-in fallback key. Without it, lookups report `not_configured` (fingerprint evidence unavailable, never "no match", never cached) and the setup status says "AcoustID not configured". Fingerprinting also requires Chroma/fpcalc in the Beets engine. |
| `ACOUSTID_USER_KEY` | Your AcoustID **user** key, used for fingerprint submissions. Submissions fall back to the application key when it is empty. |
| `DISCOGS_TOKEN` | Optional Discogs metadata. Also enables the second artist-photo source: the primary image of the Discogs artist that MusicBrainz links to the artist's verified Artist MBID (never a name search). Without it, artist photos come only from Wikimedia Commons (freely licensed, via the artist's Wikidata link). |
| `WIKIMEDIA_CONTACT` | Optional contact (a URL or email address) for the artist-photo lookups on Wikidata and Wikimedia Commons. Empty (the default) sends nothing identifying: the User-Agent is `BeetsWebControl/<version>`, and Wikimedia allows such clients about 10 requests per minute, so Web Manager spaces Wikimedia requests 6.5 s apart and a large Library fills in its photos slowly. Set, the User-Agent becomes `BeetsWebControl/<version> (<contact>)`, Wikimedia allows about 200 requests per minute (see https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits) and the spacing drops to 0.5 s. The contact goes only to the Wikimedia hosts, never to MusicBrainz or Discogs. At most 200 printable characters with no parentheses or line breaks; any other value is ignored (logged once). Read on every lookup, so no restart is needed. |
| `ARTIST_PHOTO_SERVE_VERIFIED_ONLY` | Artist-photo switch-over, read live (no restart). `auto` (the default, also when empty): an install that still has photos from the retired Discogs *name* search keeps showing them, for artists without a verified photo, until the **Artist photos: verified backfill** job has checked every Library Artist MBID once (a photo, or a verified "no photo"); from then on only photos verified by Artist MBID are served, for good. A new install has no old photos and serves verified photos only from the start. `true`: verified photos only, immediately. The backfill runs hourly until the switch-over (and can be started with `POST /api/library/artist-photo-backfill`; `GET` shows the state and the last run's counts). It writes only to the artist-photo cache in `METADATA_CACHE_DIR`, never to music files, tags or the Beets database, and waits (at most 2 hours per run) while an import, Clean All or the Find Music build runs. The old files are never deleted. |
| `LISTENBRAINZ_TOKEN` | Optional ListenBrainz integration. Also enables the ListenBrainz MBID-mapping lookup, which adds MusicBrainz-verified, review-only recording candidates when a track has no fingerprint answer. |
| `MB_EDITION_PREFERENCE` | Which **edition** (release) of a Release Group to prefer, applied only as a tiebreak *after* tracklist/duration fit. Default (unset/blank) reproduces today's ranking exactly: non-vinyl media before vinyl, US/worldwide before other countries, and no release-type opinion — so nothing changes for anyone who sets nothing. Set a `;`-separated, case-insensitive list of up to three ordered fields to override: `format=` (e.g. `vinyl,cd,digital`), `country=` (e.g. `gb,us`), `type=` (release-group primary type, e.g. `album,ep`). Example: `format=vinyl; country=us,gb; type=album`. It only ever reorders editions **within** a Release Group; it can never pick or change a Release Group (`mb_releasegroupid`), a matching score, or any auto-import acceptance gate, and fit always outranks it. An unparseable value falls back to the default. |
| `MB_TEXT_USABLE_SCORE` | Import-matching clean-retry tuning knob (default `0`). When the raw-tag MusicBrainz release-search cascade in folder identification is unusable, it builds one cleaned query (bracketed junk, `feat.` and version words stripped) and retries MusicBrainz once to widen the candidate net — at most one extra search per folder. `0` (default) retries only when the raw search found nothing; a positive MusicBrainz relevance score (0–100) also triggers the retry when every raw hit scores below it ("weak hit" floor). The retry only ever adds ordinary text (tier-5) candidates that pass the same identity gate as any other, so it can never change the Release Group (`mb_releasegroupid`) or auto-import on its own. An invalid value is treated as `0`. |
| `PLEX_URL`, `PLEX_TOKEN` | Optional Plex sync and refresh. Use deployment-specific URLs, not committed private LAN defaults. |
| `PLAYLIST_AUTO_SYNC`, `PLAYLIST_AUTO_SYNC_INTERVAL` | Automatic playlist sync with Plex. **Opt-in: off by default**; set `PLAYLIST_AUTO_SYNC` to `1`/`true`/`yes`/`on` to enable the background scheduler (manual/explicit sync always works regardless). When enabled it runs every `PLAYLIST_AUTO_SYNC_INTERVAL` seconds (default `300`, minimum `60`), with the first run one full interval after start. Each run is a tracked job on the Jobs page ("Playlist sync (automatic)"); it never overlaps a manual sync (a manual start while one runs answers 409 `job_already_running`) and skips a playlist whose download/import pipeline is running. Errors show in `GET /api/playlists/sync/status` (`last_error`, `last_job_id`, `next_run_at`). The Web Manager list is the master copy: the Plex playlist is updated in place (entries added, removed and moved, so its Plex ID and link stay the same); tracks added in Plex or in the playlist's `.m3u` are merged into the list; a track leaves Plex only when it was removed in Web Manager. A sync with no changes makes no Plex writes. A track listed twice stays twice in the Web Manager list and its `.m3u`; Plex keeps one entry per track, so the repeat is satisfied by that one entry and is not re-sent. The number of tracks added is read back from Plex after the write. Tracks that cannot be placed are listed as pending with a reason (not in the Beets library, or not indexed by Plex yet). Playlists that exist only in Plex are not adopted. Local playlist files are imported once, read-only, when the Playlists page loads or a sync runs, and only when Web Manager has no list with that name: `*.m3u` and `*.playlist.json` in `MUSIC_ROOT/playlists` (older versions and the Beets smartplaylist folder; never written to; a symlinked `playlists` folder, symlinked or non-regular files, files over 5 MB, and files beyond the first 500 per folder are skipped), and `*.m3u` files you place in `WEB_MANAGER_DATA_DIR/playlists` (Web Manager's own exports there, named `<id>_<hash>.m3u`, are not imported). The list name is the file name without `.m3u`; `#EXTINF` "Artist - Title" labels give the tracks, and files in the library are matched by path. Parsing with source `local_m3u` also finds such a file before it is imported. Imports are recorded in `legacy_imports.json` in the playlist state folder, so a deleted list is not imported again. |
| `PLEX_API_TIMEOUT` | Seconds (default `20`, minimum `5`) for one Plex API request. It is also the total time a playlist sync spends on per-track title searches when the Plex index is unavailable; tracks not searched in time stay pending. |
| `PLEX_SYNC_MAX_FALLBACK_SEARCHES` | Most per-track Plex title searches (default `10`, `0` turns them off) one playlist sync makes when the Plex index is unavailable. |
| `PLEX_INDEX_TIMEOUT` | Total seconds (default `90`, minimum `20`) for reading the Plex music index during a playlist sync, across all pages. Past it, the sync reports a Plex timeout instead of waiting. |
| `PLEX_MUSIC_ROOTS`, `PLAYLIST_PATH_ROOT_ALIASES` | `PLEX_MUSIC_ROOTS`: comma-separated library paths as Plex sees them (Plex path mapping); it can also be set as `plex_music_roots` in the `plex:` section of the Beets `config.yaml`. `PLAYLIST_PATH_ROOT_ALIASES`: comma-separated library roots that playlist and Plex track paths may start with; falls back to `PLEX_MUSIC_ROOT`, then to `MUSIC_ROOT`. Plex path mapping also always tries `MUSIC_ROOT` and `/music`. Neither variable is an application setting: the System page cannot save them, they are not loaded from `/web-manager-data/.env`, and the shipped Compose files do not pass them through, so set them under the Web Manager service's `environment:` in Compose and recreate the container. |
| `PLEX_FS_GID` | Numeric primary group the Plex media server runs as (numeric, default `568` — the linuxserver.io PUID/PGID convention). Music files this group cannot read never reach Plex's library, so the audit judges each file exactly as the kernel would for that group (POSIX ACL masks included) and the heal may chgrp only files it repairs to this group. Set it to the numeric group of your own deployment if Plex does not run as group 568 or files are chgrp'ed to a different group. |
| `PLEX_SYNC_AUTO_CHMOD`, `PLEX_SYNC_AUTO_TOUCH`, `PLEX_SYNC_AUTO_REFRESH`, `PLEX_SYNC_MAX_REPAIR_PATHS` | Library-sync auto-heal switches. **Every action is opt-in: off by default.** `POST /api/plex/sync/audit` starts the read-only audit job (folder naming, per-file readability for `PLEX_FS_GID`, beets join by album directory, Plex index presence both ways). `POST /api/plex/sync/heal` starts a tracked job running only the enabled repairs: **chmod** adds missing group read bits (and directory traverse bits) and, only where no POSIX ACL entry covers Plex's group and a plain-mode fix suffices, chgrps the file — bits are only ever added, never removed; **touch** bumps repaired album directories and their parents, because Plex's incremental scanner decides what to reopen from mtimes (a permission fix alone stays invisible to it); **refresh** triggers one Plex library scan. The request body's `allow_chmod` / `allow_touch` / `allow_refresh` / `max_paths` override the environment for that single run (an explicit `false` also disables the env default for that run). A heal with every action disabled is refused. `PLEX_SYNC_MAX_REPAIR_PATHS` (default `20000`, minimum `100`) caps permission edits per run; anything above the cap is reported as remaining, not silently skipped. Heals never delete, move or rewrite content, and duplicate deletion stays behind the unattended-deletion authorization gates. |
| `LIDARR_URL`, `LIDARR_API_KEY` | Optional wanted-album integration. The wanted list is read in pages of 1,000 until Lidarr's `totalRecords` is covered, with a 60 s timeout per page and one retry after a timeout or 5xx. If the fetch fails (or runs past the overall budget below), the Find Music list is still built from the Beets library side and the Lidarr part is marked unavailable with the reason ("Lidarr did not respond in time (wanted list)" when Lidarr accepted the connection but did not answer, "Could not reach Lidarr" when it could not be connected to); the list is never shown as complete when the Lidarr side is missing. |
| `LIDARR_WANTED_DEADLINE_SECONDS` | Wall-clock budget (default `600`, minimum `60`) for one round of the paged wanted-list read, on top of the 60 s per-page timeout. The list is read in 1,000-album pages, one request at a time, and saved as it arrives (`/web-manager-data/lidarr_wanted_walk.json`). When a round's budget is spent, Find Music publishes the list with every Lidarr album read so far (marked partial: Lidarr totals show as unknown and those rows are never bulk-downloaded), and the same build resumes the read where it stopped, for up to 12 rounds; a later build, or the first Find Music visit after a restart, resumes a saved read instead of starting over. A saved read started more than 6 hours ago (the Find Music snapshot window) starts over, however recently it was resumed, so its albums are never older than that; a read that keeps moving without settling also ends, and the next one starts over. The saved file keeps a SHA-256 of `LIDARR_URL`, never the URL itself. Raising the budget only makes the rounds longer. This is an env-only knob: the System page cannot save it, it is not loaded from `/web-manager-data/.env`, and the shipped Compose files do not pass it through, so set it under the Web Manager service's `environment:` in Compose and recreate the container. |
| `LIDARR_MUSIC_ROOT` | The music root as Lidarr sees it (for example `/data/media/music` when Lidarr mounts the library at a different path than Web Manager's `MUSIC_ROOT`). Used only to translate Web Manager paths into Lidarr paths when the artist-folder consolidation asks Lidarr to rescan folders (`backend/library_reconcile.py`). Blank (the default) uses Lidarr's only root folder; with more than one Lidarr root folder and no value, rescanning source folders is refused with "set LIDARR_MUSIC_ROOT". Env-only: the System page cannot save it, it is not loaded from the data directory's `.env`, and the shipped Compose files do not pass it through, so set it under the Web Manager service's `environment:` in Compose and recreate the container. |
| `SLSKD_URL`, `SLSKD_API_KEY`, `SLSKD_API_KEY_FILE`, `SLSKD_SLSK_USERNAME`, `SLSKD_SLSK_PASSWORD` | Optional SLSKD/Soulseek acquisition. Without an API key, an slskd download that allows a direct-source fallback skips slskd and goes straight to the fallback (the job log says why). One that does not is refused with `slskd is not configured (SLSKD_API_KEY)`. The acquisition queue reports `download_sources.slskd_configured` and each fallback's availability. When slskd fails, its reason is logged and appears first in the job's final error. |
| `SLSKD_FALLBACK_METHODS` | Direct sources tried, in order, after slskd fails (default `ytdlp,soundcloud`). SpotiFLAC is not in the default and is used only when it is listed here and its CLI is installed; a download request cannot add or reorder sources (`SPOTIFLAC_CMD`). `ytdlp` is always in the chain: a list without it gets it added before `soundcloud`, or at the end (`spotiflac,soundcloud` runs as `spotiflac,ytdlp,soundcloud`). A source that cannot run here (yt-dlp not installed, no JavaScript runtime for YouTube, no SpotiFLAC CLI) is skipped once per job, with the reason in the log. |
| `PLAYLIST_DOWNLOAD_METHODS` | Sources a playlist download tries for missing tracks, in order, when the Workbench > Playlists Download Source is **Auto** (default `slskd,ytdlp,soundcloud`; applies after a restart). SpotiFLAC is not in the default and is used only when it is listed here (`slskd,spotiflac,ytdlp,soundcloud`) or chosen as the method for one download, and its CLI is installed (`SPOTIFLAC_CMD`). |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | Optional Spotify playlist parsing. |
| `YTDLP_PO_PROVIDER_URL` | Optional bgutil PO token provider for YouTube, blank by default (`docker-compose.full.yml` runs the sidecar and sets it). It is used only when the outbound policy admits it (its own configured private URL is trusted) and it answers. Otherwise YouTube downloads go ahead without PO tokens, and a warning is logged. |
| `YTDLP_COOKIE_FILE`, `YTDLP_ALLOW_BROWSER_COOKIES`, `YTDLP_NETRC_FILE` | Optional direct-source helper configuration. `YTDLP_COOKIE_FILE` is a Netscape-format cookies file you place via the host's secrets mechanism and reference only by path; its contents are never read into logs, API responses or state. It is what authorizes access to your own private/unlisted uploads for **Recover My Uploads** (`POST /api/recover/fetch`), which uses the cookies so owner-only items are not silently missed. The recovery routes never choose, create or rotate the file — that is the operator's decision. `GET /api/recover/cookie-state` reports `none` / `invalid` / `rejected` / `ok` (by path/size/mtime signature only) so a stale export can be refreshed. |
| `RECOVER_OWNED_ACCOUNTS` | Optional **Recover My Uploads** authorization allowlist. Comma-separated **immutable channel/profile identifiers** — a channel/uploader **ID** or a **canonical channel/profile URL**, never a display name. Per platform: YouTube — a channel ID (`UCxxxxxxxxxxxxxxxxxxxxxx`), a handle URL (`https://www.youtube.com/@mychannel`), or a `.../channel/UCxxxx` / `.../user/myname` URL; SoundCloud — the profile URL (`https://soundcloud.com/myprofile`). Entries shorter than 3 characters are ignored. Recover fetch and import require an `authorization` basis on the request (`original_creation`, `own_account`, `licensed_permission`, or `open_license`); a missing/invalid basis is refused. An `own_account` claim is independently *verified* only when an entry matches one of the source's **immutable identifiers** (yt-dlp `channel_id`/`uploader_id` by exact case-insensitive match, or `channel_url`/`uploader_url` by canonical-URL / `@handle` / `/channel/<id>` / `/user/<name>` path-segment match). The mutable display `uploader`/`channel` name is **never** evidence — so a stranger's upload whose display name merely contains your token does not verify. An `open_license` claim is independently *verified* only when the source's own platform license metadata (yt-dlp's `license` field, captured at probe/fetch) matches an open-license pattern (`creative commons`, `cc-by`, `cc0`, `public domain`, `reuse allowed`) — it is verified by the platform's license, never by the user's claim, and needs no entry here. `original_creation` and `licensed_permission` are always asserted-only. A verified upload proceeds through the normal AcoustID/MusicBrainz identity gate; an asserted-only (unverified) upload is forced to `review_required` and never auto-imported. Blank (default) means no `own_account` claim is ever auto-verified, so those uploads go to operator review. |
| `DEMO_MODE` | Marks setup/status responses as demo data when using the synthetic demo library. |
| `PLEX_MUSIC_SECTION` | Plex music library section. It can also be set in the `plex:` section of the Beets `config.yaml`. |
| `QBITTORRENT_URL`, `QBITTORRENT_USERNAME`, `QBITTORRENT_PASSWORD`, `QBITTORRENT_CATEGORY` | Optional qBittorrent connection for the torrent repair tools and for Import batches with the qBittorrent source (which read every completed torrent unless `QBITTORRENT_IMPORT_CATEGORY`/`QBITTORRENT_IMPORT_TAG` is set, ignore `QBITTORRENT_CATEGORY` and map paths through `QBIT_PATH_ALIASES`; files must be under `TORRENT_SOURCE_ROOTS`). Category defaults to `music`. A qBittorrent-source batch copies each torrent's files, never moves them. Right before a unit is imported it re-checks every file (same file as at discovery, no link, still under `TORRENT_SOURCE_ROOTS`, not in the library, not app-managed) and records its sha256, inode, size and mtime; after the import it checks them again. A unit that fails either check is shown as `source_missing` with reason `source_unsafe`, `source_changed` or `source_modified_during_import`, gets no Review row and is not retried. |
| `PLAYLIST_MIN_DOWNLOAD_SECONDS` | Length in seconds below which a playlist download counts as a preview clip (default `45`; applies after a restart). A shorter downloaded file is deleted and logged, and a shorter track is flagged `preview_risk`. `0` turns this off. |
| `BEETS_WEB_AUTH_MIN_LENGTH`, `BEETS_WEB_PASSWORD_MIN_LENGTH` | Shortest accepted API token (default `32`) and password (default `16`). |
| `BEETS_LONG_OPERATION_POLL_SECONDS`, `BEETS_LONG_OPERATION_MAX_SECONDS`, `BEETS_ARTIST_RECONCILE_TIMEOUT_SECONDS` | Polling interval (default `5`) and limit (default `600`) for long Beets operations, and the artist reconcile timeout (default `120`), which has no effect while artist folder stamping and merging are unavailable. |
| `BEETS_OUTBOUND_TIMEOUT_SECONDS`, `BEETS_OUTBOUND_MAX_REDIRECTS`, `BEETS_OUTBOUND_MAX_RESPONSE_BYTES` | Outbound fetch limits: timeout per request (default `20`), redirects (default `5`) and response size (default 20 MiB). A value above the ceiling (300 s, 20 redirects, 200 MiB) is capped to the ceiling, with a warning in the log. |

## Deprecated variable names

Each old name below keeps working when its canonical name is blank. Using one logs a warning once, with the name only and never the value. Set the canonical name instead.

| Deprecated | Canonical |
|---|---|
| `QBIT_URL`, `QB_URL` | `QBITTORRENT_URL` |
| `QBIT_USER`, `QB_USER` | `QBITTORRENT_USERNAME` |
| `QBIT_PASS`, `QB_PASS` | `QBITTORRENT_PASSWORD` |
| `QBIT_CATEGORY` | `QBITTORRENT_CATEGORY` |
| `QBIT_FILTER` | `QBITTORRENT_FILTER` |
| `BEETS_WEB_TOKEN` | `BEETS_WEB_AUTH_TOKEN` |
| `DISCOGS_USER_TOKEN` | `DISCOGS_TOKEN` |
| `ACOUSTID_KEY` | `ACOUSTID_API_KEY` |
| `PLEX_SECTION_KEY` | `PLEX_MUSIC_SECTION` |
| `BEETS_MUSIC_ROOT` | `PLEX_BEETS_MUSIC_ROOT` |
| `YTDLP_COOKIES_BROWSER` | `YTDLP_COOKIES_FROM_BROWSER` |

Where each name takes effect: every shipped Compose file forwards `BEETS_WEB_AUTH_TOKEN`, `DISCOGS_TOKEN`, `ACOUSTID_API_KEY` and `ACOUSTID_KEY` from the Compose `.env`, and `docker-compose.full.yml` also forwards `DISCOGS_USER_TOKEN`; no Compose file forwards any other name in this table, so set those under the Web Manager service's `environment:` and recreate the container.

The container path aliases are listed under [Container paths](#3-container-paths-compose-environment). `PLEX_MUSIC_ROOT` is not deprecated: besides being the single-value form of `PLEX_MUSIC_ROOTS`, it is the fallback for `PLAYLIST_PATH_ROOT_ALIASES`.

## Advanced environment-only settings

Most installs never need these. They are read only from the container environment: set them under the Web Manager service's `environment:` in Compose and recreate the container. The System page cannot save them, and they are not loaded from `/web-manager-data/.env`. `WD` below means `WEB_MANAGER_DATA_DIR`. A test keeps this list and the code in step.

| Variable | Default | Meaning |
|---|---|---|
| `BEETS_LOG` | `/config/beet.log` | Beets log file. |
| `BEETS_WEB_SECRET_KEY`, `BEETS_WEB_SECRET_KEY_FILE` | generated, `WD/.flask_secret_key` | Flask session-signing secret, or the file holding it. |
| `BEETS_WEB_PASSWORD_FILE` | | File whose first line is the administrator password, used when `BEETS_WEB_PASSWORD` is blank. |
| `BEETS_WEB_AUTH_TOKEN_FILE`, `BEETS_WEB_INITIAL_PASSWORD_FILE`, `BEETS_WEB_PERSISTED_PASSWORD_FILE`, `BEETS_WEB_PERSISTED_USERNAME_FILE`, `BEETS_WEB_SETUP_STATE_FILE` | `WD/.auth_token`, `WD/.initial_admin_password`, `WD/.browser_password`, `WD/.browser_username`, `WD/.browser_setup_state` | Locations of the credential and setup state files. |
| `LIDARR_URL_FILE`, `LIDARR_API_KEY_FILE` | `/config/lidarr_url`, `/config/lidarr_api_key` | Files whose first line is used when the variable itself is blank. |
| `QBITTORRENT_URL_FILE`, `QBITTORRENT_USERNAME_FILE`, `QBITTORRENT_PASSWORD_FILE` | `/config/qbittorrent_url`, `/config/qbittorrent_username`, `/config/qbittorrent_password` | Same, for qBittorrent. |
| `PLEX_CLIENT_IDENTIFIER_FILE` | `WD/.plex_client_identifier` | Where the Plex client identifier is kept. |
| `BEETS_WEB_MAX_CONTENT_LENGTH`, `BEETS_WEB_MAX_FORM_MEMORY_SIZE`, `BEETS_WEB_MAX_FORM_PARTS` | 64 MiB, 1 MiB, `100` | Request body and form limits. |
| `BEETS_CONFIG_CONTENT_MAX_CHARS` | 1 MiB | Largest `config.yaml` text the config routes accept. |
| `WEBCONTROL_THREADS` | `8` | Web server worker threads (1 to 64). |
| `WEBMANAGER_MISSING_SCAN_BUDGET_S` | `120` | Wall-clock seconds for Clean All's missing-file disk scan before it stops; raise for very large libraries, lower for fast local disks. A non-numeric value falls back to the default. |
| `BEETS_WEB_DURABLE_JOBS` | on when `WEB_MANAGER_DATA_DIR` is set | `1` or `0` forces durable job records on or off. |
| `BEETS_ENABLE_LEGACY_LOCAL_SCAN`, `BEETS_SCAN_STATE_FILE` | `0`, | Legacy local library scan switch and its state file. |
| `BEETS_WEB_URL` | `http://beets:8337` | See the retired settings under *Operator-only settings*. |
| `BEETS_ALLOWED_ROOTS`, `BEETS_WEBMANAGER_IMPORT_ROOTS` | | Comma-separated overrides of the `webmanager` plugin's `allowed_roots` and `import_roots`. |
| `PROVIDER_MAX_ATTEMPTS` | per provider | Lowers the retry limit of every provider. |
| `RECOVERY_ADVANCE_INTERVAL_SECONDS`, `RECOVERY_ADVANCE_RECHECK_FLOOR_SECONDS`, `RECOVERY_CARRIER_STATE_DIR` | `120`, `3600`, `WD/recovery_carriers` | Recovery advancer sweep interval (`0` turns it off); re-check floor — a stuck carrier whose staged inputs are unchanged is re-verified at most this often (`0` disables the floor = re-verify every tick); carrier state folder. A no-change sweep refreshes the rolling status (`GET /api/import/recovery/status`) without recording a Job History row. `RECOVERY_ADVANCE_CACHE_DIR` overrides where the rolling status + re-check checkpoint sidecars live (default: the metadata-cache root). |
| `ACOUSTID_MIN_INTERVAL_SECONDS` | `0.35` | Shortest time between AcoustID requests. |
| `AI_BATCH_AI_TIMEOUT`, `AI_BATCH_MAX_AI_WORKERS`, `AI_BATCH_STALE_SECONDS` | `180`, `3`, `300` | `AI_BATCH_AI_TIMEOUT` (minimum 30): age in seconds at which a running AI suggestion counts as stuck, so the batch's skip-stale control skips that folder. It is also saved in batch state as `ai_timeout_seconds`. It does not stop a request. `AI_BATCH_MAX_AI_WORKERS` (1 to 10): how many running folders batch status names, also saved as `ai_max_parallel`. It does not limit how many run. `AI_BATCH_STALE_SECONDS` (minimum 60): how long since its last heartbeat a running batch with no live worker counts as stale. |
| `AI_BATCH_STATE_DIR`, `AI_PENDING_REVIEW_FILE` | `WD/ai_batch_jobs`, `WD/ai_pending_review.json` | AI batch state locations. |
| `BEETS_SUBMISSION_DRAFTS` | `/config/submission_drafts.json` | Submission drafts file. |
| `IMPORT_REVIEW_AUTO_IMPORTS_FILE`, `IMPORT_TARGET_PREVIEW_CACHE_TTL` | `/config/import_review_auto_imports.json`, `20` | Import review record file, and import target preview cache seconds. |
| `IMPORT_SCAN_MAX_ENTRIES`, `IMPORT_SCAN_MAX_SECONDS` | `250000`, `120` | Limits for one import preview or folder check (files and folders read, and seconds). Past either limit the preview stops and says how much it covered instead of guessing; raise them for a larger downloads folder. Minimums 1000 and 5. Read at startup. |
| `UNMATCHED_DRAFT_DIR`, `METADATA_CACHE_DIR` | `WD/unmatched_drafts`, `/config/.cache/metadata` | Unmatched draft folder and metadata cache folder. |
| `RELEASE_ART_CACHE_MAX_MB` | `500` | Size cap of the cover-art cache in `METADATA_CACHE_DIR/release-art` (minimum 1). Art from Cover Art Archive or Discogs is downloaded there once per release group and served from disk; the oldest images are removed when the cap is passed. The cache is never written into album folders. |
| `MB_RELEASE_TRACKLIST_DISK_CACHE_TTL` | `604800` | MusicBrainz tracklist cache seconds. When MusicBrainz is unavailable, rate limited or times out, an older stored tracklist is still used (stale-if-error); `0` turns the disk cache, and that fallback, off. |
| `AUDIO_FFPROBE_TIMEOUT`, `AUDIO_FFPROBE_FAST_TIMEOUT`, `AUDIO_FFMPEG_TIMEOUT`, `AUDIO_DECODE_MD5_TIMEOUT` | `20`, `20`, `180`, `120` | Audio tool timeouts in seconds. |
| `MUSIC_FORMAT_PREFS_FILE`, `MUSIC_FORMAT_REPLACEMENT_STATUS_FILE` | `/config/music_format_preferences.json`, `/config/music_format_replacements.json` | Music format state files. |
| `MUSIC_FORMAT_REPLACEMENT_MAX_ATTEMPTS`, `MUSIC_FORMAT_REPLACEMENT_BACKOFF_SECONDS` | `3`, `900` | Replacement download attempts and wait between them. |
| `PLAYLIST_DOWNLOAD_ROOT`, `PLAYLIST_JOB_STATE_DIR` | see *Container paths* | Playlist download folder and job checkpoints. |
| `PLAYLIST_DOWNLOAD_BATCH_SIZE`, `PLAYLIST_DOWNLOAD_MAX_ROUNDS` | `0`, `8` | Tracks per download round (`0` means all) and most rounds per job. |
| `PLAYLIST_SLSKD_BUSY_RETRIES`, `PLAYLIST_SLSKD_TIMEOUT` | `3`, `90` | slskd retries and wait seconds per playlist track. |
| `PLAYLIST_MB_REPAIR_TITLE_SCORE`, `PLAYLIST_MB_REPAIR_ARTIST_SCORE`, `PLAYLIST_MB_REPAIR_MIN_MB_SCORE` | `0.86`, `0.68`, `70` | Lowest scores a playlist MusicBrainz repair accepts. |
| `PLAYLIST_CHANNEL_ARTIST_ALIASES` | built-in list | `Channel=Artist` pairs for channel names in playlist sources. |
| `PLAYLIST_WARM_INDEX` | `0` | Warms the playlist index at startup. |
| `PLEX_BEETS_MUSIC_ROOT` | `MUSIC_ROOT` | Library root as Beets sees it, for Plex path mapping. |
| `PLEX_MUSIC_ROOT` | | Single-value form of `PLEX_MUSIC_ROOTS`; also the fallback for `PLAYLIST_PATH_ROOT_ALIASES`. |
| `PLEX_SCAN_TIMEOUT`, `PLEX_INDEX_PAGE_SIZE`, `PLEX_INDEX_CACHE_TTL`, `PLEX_PLAYLIST_CHUNK_SIZE` | `90`, `500`, `600`, `200` | Plex scan timeout, index page size, index cache seconds, and playlist write chunk size (25 to 500). |
| `PLEX_SYNC_MIN_MATCH_RATIO`, `PLEX_SYNC_MAX_UNMATCHED_REPLACE` | `0.85`, `25` | `PLEX_SYNC_MIN_MATCH_RATIO`: when a playlist sync matches no track in Plex, path mapping is unverified and the ratio is below this, the sync reports a path mapping failure. `PLEX_SYNC_MAX_UNMATCHED_REPLACE`: when a Plex sync fails with more unmatched tracks than this, per-track Plex stamps are skipped and the failure is kept in the playlist summary. Neither limits changes to the Plex playlist. |
| `QBITTORRENT_FILTER`, `QBIT_PATH_ALIASES` | `errored`, | Torrent list filter for repair tools, and qBittorrent path mappings. |
| `QBITTORRENT_IMPORT_CATEGORY`, `QBITTORRENT_IMPORT_TAG` | (empty), (empty) | Optional limit for Import batches with the qBittorrent source: only torrents in this qBittorrent category and/or with this tag are imported (passed to qBittorrent's `torrents/info` as `category`/`tag`). Empty imports every completed torrent. Separate from `QBITTORRENT_CATEGORY`, whose `music` default would otherwise filter imports. The batch's source summary shows the filter used. Read at startup. |
| `TORRENT_SOURCE_ROOTS`, `QBIT_REPAIR_ALLOWED_ROOTS`, `ALLOW_TORRENT_SOURCE_MOVE` | `DOWNLOADS_ROOT`, `DOWNLOADS_ROOT`, `0` | See `DOWNLOADS_ROOT` under *Container paths*. |
| `SPOTIFLAC_INPUT_SOURCES`, `SPOTIFLAC_PIP_PACKAGE`, `SPOTIFLAC_TIMEOUT` | `soundcloud`, `SpotiFLAC`, `1200` | SpotiFLAC input sources and run timeout. `SPOTIFLAC_PIP_PACKAGE` is only the package name shown in SpotiFLAC status: runtime installs are disabled, so it installs nothing. |
| `YTDLP_PIP_PACKAGE`, `YTDLP_PIP_FALLBACK_PACKAGE`, `YTDLP_BGUTIL_PIP_PACKAGE` | `yt-dlp[default,curl-cffi]`, `yt-dlp[default]`, `bgutil-ytdlp-pot-provider==2.0.2` | Package names shown in yt-dlp status only. Runtime installs are disabled, so these install nothing; the image ships the tools. |
| `YTDLP_RUNTIME_BIN_DIR` | `/config/yt-dlp/bin` | Folder added to the front of `PATH` and searched for runtime tools. |
| `YTDLP_REQUIRE_YOUTUBE_AUTH`, `YTDLP_AUTH_SMOKE_URL`, `YTDLP_AUTH_SMOKE_TTL`, `YTDLP_YOUTUBE_TEST_URL` | `0`, built-in, `300`, built-in | YouTube authentication requirement and its test URLs. |
| `YTDLP_YOUTUBE_CLIENTS`, `YTDLP_YOUTUBE_IMPERSONATE` | built-in, `chrome` | YouTube client order and browser impersonation target. |
| `YTDLP_COOKIES_FROM_BROWSER`, `YTDLP_COOKIES_FROM_BROWSER_FALLBACK` | | Browser cookie stores for yt-dlp; they need `YTDLP_ALLOW_BROWSER_COOKIES`. |

## Beets config

The authoritative Beets config is `/config/config.yaml` (`BEETSDIR=/config`).

Beets runs inside Web Manager and reads this file as it is: `library:` and `directory:` name the database and the music folder, `plugins:` the plugins to load. Without a `config.yaml`, Beets uses `library: /config/musiclibrary.blb` and `directory:` = `MUSIC_ROOT` (`/music`) and reports `config_missing`; nothing is written. Web Manager adds `web` and `webmanager` to the plugin list and turns on `web.include_paths` in memory only; it never writes the file at startup and never installs anything into `/config/beetsplug`. `web` and `webmanager` always load, whatever `plugins:` or `disabled_plugins:` say, and the image's own copies of `webmanager` and `discpath` are used. Everything `config.yaml` makes Beets run (plugins, `pluginpath` modules, `hook` commands, plugin commands such as `convert`) runs in the Web Manager container, so the browser may change only an allowlist of settings: `import` (except `import.log` and `import.set_fields`), `match`, `paths`, `art_filename`, `ui`, `ignore`, the format/sort/naming scalars, `acoustid`, and the sections of the plugins it may add. It may add only `musicbrainz`, `fetchart`, `embedart`, `scrub`, `zero`, `ftintitle`, `fromfilename`, `mbsync`, `chroma`, `lastgenre`, `discogs`, `deezer`, `spotify`, `listenbrainz`, `lyrics`, `parentwork` and `discpath`, none of which runs a command or a user-written expression taken from `config.yaml`. Two of them still reach outside Beets: `chroma` runs the image's fixed `fpcalc` helper on each file it fingerprints, and `fetchart`'s `cover_art_url` source fetches the URL stored in a file's `cover_art_url` tag, which does not go through Web Manager's outbound policy. Removing a plugin is always allowed. `disabled_plugins` may be edited too: disabling more plugins is always allowed, and un-disabling plugins (or replacing a value that is not a list, such as `disabled_plugins: true`, with a list) is allowed only when every plugin that starts loading is one of the plugins above. A name outside that list is never removed from `disabled_plugins` from the browser (an `include:`d file may list it), replacing an invalid value is refused when the file has `include:`, and the new value must be a list of names or a string; anything else (for example un-disabling `hook` or `convert`) is refused. File-path and host keys inside those sections stay locked (`import.log`, `import.set_fields` (it can set any field, including a file's path), `musicbrainz.host`/`https`, `lyrics.lrcmux`, `lastgenre.whitelist`/`canonical`, `fetchart.fallback`, `discogs.tokenfile`, `spotify.tokenfile`). `replace` is locked too: its rules (by default, `/` and a leading `.` become `_`) are what keep `paths` and `art_filename` inside `directory`, so path templates stay editable only while `replace` is not, and only while the file has no `replace` or `include` of its own (a custom rule set is not checked, so with one, `paths` and `art_filename` are edited on the server too). Any other change (`pluginpath`, `include`, `hook`, `inline` fields, plugin command options such as `convert` or `replaygain`, `replace`, `directory`, `library`, ...) is refused with `CONFIG_CODE_EXECUTION_EDIT_REFUSED` (403). The rule applies to every Web Manager writer: the config editor's save and revert, and Setup's recommended-plugins edit. Settings that are already in the file and are not changed still load. Make any other edit in the file on the server. Restart Web Manager so Beets reads a change. Plugin network traffic (MusicBrainz, AcoustID, cover art) leaves from the Web Manager container through Beets' own clients, not through Web Manager's outbound policy.

The Settings page's config text editor (`GET/POST /api/config`, `POST /api/config/revert`) edits the file named by `BEETS_CONFIG` through `backend/config_manager.py`. Every save checks the revision, validates the YAML, makes a backup and writes atomically, all under one lock shared with Web Manager's own plugin edits to `config.yaml`. The backups (`config.yaml.bak` and `config.yaml.bak.<time>`) are created mode 0600 and are never written through a symlink. Only the newest 10 `config.yaml.bak.<time>` copies are kept; older ones are deleted on the next save. `config.yaml.bak` (the revert source) is always kept. A file that uses CRLF line endings keeps them when saved. The revision is an HMAC under a key that changes when Web Manager restarts, so it reveals nothing about the file's secrets; after a restart, reload the page before saving. Secrets are shown as `[REDACTED]`: values under secret-looking keys (the Beets secret keys plus any key ending in `key`, `pass` or `pwd`, starting with `auth`, or containing `token`, `secret`, `password`...), in any YAML form (flow mappings, anchors, `? key` entries, JSON), and passwords or `token`/`key`-style query parameters inside URLs. If a secret cannot be hidden reliably, the editor shows no content (`config_redaction_failed`). The editor fails closed rather than showing an empty config: it returns an error when the file is missing or the path is outside the Beets config directory. Restart Web Manager so Beets reads a change.

### `musicbrainz.data_source_mismatch_penalty` and strong matches

With more than one metadata source loaded (`musicbrainz` and `chroma`, as both shipped configs do), Beets 2.14 adds a `data_source` mismatch penalty (default 0.5) to the album and to every track of a candidate when the files carry no `data_source`, which is true of every new download. The penalty says nothing about the match, but on its own it puts a perfect MusicBrainz match at about 0.11, above `match.strong_rec_thresh` (0.04). Quiet imports then skip the folder: Stage 1 of the batch import and `POST /api/import` import nothing on Beets' strong match, and every folder needs the fingerprint path (Stage 2b) or Review. `config.yaml.example` and the starter config written on a fresh install set `musicbrainz: data_source_mismatch_penalty: 0.0`, which lifts the penalty for MusicBrainz candidates only; candidates from other sources (`deezer`, `discogs`) keep Beets' 0.5, so MusicBrainz stays preferred. Web Manager never changes an existing `config.yaml`. To get the same behaviour on an existing install, add the setting under `musicbrainz:` (Settings › config.yaml) and restart Web Manager. Pinned imports (Import with ID, Review confirm, downloads, Stage 2b) already leave this penalty out and do not need it.

Your own plugins can live in `/config/beetsplug` with that folder in `pluginpath:`, as before; they run inside the Web Manager container.

### Artist folders (`$canonical_artist`)

The webmanager plugin provides the path field `$canonical_artist`: `<current MusicBrainz name> (<artist MBID>)` of the album's first credited album artist (for a singleton, the first credited track artist), so every credit of one artist ("A feat. B", "A & C", a composer-first classical credit) lands in one folder (ADR 0008). The shipped templates in `config.yaml.example` and the starter `config.yaml` written on a fresh install start with it (`default`, `singleton`, `comp`, `albumtype_single`), for example `default: "$canonical_artist/$album (%left{$year,4})%if{$mb_releasegroupid, {$mb_releasegroupid$}}/$albumartist - $album - %right{00$track,2} - $title"`. The name follows your `replace:`, `asciify_paths` and `path_sep_replace` settings.

The field never falls back to the credit text. When the artist cannot be verified (no or invalid artist MBID, conflicting MBIDs, an MBID MusicBrainz does not know or merged, MusicBrainz down or rate limited, or a name too long for a filename), Web Manager holds the import and queues it for Review with the reason, and refuses to move the album. Names are cached in `WEB_MANAGER_DATA_DIR/canonical_artist_names.json`. A native `beet import` or `beet move` inside the container resolves the same way (one MusicBrainz artist lookup per new artist, then the shared cache in `WEB_MANAGER_DATA_DIR`) and holds or refuses what it cannot verify, including when `WEB_MANAGER_DATA_DIR` is unset (`resolver_unavailable`).

To use it in a custom template, start the entry with `$canonical_artist/`. Templates without it behave as before, and imports are held only when a path format uses the field. Setup's diagnostics show the live `paths:` (`beets_library.path_formats`).

**Upgrade migration.** Once, at the first start of the version that introduced it, Web Manager rewrites each `paths:` entry that starts with the old shipped component `$albumartist%if{$mb_albumartistid, ($mb_albumartistid),}/` to start with `$canonical_artist/`, and changes nothing else in the file. It backs the file up first as `config.yaml.bak-canonical-artist-<YYYYmmdd-HHMMSS>` (mode 600) and records the result in `WEB_MANAGER_DATA_DIR/beets_path_migration.json`; while that record exists it never runs again. Any other template is left alone, and the self-test warns `artist_path_template_custom`.

### What Web Manager changes in `config.yaml`, and what it only offers

At startup only the one-time artist-folder migration above, and nothing else without you asking. One edit is available as an explicit action. When it changes the file, it takes a timestamped `config.yaml.bak-<YYYYmmdd-HHMMSS>` backup (mode 600) next to it, writes atomically, keeps your comments, and responds with `restart_required: true`. Restart Web Manager afterwards. The POST route requires the CSRF token.

- **Recommended plugins.** `GET /api/setup/plugins/recommended` writes nothing. It returns the offered set (`musicbrainz`, `fetchart`, `embedart`, `scrub`, `zero`, `ftintitle`, `fromfilename`, `mbsync`, `chroma`, `lastgenre`, `discpath`: only plugins the browser may add, so not `mbsubmit` or `replaygain`), which of them are `configured` and `missing`, a unified `diff` of the change (secret values masked), and the file's `revision`. `POST /api/setup/plugins/recommended/apply` with `{"plugins": ["fetchart", ...], "revision": "<revision from the preview>"}` adds only the named plugins. An unknown or refused name or an empty list is rejected with HTTP 400 and nothing is written; a missing `revision` is HTTP 428 (`config_missing_revision`); a `config.yaml` changed since the preview, including a save that lands while the apply runs, is HTTP 409 (`config_revision_conflict`) and nothing is written; a missing `config.yaml` returns HTTP 409.

### `webmanager` plugin roots and what the plugin reports

From plugin 1.6.0, `/webmanager/status` reports Beets' own view of the library:

- `library_directory` (Beets' `directory:`) and `library_path` (Beets' `library:`);
- the effective `allowed_roots` and `import_roots`;
- `web_include_paths`;
- whether `fpcalc` and `ffmpeg` are on the container's `PATH` (`fpcalc_available`, `ffmpeg_available`).

The roots are configured in `config.yaml`:

- `webmanager.import_roots` (default `[/downloads]`): directories the plugin accepts imports from.
- `webmanager.allowed_roots`: directories the plugin may move or remove files in. When unset or empty, it is derived from Beets: the library `directory:` plus `import_roots`. A derived root that is `/`, the Beets config directory, one of its parents or a directory inside it is skipped (logged once in the Beets log); if `directory:` itself is skipped, the plugin falls back to its default roots. Set it only if you need something different. The `BEETS_ALLOWED_ROOTS` environment variable (comma-separated) overrides it.

Setup compares these with Web Manager's own mounts. It changes nothing, but it warns when:

- `music_root_mismatch`: Beets' `directory:` is not Web Manager's `MUSIC_ROOT` (the self-test reports the same as `library_dir_mismatch` and refuses library changes).
- `downloads_root_not_import_root`: `DOWNLOADS_ROOT` is not inside any `webmanager.import_roots`, so the plugin would reject imports from it.
`/api/health` reports Web Manager liveness plus Beets' self-test (`"beets": {"ok": ..., "codes": [...]}`); the shipped Compose healthcheck fails while `beets.ok` is false. `/health/ready` and `/api/setup/status` call `BeetsAdapter.get_plugin_status()`/`get_stats()` (the `webmanager` plugin's handshake, in-process) and fail closed when Beets did not start.

### Item pagination is not real upstream pagination (known limitation)

`BeetsAdapter.get_items_page()` (used by `GET /api/library/items` and similar paged reads) does not have a real bounded query to page against: Beets' own `beetsplug.web` `GET /item/` always returns the entire library, with no `offset`/`limit` support. Web Manager therefore fetches the full item list and slices it in Python. This is deliberately not disguised as real pagination -- the response shape (`items`/`offset`/`limit`/`returned`/`total`) is honest about `total` being the whole library, not an upstream-reported page count.

To avoid re-fetching the whole library on every single page request within one browsing session or workflow, `BeetsAdapter` caches the full item list for a short, bounded TTL (`_ITEMS_PAGE_CACHE_TTL_SECONDS`, 5 seconds). This is a latency/load mitigation only -- it does not make the underlying operation real pagination, and the short TTL is intentional so a concurrent import/modify becomes visible again within a few seconds. Building a custom SQL/pagination endpoint against `musiclibrary.blb` to fix this properly is explicitly out of scope: Beets Web Manager does not become a second owner of the Beets database (see `docs/ARCHITECTURE.md`'s non-negotiable rules). If upstream Beets ever adds real `beetsplug.web` pagination, `get_items_page()` should be updated to use it directly instead of this workaround.

## Authentication and sessions

First-run setup (`POST /api/setup/first-run`) creates the administrator credential and establishes a session in one step; `POST /api/setup/complete` (also session-authenticated at that point) validates Beets connectivity and atomically marks setup done. Both are cross-process-safe: `.setup_complete` is created with `O_CREAT|O_EXCL`, so only one completion request can ever succeed even if this deployment model ever changed from its current single-process Waitress server.

Session cookies are `HttpOnly` and `SameSite=Lax`. They are `Secure` only when `BEETS_WEB_SESSION_COOKIE_SECURE=1`: the app does not detect HTTPS itself, so set it when the UI is served over HTTPS. It is operator-only and not forwarded from the stack `.env`: add it under the Web Manager service's `environment:` and recreate the container. `remember=false` produces a browser-session cookie (cleared on browser close); `remember=true` produces a persistent cookie with a `BEETS_WEB_SESSION_HOURS`-hour lifetime (default 168 = 7 days). State-changing requests (`POST`/`PUT`/`PATCH`/`DELETE`) are additionally checked for same-origin intent (`Origin`/`Referer`/`Sec-Fetch-Site` plus an `X-Beets-CSRF: 1` header) unless an explicit `Authorization: Bearer`/`Basic` header is present, since a script presenting its own credential is not a browser CSRF target.

## MusicBrainz is a Beets plugin (Beets 2.4 and later)

Since Beets 2.4, MusicBrainz autotagging is the `musicbrainz` plugin and must be listed in `plugins:`. Without it the importer finds no candidates, so every quiet import skips its albums ("not matched; left in place for review"). Web Manager treats it as a required plugin but never adds it to your `config.yaml` or in memory: list it in `plugins:` (`config.yaml.example` and the starter config the setup wizard writes both do). A config carried over from Beets older than 2.4, or written by the v0.17.0 setup wizard, may lack it. When Beets did not load it, `/api/health` carries the code `musicbrainz_not_loaded`, the plugin report shows `musicbrainz` unhealthy (`all_required_healthy: false`), `/api/setup/status` has a blocking reason, and its `integrations.musicbrainz.state` is `installed_but_disabled` instead of `connected` (its `note` is the plugin's cause-specific note). Setup still completes: `POST /api/setup/complete` returns `warnings` with `musicbrainz_not_loaded` instead of refusing, because the in-app fix needs a signed-in admin. To fix it, use **Enable MusicBrainz** on System (after setup; not offered in the wizard), or add `musicbrainz` to `plugins:` in Settings › config.yaml, then restart Web Manager. If it is listed but still not loaded, `disabled_plugins: [musicbrainz]` or the deprecated `musicbrainz.enabled: no` switches it off: remove that setting; the musicbrainz plugin note and the self-test message name every step that applies. A config with no `plugins:` key loads Beets' default list, which holds `musicbrainz`. The same edit is available as an API: `GET /api/setup/plugins/recommended` previews it and `POST /api/setup/plugins/recommended/apply` with `{"plugins": ["musicbrainz"]}` writes it after a timestamped backup. It offers only `musicbrainz` and the recommended plugins the browser may add, and when the file has no `plugins:` key it lists `musicbrainz` too, so the default is kept. `GET /api/setup/plugins/recommended?plugins=musicbrainz` previews exactly what the apply for that list writes (`missing`, `would_change`, `diff`, and the file's `revision`); an unknown or refused name is a 400. The apply body must carry that `revision`: without one the answer is 428 (`config_missing_revision`), and if `config.yaml` changed since the preview it is 409 (`config_revision_conflict`) and nothing is written. The apply answer carries `message` with the restart instruction whenever `restart_required` is true. The plugin report's `musicbrainz` entry and `/api/setup/status`'s `integrations.musicbrainz` carry `cause`: `not_listed`, `disabled_plugins`, `enabled_false`, `listed_not_loaded`, `config_invalid` (`disabled_plugins:` is neither a list nor a string), or `null` when it is loaded. When several apply, `cause` is the first in that order and the note lists every step.

Beets reads `config.yaml` only when Web Manager starts, so no change to it (a plugin added or removed included) takes effect until you restart Web Manager: **Restart app** in the top-right menu, or restart the container. Saving or reverting in the config.yaml editor answers `restart_required: true` with that instruction, and until the restart the plugin report says a newly listed plugin is enabled but not loaded.

The plugin report (`/api/plugins/status`) shows `musicbrainz` as enabled and loaded only when Beets really lists and loads it. `/api/setup/status`'s `integrations.musicbrainz` still reports Beets-engine/plugin-loader health (`connected` / `unavailable` / `plugin_loader_failed`), and every integration entry carries a `category` field (`service` for MusicBrainz/AcoustID/AI/Plex/Lidarr/SLSKD, `beets_plugin` for togglable Beets plugins) so the UI can render them as distinct groups. MusicBrainz lookups, matching, and review never depend on any AI provider credential being configured.

## Submission and fingerprinting terms

- Fingerprinting: local audio fingerprint generation through Chroma/fpcalc in Beets, inside the Web Manager container.
- AcoustID lookup: querying AcoustID for candidate recordings from a fingerprint.
- `submit`: Beets/Chroma command for AcoustID submission readiness. Requires Chroma loaded and the command registered.
- `mbsubmit`: MusicBrainz submission command readiness. It is independent of `submit`.

## Beets version

The Beets version is part of the Web Manager image: `requirements.txt` pins `beets==2.14.1` (with `requirements-dev.txt` and `backend/beets_embedded.PINNED_BEETS_VERSION`, which a test keeps equal), and the self-test refuses to open the library with any other version (`beets_version_mismatch`). A newer Beets therefore never reaches you unannounced: it arrives as a Dependabot or maintainer PR that moves the pin, re-runs the embedded-Beets acceptance (`stock-beets-acceptance` CI job) against it, and is listed in the CHANGELOG. Past upstream Beets releases changed behavior Web Manager depends on (Beets 2.13 renamed `genre` to `genres`; Beets 2.14 changed relative paths), so the version never floats. The scheduled `beets-latest-canary` workflow runs the same acceptance against the newest Beets on PyPI every week so upstream breakage is seen before a pin bump; it is informational and never blocks a merge.

Beets Web Manager builds and publishes exactly one image, `ghcr.io/iranman/beets-web-manager`. A release that moves the Beets pin on a deployment with an existing library needs the backup/upgrade/rollback procedure in `docs/BEETS_ENGINE_MIGRATION.md` -- newer Beets releases can perform an automatic, one-time, non-reversible database schema migration on first open.

## Music Format Preferences and rejected downloads

Settings > Music Format Preferences decides which audio an import or download may bring in. The preferences are stored in `MUSIC_FORMAT_PREFS_FILE` (default `/config/music_format_preferences.json`). Saving through `POST /api/settings/music-format` requires the `revision` from the last `GET` as `expected_revision`: a stale revision gets 409 and a missing one 428, so a second tab cannot overwrite a newer save. The defaults are:

- **Accepted channel layouts:** stereo, 2.1 and Dolby Atmos. Mono, 5.1 and 7.1 are rejected, and so is any other channel count unless you set a custom maximum.
- **Accepted formats:** FLAC, MP3, AAC, E-AC-3 and TrueHD. Every other format is rejected, including WAV, ALAC, Opus and Ogg Vorbis.
- A file whose channel layout cannot be determined, or that ffprobe cannot inspect, is rejected too.
- **Rejected downloads:** Quarantine.

Folder imports (`POST /api/import`), imports with a MusicBrainz ID, disk re-imports, AI imports, import review, album downloads and playlist downloads check every audio file before Beets imports it. When a file is rejected:

- **The source is outside `MUSIC_ROOT`** (for example under `/downloads`): with "Quarantine", the rejected file is **moved** out of its folder to `MUSIC_FORMAT_QUARANTINE_DIR/<YYYYMMDD>/<file name>`. A name that is already taken gets `-<unix time>` added. With "Delete", the file is deleted. Only the rejected audio files are handled; other files in the folder stay where they are. The import stops (a playlist download skips that track instead), and the job log names each file and where it went (`Rejected download quarantined: …`).
- **The source is a preserved torrent source** (a folder under `TORRENT_SOURCE_ROOTS`, which defaults to `DOWNLOADS_ROOT`, that the app did not create, unless `ALLOW_TORRENT_SOURCE_MOVE=1`; the same rule that makes imports copy instead of move): the rejected file is **left in place** under both "Quarantine" and "Delete", so a torrent client keeps seeding it. The import still stops, and the job log says `Rejected download left in place (file is a preserved torrent source that may still be seeding): <file>`. Folder imports, imports with a MusicBrainz ID and AI imports apply the rule to the source folder, so a rejected file and its import agree; other paths apply it to the file. If Web Manager cannot evaluate the rule, it also leaves the file in place. App-created downloads (album downloads staged under `DOWNLOADS_ROOT/_beets_missing_import`, playlist downloads) are still quarantined or deleted.
- **The source is inside `MUSIC_ROOT`:** nothing is moved or deleted. The files are marked "Needs replacement" and the import stops.
- **The file could not be inspected** (ffprobe timed out, could not run, or returned unreadable output): this is not a rejection. Folder, MusicBrainz-ID, AI and import-review imports leave the file in place, do not mark it "Needs replacement", and stop with "Audio inspection did not complete … retry the import later". A file that ffprobe reads and reports as damaged is still rejected. Timeouts usually mean storage or the host is busy (for example right after a stack restart); retry later, or raise `AUDIO_FFPROBE_TIMEOUT` / `AUDIO_FFPROBE_FAST_TIMEOUT`.

| Variable | Default | Meaning |
|---|---|---|
| `MUSIC_FORMAT_QUARANTINE_DIR` | `/config/music_format_quarantine` | Where rejected downloads are moved. In the shipped Compose files, Web Manager's `/config` is the Beets config folder (`BEETS_CONFIG_PATH`, default `./beets`), so the files end up on the host in `<Beets config folder>/music_format_quarantine/`. It is operator-only: set it in the Web Manager service's `environment:` block (`docker-compose.yml` does not forward it from the Compose `.env`) and recreate the container. |

The quarantine move is not a library transaction. It does not appear on the Transactions page and cannot be rolled back there. Nothing empties the quarantine folder. To use a quarantined file, move it back yourself, change the preferences so that it is accepted, and import again.

## Library location and unattended duplicate deletion

- `MUSIC_ROOT` — where the Beets library is mounted inside the Web Manager container (default `/music`). Every shipped compose file mounts this path and now also sets the variable explicitly. It is the only setting for the library location. The setup and System page "Music Library" check tests this path inside the Web Manager container. It blocks setup only when the path is missing or unreadable; a read-only mount is fine. Web Manager uses the absolute item paths Beets reports, so `MUSIC_ROOT` must be the same path as Beets' `directory:` in the `beets` container. It is a container-side variable (layer 3 above): change it under the `beets-web-manager` service's `environment:` together with the volume target.
- Unattended (scheduled) duplicate deletion is a separate, explicit authorization, **off by default**. It is stored in `web-manager-data/duplicate_cleanup_authorization.json` and changed only through `POST /api/dedup/unattended-cleanup` (enabling requires the confirmation phrase `ENABLE UNATTENDED DUPLICATE DELETION`) or the Duplicate Files panel. Changing `MUSIC_ROOT` or any other setting never enables it. While it is off, the maintenance duplicate step still scans, fingerprint-verifies and records a review proposal (both paths, sizes, Recording IDs, fingerprint evidence, release slot, which copy is kept) but deletes nothing. `POST /api/dedup/maintenance-run` runs that step on its own.
