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
BACKUP_DIR="$(cd "${BACKUP_DIR}" && pwd -P)"  # absolute: the checks below cd into the restored copy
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
      CHECK="$(python3 -I - "${DB}" "${STAGE}/beets/musiclibrary.blb" <<'PYEOF'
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

# Web Manager's own state and the metadata trash folders are copied file by
# file (never with tar). Web Manager rewrites files under /web-manager-data all
# the time: job records in jobs/, transaction records in transactions/, lock
# heartbeats in locks/, settings documents, and its own SQLite databases in WAL
# mode, whose -wal/-shm side files appear and vanish. GNU tar fails such a
# folder with "file changed as we read it" (exit 1). Do NOT answer that by
# silencing tar's file-changed warning or by accepting tar's exit 1: that would
# also hide a real torn copy (tests/test_backup_restore_scripts.py fails if
# either comes back). Instead copy_tree (python3) walks the folder:
#   - Every folder and file is opened relative to its parent's descriptor with
#     O_NOFOLLOW, so a folder the container swaps for a link mid-backup cannot
#     make this script (run as root) read or write outside the folder or the
#     private staging copy. Links are never copied (restore.sh refuses them);
#     they are skipped and counted.
#   - Web Manager's SQLite databases (*.db, *.sqlite, *.sqlite3 with a SQLite
#     header) go through SQLite's online backup API (read-only; everything
#     committed, including what is still in the -wal, is in the copy) and the
#     copy must pass PRAGMA integrity_check. Their -wal and -shm are left out:
#     the copy already holds their committed content.
#   - Every other file is read through one descriptor, and its size and mtime
#     must be the same before and after the read. Writers replace records by
#     renaming a complete temp file over them, so the file that was opened is
#     complete; a file changed in place while it was read is read again, and
#     one that keeps changing fails the backup.
#   - A file deleted between listing and copying is skipped and counted. Any
#     other read error is fatal.
# Left out of /web-manager-data on purpose: *.lock files and folders (resource
# lock heartbeats), *.tmp files (every Web Manager writer writes a temp file and
# renames it into place, so the record itself is copied), jobs/ subfolders
# (only the top-level jobs/<id>.json records are kept), and a leftover
# musiclibrary.blb a very old version created at the top (never used now).
# The two metadata trash folders are copied whole (links skipped).
HAVE_PYTHON=""
if [ -z "${BWM_BACKUP_TEST_NO_PYTHON:-}" ] && command -v python3 >/dev/null 2>&1 \
    && python3 -c 'import sqlite3' 2>/dev/null; then HAVE_PYTHON=1; fi
DB_TOOL=""  # for checking the restored copies below
if [ -n "${HAVE_PYTHON}" ]; then DB_TOOL=python
elif [ -z "${BWM_BACKUP_TEST_NO_PYTHON:-}" ] && command -v sqlite3 >/dev/null 2>&1; then DB_TOOL=sqlite3; fi

copy_tree() {  # <mode wmd|trash> <base dir> <path below base, or .> <dst> <list out> <db list out> <label>
  python3 -I - "$@" <<'PYEOF'
import errno, os, stat, sqlite3, sys, time, urllib.parse
mode, base, rel_root, dst_root, list_out, db_out, label = sys.argv[1:8]
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
counts = {"files": 0, "vanished": 0, "links": 0, "special": 0, "unsafe": 0}
entries, dbs = [], []
ROOT = os.geteuid() == 0


def die(msg):
    print("ERROR: %s" % msg, file=sys.stderr)
    sys.exit(1)


def show(rel):  # a name for messages: never raw control characters
    return rel.encode("unicode_escape").decode("ascii")


def keep_meta(st, dst):  # owner (as root), mode and times of the source
    if ROOT:
        os.chown(dst, st.st_uid, st.st_gid, follow_symlinks=False)
    os.chmod(dst, stat.S_IMODE(st.st_mode))
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)


def excluded(rel, name, is_dir):
    if mode != "wmd":
        return False
    if name.endswith(".lock") or (not is_dir and name.endswith(".tmp")):
        return True
    parts = rel.split("/")
    if len(parts) == 1 and name in ("musiclibrary.blb", "musiclibrary.blb-wal", "musiclibrary.blb-shm"):
        return True
    if parts[0] == "jobs" and len(parts) > 1:
        return len(parts) > 2 or is_dir or not name.endswith(".json")
    return False


