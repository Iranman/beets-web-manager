#!/usr/bin/env bash
# Back up a Beets Web Manager stack's state: the Beets library database,
# Beets config.yaml and plugin files, and Web Manager's own state directory
# (/web-manager-data: settings, login, sessions key, audit trail).
#
# It does NOT back up your music files -- use your storage's own
# snapshot/backup tooling for those.
#
# Run it on the Docker host, from your stack directory (the directory with
# docker-compose.yml), or point it at the host folders explicitly:
#
#   ./backup.sh                                    # ./beets + ./web-manager
#   ./backup.sh --beets-config /srv/beets --web-manager-data /srv/web-manager --out /srv/backups
#
# Options (or the environment variable in brackets):
#   --beets-config DIR       host folder mounted at /config     [BEETS_CONFIG_DIR, default ./beets]
#   --web-manager-data DIR   host folder mounted at /web-manager-data
#                                                               [WEB_MANAGER_DATA_DIR, default ./web-manager]
#   --out DIR                where the .tar.gz is written       [BACKUP_DIR, default ./backups]
#   --metadata-cache DIR     host folder of Web Manager's metadata cache (METADATA_CACHE_DIR in
#                            the container, default /config/.cache/metadata)
#                                                               [METADATA_CACHE_HOST_DIR,
#                                                                default <beets config>/.cache/metadata]
#   --beets-stopped          you have stopped Web Manager, which runs Beets (needed only
#                            when neither the sqlite3 tool nor python3 is installed)
#
# The database is copied with SQLite's online backup API (the `sqlite3`
# command's .backup, or python3's sqlite3 module, both opening the database
# read-only), so it is consistent even while Beets is running and writes
# that are still in the -wal file are included. Without either tool the
# script copies the file only when you confirm Beets is stopped and the WAL
# is empty. The live database is never modified.
#
# Every backup verifies itself before it counts: the finished archive is
# extracted into a private temporary folder next to it, every file is checked
# against MANIFEST.txt, the restored Web Manager file list is compared with
# what was copied, and every restored SQLite database (the Beets library and
# Web Manager's own) must pass PRAGMA integrity_check. Any failure fails the
# backup (exit status non-zero) and removes the archive; the temporary folder
# is removed on success and on failure. The output names no file contents:
# only counts, ok/FAILED lines, names of missing files, and sha256:-labelled
# digests of the archive, the database copy and this script.
#
# The archive contains secrets (Web Manager's API token, password hash and
# session key, the Beets plugin key). It is written with mode 600.
set -euo pipefail

BEETS_CONFIG_DIR="${BEETS_CONFIG_DIR:-./beets}"
WEB_MANAGER_DATA_DIR="${WEB_MANAGER_DATA_DIR:-./web-manager}"
METADATA_CACHE_HOST_DIR="${METADATA_CACHE_HOST_DIR:-}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
BEETS_STOPPED=0
# Test hook: force one database copy method (sqlite3 | python | stopped).
FORCE_METHOD="${BWM_BACKUP_FORCE_METHOD:-}"

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --beets-config) BEETS_CONFIG_DIR="${2:?--beets-config needs a directory}"; shift 2 ;;
    --web-manager-data) WEB_MANAGER_DATA_DIR="${2:?--web-manager-data needs a directory}"; shift 2 ;;
    --metadata-cache) METADATA_CACHE_HOST_DIR="${2:?--metadata-cache needs a directory}"; shift 2 ;;
    --out) BACKUP_DIR="${2:?--out needs a directory}"; shift 2 ;;
    --beets-stopped) BEETS_STOPPED=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 1 ;;
  esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

[ -d "${BEETS_CONFIG_DIR}" ] || fail "Beets config folder not found: ${BEETS_CONFIG_DIR}
  This is the host folder mounted at /config (default ./beets in the stack directory).
  Run from your stack directory, or pass --beets-config <dir> / set BEETS_CONFIG_DIR."
