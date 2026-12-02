#!/usr/bin/env python3
"""
backup.py — a verified point-in-time copy of the shared database, made
exactly the way the apps make theirs (shared_db_backup in
shared_data/src/shared_db.c):

  1. remove crashed runs' leftovers from the backup directory: directories
     named exactly ".in-progress-" + 6 letters/digits whose newest mtime
     (the directory's and its files') is more than an hour old — nothing
     else is ever touched;
  2. make a fresh private directory ".in-progress-XXXXXX" there and
     VACUUM INTO copy.db inside it;
  3. verify the copy on a read-only connection (integrity_check "ok" and
     both stamps);
  4. link() it to its final name shared_data-YYYYMMDD-HHMMSSZ.db (the time
     in UTC; a taken name gets the next _NN, an existing file is never
     replaced) and remove the private directory.
     No placeholder is ever created: a crash leaves only a private
     directory, which no retention count includes;
  5. retention, in the apps' backup directory only: the oldest backups
     beyond shared_settings backup_keep are deleted — only files named
     exactly like a backup, never the live database.

Where: shared_settings backup_dir when set, else "backups" in the
directory of the database file being backed up (the default
~/Library/Application Support/camb.io/shared_data.db → camb.io/backups; a
sandbox file → a "backups" folder beside it).  --dir names another
destination: the copy is made the same way but nothing there is pruned,
so a copy that must be kept goes there.

Safe while the apps run: VACUUM INTO reads one consistent snapshot and
writes nothing to the live file.  backup_last_at / backup_claim_at are
NOT touched, so the apps' own schedule is unchanged.

Usage: backup.py [--db PATH] [--dir DIR] [--json]
Prints the new file's path.  Exit status: 0 verified copy made (even when
pruning then failed: the error is printed), 1 no copy made, 2 usage.
"""

import argparse
import ctypes
import ctypes.util
import errno
import json
import os
import secrets
import sqlite3
import stat
import string
import sys
import time

import shared_db

TMP_CHARS = string.ascii_letters + string.digits    # mkdtemp's alphabet
RENAME_EXCL = 0x00000004                            # <stdio.h> renamex_np


def is_backup_name(name):
    """
    is_backup_name — the module's is_backup_name: BACKUP_PREFIX, 8 digits,
    '-', 6 digits, 'Z', optionally '_' and 2 digits, then ".db".

    Inputs:
      name — directory entry name.

    Output:
      bool.
    """
    p = len(shared_db.BACKUP_PREFIX)
    if not name.startswith(shared_db.BACKUP_PREFIX) or len(name) < p + 16:
        return False
    stamp = name[p:p + 16]
    if not all(c == "-" if i == 8 else c == "Z" if i == 15 else
               "0" <= c <= "9" for i, c in enumerate(stamp)):
        return False
    rest = name[p + 16:]
    if rest.startswith("_"):
        if len(rest) < 3 or not all("0" <= c <= "9" for c in rest[1:3]):
            return False
        rest = rest[3:]
    return rest == ".db"


def is_tmp_dir_name(name):
    """
    is_tmp_dir_name — the module's is_tmp_dir_name: BACKUP_TMP_PREFIX and
    exactly six ASCII letters or digits.

    Inputs:
      name — directory entry name.

    Output:
      bool.
    """
    p = len(shared_db.BACKUP_TMP_PREFIX)
    return (name.startswith(shared_db.BACKUP_TMP_PREFIX)
            and len(name) == p + 6 and all(c in TMP_CHARS for c in name[p:]))


def backup_dir(conn, db_path, override):
    """
    backup_dir — shared_db_backup_dir: `override` when given, else the
    shared_settings backup_dir (must be absolute), else "backups" in the
    database file's directory; created 0700 when missing.

    Inputs:
      conn     — connection to the live file.
      db_path  — the live file's absolute path.
      override — --dir value or None.

    Output:
      absolute directory path; raises SharedDbError for a relative
      setting, OSError when it cannot be created.
    """
    if override:
        path = os.path.abspath(override)
    else:
        row = conn.execute("SELECT value FROM shared_settings WHERE key=?",
                           (shared_db.SETTING_BACKUP_DIR,)).fetchone()
        path = row[0] if row is not None and row[0] else os.path.join(
            os.path.dirname(db_path), shared_db.BACKUP_DIR_NAME)
        if not path.startswith("/"):
            raise shared_db.SharedDbError(
                "the backup directory must be an absolute path (\"%s\")"
                % path)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def tmp_files(directory):
    """
    tmp_files — the regular files directly inside a private directory
    (links and subdirectories skipped), with their lstat.

    Inputs:
      directory — the directory.

    Output:
      list of (path, stat_result); raises OSError when it cannot be read.
    """
    out = []
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append((path, st))
    return out