def is_sqlite(dfd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode) and os.read(fd, 16) == b"SQLite format 3\x00"
    finally:
        os.close(fd)


def copy_file(dfd, name, dst, rel):
    for _ in range(5):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except FileNotFoundError:
            return "vanished"
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return "link"  # swapped for a link after listing
            die("could not open %s: %s" % (show(rel), exc.strerror))
        try:
            st1 = os.fstat(fd)
            if not stat.S_ISREG(st1.st_mode):
                return "special"
            out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            size = 0
            try:
                while True:
                    chunk = os.read(fd, 1 << 20)
                    if not chunk:
                        break
                    os.write(out, chunk)
                    size += len(chunk)
            finally:
                os.close(out)
            st2 = os.fstat(fd)
        except OSError as exc:
            die("could not copy %s: %s" % (show(rel), exc.strerror))
        finally:
            os.close(fd)
        if (st1.st_size, st1.st_mtime_ns) == (st2.st_size, st2.st_mtime_ns) == (size, st2.st_mtime_ns):
            keep_meta(st2, dst)
            return "ok"
        time.sleep(0.2)  # changed in place while it was read: read it again
    die("%s kept changing while it was read; try the backup again" % show(rel))


def copy_db(dfd, dir_path, name, dst, rel):
    st1 = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    # Through the pinned folder descriptor, so a swapped parent cannot redirect it;
    # SQLite finds the -wal/-shm next to that same path.
    proc = "/proc/self/fd/%d" % dfd
    path = os.path.join(proc if os.path.isdir(proc) else dir_path, name)
    try:
        src = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=30)
        dst_con = sqlite3.connect(dst)
        try:
            src.backup(dst_con)
            dst_con.execute("PRAGMA trusted_schema=OFF")
            check = [r[0] for r in dst_con.execute("PRAGMA integrity_check")]
        finally:
            dst_con.close()
            src.close()
    except sqlite3.Error as exc:
        die("could not back up the database %s (%s)" % (show(rel), exc))
    st2 = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    if not stat.S_ISREG(st2.st_mode) or (st1.st_dev, st1.st_ino) != (st2.st_dev, st2.st_ino):
        die("the database %s was replaced during the backup; try again" % show(rel))
    if check != ["ok"]:
        die("the copy of %s failed its integrity check" % show(rel))
    keep_meta(st2, dst)
    print("web_manager_db %s: online backup, integrity_check ok" % show(rel))


def walk(dfd, dir_path, rel_dir, dst_dir):
    names = sorted(os.listdir(dfd))
    dbset = set()
    if mode == "wmd" and not rel_dir.startswith("jobs"):
        dbset = {n for n in names if n.endswith((".db", ".sqlite", ".sqlite3")) and is_sqlite(dfd, n)}
    for name in names:
        rel = name if not rel_dir else rel_dir + "/" + name
        if "\n" in name or "\r" in name:
            counts["unsafe"] += 1
            print("Note: skipped %s (a newline in its name)" % show(rel), file=sys.stderr)
            continue
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            counts["vanished"] += 1
            continue
        if stat.S_ISLNK(st.st_mode):
            if not excluded(rel, name, False):
                counts["links"] += 1
                print("Note: skipped the link %s (links are not backed up)" % show(rel), file=sys.stderr)
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        if excluded(rel, name, is_dir):
            continue
        dst = os.path.join(dst_dir, name)
        if is_dir:
            try:
                sub = os.open(name, DIR_FLAGS, dir_fd=dfd)
            except FileNotFoundError:
                counts["vanished"] += 1
                continue
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    counts["links"] += 1  # swapped for a link after listing
                    continue
                die("could not open %s: %s" % (show(rel), exc.strerror))
            try:
                os.mkdir(dst, 0o700)
                entries.append("d " + rel)
                walk(sub, os.path.join(dir_path, name), rel, dst)
                keep_meta(os.fstat(sub), dst)  # last: copying into it changed its times
            finally:
                os.close(sub)
        elif stat.S_ISREG(st.st_mode):
            if name in dbset:
                copy_db(dfd, dir_path, name, dst, rel)
                dbs.append(rel)
                entries.append("f " + rel)
                continue
            if name.endswith(("-wal", "-shm")) and name[:-4] in dbset:
                continue  # that database's own side files
            result = copy_file(dfd, name, dst, rel)
            if result == "ok":
                counts["files"] += 1
                entries.append("f " + rel)
            elif result == "vanished":
                counts["vanished"] += 1
            elif result == "link":
                counts["links"] += 1
            else:
                counts["special"] += 1
        else:
            counts["special"] += 1
            print("Note: skipped %s (not a regular file or folder)" % show(rel), file=sys.stderr)