[ -d "${WEB_MANAGER_DATA_DIR}" ] || fail "Web Manager data folder not found: ${WEB_MANAGER_DATA_DIR}
  This is the host folder mounted at /web-manager-data (default ./web-manager).
  Pass --web-manager-data <dir> / set WEB_MANAGER_DATA_DIR."

DB="${BEETS_CONFIG_DIR}/musiclibrary.blb"
STAMP="$(date -u +%Y%m%d-%H%M%S)"  # UTC, so names sort the same on every host
NAME="beets-backup-${STAMP}"
umask 077
mkdir -p "${BACKUP_DIR}"
ARCHIVE="${BACKUP_DIR}/${NAME}.tar.gz"
[ ! -e "${ARCHIVE}" ] || fail "${ARCHIVE} already exists; wait a second and run again"
WORK="" VERIFY="" OWN_ARCHIVE="" DONE=""
# On any exit, drop the private staging and verification folders. On a
# *failed* exit (DONE unset) also drop the archive this run started writing,
# so a failed or unverified run never leaves a misleading backup behind (#449).
cleanup() {
  [ -z "${WORK}" ] || rm -rf "${WORK}"
  [ -z "${VERIFY}" ] || rm -rf "${VERIFY}"
  if [ -z "${DONE}" ] && [ -n "${OWN_ARCHIVE}" ]; then rm -f "${ARCHIVE}"; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
WORK="$(mktemp -d "${BACKUP_DIR}/.${NAME}.XXXXXX")"
STAGE="${WORK}/${NAME}"
mkdir -p "${STAGE}/beets" "${STAGE}/web-manager-data"

pick_method() {
  if [ -n "${FORCE_METHOD}" ]; then echo "${FORCE_METHOD}"; return; fi
  if command -v sqlite3 >/dev/null 2>&1; then echo sqlite3; return; fi
  if command -v python3 >/dev/null 2>&1 && python3 -c 'import sqlite3' 2>/dev/null; then echo python; return; fi
  echo stopped
}

METHOD="none"
if [ -f "${DB}" ]; then
  METHOD="$(pick_method)"
  # sqlite3's dot-commands take a single-quoted argument with no escaping, so
  # a ' in the destination path would break (or redirect) the .backup target.
  # Use the Python online backup for such paths, which passes them as data.
  case "${STAGE}" in
    *"'"*)
      if [ "${METHOD}" = sqlite3 ]; then
        if command -v python3 >/dev/null 2>&1 && python3 -c 'import sqlite3' 2>/dev/null; then
          METHOD=python
        else
          fail "the backup folder path contains a single quote ('), which the sqlite3 command cannot handle safely.
  Choose a backup folder without ' (--out <dir>), or install python3."
        fi
      fi
      ;;
  esac
  case "${METHOD}" in
    sqlite3)
      sqlite3 -readonly "${DB}" ".backup '${STAGE}/beets/musiclibrary.blb'"
      CHECK="$(sqlite3 "${STAGE}/beets/musiclibrary.blb" 'PRAGMA quick_check;')"
      ;;
    python)
      CHECK="$(python3 - "${DB}" "${STAGE}/beets/musiclibrary.blb" <<'PYEOF'
import sqlite3, sys, urllib.parse
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(src_path), uri=True, timeout=30)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    print(dst.execute("PRAGMA quick_check;").fetchone()[0])
finally:
    dst.close()
    src.close()
PYEOF
)"
      ;;
    stopped)
      WAL="${DB}-wal"
      [ "${BEETS_STOPPED}" -eq 1 ] || fail "Neither the sqlite3 command nor python3 is installed, so the database
  can only be copied while Beets is stopped. Stop Web Manager (docker compose stop),
  re-run with --beets-stopped, then start it again (docker compose start).
  Or install sqlite3 to back up while Beets runs."
      if [ -s "${WAL}" ]; then
        fail "${WAL} is not empty, so Beets is still running or did not close the database
  cleanly. Stop Web Manager and try again (or install sqlite3)."
      fi
      cp -p "${DB}" "${STAGE}/beets/musiclibrary.blb"
      CHECK="not checked (no sqlite tool)"
      ;;
    *) fail "unknown database copy method: ${METHOD}" ;;
  esac
  case "${CHECK}" in
    ok|"not checked (no sqlite tool)") : ;;
    *) fail "the database copy failed its integrity check: ${CHECK}" ;;
  esac
