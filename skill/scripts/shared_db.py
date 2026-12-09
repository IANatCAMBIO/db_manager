#!/usr/bin/env python3
"""
shared_db.py — where the shared Notes + Tasks database lives and how to
open it safely: the Python mirror of shared_data/src/shared_db.[ch]
(constants and SQL fragments, path resolution, location and stamp checks
with the module's refusal messages, the connection settings, write
transactions, the backup policy).  Every other script imports this one,
so each rule exists once on the Python side; tests/test_constants.py
checks every mirrored value against shared_db.h / shared_db.c.

Run as a script:
    shared_db.py path        print the resolved database path and how it
                             was chosen; exit 1 when it cannot be resolved
    shared_db.py constants   print the mirrored constants and SQL fragments
                             as JSON (status codes, the pending predicate…)
"""

import contextlib
import ctypes
import ctypes.util
import json
import os
import pwd
import re
import sqlite3
import sys
import urllib.parse

# ---------------------------------------------------------------------------
# Constants (shared_db.h; test_constants.py keeps them equal)
# ---------------------------------------------------------------------------

APPLICATION_ID = 0x43414D42           # PRAGMA application_id, "CAMB"
SCHEMA_VERSION = 211                  # PRAGMA user_version
BUSY_TIMEOUT_MS = 5000

ENV_VAR = "CAMBIO_SHARED_DB"
DIR_RELATIVE = "Library/Application Support/camb.io"
FILE_NAME = "shared_data.db"
POINTER_NAME = "location"
BACKUP_DIR_NAME = "backups"
BACKUP_PREFIX = "shared_data-"
BACKUP_TMP_PREFIX = ".in-progress-"
TMP_STALE_SEC = 3600
BACKUP_TIME_FORMAT = "%Y%m%d-%H%M%SZ"  # UTC (shared_db.c publish_backup)

STATUS_NEW = 0                        # tasks.status
STATUS_IN_PROGRESS = 1
STATUS_DONE = 2

# SET fragment over `tasks`: un-strike the way Notes does (Done -> In
# Progress, New and In Progress unchanged).
SQL_UNTICK_STATUS = ("status = CASE WHEN status = %d THEN %d ELSE status END"
                     % (STATUS_DONE, STATUS_IN_PROGRESS))

# WHERE fragment, the ONE definition of "this note_task row needs a pull"
# (aliases nt = note_task, t = tasks joined on t.id = nt.task_id).
SQL_ACTION_PENDING = (
    "(nt.seen_deleted = 0 AND (t.deleted = 1 OR t.title <> nt.seen_title"
    " OR (t.status = %d) <> (nt.seen_done <> 0) OR t.due <> nt.seen_due))"
    % STATUS_DONE)

def sql_tombstone_where(id_expr):
    """
    sql_tombstone_where — SHARED_DB_SQL_TOMBSTONE_WHERE(id): the ONE WHERE
    fragment (over `tasks`, unqualified columns) that tombstones a task
    with its live subtasks, for
      UPDATE tasks SET deleted = 1, updated_at = <now> WHERE <fragment>
    Already-deleted subtasks keep their own updated_at.

    Inputs:
      id_expr — how the statement names the task id: a parameter ("?2",
                ":task_id") or a column ("OLD.task_id").

    Output:
      str.
    """
    return ("(id = %s OR parent_id = %s) AND deleted = 0"
            % (id_expr, id_expr))


# notes.title of a note whose text gives no title (the column default).
NOTE_DEFAULT_TITLE = "New Note"

# WHERE fragment over `notes` (unqualified columns): visible in normal,
# non-Trash views (the action_items view's `visible`).
NOTE_VISIBLE_SQL = "trashed = 0"

# tasks column defaults (minutes): the schema applies them; mirrored so the
# reference and any script state the same numbers.
TASK_RECUR_DUE_TIME = 480             # 08:00: when every recurring occurrence is due
TASK_DUE_TIME_DEFAULT = 1020          # 17:00
TASK_SCHEDULED_DURATION_DEFAULT = 60

ACTION_LIST_NAME = "Action Items"
ACTION_LIST_EMOJI = "❗"          # ❗

