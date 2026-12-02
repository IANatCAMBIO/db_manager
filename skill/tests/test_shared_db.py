"""
test_shared_db.py — scripts/shared_db.py refuses what the C module
refuses, with the module's own words (compared with dbtool, which runs
shared_db_open / shared_db_open_readonly), never creates or changes a
refused file, and its write transaction never leaves a failed one open.
"""

import os
import sqlite3
import subprocess
import unittest
from unittest import mock

import shared_db
from fixture import DBTOOL, TEST_DIR, lib, new_db, run


def c_refusal(mode, path):
    """
    c_refusal — the C module's message for `path` (dbtool create = the
    read-write open, check = the read-only open).

    Inputs:
      mode — "create" or "check".
      path — the file.

    Output:
      the message without dbtool's prefix.
    """
    res = subprocess.run([DBTOOL, mode, path], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    assert res.returncode == 1, res
    return res.stderr.decode().strip()[len("dbtool: "):]


def py_refusal(path):
    """
    py_refusal — the message open_db raises for `path`.

    Inputs:
      path — the file.

    Output:
      str.
    """
    try:
        shared_db.open_db(path).close()
    except shared_db.SharedDbError as e:
        return str(e)
    raise AssertionError("%s was not refused" % path)


def snapshot(path):
    """
    snapshot — the names and bytes of a file and its sidecars.

    Inputs:
      path — database path.

    Output:
      dict suffix -> bytes (missing files left out).
    """
    out = {}
    for side in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(path + side):
            with open(path + side, "rb") as f:
                out[side] = f.read()
    return out


class Refusals(unittest.TestCase):
    """Files that are not a shared database, refused untouched."""

    def make(self, name, setup):
        """
        make — a file in the sandbox prepared by `setup`.

        Inputs:
          name  — file name.
          setup — function(path).

        Output:
          path.
        """
        path = os.path.join(TEST_DIR, "refuse-" + name)
        setup(path)
        return path

    def test_same_words_as_the_module(self):
        """0-byte, schema-less, foreign, old-version files: C's message."""
        def empty(p):
            """
            empty — make a 0-byte file.

            Inputs:
              p — path.

            Output:
              none.
            """
            open(p, "wb").close()

        def schemaless(p):
            """
            schemaless — make a database file with no schema objects and no
            stamps.

            Inputs:
              p — path.

            Output:
              none.
            """
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE x (a)")
            c.execute("DROP TABLE x")
            c.commit()
            c.close()

        def foreign(p):
            """
            foreign — make another application's database file.

            Inputs:
              p — path.

            Output:
              none.
            """
            c = sqlite3.connect(p)
            c.execute("PRAGMA application_id = 7")
            c.execute("CREATE TABLE x (a)")
            c.commit()
            c.close()

        def old_notes(p):
            """
            old_notes — make an unstamped file with a schema (an old notes.db).

            Inputs:
              p — path.

            Output:
              none.
            """
            c = sqlite3.connect(p)
            c.execute("PRAGMA user_version = 5")
            c.execute("CREATE TABLE notes (id INTEGER)")
            c.commit()
            c.close()

        def newer(p):
            """
            newer — make a shared database at another schema version.

            Inputs:
              p — path.

            Output:
              none.
            """
            subprocess.run([DBTOOL, "create", p], check=True)
            c = sqlite3.connect(p)
            c.execute("PRAGMA user_version = %d" % (shared_db.SCHEMA_VERSION + 1))
            c.commit()
            c.close()
        for name, setup in (("empty", empty), ("schemaless", schemaless),
                            ("foreign", foreign), ("old", old_notes),
                            ("newer", newer)):
            with self.subTest(name=name):
                path = self.make(name + ".db", setup)
                before = snapshot(path)
                self.assertEqual(py_refusal(path), c_refusal("check", path))
                err = lib(path, "tag", "1", "X", expect=1)
                self.assertIn(c_refusal("check", path), err)
                self.assertEqual(snapshot(path), before)

    def test_missing_file_and_orphan_log(self):
        """Scripts never create the file; a lone -wal gets C's words."""
        missing = os.path.join(TEST_DIR, "refuse-missing.db")
        self.assertIn("does not exist", py_refusal(missing))
        self.assertFalse(os.path.exists(missing))
        orphan = os.path.join(TEST_DIR, "refuse-orphan.db")
        with open(orphan + "-wal", "wb") as f:
            f.write(b"\0" * 32)
        self.assertEqual(py_refusal(orphan), c_refusal("create", orphan))
        self.assertFalse(os.path.exists(orphan))
        os.unlink(orphan + "-wal")

    def test_not_a_database(self):
        """A text file is refused with a message, not a traceback."""
        path = self.make("text.db", lambda p: open(p, "w").write("hello\n"
                                                                 * 200))
        self.assertIn("cannot be read as a database", py_refusal(path))
        _, err = run("dbcheck.py", "--db", path, expect=1)
        self.assertNotIn("Traceback", err)
        self.assertIn("cannot be read as a database", err)

    def test_location(self):
        """statfs failing or a network volume refuses; so does a cloud
        folder."""
        db = new_db("location")
        with mock.patch.object(shared_db, "_statfs",
                               side_effect=OSError(5, "Input/output error")):
            with self.assertRaisesRegex(shared_db.SharedDbError,
                                        "cannot examine the volume"):
                shared_db.location_check(db)
        with mock.patch.object(shared_db, "_statfs",
                               return_value=(0, "/Volumes/share")):
            with self.assertRaisesRegex(shared_db.SharedDbError,
                                        r"network volume \(/Volumes/share\)"):
                shared_db.location_check(db)
        cloud = os.path.join(shared_db.home_dir(), "Dropbox", "x.db")
        with mock.patch.object(shared_db, "absolute_path",
                               return_value=cloud), \
                mock.patch.object(shared_db, "_statfs",
                                  return_value=(shared_db.MNT_LOCAL, "/")):
            with self.assertRaisesRegex(shared_db.SharedDbError,
                                        "cloud-synced folder"):
                shared_db.location_check(cloud)

    def test_bad_pointer_is_an_error(self):
        """resolve_path: an unreadable pointer file is SharedDbError."""
        with mock.patch.dict(os.environ, {shared_db.ENV_VAR: ""}), \
                mock.patch.object(shared_db, "camb_io_dir",
                                  return_value=TEST_DIR):
            pointer = os.path.join(TEST_DIR, shared_db.POINTER_NAME)
            os.mkdir(pointer)         # a directory: open() fails
            try:
                with self.assertRaisesRegex(shared_db.SharedDbError,
                                            "cannot read"):
                    shared_db.resolve_path()
            finally:
                os.rmdir(pointer)


class Transactions(unittest.TestCase):
    """write_txn: commit, dry run, and a COMMIT that fails."""

    def test_commit_failure_rolls_back(self):
        """A failed COMMIT (deferred foreign key) leaves no open txn."""
        db = new_db("txn")
        conn = shared_db.open_db(db)
        with self.assertRaises(sqlite3.IntegrityError):
            with shared_db.write_txn(conn):
                conn.execute("PRAGMA defer_foreign_keys = ON")
                conn.execute("INSERT INTO tasks (parent_id, title) VALUES "
                             "(999, 'orphan')")
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks"
                                      ).fetchone()[0], 0)
        with shared_db.write_txn(conn, dry_run=True):
            conn.execute("INSERT INTO sync_state (key) VALUES ('dry')")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_state"
                                      ).fetchone()[0], 0)
        with shared_db.write_txn(conn):
            conn.execute("INSERT INTO sync_state (key) VALUES ('kept')")
        self.assertEqual(conn.execute("SELECT key FROM sync_state").fetchall(),
                         [("kept",)])
        conn.close()

    def test_error_after_sqlite_rolled_back_surfaces(self):
        """When SQLite already ended the transaction, the real error is
        raised (not "cannot rollback - no transaction is active")."""
        db = new_db("txn-raise")
        conn = shared_db.open_db(db)
        conn.execute("CREATE TEMP TRIGGER refuse BEFORE INSERT ON sync_state "
                     "BEGIN SELECT RAISE(ROLLBACK, 'the real error'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError,
                                    "the real error"):
            with shared_db.write_txn(conn):
                conn.execute("INSERT INTO sync_state (key) VALUES ('x')")
        self.assertFalse(conn.in_transaction)
        conn.execute("DROP TRIGGER temp.refuse")
        with shared_db.write_txn(conn):
            conn.execute("INSERT INTO sync_state (key) VALUES ('after')")
        self.assertEqual(conn.execute("SELECT key FROM sync_state").fetchall(),
                         [("after",)])
        conn.close()

    def test_backup_policy(self):
        """Defaults, clamps and strtoll parsing as the module applies."""
        db = new_db("policy")
        conn = shared_db.open_db(db)
        keep = shared_db.SETTING_BACKUP_KEEP
        self.assertEqual(shared_db.backup_policy_get(conn, keep),
                         shared_db.BACKUP_KEEP_DEFAULT)
        for stored, want in (("0", 1), ("9999", 500), (" 7", 7), ("7 ", 48),
                             ("x", 48), ("1_0", 48), ("+3", 3)):
            with shared_db.write_txn(conn):
                conn.execute("INSERT OR REPLACE INTO shared_settings "
                             "VALUES (?, ?)", (keep, stored))
            self.assertEqual(shared_db.backup_policy_get(conn, keep), want,
                             stored)
        conn.close()


if __name__ == "__main__":
    unittest.main()