def remove_tmp_dir(directory):
    """
    remove_tmp_dir — the module's remove_tmp_dir: delete the regular files
    directly inside a private directory, then the directory (which stays
    when anything else is in it).  Best effort.

    Inputs:
      directory — a private directory (made here, or of that name shape).

    Output:
      none.
    """
    try:
        for path, _ in tmp_files(directory):
            os.unlink(path)
        os.rmdir(directory)
    except OSError:
        pass


def clean_stale(directory, now):
    """
    clean_stale — the module's clean_stale: remove private directories
    (not links) of exactly the .in-progress- shape whose newest mtime —
    the directory's and its files' — is more than TMP_STALE_SEC old,
    so a run in progress elsewhere is never disturbed.  Best effort.

    Inputs:
      directory — the backup directory.
      now       — the real clock (UNIX seconds).

    Output:
      none.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not is_tmp_dir_name(name):
            continue
        path = os.path.join(directory, name)
        try:
            st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode):
                continue
            newest = max([st.st_mtime] + [f.st_mtime
                                          for _, f in tmp_files(path)])
        except OSError:
            continue
        if now - newest > shared_db.TMP_STALE_SEC:
            remove_tmp_dir(path)


def make_tmp_dir(directory):
    """
    make_tmp_dir — mkdtemp(".in-progress-XXXXXX") in `directory`: six
    random letters or digits, created 0700, never an existing name.

    Inputs:
      directory — the backup directory.

    Output:
      path of the new directory; raises OSError.
    """
    for _ in range(100):
        path = os.path.join(directory, shared_db.BACKUP_TMP_PREFIX + "".join(
            secrets.choice(TMP_CHARS) for _ in range(6)))
        try:
            os.mkdir(path, 0o700)
            return path
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "cannot create a temporary directory in %s"
                  % directory)


def verify(path):
    """
    verify — the module's verify_backup: open the copy read-only and
    require integrity_check "ok" and both stamps.

    Inputs:
      path — the copy.

    Output:
      none; raises SharedDbError when the copy is not good.
    """
    conn = shared_db.connect_readonly(path)
    try:
        rows = [r[0] for r in conn.execute("PRAGMA integrity_check")]
        if rows != ["ok"]:
            raise shared_db.SharedDbError("backup %s failed verification: %s"
                                          % (path, rows[0]))
        stamps = shared_db.read_stamps(conn)
        if not shared_db.is_current(stamps):
            raise shared_db.refusal(path, stamps)
    finally:
        conn.close()


def link_excl(src, dst):
    """
    link_excl — give `src` the new name `dst` without ever replacing a
    file: link(), or on a volume without hard links (ENOTSUP,
    EOPNOTSUPP, EPERM, EXDEV) renamex_np with RENAME_EXCL (as the
    module's link_exclusive).

    Inputs:
      src — the verified copy.
      dst — the final name.

    Output:
      none; raises FileExistsError when dst exists, OSError otherwise.
    """
    try:
        os.link(src, dst)
        return
    except OSError as e:
        if e.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM,
                           errno.EXDEV):
            raise
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    if libc.renamex_np(os.fsencode(src), os.fsencode(dst), RENAME_EXCL):
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), dst)


def publish(copy, directory, now):
    """
    publish — the module's publish_backup: the UTC time `now` as
    BACKUP_PREFIX + "YYYYMMDD-HHMMSSZ.db", or the first free "_NN"
    variant.

    Inputs:
      copy      — the verified copy (in its private directory).
      directory — backup directory.
      now       — the time the name records.

    Output:
      the final path; raises SharedDbError when every name is taken or
      the link fails.
    """
    stamp = time.strftime(shared_db.BACKUP_TIME_FORMAT, time.gmtime(now))
    for seq in range(100):
        path = os.path.join(directory, "%s%s%s.db" % (
            shared_db.BACKUP_PREFIX, stamp, "" if seq == 0 else
            "_%02d" % seq))
        try:
            link_excl(copy, path)
            return path
        except FileExistsError:
            continue
        except OSError as e:
            raise shared_db.SharedDbError("cannot create %s: %s"
                                          % (path, e.strerror))
    raise shared_db.SharedDbError("every backup name for %s in %s is taken"
                                  % (stamp, directory))


def make_copy(conn, directory, now):
    """
    make_copy — the module's make_copy: a fresh private directory, VACUUM
    INTO copy.db inside it, verification, publish, and the private
    directory removed again whatever happened.

    Inputs:
      conn      — read-write connection, no transaction open.
      directory — backup directory.
      now       — the time the name records.

    Output:
      path of the new, verified backup.
    """
    tmp = make_tmp_dir(directory)
    try:
        copy = os.path.join(tmp, "copy.db")
        try:
            conn.execute("VACUUM INTO ?", (copy,))
        except sqlite3.Error as e:
            raise shared_db.SharedDbError("VACUUM INTO %s failed: %s"
                                          % (copy, e))
        verify(copy)
        return publish(copy, directory, now)
    finally:
        remove_tmp_dir(tmp)


def prune(directory, keep, live_path):
    """
    prune — the module's prune_backups: delete the oldest backups beyond
    `keep` (oldest = first by name), only names is_backup_name accepts,
    never the live database (same device and inode).

    Inputs:
      directory — backup directory.
      keep      — how many to retain (>= 1).
      live_path — the live database file.

    Output:
      none; raises SharedDbError when a delete fails.
    """
    names = sorted(n for n in os.listdir(directory) if is_backup_name(n))
    try:
        live = os.stat(live_path)
    except OSError:
        live = None
    for name in names[:max(0, len(names) - keep)]:
        path = os.path.join(directory, name)
        try:
            st = os.stat(path)
            if live is not None and (st.st_dev, st.st_ino) == \
                    (live.st_dev, live.st_ino):
                continue              # the live database itself
            os.unlink(path)
        except FileNotFoundError:
            continue
        except OSError as e:
            raise shared_db.SharedDbError("cannot delete old backup %s: %s"
                                          % (path, e.strerror))


def make_backup(db_path=None, directory=None):
    """
    make_backup — the whole backup (see the module docstring).

    Inputs:
      db_path   — live database (None = resolved like the apps).
      directory — destination override, or None for the apps' directory.

    Output:
      (path of the verified copy, retention error message or None).
    """
    if db_path is None:
        db_path = shared_db.resolve_path()[0]
    # A read-write connection, as the apps use: VACUUM INTO only READS the
    # live file, but some SQLite builds refuse it on a read-only one.
    conn = shared_db.open_db(db_path)
    try:
        dest = backup_dir(conn, db_path, directory)
        keep = shared_db.backup_policy_get(conn, shared_db.SETTING_BACKUP_KEEP)
        now = time.time()
        clean_stale(dest, now)
        path = make_copy(conn, dest, int(now))
    finally:
        conn.close()
    if directory is not None:
        return path, None
    try:
        prune(dest, keep, db_path)
    except (shared_db.SharedDbError, OSError) as e:
        return path, str(e)
    return path, None


def main(argv=None):
    """
    main — parse, back up, print the path.

    Inputs:
      argv — arguments (None = sys.argv[1:]).

    Output:
      exit status (see the module docstring).
    """
    p = argparse.ArgumentParser(prog="backup.py")
    p.add_argument("--db")
    p.add_argument("--dir")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        dest, prune_error = make_backup(args.db, args.dir)
    except (shared_db.SharedDbError, sqlite3.Error, OSError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    if prune_error is not None:
        sys.stderr.write("warning: retention: %s\n" % prune_error)
    if args.json:
        print(json.dumps({"backup": dest, "retention_error": prune_error}))
    else:
        print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