# The tag the schema's triggers give every live recurring task (and take
# off a task that stops recurring), with its emoji when the tag is new.
RECUR_TAG_NAME = "Recurring"
RECUR_TAG_EMOJI = "🔄"            # 🔄

POLL_SECONDS = 1.0                    # apps poll data_version this often

REV_TASKS = "tasks"                   # change_rev rows
REV_NOTES = "notes"
REV_BROWSER = "browser"

SITE_DEFAULT = 0                      # browser_site permission columns:
SITE_ASK = 1                          # 0 = Browser's default for every site
SITE_ALLOW = 2
SITE_DENY = 3

SETTING_BACKUP_ENABLED = "backup_enabled"
SETTING_BACKUP_DIR = "backup_dir"
SETTING_BACKUP_INTERVAL_MIN = "backup_interval_min"
SETTING_BACKUP_KEEP = "backup_keep"
SETTING_BACKUP_LAST_AT = "backup_last_at"
SETTING_BACKUP_CLAIM_AT = "backup_claim_at"
SETTING_BACKUP_LAST_ERROR = "backup_last_error"

BACKUP_ENABLED_DEFAULT = 1
BACKUP_INTERVAL_MIN_DEFAULT = 60
BACKUP_INTERVAL_MIN_MAX = 10080
BACKUP_INTERVAL_MIN_STEP = 15
BACKUP_KEEP_DEFAULT = 48
BACKUP_KEEP_MIN = 1
BACKUP_KEEP_MAX = 500
BACKUP_CLAIM_LEASE_SEC = 600
BACKUP_POLL_MIN = 1

# shared_db.c backup_policy[]: key -> (default, min, max, flag).
BACKUP_POLICY = {
    SETTING_BACKUP_ENABLED: (BACKUP_ENABLED_DEFAULT, 0, 1, True),
    SETTING_BACKUP_INTERVAL_MIN: (BACKUP_INTERVAL_MIN_DEFAULT, 0,
                                  BACKUP_INTERVAL_MIN_MAX, False),
    SETTING_BACKUP_KEEP: (BACKUP_KEEP_DEFAULT, BACKUP_KEEP_MIN,
                          BACKUP_KEEP_MAX, False),
    SETTING_BACKUP_LAST_AT: (0, None, None, False),
    SETTING_BACKUP_CLAIM_AT: (0, None, None, False),
}

# Folders a sync daemon may rewrite under an open database (shared_db.c
# cloud_folders[]).
CLOUD_FOLDERS = ["Library/Mobile Documents", "Library/CloudStorage",
                 "Dropbox", "Google Drive"]

MNT_LOCAL = 0x00001000                # <sys/mount.h>


class SharedDbError(Exception):
    """The file cannot be used: not found, refused, or wrongly placed."""


def home_dir():
    """
    home_dir — the user's home directory from the password database (not
    $HOME), as the C module takes it.

    Output:
      absolute path.
    """
    return pwd.getpwuid(os.getuid()).pw_dir


def camb_io_dir():
    """
    camb_io_dir — ~/Library/Application Support/camb.io.

    Output:
      absolute path (not created).
    """
    return os.path.join(home_dir(), DIR_RELATIVE)


def resolve_path():
    """
    resolve_path — which file the apps use: $CAMBIO_SHARED_DB when set and
    non-empty (must be absolute); else the one-line pointer file
    camb.io/location when it exists (must hold an absolute path); else
    camb.io/shared_data.db.  Creates nothing.

    Output:
      (path, how) — how is "env", "pointer" or "default".

    Raises SharedDbError for a relative env value, an unreadable, empty or
    relative pointer file.
    """
    env = os.environ.get(ENV_VAR, "")
    if env:
        if not env.startswith("/"):
            raise SharedDbError("$%s must be an absolute path (\"%s\")"
                                % (ENV_VAR, env))
        return env, "env"
    pointer = os.path.join(camb_io_dir(), POINTER_NAME)
    try:
        with open(pointer, "r", encoding="utf-8",
                  errors="surrogateescape") as f:
            line = f.readline()
    except FileNotFoundError:
        return os.path.join(camb_io_dir(), FILE_NAME), "default"
    except OSError as e:
        raise SharedDbError("cannot read %s: %s" % (pointer, e.strerror))
    if line == "":
        raise SharedDbError("%s is empty; it must hold one absolute path"
                            % pointer)
    line = line.rstrip("\r\n")
    if not line.startswith("/"):
        raise SharedDbError("%s does not hold an absolute path (\"%s\")"
                            % (pointer, line))
    return line, "pointer"