else
  echo "Note: no ${DB} yet (empty library) -- backing up configuration only." >&2
fi

# Beets configuration and the plugin files Web Manager provisions.
for f in config.yaml .webmanager_api_key; do
  if [ -f "${BEETS_CONFIG_DIR}/${f}" ]; then cp -p "${BEETS_CONFIG_DIR}/${f}" "${STAGE}/beets/"; fi
done
if [ -d "${BEETS_CONFIG_DIR}/beetsplug" ]; then cp -Rp "${BEETS_CONFIG_DIR}/beetsplug" "${STAGE}/beets/"; fi
# Legacy JSON state some older installs kept in /config.
mkdir -p "${STAGE}/beets/state"
find "${BEETS_CONFIG_DIR}" -maxdepth 1 -name "*.json" -exec cp -p {} "${STAGE}/beets/state/" \;

# The two trash folders in the metadata cache hold real artwork and files that
# art rebuilds and folder cleanups moved out of the library (not cache copies),
# so they are backed up as they are, into metadata-trash/<name>. The rest of the
# metadata cache is re-downloadable and is not backed up.
METADATA_CACHE_HOST_DIR="${METADATA_CACHE_HOST_DIR:-${BEETS_CONFIG_DIR}/.cache/metadata}"
TRASH_DIRS=()
for t in album-art-rebuild-trash album-folder-cleanup-trash; do
  src="${METADATA_CACHE_HOST_DIR}/${t}"
  [ -e "${src}" ] || [ -L "${src}" ] || continue
  { [ -d "${src}" ] && [ ! -L "${src}" ]; } || fail "${src} is not a folder"
  mkdir -p "${STAGE}/metadata-trash"
  cp -RPp -- "${src}" "${STAGE}/metadata-trash/" || fail "could not copy ${src}"
  # The name list the archive must hold (checked after the round trip below).
  ( cd "${src}" && find . -mindepth 1 -print ) | LC_ALL=C sort > "${WORK}/trash-${t}.list" \
    || fail "could not list ${src}"
  TRASH_DIRS+=("${t}")
  echo "metadata_trash ${t}: $(wc -l < "${WORK}/trash-${t}.list" | tr -d ' ') entries copied"
done
[ "${#TRASH_DIRS[@]}" -gt 0 ] || echo "metadata_trash: no trash folders present"

# Web Manager's own state, copied file by file (not with tar). The app
# rewrites files there all the time: job records in jobs/, transaction records
# in transactions/ (the scheduled playlist sync writes thousands), and its own
# SQLite databases in WAL mode, whose -wal/-shm side files appear and vanish.
# GNU tar fails such a folder with "file changed as we read it" (exit 1). Do
# NOT answer that by silencing tar's file-changed warning or by accepting tar's
# exit 1: that would also hide a real torn copy (tests/test_backup_restore_scripts.py
# fails if either comes back). Instead every file is copied so that a change
# is detected and handled:
#   - Web Manager's SQLite databases (*.db, *.sqlite, *.sqlite3 with a SQLite
#     header) go through SQLite's online backup API (read-only; everything
#     committed, including what is still in the -wal, is in the copy) and the
#     copy must pass PRAGMA integrity_check. Their own -wal and -shm are left
#     out: the copy already holds their committed content.
#   - Every other file is read with cat. Writers replace records by renaming a
#     complete temp file over them, so the one file cat opened is complete. A
#     file changed in place while it was read (same inode, different size or
#     mtime afterwards) is read again; if it keeps changing the backup fails.
#   - A file deleted between listing and copying is skipped (the app removes
#     its own temp files) and counted. Any other read error is fatal.
# Left out on purpose: *.lock files and folders (resource lock heartbeats),
# *.tmp files (every Web Manager writer writes a temp file and renames it into
# place, so the record itself is copied), jobs/ subfolders (only the top-level
# jobs/<id>.json records are kept), and a leftover musiclibrary.blb a very old
# version created at the top (never used now).
# Without python3 or sqlite3 (then Web Manager must be stopped, see
# --beets-stopped) the databases are plain files and their side files are kept.
WMD_SQLITE=""
if command -v python3 >/dev/null 2>&1 && python3 -c 'import sqlite3' 2>/dev/null; then WMD_SQLITE=python
elif command -v sqlite3 >/dev/null 2>&1; then WMD_SQLITE=sqlite3; fi