try:
    dfd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)  # the operator's own path
    for part in [p for p in rel_root.split("/") if p not in ("", ".")]:
        nxt = os.open(part, DIR_FLAGS, dir_fd=dfd)  # below it, never through a link
        os.close(dfd)
        dfd = nxt
except OSError as exc:
    die("cannot open %s/%s: %s" % (base, rel_root, exc.strerror))
try:
    walk(dfd, os.path.join(base, rel_root), "", dst_root)
except PermissionError as exc:
    die("cannot read %s: %s" % (show(exc.filename or label), exc.strerror))
finally:
    os.close(dfd)
with open(list_out, "w") as f:
    f.write("".join(e + "\n" for e in entries))
with open(db_out, "w") as f:
    f.write("".join(d + "\n" for d in dbs))
print("%s: %d files copied, %d databases, %d removed by the app while copying, %d links and %d other entries skipped"
      % (label, counts["files"], len(dbs), counts["vanished"], counts["links"], counts["special"] + counts["unsafe"]))
PYEOF
}

WMD_OUT="${STAGE}/web-manager-data"
COPIED="${WORK}/web-manager-data.list"
WMD_DB_LIST="${WORK}/web-manager-data.dbs"
JOBS_DIR="${WEB_MANAGER_DATA_DIR}/jobs"
if [ -d "${JOBS_DIR}" ] && { [ ! -r "${JOBS_DIR}" ] || [ ! -x "${JOBS_DIR}" ]; }; then
  fail "cannot read the job records folder ${JOBS_DIR}"
fi
if [ -n "${HAVE_PYTHON}" ]; then
  copy_tree wmd "${WEB_MANAGER_DATA_DIR}" . "${WMD_OUT}" "${COPIED}" "${WMD_DB_LIST}" web_manager_data
else
  # No python3: copy only while Web Manager is stopped (nothing then changes
  # the folder), then drop what is never backed up. Links are refused below.
  [ "${BEETS_STOPPED}" -eq 1 ] || fail "python3 is needed to back up ${WEB_MANAGER_DATA_DIR} while Web Manager runs.
  Install python3, or stop Web Manager (docker compose stop), re-run with --beets-stopped, then start it again."
  cp -RPp -- "${WEB_MANAGER_DATA_DIR}/." "${WMD_OUT}/" || fail "could not copy ${WEB_MANAGER_DATA_DIR}"
  ( cd "${WMD_OUT}" && find . -mindepth 1 \( -name '*.lock' -o -name '*.tmp' -o -path './jobs/*/*' \
      -o \( -path './jobs/*' -type d \) -o -path './musiclibrary.blb' -o -path './musiclibrary.blb-wal' \
      -o -path './musiclibrary.blb-shm' \) -prune -exec rm -rf -- {} + )
  ( cd "${WMD_OUT}" && find . -mindepth 1 -path './jobs/*' ! -name '*.json' -exec rm -rf -- {} + )
  ( cd "${WMD_OUT}" && { find . -mindepth 1 -type d -print | sed 's#^\./#d #'
                         find . -mindepth 1 ! -type d -print | sed 's#^\./#f #'; } ) > "${COPIED}"
  : > "${WMD_DB_LIST}"
  echo "web_manager_data: $(grep -c '^f ' "${COPIED}" || :) files copied (Web Manager stopped)"
fi