def _statfs(directory):
    """
    _statfs — statfs(2) for `directory` (macOS 64-bit-inode layout).

    Inputs:
      directory — a path.

    Output:
      (f_flags, f_mntonname); raises OSError when statfs fails or is not
      available.
    """
    class StatFs(ctypes.Structure):
        """struct statfs, 64-bit-inode layout (<sys/mount.h>)."""
        _fields_ = [("f_bsize", ctypes.c_uint32),
                    ("f_iosize", ctypes.c_int32),
                    ("f_blocks", ctypes.c_uint64),
                    ("f_bfree", ctypes.c_uint64),
                    ("f_bavail", ctypes.c_uint64),
                    ("f_files", ctypes.c_uint64),
                    ("f_ffree", ctypes.c_uint64),
                    ("f_fsid", ctypes.c_int32 * 2),
                    ("f_owner", ctypes.c_uint32),
                    ("f_type", ctypes.c_uint32),
                    ("f_flags", ctypes.c_uint32),
                    ("f_fssubtype", ctypes.c_uint32),
                    ("f_fstypename", ctypes.c_char * 16),
                    ("f_mntonname", ctypes.c_char * 1024),
                    ("f_mntfromname", ctypes.c_char * 1024),
                    ("f_flags_ext", ctypes.c_uint32),
                    ("f_reserved", ctypes.c_uint32 * 7)]
    if sys.platform != "darwin":
        raise OSError(0, "statfs is only examined on macOS")
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    fn = getattr(libc, "statfs$INODE64", None) or libc.statfs
    buf = StatFs()
    if fn(os.fsencode(directory), ctypes.byref(buf)) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return buf.f_flags, os.fsdecode(buf.f_mntonname)


def absolute_path(path):
    """
    absolute_path — shared_db_absolute_path(): the file's real path when
    it exists, else its directory's real path plus the name.

    Inputs:
      path — absolute file path.

    Output:
      str; raises SharedDbError when the directory does not exist.
    """
    if os.path.exists(path):
        return os.path.realpath(path)
    directory, name = os.path.split(path)
    if not os.path.isdir(directory):
        raise SharedDbError("the directory of %s does not exist: %s"
                            % (path, os.strerror(2)))
    return os.path.join(os.path.realpath(directory), name)


def location_check(path):
    """
    location_check — shared_db_location_check(): may a database live at
    `path`?  It must be absolute, its directory must exist and be on a
    local volume (statfs MNT_LOCAL; a statfs failure refuses too), and the
    resolved path must not be inside ~/Library/Mobile Documents,
    ~/Library/CloudStorage, ~/Dropbox or ~/Google Drive.

    Inputs:
      path — absolute file path.

    Output:
      none; raises SharedDbError with the module's wording when refused.
    """
    if not path.startswith("/"):
        raise SharedDbError("the database path must be absolute (\"%s\")"
                            % path)
    real = absolute_path(path)
    try:
        flags, mount = _statfs(os.path.dirname(real) or "/")
    except OSError as e:
        raise SharedDbError("cannot examine the volume holding %s: %s"
                            % (path, e.strerror))
    if not flags & MNT_LOCAL:
        raise SharedDbError("%s is on a network volume (%s); the shared "
                            "database must be on a local disk, where "
                            "SQLite's WAL locking works" % (path, mount))
    home = home_dir()
    for base in (home, os.path.realpath(home)):
        for cloud in CLOUD_FOLDERS:
            top = os.path.join(base, cloud)
            if real == top or real.startswith(top + "/"):
                raise SharedDbError(
                    "%s is inside ~/%s, a cloud-synced folder; a sync "
                    "daemon can replace the file under an open database, "
                    "so the shared database may not live there"
                    % (path, cloud))


def ro_uri(path, immutable=False):
    """
    ro_uri — a read-only SQLite URI for `path`.

    Inputs:
      path      — absolute file path.
      immutable — also promise SQLite the file cannot change (no locks,
                  no -wal/-shm created): only for a file whose -wal is
                  absent or empty.

    Output:
      "file:...?mode=ro[&immutable=1]".
    """
    return "file:%s?mode=ro%s" % (urllib.parse.quote(path),
                                  "&immutable=1" if immutable else "")