stat_id() {  # "dev:inode|size|mtime" of a file, or fail if it is gone
  stat -c '%d:%i|%s|%y' -- "$1" 2>/dev/null || stat -f '%d:%i|%z|%Fm' -- "$1" 2>/dev/null
}

copy_file() {  # <src> <dst>: 0 copied, 2 vanished; fails the backup otherwise
  local s1 s2 err try
  for try in 1 2 3 4 5; do
    s1="$(stat_id "$1")" || return 2
    if err="$(cat -- "$1" 2>&1 > "$2")"; then
      s2="$(stat_id "$1")" || return 0            # deleted after a complete read
      [ "${s1}" = "${s2}" ] && return 0
      [ "${s1%%|*}" != "${s2%%|*}" ] && return 0    # renamed over: cat read the old complete file
      sleep 1                                      # changed in place while read: read again
    elif stat_id "$1" >/dev/null; then
      fail "could not copy ${1}: ${err}"
    else
      rm -f -- "$2"; return 2
    fi
  done
  fail "${1} kept changing while it was read; try the backup again when Web Manager is idle"
}

wmd_db_copy() {  # <live db> <staged copy>: SQLite online backup, then integrity_check
  local check
  if [ "${WMD_SQLITE}" = python ]; then
    check="$(python3 - "$1" "$2" <<'PYEOF'
import sqlite3, sys, urllib.parse
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(src_path), uri=True, timeout=30)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
    print("\n".join(r[0] for r in dst.execute("PRAGMA integrity_check;").fetchall()))
finally:
    dst.close()
    src.close()
PYEOF
)" || fail "could not back up the database ${1}"
  else
    case "$1$2" in *"'"*) fail "the path of ${1} contains a single quote ('); install python3 to back it up" ;; esac
    sqlite3 -readonly "$1" ".backup '$2'" || fail "could not back up the database ${1}"
    check="$(sqlite3 "$2" 'PRAGMA integrity_check;')"
  fi
  [ "${check}" = ok ] || fail "the copy of ${1} failed its integrity check"
  chown --reference="$1" "$2" 2>/dev/null || :; chmod --reference="$1" "$2" 2>/dev/null || :
  touch -r "$1" "$2" 2>/dev/null || :
  echo "web_manager_db ${1#"${WEB_MANAGER_DATA_DIR}/"}: online backup, integrity_check ok"
}

is_sqlite() { [ "$(head -c 15 -- "$1" 2>/dev/null)" = "SQLite format 3" ]; }

# The databases first, so their -wal/-shm are known before the walk meets them.
# Listings go to files first, so a folder find cannot read fails the backup.
WMD_DBS=()
if [ -n "${WMD_SQLITE}" ]; then
  ( cd "${WEB_MANAGER_DATA_DIR}" && find . -path ./jobs -prune -o -type f \
      \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0 ) > "${WORK}/dbs.find" \
    || fail "could not list ${WEB_MANAGER_DATA_DIR}"
  while IFS= read -r -d '' f; do
    if is_sqlite "${WEB_MANAGER_DATA_DIR}/${f}"; then WMD_DBS+=("${f}"); fi
  done < "${WORK}/dbs.find"
fi
is_wmd_db() { local x; for x in ${WMD_DBS[@]+"${WMD_DBS[@]}"}; do [ "${x}" = "$1" ] && return 0; done; return 1; }