# The two trash folders in the metadata cache hold real artwork and files that
# art rebuilds and folder cleanups moved out of the library (not cache copies),
# so they are backed up as they are, into metadata-trash/<name>, and checked by
# name list. The rest of the metadata cache can be downloaded again and is not
# backed up. Unless --metadata-cache names it, the cache is found below the
# Beets config folder without following links (the container can write there).
if [ -n "${METADATA_CACHE_HOST_DIR}" ]; then TRASH_BASE="${METADATA_CACHE_HOST_DIR}" TRASH_REL=""
else TRASH_BASE="${BEETS_CONFIG_DIR}" TRASH_REL=".cache/metadata/"; fi
TRASH_DIRS=()
for t in album-art-rebuild-trash album-folder-cleanup-trash; do
  [ -e "${TRASH_BASE}/${TRASH_REL}${t}" ] || [ -L "${TRASH_BASE}/${TRASH_REL}${t}" ] || continue
  [ -n "${HAVE_PYTHON}" ] || fail "python3 is needed to back up ${TRASH_BASE}/${TRASH_REL}${t}"
  mkdir -p "${STAGE}/metadata-trash/${t}"
  copy_tree trash "${TRASH_BASE}" "${TRASH_REL}${t}" "${STAGE}/metadata-trash/${t}" \
    "${WORK}/trash-${t}.list" "${WORK}/trash-${t}.dbs" "metadata_trash ${t}"
  TRASH_DIRS+=("${t}")
done
[ "${#TRASH_DIRS[@]}" -gt 0 ] || echo "metadata_trash: no trash folders present"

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
  if [ -z "${DB_TOOL}" ]; then echo "verify $1: integrity_check not run (no sqlite tool)"; return 0; fi
  if [ "${DB_TOOL}" = python ]; then
    out="$(python3 -I - "$@" <<'PYEOF'
import sqlite3, sys, urllib.parse
label, path, counts = sys.argv[1], sys.argv[2], len(sys.argv) > 3
try:
    con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True)
    try:
        con.execute("PRAGMA trusted_schema=OFF")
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
  # sha256sum prints only names and its own diagnostics (no file contents).
  printf '%s\n' "${out}" | sed 's#^\./\(.*\): FAILED.*#checksum mismatch: \1#; s#^#verify: #' >&2
  vfail "a file in the archive does not match its MANIFEST.txt checksum"
fi
echo "verify manifest: $(wc -l < "${WORK}/manifest.sums" | tr -d ' ') files match MANIFEST.txt"

# 2. The archive holds no link or special file (restore.sh refuses those), and
#    the restored Web Manager folder and each metadata trash folder hold
#    exactly what was copied (names, files and folders).
odd="$(cd "${R}" && find . ! -type f ! -type d -print | head -n 20)"
if [ -n "${odd}" ]; then
  printf '%s\n' "${odd}" | sed 's#^\./#verify: link or special file in the archive: #' >&2
  vfail "the archive holds links or special files, which restore.sh refuses"
fi
check_list() {  # <copied list> <restored folder> <label>
  ( cd "$2" && { find . -mindepth 1 -type d -print | sed 's#^\./#d #'
                 find . -mindepth 1 -type f -print | sed 's#^\./#f #'; } ) | LC_ALL=C sort > "${WORK}/restored.list"
  LC_ALL=C sort -o "$1" "$1"
  if ! cmp -s "$1" "${WORK}/restored.list"; then
    LC_ALL=C comm -23 "$1" "${WORK}/restored.list" | sed "s#^. #verify: missing from the archive: $3/#" >&2
    LC_ALL=C comm -13 "$1" "${WORK}/restored.list" | sed "s#^. #verify: unexpected in the archive: $3/#" >&2
    vfail "the archive's $3 does not match what was copied"
  fi
  echo "verify $3: $(wc -l < "$1" | tr -d ' ') entries complete"
}
check_list "${COPIED}" "${R}/web-manager-data" web-manager-data
for t in ${TRASH_DIRS[@]+"${TRASH_DIRS[@]}"}; do
  [ -d "${R}/metadata-trash/${t}" ] || vfail "metadata-trash/${t} is missing from the archive"
  check_list "${WORK}/trash-${t}.list" "${R}/metadata-trash/${t}" "metadata-trash/${t}"
done

# 3. Every restored SQLite database passes integrity_check.
if [ -f "${R}/beets/musiclibrary.blb" ]; then
  db_verify beets/musiclibrary.blb "${R}/beets/musiclibrary.blb" counts
fi
while IFS= read -r f; do
  [ -f "${R}/web-manager-data/${f}" ] || vfail "web-manager-data/${f} is missing from the archive"
  db_verify "web-manager-data/${f}" "${R}/web-manager-data/${f}"
done < "${WMD_DB_LIST}"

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