def text_factory(data):
    """
    text_factory — how every connection here decodes TEXT values: UTF-8,
    with bytes that are not UTF-8 kept as lone surrogates (surrogateescape)
    instead of failing the whole query.  A title holding such characters,
    or a NUL, is one the Notes line refuses (bnbf.action_text_refused).

    Inputs:
      data — the value's bytes.

    Output:
      str.
    """
    return data.decode("utf-8", "surrogateescape")


def _connect(target, uri=False):
    """
    _connect — a sqlite3 connection the scripts' way: autocommit (every
    write is an explicit write_txn), busy timeout, tolerant text decoding.

    Inputs:
      target — file path or URI.
      uri    — True when target is a URI.

    Output:
      sqlite3.Connection.
    """
    conn = sqlite3.connect(target, uri=uri, isolation_level=None,
                           timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.text_factory = text_factory
    conn.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
    return conn


def connect_readonly(path):
    """
    connect_readonly — a connection that cannot write: mode=ro; where the
    SQLite build cannot open a WAL file read-only because its -shm does
    not exist yet (Apple's system SQLite), a normal connection with
    PRAGMA query_only = ON instead.

    Inputs:
      path — existing database file.

    Output:
      sqlite3.Connection (autocommit, busy timeout set).
    """
    conn = _connect(ro_uri(path), uri=True)
    try:
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError:
        conn.close()
        conn = _connect(path)
        conn.execute("PRAGMA query_only = ON")
    return conn


def read_stamps(conn):
    """
    read_stamps — application_id, user_version and schema object count.

    Inputs:
      conn — open connection.

    Output:
      (application_id, user_version, objects); raises sqlite3.Error when
      the file is not a database.
    """
    app = conn.execute("PRAGMA application_id").fetchone()[0]
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    objs = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
    return app, ver, objs


def inspect_stamps(path):
    """
    inspect_stamps — the C module's inspect_file: read a file's stamps
    before anything opens it for writing, with immutable=1 when its -wal
    is absent or empty (no locks, no sidecars created beside a file that
    may not be ours), else on a read-only connection.

    Inputs:
      path — existing, non-empty file.

    Output:
      (application_id, user_version, objects); raises SharedDbError when
      the file cannot be read as a database.
    """
    wal = path + "-wal"
    quiet = not os.path.exists(wal) or os.path.getsize(wal) == 0
    conn = None
    try:
        conn = (_connect(ro_uri(path, immutable=True), uri=True) if quiet
                else connect_readonly(path))
        return read_stamps(conn)
    except sqlite3.Error as e:
        raise SharedDbError("%s cannot be read as a database: %s"
                            % (path, e))
    finally:
        if conn is not None:
            conn.close()


def is_current(stamps):
    """
    is_current — do the stamps say "a shared database at this schema"?

    Inputs:
      stamps — (application_id, user_version, objects).

    Output:
      bool.
    """
    return stamps[0] == APPLICATION_ID and stamps[1] == SCHEMA_VERSION


def refusal(path, stamps):
    """
    refusal — refuse_stamps(): the module's message for a file whose
    stamps are not ours.

    Inputs:
      path   — the file.
      stamps — (application_id, user_version, objects).

    Output:
      SharedDbError (to raise).
    """
    app, ver, objs = stamps
    if app == APPLICATION_ID:
        msg = ("%s is a shared database at schema version %d; this build "
               "opens only version %d" % (path, ver, SCHEMA_VERSION))
    elif app != 0:
        msg = ("%s belongs to another application (application_id "
               "0x%08X); refused, left untouched" % (path, app & 0xFFFFFFFF))
    elif ver == 0 and objs == 0:
        msg = ("%s has no schema and no stamps; a shared database is always "
               "created complete, so this file is not one (another program "
               "made it, or it was emptied); refused, left untouched" % path)
    else:
        msg = ("%s is not a shared database (no application_id, "
               "user_version %d, %d schema objects) — an old tasks.db or "
               "notes.db is never opened as a shared database; refused, "
               "left untouched" % (path, ver, objs))
    return SharedDbError(msg)


def check_file(path):
    """
    check_file — the checks shared_db_open makes before opening, for a
    script, which never creates the file: a missing file is refused (with
    the module's wording when a non-empty -wal is left beside it), as are
    a 0-byte file and a file without both stamps.

    Inputs:
      path — absolute file path (location_check already passed).

    Output:
      none; raises SharedDbError when refused.
    """
    if not os.path.exists(path):
        wal = path + "-wal"
        if os.path.exists(wal) and os.path.getsize(wal) > 0:
            raise SharedDbError(
                "%s does not exist but %s-wal does and is not empty: the "
                "database was moved or deleted without its log; refused "
                "(put the file back, or move the -wal and -shm aside "
                "together)" % (path, path))
        raise SharedDbError("%s does not exist; only the apps create the "
                            "shared database" % path)
    if os.path.getsize(path) == 0:
        raise SharedDbError("%s is an empty (0-byte) file; a shared database "
                            "is never empty (it is created complete), so "
                            "something truncated or pre-created it; refused, "
                            "left untouched" % path)
    stamps = inspect_stamps(path)
    if not is_current(stamps):
        raise refusal(path, stamps)


def open_db(path=None, readonly=False):
    """
    open_db — open the shared file the one way it is meant to be used.
    Refuses (SharedDbError, the module's wording) a bad location, a
    missing, empty or unstamped file (check_file), and — for writing — a
    file not in WAL mode (a read-only connection leaves that to
    dbcheck.py).  Then: busy timeout 5000 ms, foreign_keys ON, synchronous
    NORMAL (read-write), autocommit mode so every write is an explicit
    write_txn, TEXT decoded by text_factory.

    Inputs:
      path     — database file; None resolves it (resolve_path).
      readonly — True for a read-only connection.

    Output:
      sqlite3.Connection.
    """
    if path is None:
        path = resolve_path()[0]
    location_check(path)
    check_file(path)
    try:
        conn = connect_readonly(path) if readonly else _connect(path)
    except sqlite3.Error as e:
        raise SharedDbError("cannot open %s: %s" % (path, e))
    try:
        stamps = read_stamps(conn)    # again: it may have changed since
        if not is_current(stamps):
            raise refusal(path, stamps)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if mode != "wal" and not readonly:
            raise SharedDbError("%s is in journal_mode \"%s\", not WAL; let "
                                "an app open it first; refused"
                                % (path, mode))
        conn.execute("PRAGMA foreign_keys = ON")
        if not readonly:
            conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error as e:
        conn.close()
        raise SharedDbError("cannot open %s: %s" % (path, e))
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def write_txn(conn, dry_run=False):
    """
    write_txn — one write transaction (shared_db_begin / shared_db_commit):
    BEGIN IMMEDIATE (the write lock is taken up front, waiting out the
    busy timeout, so nothing fails half way); on success COMMIT — or
    ROLLBACK for a dry run; on any exception, or when COMMIT itself
    fails, ROLLBACK, so the connection is never left inside a failed
    transaction.  The ROLLBACK runs only while a transaction is still
    open (SQLite may already have rolled it back, e.g. RAISE(ROLLBACK) or
    a full disk), so the error that ended the work is the one raised.

    Inputs:
      conn    — read-write connection from open_db, no transaction open.
      dry_run — True to do all the work and roll it back.

    Output:
      a context manager yielding conn.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    try:
        conn.execute("ROLLBACK" if dry_run else "COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def backup_policy_get(conn, key):
    """
    backup_policy_get — shared_backup_policy_get(): one integer backup
    setting as the module applies it — the stored value, or its default
    when unset or not an integer, held to its range (a flag is 0 or 1).

    Inputs:
      conn — open connection.
      key  — one of the BACKUP_POLICY keys.

    Output:
      int; raises KeyError for another key.
    """
    default, low, high, flag = BACKUP_POLICY[key]
    row = conn.execute("SELECT value FROM shared_settings WHERE key=?",
                       (key,)).fetchone()
    # shared_settings_get_int: strtoll over the whole text (leading
    # whitespace and a sign allowed, nothing after the digits, in range).
    text = "" if row is None or row[0] is None else str(row[0])
    value = default
    if re.fullmatch(r"[ \t\n\v\f\r]*[+-]?[0-9]+", text, re.ASCII):
        number = int(text.strip(" \t\n\v\f\r"), 10)
        if -2 ** 63 <= number < 2 ** 63:
            value = number
    if flag:
        return 1 if value else 0
    if low is not None:
        value = min(max(value, low), high)
    return value


def constants():
    """
    constants — the mirrored constants an agent may need, by their
    shared_db.h names.

    Output:
      dict.
    """
    return {
        "SHARED_DB_APPLICATION_ID": APPLICATION_ID,
        "SHARED_DB_SCHEMA_VERSION": SCHEMA_VERSION,
        "SHARED_DB_BUSY_TIMEOUT_MS": BUSY_TIMEOUT_MS,
        "SHARED_DB_ENV_VAR": ENV_VAR,
        "SHARED_DB_POLL_SECONDS": POLL_SECONDS,
        "SHARED_DB_TASK_STATUS_NEW": STATUS_NEW,
        "SHARED_DB_TASK_STATUS_IN_PROGRESS": STATUS_IN_PROGRESS,
        "SHARED_DB_TASK_STATUS_DONE": STATUS_DONE,
        "SHARED_DB_SQL_UNTICK_STATUS": SQL_UNTICK_STATUS,
        "SHARED_DB_SQL_ACTION_PENDING": SQL_ACTION_PENDING,
        "SHARED_DB_NOTE_VISIBLE_SQL": NOTE_VISIBLE_SQL,
        "SHARED_DB_NOTE_DEFAULT_TITLE": NOTE_DEFAULT_TITLE,
        "SHARED_DB_TASK_DUE_TIME_DEFAULT": TASK_DUE_TIME_DEFAULT,
        "SHARED_DB_ACTION_LIST_NAME": ACTION_LIST_NAME,
        "SHARED_DB_ACTION_LIST_EMOJI": ACTION_LIST_EMOJI,
        "SHARED_DB_RECUR_TAG_NAME": RECUR_TAG_NAME,
        "SHARED_DB_RECUR_TAG_EMOJI": RECUR_TAG_EMOJI,

        "SHARED_DB_REV_TASKS": REV_TASKS,
        "SHARED_DB_REV_NOTES": REV_NOTES,
        "SHARED_DB_REV_BROWSER": REV_BROWSER,
        "SHARED_DB_SITE_DEFAULT": SITE_DEFAULT,
        "SHARED_DB_SITE_ASK": SITE_ASK,
        "SHARED_DB_SITE_ALLOW": SITE_ALLOW,
        "SHARED_DB_SITE_DENY": SITE_DENY,
        "SHARED_DB_BACKUP_PREFIX": BACKUP_PREFIX,
        "SHARED_DB_BACKUP_TMP_PREFIX": BACKUP_TMP_PREFIX,
        "SHARED_BACKUP_POLL_MIN": BACKUP_POLL_MIN,
        "SHARED_BACKUP_INTERVAL_MIN_STEP": BACKUP_INTERVAL_MIN_STEP,
        "SHARED_BACKUP_CLAIM_LEASE_SEC": BACKUP_CLAIM_LEASE_SEC,
        "settings": [SETTING_BACKUP_ENABLED, SETTING_BACKUP_DIR,
                     SETTING_BACKUP_INTERVAL_MIN, SETTING_BACKUP_KEEP,
                     SETTING_BACKUP_LAST_AT, SETTING_BACKUP_CLAIM_AT,
                     SETTING_BACKUP_LAST_ERROR],
        "backup_policy": {k: {"default": v[0], "min": v[1], "max": v[2]}
                          for k, v in BACKUP_POLICY.items()},
    }


def _main(argv):
    """
    _main — `shared_db.py path` / `shared_db.py constants`.

    Inputs:
      argv — sys.argv.

    Output:
      exit status: 0 done, 1 unresolvable, 2 usage.
    """
    if argv[1:] == ["constants"]:
        json.dump(constants(), sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
        return 0
    if argv[1:] != ["path"]:
        sys.stderr.write("usage: shared_db.py path | constants\n")
        return 2
    try:
        path, how = resolve_path()
    except SharedDbError as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    print("%s\t(%s)" % (path, how))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