# What was copied ("<type> <path>" per entry), compared with the archive below.
COPIED="${WORK}/web-manager-data.list"
: > "${COPIED}"
VANISHED=0
WMD_OUT="${STAGE}/web-manager-data"
JOBS_DIR="${WEB_MANAGER_DATA_DIR}/jobs"
if [ -d "${JOBS_DIR}" ] && { [ ! -r "${JOBS_DIR}" ] || [ ! -x "${JOBS_DIR}" ]; }; then
  fail "cannot read the job records folder ${JOBS_DIR}"
fi
( cd "${WEB_MANAGER_DATA_DIR}" && find . -mindepth 1 -print0 ) > "${WORK}/wmd.find" \
  || fail "could not list everything under ${WEB_MANAGER_DATA_DIR}"
while IFS= read -r -d '' p; do
  rel="${p#./}" src="${WEB_MANAGER_DATA_DIR}/${p#./}" dst="${WMD_OUT}/${p#./}"
  case "/${rel}/" in *.lock/*) continue ;; esac  # a *.lock file or folder, or inside one
  case "${rel}" in *.tmp) [ -d "${src}" ] || continue ;; esac  # a writer's temp file (renamed into place)
  case "${rel}" in
    musiclibrary.blb|musiclibrary.blb-wal|musiclibrary.blb-shm) continue ;;
    jobs/*/*) continue ;;
    jobs/*) if [ -d "${src}" ] || [ "${rel##*.}" != json ]; then continue; fi ;;
  esac
  if [ -L "${src}" ]; then
    cp -P -- "${src}" "${dst}" || fail "could not copy the link ${src}"
    echo "l ${rel}" >> "${COPIED}"
  elif [ -d "${src}" ]; then
    mkdir -p -- "${dst}"; chown --reference="${src}" "${dst}" 2>/dev/null || :; chmod --reference="${src}" "${dst}" 2>/dev/null || :
    echo "d ${rel}" >> "${COPIED}"
  elif [ -f "${src}" ]; then
    if is_wmd_db "${p}"; then wmd_db_copy "${src}" "${dst}"; echo "f ${rel}" >> "${COPIED}"; continue; fi
    case "${p}" in *-wal|*-shm) if is_wmd_db "${p%-*}"; then continue; fi ;; esac
    rc=0; copy_file "${src}" "${dst}" || rc=$?
    if [ "${rc}" -eq 2 ]; then VANISHED=$((VANISHED + 1)); continue; fi
    chown --reference="${src}" "${dst}" 2>/dev/null || :; chmod --reference="${src}" "${dst}" 2>/dev/null || :
    touch -r "${src}" "${dst}" 2>/dev/null || :
    echo "f ${rel}" >> "${COPIED}"
  elif [ -e "${src}" ]; then
    echo "Note: skipped ${rel} (not a regular file, folder or link)" >&2
  else
    VANISHED=$((VANISHED + 1))  # deleted after listing
  fi
done < "${WORK}/wmd.find"
# Folder timestamps last (copying into them changed them).
( cd "${WEB_MANAGER_DATA_DIR}" && find . -mindepth 1 -type d -print0 ) | while IFS= read -r -d '' p; do
  [ -d "${WMD_OUT}/${p#./}" ] && touch -r "${WEB_MANAGER_DATA_DIR}/${p#./}" "${WMD_OUT}/${p#./}" 2>/dev/null || :
done
echo "web_manager_data: $(grep -c '^f ' "${COPIED}" || :) files copied, ${VANISHED} removed by the app while copying"

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }

{
  echo "created=${STAMP} (UTC)"
  echo "database_method=${METHOD}"
  echo "database_check=${CHECK:-n/a}"
  echo "beets_config_dir=${BEETS_CONFIG_DIR}"
  echo "web_manager_data_dir=${WEB_MANAGER_DATA_DIR}"
  ( cd "${STAGE}" && find . -type f ! -path ./MANIFEST.txt -print | LC_ALL=C sort | while IFS= read -r f; do
      sha256 "$f"
    done )
} > "${STAGE}/MANIFEST.txt"

OWN_ARCHIVE=1
tar -czf "${ARCHIVE}" -C "${WORK}" "${NAME}"
chmod 600 "${ARCHIVE}"

# --- Self-verification: restore the archive privately and check it. -----------
vfail() { echo "verify: FAILED -- $*" >&2; fail "the backup failed its self-verification; the archive was removed"; }
db_verify() {  # <label> <restored db> [counts]: integrity_check (+ album/item counts)
  local out
  if [ -z "${WMD_SQLITE}" ]; then echo "verify $1: integrity_check not run (no sqlite tool)"; return 0; fi
  if [ "${WMD_SQLITE}" = python ]; then
    out="$(python3 - "$@" <<'PYEOF'
import sqlite3, sys, urllib.parse
label, path, counts = sys.argv[1], sys.argv[2], len(sys.argv) > 3
try:
    con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True)
    try:
        res = [r[0] for r in con.execute("PRAGMA integrity_check;")]
        if res != ["ok"]:
            print("integrity_check FAILED (%d problem(s))" % len(res)); sys.exit(1)
        line = "integrity_check ok"
        if counts:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for t in ("albums", "items"):
                if t in tables:
                    line += " %s=%d" % (t, con.execute("SELECT count(*) FROM %s" % t).fetchone()[0])
        print(line)
    finally:
        con.close()
except sqlite3.Error as exc:
    print("integrity_check FAILED (%s)" % type(exc).__name__); sys.exit(1)
PYEOF
)" || vfail "$1: ${out}"
  else
    out="$(sqlite3 -readonly "$2" 'PRAGMA integrity_check;' 2>/dev/null)" || out="unreadable"
    [ "${out}" = ok ] || vfail "$1: integrity_check FAILED"
    out="integrity_check ok"
    if [ $# -gt 2 ]; then
      local t n
      for t in albums items; do
        n="$(sqlite3 -readonly "$2" "SELECT count(*) FROM ${t};" 2>/dev/null)" && out="${out} ${t}=${n}"
      done
    fi
  fi
  echo "verify $1: ${out}"
}

VERIFY="$(mktemp -d "${BACKUP_DIR}/.${NAME}.verify.XXXXXX")"
tar -xzf "${ARCHIVE}" -C "${VERIFY}" || vfail "the archive could not be read back"
R="${VERIFY}/${NAME}"
[ -f "${R}/MANIFEST.txt" ] || vfail "MANIFEST.txt is missing from the archive"

# 1. Every file matches MANIFEST.txt, and no file is missing from or added to it.
grep -E '^[0-9a-f]{64}  \./' "${R}/MANIFEST.txt" | sed 's/^[0-9a-f]*  //' | LC_ALL=C sort > "${WORK}/manifest.names"
( cd "${R}" && find . -type f ! -path ./MANIFEST.txt -print | LC_ALL=C sort ) > "${WORK}/restored.names"
if ! cmp -s "${WORK}/manifest.names" "${WORK}/restored.names"; then
  LC_ALL=C comm -23 "${WORK}/manifest.names" "${WORK}/restored.names" | sed 's#^\./#verify: missing from the archive: #' >&2
  LC_ALL=C comm -13 "${WORK}/manifest.names" "${WORK}/restored.names" | sed 's#^\./#verify: not in MANIFEST.txt: #' >&2
  vfail "the archive's files do not match MANIFEST.txt"
fi
grep -E '^[0-9a-f]{64}  \./' "${R}/MANIFEST.txt" > "${WORK}/manifest.sums"
if command -v sha256sum >/dev/null 2>&1; then SUMCHECK="sha256sum -c"; else SUMCHECK="shasum -a 256 -c"; fi
# shellcheck disable=SC2086  # SUMCHECK is one of the two fixed commands above.
if ! out="$(cd "${R}" && ${SUMCHECK} "${WORK}/manifest.sums" 2>&1)"; then
  # Only the names of the files that failed ("./<path>: FAILED"), never contents.
  printf '%s\n' "${out}" | sed -n 's#^\./\(.*\): FAILED.*#verify: checksum mismatch: \1#p' >&2
  vfail "a file in the archive does not match its MANIFEST.txt checksum"
fi
echo "verify manifest: $(wc -l < "${WORK}/manifest.sums" | tr -d ' ') files match MANIFEST.txt"

# 2. The restored Web Manager folder holds exactly what was copied.
( cd "${R}/web-manager-data" && {
    find . -mindepth 1 -type d -print | sed 's#^\./#d #'
    find . -mindepth 1 -type f -print | sed 's#^\./#f #'
    find . -mindepth 1 -type l -print | sed 's#^\./#l #'
  } ) | LC_ALL=C sort > "${WORK}/restored.list"
LC_ALL=C sort -o "${COPIED}" "${COPIED}"
if ! cmp -s "${COPIED}" "${WORK}/restored.list"; then
  LC_ALL=C comm -23 "${COPIED}" "${WORK}/restored.list" | sed 's#^. #verify: missing from the archive: web-manager-data/#' >&2
  LC_ALL=C comm -13 "${COPIED}" "${WORK}/restored.list" | sed 's#^. #verify: unexpected in the archive: web-manager-data/#' >&2
  vfail "the archive's web-manager-data does not match what was copied"
fi
echo "verify web-manager-data: $(wc -l < "${COPIED}" | tr -d ' ') entries complete"

# 2b. Each metadata trash folder holds exactly the names it had when copied.
for t in ${TRASH_DIRS[@]+"${TRASH_DIRS[@]}"}; do
  [ -d "${R}/metadata-trash/${t}" ] || vfail "metadata-trash/${t} is missing from the archive"
  ( cd "${R}/metadata-trash/${t}" && find . -mindepth 1 -print ) | LC_ALL=C sort > "${WORK}/trash-${t}.restored"
  if ! cmp -s "${WORK}/trash-${t}.list" "${WORK}/trash-${t}.restored"; then
    LC_ALL=C comm -23 "${WORK}/trash-${t}.list" "${WORK}/trash-${t}.restored" | sed "s#^\\./#verify: missing from the archive: metadata-trash/${t}/#" >&2
    LC_ALL=C comm -13 "${WORK}/trash-${t}.list" "${WORK}/trash-${t}.restored" | sed "s#^\\./#verify: unexpected in the archive: metadata-trash/${t}/#" >&2
    vfail "the archive's metadata-trash/${t} does not match the folder"
  fi
  echo "verify metadata-trash/${t}: $(wc -l < "${WORK}/trash-${t}.list" | tr -d ' ') entries complete"
done

# 3. Every restored SQLite database passes integrity_check.
if [ -f "${R}/beets/musiclibrary.blb" ]; then
  db_verify beets/musiclibrary.blb "${R}/beets/musiclibrary.blb" counts
fi
for f in ${WMD_DBS[@]+"${WMD_DBS[@]}"}; do
  [ -f "${R}/web-manager-data/${f#./}" ] || vfail "web-manager-data/${f#./} is missing from the archive"
  db_verify "web-manager-data/${f#./}" "${R}/web-manager-data/${f#./}"
done

# Digests (labelled sha256:) of the archive, the database copy and this script,
# so a run can be matched to its archive and the script to its release
# (git show vX.Y.Z:scripts/backup.sh | sha256sum).
echo "verify archive: sha256:$(sha256 "${ARCHIVE}" | cut -d' ' -f1)"
if [ -f "${R}/beets/musiclibrary.blb" ]; then
  echo "verify beets/musiclibrary.blb copy: sha256:$(sha256 "${R}/beets/musiclibrary.blb" | cut -d' ' -f1)"
fi
echo "backup.sh script: sha256:$(sha256 "${BASH_SOURCE[0]}" | cut -d' ' -f1)"
echo "verify: ok"
DONE=1  # archive is complete and verified; the EXIT trap must now keep it

echo "Backup written to ${ARCHIVE} (database: ${METHOD}, check: ${CHECK:-n/a})"
echo "It contains secrets -- keep it private. It does not include your music files."
