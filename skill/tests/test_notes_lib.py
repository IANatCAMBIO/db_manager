"""
test_notes_lib.py — notes_lib.py, dbcheck.py and backup.py on staged
databases the C module creates.  After every write the file is checked
three ways: dbcheck.py --strict (no error, no warning), the C module's
shared_db_check (no finding), and the Notes C model reading every stored
blob (title and body_text agree, action uids agree with note_task, and
the C saver writes the blob back byte-identical — so what notes_lib
stored is exactly what the app would have stored).
"""

import os
import subprocess
import sqlite3
import sys
import threading
import time
import unittest

import bnbf
from fixture import (SCRIPTS, TEST_DIR, c_check, c_notes, lib, new_db, raw,
                     run, tiny_png)


def midnight(y, m, d):
    """
    midnight — local midnight of a date, as the apps store due dates.

    Inputs:
      y, m, d — the date.

    Output:
      int UNIX time.
    """
    return bnbf.local_midnight(y, m, d)


class Base(unittest.TestCase):
    """Common assertions."""

    def assert_consistent(self, db):
        """
        assert_consistent — the three-way check described above.

        Inputs:
          db — database path.

        Output:
          none (fails the test on any disagreement).
        """
        out, _ = run("dbcheck.py", "--db", db, "--json", "--strict")
        self.assertTrue(out["ok"], out)
        self.assertEqual(c_check(db), [])
        conn = raw(db)
        notes = dict((r[0], r[1:]) for r in conn.execute(
            "SELECT id, title, body_text FROM notes"))
        live = dict(((r[0], r[1]), r[2:]) for r in conn.execute(
            "SELECT nt.note_id, nt.uid, t.title, t.status, t.due FROM "
            "note_task nt JOIN tasks t ON t.id = nt.task_id "
            "WHERE t.deleted = 0"))
        conn.close()
        seen = set()
        for note_id, (summary, same) in c_notes(db).items():
            self.assertIsNone(summary["error"])
            self.assertTrue(same, "C re-save differs for note %d" % note_id)
            self.assertEqual(summary["title"], notes[note_id][0])
            self.assertEqual(summary["plain"], notes[note_id][1])
            for text, due, done, uid, _ in summary["actions"]:
                self.assertIn((note_id, uid), live)
                title, status, tdue = live[(note_id, uid)]
                self.assertEqual((text, due, bool(done)),
                                 (title, tdue, status == 2))
                seen.add((note_id, uid))
        self.assertEqual(seen, set(live))


class CreateAndEdit(Base):
    """Notes and items made and changed the way the app makes them."""

    def setUp(self):
        """A fresh database with one note of three items."""
        self.db = new_db("edit")
        self.note = lib(self.db, "new", "--tag", "Salt", "--tag", " Stride ",
                        "-", stdin="Stride kickoff\nnotes line\n"
                        "! send the report due 2026-10-20\n"
                        "! book the room\n!   \n! due 2026-01-01\n")

    def test_new_note(self):
        """Title, items, the action tag, given tags, uids and the view."""
        self.assertEqual(self.note["title"], "Stride kickoff")
        self.assertEqual([a["text"] for a in self.note["actions"]],
                         ["send the report", "book the room"])
        self.assertEqual(self.note["created"], 2)
        conn = raw(self.db)
        # The tasks carry the action tag (the schema) and the note's tags.
        self.assertEqual(sorted(conn.execute(
            "SELECT DISTINCT g.name FROM task_tags tt JOIN tags g"
            " ON g.id = tt.tag_id").fetchall()),
            [("Action Items",), ("Salt",), ("Stride",)])
        self.assertEqual(conn.execute(
            "SELECT emoji FROM tags WHERE name='Action Items'").fetchone(),
            ("❗",))
        self.assertEqual(conn.execute(
            "SELECT notes FROM tasks ORDER BY id LIMIT 1").fetchone()[0],
            "Stride kickoff\nnotes line\n! send the report due 2026-10-20")
        self.assertEqual([(t["name"], t["field"], t["text"])
                          for t in self.note["tags"]],
                         [("Salt", False, True), ("Stride", False, True)])
        self.assertEqual(conn.execute(
            "SELECT next FROM action_uid_seq").fetchone()[0], 3)
        rows = conn.execute(
            "SELECT text, done, due, visible FROM action_items "
            "ORDER BY ord").fetchall()
        self.assertEqual(rows, [("send the report", 0,
                                 midnight(2026, 10, 20), 1),
                                ("book the room", 0, 0, 1)])
        self.assertEqual(conn.execute(
            "SELECT due_time, scheduled_duration, status "
            "FROM tasks LIMIT 1").fetchone(), (1020, 60, 0))
        conn.close()
        self.assert_consistent(self.db)

    def test_action_edits(self):
        """done / undone / due / text rewrite the line and the task."""
        uid = self.note["actions"][0]["uid"]
        out = lib(self.db, "action-done", str(uid))
        self.assertTrue(out["actions"][0]["done"])
        conn = raw(self.db)
        status, completed = conn.execute(
            "SELECT t.status, t.completed_at FROM tasks t JOIN note_task nt "
            "ON nt.task_id = t.id WHERE nt.uid=?", (uid,)).fetchone()
        self.assertEqual(status, 2)
        self.assertGreater(completed, 0)
        self.assert_consistent(self.db)
        lib(self.db, "action-undone", str(uid))
        self.assertEqual(conn.execute(
            "SELECT t.status FROM tasks t JOIN note_task nt ON nt.task_id = "
            "t.id WHERE nt.uid=?", (uid,)).fetchone()[0], 1)
        lib(self.db, "action-due", str(uid), "11/2/26")
        out = lib(self.db, "action-text", str(uid), "send the FINAL report")
        self.assertEqual(out["actions"][0], {
            "uid": uid, "ord": 0, "text": "send the FINAL report",
            "done": False, "due": "2026-11-02"})
        shown = lib(self.db, "show", str(self.note["note_id"]))
        self.assertIn("! send the FINAL report due 2026-11-02", shown["text"])
        lib(self.db, "action-due", str(uid), "-")
        lib(self.db, "action-text", str(uid), "x due 2026-01-01", expect=1)
        conn.close()
        self.assert_consistent(self.db)

    def test_tasks_only_fields_survive(self):
        """Notes never writes priority, notes, recurrence or a tag set in
        Tasks; the task keeps following the note's tags (and the schema
        tags a recurring task)."""
        uid = self.note["actions"][1]["uid"]
        conn = raw(self.db)
        task = conn.execute("SELECT task_id FROM note_task WHERE uid=?",
                            (uid,)).fetchone()[0]
        conn.execute(
            "UPDATE tasks SET priority=1, notes='keep me', recur_interval=2,"
            " recur_unit=3, due_time=600 WHERE id=?", (task,))
        conn.execute("INSERT INTO tags (name) VALUES ('Work')")
        conn.execute("INSERT INTO task_tags (task_id, tag_id) SELECT ?, id"
                     " FROM tags WHERE name='Work'", (task,))
        conn.execute("DELETE FROM task_tags WHERE task_id=? AND tag_id="
                     "(SELECT id FROM tags WHERE name='Action Items')",
                     (task,))
        lib(self.db, "action-done", str(uid))
        lib(self.db, "append", str(self.note["note_id"]), "more text")
        self.assertEqual(conn.execute(
            "SELECT priority, notes, recur_interval, recur_unit, due_time,"
            " status FROM tasks WHERE id=?", (task,)).fetchone(),
            (1, "keep me", 2, 3, 600, 2))
        self.assertEqual(sorted(conn.execute(
            "SELECT g.name FROM task_tags tt JOIN tags g ON g.id = tt.tag_id"
            " WHERE tt.task_id=?", (task,)).fetchall()),
            [("Recurring",), ("Salt",), ("Stride",), ("Work",)])
        conn.close()
        self.assert_consistent(self.db)

    def test_outside_change_is_pulled_not_lost(self):
        """A Tasks edit not yet pulled survives a Notes content edit."""
        uid = self.note["actions"][0]["uid"]
        conn = raw(self.db)
        conn.execute("UPDATE tasks SET title='renamed in Tasks', status=2, "
                     "updated_at=1 WHERE id=(SELECT task_id FROM note_task "
                     "WHERE uid=?)", (uid,))
        out, _ = run("dbcheck.py", "--db", self.db, "--json")
        self.assertTrue(out["ok"])
        self.assertEqual(out["counts"]["pending_sync"], 1)
        lib(self.db, "append", str(self.note["note_id"]), "! a new item")
        self.assertEqual(conn.execute(
            "SELECT title, status FROM tasks WHERE id=(SELECT task_id FROM "
            "note_task WHERE uid=?)", (uid,)).fetchone(),
            ("renamed in Tasks", 2))
        shown = lib(self.db, "show", str(self.note["note_id"]))
        self.assertEqual(shown["actions"][0]["text"], "renamed in Tasks")
        self.assertTrue(shown["actions"][0]["done"])
        self.assertTrue(all(a["in_sync"] for a in shown["actions"]))
        conn.close()
        self.assert_consistent(self.db)

    def test_sync_applies_row_edits(self):
        """Row-only edits (the RECIPES way) reach the note on sync."""
        uid = self.note["actions"][1]["uid"]
        conn = raw(self.db)
        conn.execute("UPDATE tasks SET due=?, updated_at=strftime('%s','now')"
                     " WHERE id=(SELECT task_id FROM note_task WHERE uid=?)",
                     (midnight(2026, 12, 24), uid))
        out = lib(self.db, "sync")
        self.assertEqual(len(out["synced"]), 1)
        self.assertEqual(out["synced"][0]["actions"][1]["due"], "2026-12-24")
        self.assertEqual(lib(self.db, "sync")["synced"], [])
        conn.close()
        self.assert_consistent(self.db)

    def test_sync_rolls_back_a_failing_note(self):
        """A note whose save fails keeps its seen_*; other notes sync."""
        other = lib(self.db, "new", "Other\n! call Priya")
        renamed = self.note["actions"][0]["uid"]
        conn = raw(self.db)
        # Note 1 gains a '!' line with no uid (as an outside writer could
        # leave it), so its save needs a new uid — and the uid sequence is
        # broken, so that save fails after the pull touched seen_*.
        blob = conn.execute("SELECT content FROM notes WHERE id=?",
                            (self.note["note_id"],)).fetchone()[0]
        doc = bnbf.Document.from_bnbf(blob)
        doc.append_text("! needs a uid")
        conn.execute("UPDATE notes SET content=? WHERE id=?",
                     (doc.to_bnbf(), self.note["note_id"]))
        conn.execute("UPDATE action_uid_seq SET next=0")
        for uid, title in ((renamed, "renamed in Tasks"),
                           (other["actions"][0]["uid"], "call Priya today")):
            conn.execute("UPDATE tasks SET title=?, updated_at=1 WHERE id="
                         "(SELECT task_id FROM note_task WHERE uid=?)",
                         (title, uid))
        out = lib(self.db, "sync")
        by_note = dict((r["note_id"], r) for r in out["synced"])
        self.assertIn("action_uid_seq", by_note[self.note["note_id"]]["error"])
        self.assertEqual(by_note[other["note_id"]]["actions"][0]["text"],
                         "call Priya today")
        # The failing note's pull was rolled back with it: its baseline
        # still says the old title, so the rename is still pending (not
        # taken for a Notes edit and pushed back over).
        self.assertEqual(conn.execute(
            "SELECT nt.seen_title, t.title FROM note_task nt JOIN tasks t ON "
            "t.id = nt.task_id WHERE nt.uid=?", (renamed,)).fetchone(),
            ("send the report", "renamed in Tasks"))
        self.assertEqual(conn.execute(
            "SELECT content FROM notes WHERE id=?",
            (self.note["note_id"],)).fetchone()[0], doc.to_bnbf())
        conn.execute("UPDATE action_uid_seq SET next=100")
        out = lib(self.db, "sync")
        self.assertEqual(out["synced"][0]["actions"][0]["text"],
                         "renamed in Tasks")
        conn.close()
        self.assert_consistent(self.db)

    def test_delete_semantics(self):
        """Deleted in Tasks -> unmarked; removed in Notes -> tombstoned."""
        uid0 = self.note["actions"][0]["uid"]
        uid1 = self.note["actions"][1]["uid"]
        note = str(self.note["note_id"])
        conn = raw(self.db)
        conn.execute("UPDATE tasks SET deleted=1 WHERE id=(SELECT task_id "
                     "FROM note_task WHERE uid=?)", (uid0,))
        lib(self.db, "sync")
        shown = lib(self.db, "show", note)
        self.assertIn("\n" + bnbf.ACTION_DROPPED_MARK +
                      "send the report due 2026-10-20\n", shown["text"])
        self.assertEqual([a["uid"] for a in shown["actions"]], [uid1])
        self.assertIsNone(conn.execute("SELECT 1 FROM note_task WHERE uid=?",
                                       (uid0,)).fetchone())
        self.assert_consistent(self.db)
        # Notes removes the other line: tombstone, seen_deleted = 1.
        lib(self.db, "replace", note, "Stride kickoff\nno items now")
        self.assertEqual(conn.execute(
            "SELECT t.deleted, nt.seen_deleted FROM note_task nt JOIN tasks "
            "t ON t.id = nt.task_id WHERE nt.uid=?", (uid1,)).fetchone(),
            (1, 1))
        self.assert_consistent(self.db)
        # An undo in Notes brings the line back with its uid: revived.
        import notes_lib
        import shared_db
        c = shared_db.open_db(self.db)
        with shared_db.write_txn(c):
            doc = notes_lib.load_document(c, int(note))
            old = doc.tags()
            back = bnbf.Document.from_text("! book the room")
            back.blocks[0].action_uid = uid1
            doc.blocks.append(back.blocks[0])
            res = notes_lib.save_note(c, int(note), doc, old)
        c.close()
        self.assertEqual(res["revived"], 1)
        self.assertEqual(conn.execute(
            "SELECT t.deleted, nt.seen_deleted FROM note_task nt JOIN tasks "
            "t ON t.id = nt.task_id WHERE nt.uid=?", (uid1,)).fetchone(),
            (0, 0))
        conn.close()
        self.assert_consistent(self.db)

    def test_replace_keeps_items_and_guards_rich_notes(self):
        """replace keeps unchanged items' tasks; refuses to drop images."""
        note = str(self.note["note_id"])
        before = dict((a["text"], a["uid"]) for a in self.note["actions"])
        out = lib(self.db, "replace", note, "--markdown",
                  "# Stride kickoff\n! book the room\n! new one")
        after = dict((a["text"], a["uid"]) for a in out["actions"])
        self.assertEqual(after["book the room"], before["book the room"])
        self.assertEqual(out["tombstoned"], 1)
        png = os.path.join(TEST_DIR, "tiny.png")
        with open(png, "wb") as f:
            f.write(tiny_png())
        lib(self.db, "add-image", note, png)
        jpg = os.path.join(TEST_DIR, "tiny.jpg")
        subprocess.run(["sips", "-s", "format", "jpeg", png, "--out", jpg],
                       check=True, stdout=subprocess.DEVNULL)
        lib(self.db, "add-image", note, jpg)
        conn = raw(self.db)
        rows = conn.execute("SELECT name, size, substr(data, 1, 8) FROM"
                            " note_file WHERE note_id=? ORDER BY id",
                            (int(note),)).fetchall()
        self.assertEqual([r[0] for r in rows], ["image.png", "image.png"])
        self.assertEqual(rows[0][1:], (len(tiny_png()), tiny_png()[:8]))
        self.assertEqual(rows[1][2], tiny_png()[:8])
        self.assertEqual(lib(self.db, "show", note, "--md")["text"]
                         .count("![image]()"), 2)
        lib(self.db, "replace", note, "gone", expect=1)
        self.assertEqual(lib(self.db, "show", note)["title"],
                         "Stride kickoff")
        self.assert_consistent(self.db)
        # With --force the pictures go, and their rows with them.
        out = lib(self.db, "replace", note, "--force", "gone")
        self.assertEqual(out["title"], "gone")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM note_file WHERE"
                                      " note_id=?", (int(note),)).fetchone(),
                         (0,))
        conn.close()
        self.assert_consistent(self.db)

    def test_markdown_tags_and_show(self):
        """notes-markdown in, #tags linked (to the existing spelling, the
        other note's tag Stride), show --md reads back under the tag line;
        tag puts any name on the tag line as a #word, once in any case;
        untag takes it out in any case, wherever it is."""
        src = ("Plan **bold** *it* ~~old~~ <u>u</u> #stride\n# Head\n"
               "- bullet\n1. one\n- [x] done task\n```\ncode\n```\n"
               "!~~finished item~~ due 2026-10-01")
        out = lib(self.db, "new", "--markdown", "-", stdin=src)
        note = str(out["note_id"])
        self.assertEqual(out["actions"][0]["done"], False)
        conn = raw(self.db)
        tags = lambda: [(t["name"], t["field"], t["text"])
                        for t in lib(self.db, "show", note)["tags"]]
        self.assertEqual(tags(), [("Stride", False, True)])
        md = lib(self.db, "show", note, "--md")["text"]
        self.assertEqual(md.split("\n")[:2],
                         ["", "Plan **bold** *it* ~~old~~ <u>u</u> #stride"])
        lib(self.db, "tag", note, "#acme")
        self.assertEqual(tags(), [("acme", False, True),
                                  ("Stride", False, True)])
        self.assertFalse(lib(self.db, "tag", note, "STRIDE")["saved"])
        lib(self.db, "tag", note, "Big Client")
        self.assertEqual(tags(), [("acme", False, True),
                                  ("BigClient", False, True),
                                  ("Stride", False, True)])
        self.assertEqual(lib(self.db, "show", note)["text"].split("\n")[0],
                         "#acme #BigClient")
        self.assertEqual(lib(self.db, "show", note, "--md")["text"]
                         .split("\n")[0], "#acme #BigClient")
        self.assertIn("bad tag name", lib(self.db, "tag", note, "!!", expect=1))
        lib(self.db, "untag", note, "big client")
        lib(self.db, "untag", note, "STRIDE")
        lib(self.db, "untag", note, "acme")
        lib(self.db, "untag", note, "acme", expect=1)
        self.assertEqual(tags(), [])
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM tags WHERE name='BigClient'").fetchone())
        conn.close()
        self.assert_consistent(self.db)

    def test_dry_run_and_refusals(self):
        """--dry-run writes nothing; a malformed blob is never saved over."""
        conn = raw(self.db)
        before = conn.execute("SELECT content, updated_at FROM notes"
                              ).fetchall()
        out = lib(self.db, "--dry-run", "append", str(self.note["note_id"]),
                  "! dry")
        self.assertTrue(out["dry_run"])
        self.assertEqual(conn.execute("SELECT content, updated_at FROM notes"
                                      ).fetchall(), before)
        bad = conn.execute("INSERT INTO notes (title, content, created_at, "
                           "updated_at) VALUES ('bad', x'424e4246060000', 1, "
                           "1)").lastrowid
        err = lib(self.db, "append", str(bad), "x", expect=1)
        self.assertIn("cannot be read", err)
        out, _ = run("dbcheck.py", "--db", self.db, "--json", expect=1)
        self.assertIn("blob", [f["kind"] for f in out["findings"]])
        conn.execute("DELETE FROM notes WHERE id=?", (bad,))
        conn.close()
        self.assert_consistent(self.db)

    def test_waits_for_a_writer(self):
        """Another writer's lock is waited out (busy timeout), not broken."""
        holder = sqlite3.connect(self.db, isolation_level=None,
                                 check_same_thread=False)
        holder.execute("BEGIN IMMEDIATE")
        threading.Timer(1.0, lambda: holder.execute("COMMIT")).start()
        t0 = time.time()
        lib(self.db, "append", str(self.note["note_id"]), "after the lock")
        self.assertGreater(time.time() - t0, 0.9)
        holder.close()
        self.assert_consistent(self.db)


class PushPullRules(Base):
    """The seen_* rules at their edges, as the Notes C code applies them."""

    def setUp(self):
        """A note with two items; the first one's task id and uid."""
        self.db = new_db("rules")
        self.note = lib(self.db, "new", "Rules\n! parent item\n! other")
        self.uid = self.note["actions"][0]["uid"]
        self.conn = raw(self.db)
        self.task = self.conn.execute(
            "SELECT task_id FROM note_task WHERE uid=?",
            (self.uid,)).fetchone()[0]

    def tearDown(self):
        """Close the assertion connection."""
        self.conn.close()

    def put_line_back(self):
        """
        put_line_back — what an undo in Notes does: the removed line, with
        its uid, comes back and the note is saved.

        Output:
          save_note's dict.
        """
        import notes_lib
        import shared_db
        note = self.note["note_id"]
        c = shared_db.open_db(self.db)
        with shared_db.write_txn(c):
            doc = notes_lib.load_document(c, note)
            back = bnbf.Document.from_text("! parent item")
            back.blocks[0].action_uid = self.uid
            doc.blocks.insert(1, back.blocks[0])
            res = notes_lib.save_note(c, note, doc, doc.tags())
        c.close()
        return res

    def test_subtasks_go_with_their_parent(self):
        """Removing the line tombstones the subtasks too; the undo revives
        those, not one tombstoned earlier on its own."""
        sub = self.conn.execute(
            "INSERT INTO tasks (parent_id, title, updated_at) "
            "VALUES (?, 'sub', 5)", (self.task,)).lastrowid
        self.conn.execute("INSERT INTO task_tags (task_id, tag_id) SELECT ?,"
                          " tag_id FROM task_tags WHERE task_id=?",
                          (sub, self.task))
        old = self.conn.execute(
            "INSERT INTO tasks (parent_id, title, updated_at, deleted) "
            "VALUES (?, 'old', 7, 1)", (self.task,)).lastrowid
        lib(self.db, "replace", str(self.note["note_id"]), "Rules\n! other")
        rows = dict((r[0], r[1:]) for r in self.conn.execute(
            "SELECT id, deleted, updated_at FROM tasks WHERE id IN (?,?,?)",
            (self.task, sub, old)))
        self.assertEqual(rows[self.task][0], 1)
        self.assertEqual(rows[sub], rows[self.task])
        self.assertEqual(rows[old], (1, 7))
        self.assert_consistent(self.db)
        self.assertEqual(self.put_line_back()["revived"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT id, deleted FROM tasks WHERE id IN (?,?,?) ORDER BY id",
            (self.task, sub, old)).fetchall(),
            [(self.task, 0), (sub, 0), (old, 1)])
        self.assert_consistent(self.db)

    def test_revived_elsewhere(self):
        """A task Notes tombstoned and Tasks restored: no pull, no error,
        and seen_deleted is cleared when the line comes back."""
        lib(self.db, "replace", str(self.note["note_id"]), "Rules\n! other")
        self.conn.execute("UPDATE tasks SET deleted=0 WHERE id=?",
                          (self.task,))
        out, _ = run("dbcheck.py", "--db", self.db, "--json", "--strict")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["counts"]["pending_sync"], 0)
        self.assertEqual(lib(self.db, "sync")["synced"], [])
        lib(self.db, "resave", str(self.note["note_id"]))
        self.assertEqual(self.conn.execute(
            "SELECT t.deleted, nt.seen_deleted FROM tasks t JOIN note_task "
            "nt ON nt.task_id = t.id WHERE nt.uid=?", (self.uid,)
            ).fetchone(), (0, 1))
        self.assertEqual(self.put_line_back()["revived"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT seen_deleted FROM note_task WHERE uid=?",
            (self.uid,)).fetchone()[0], 0)
        self.assert_consistent(self.db)

    def test_refused_titles_are_pushed_back(self):
        """A title the line cannot show leaves the line; the line's text
        goes back to the task."""
        for title in (b"bad \xff bytes", b"nul \x00 inside",
                      "two\rlines".encode(), "para\u2029graph".encode(),
                      "line\nbreak".encode(), b"x due 2026-01-01", b"   "):
            with self.subTest(title=title):
                self.conn.execute("UPDATE tasks SET title=CAST(? AS TEXT) "
                                  "WHERE id=?", (title, self.task))
                out = lib(self.db, "sync")["synced"]
                self.assertEqual(len(out), 1)
                self.assertTrue(out[0]["saved"])
                self.assertEqual(self.conn.execute(
                    "SELECT t.title, nt.seen_title FROM tasks t JOIN "
                    "note_task nt ON nt.task_id = t.id WHERE t.id=?",
                    (self.task,)).fetchone(),
                    ("parent item", "parent item"))
                self.assert_consistent(self.db)

    def test_saves_only_when_something_changed(self):
        """A pending row whose line already agrees: seen_* follows, the
        note is not rewritten; an edit that changes nothing saves
        nothing."""
        self.conn.execute("UPDATE note_task SET seen_due=99 WHERE uid=?",
                          (self.uid,))
        self.conn.execute("UPDATE notes SET updated_at=1")
        out = lib(self.db, "sync")["synced"]
        self.assertEqual([o["saved"] for o in out], [False])
        self.assertEqual(self.conn.execute(
            "SELECT updated_at FROM notes").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT seen_due FROM note_task WHERE uid=?",
            (self.uid,)).fetchone()[0], 0)
        self.conn.execute("UPDATE tasks SET status=1 WHERE id=?",
                          (self.task,))
        self.assertFalse(lib(self.db, "action-undone",
                             str(self.uid))["saved"])
        self.assertEqual(self.conn.execute(
            "SELECT t.status, n.updated_at FROM tasks t, notes n "
            "WHERE t.id=?", (self.task,)).fetchone(), (1, 1))
        self.assert_consistent(self.db)

    def test_tags_after_an_item_and_retag(self):
        """tag puts #x on its own line after an action line; resave
        --tags repairs text tags that drifted."""
        note = str(self.note["note_id"])
        out = lib(self.db, "tag", note, "x")
        self.assertEqual([a["text"] for a in out["actions"]],
                         ["parent item", "other"])
        self.assertEqual(lib(self.db, "show", note)["text"].split("\n")[0],
                         "#x")
        self.conn.execute("DELETE FROM note_tags")
        out, _ = run("dbcheck.py", "--db", self.db, "--json")
        self.assertIn("note_tags", [f["kind"] for f in out["findings"]])
        lib(self.db, "resave", note)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM note_tags").fetchone()[0], 0)
        lib(self.db, "resave", note, "--tags")
        self.assertEqual(self.conn.execute(
            "SELECT t.name FROM note_tags nt JOIN tags t ON t.id = "
            "nt.tag_id").fetchall(), [("x",)])
        self.assert_consistent(self.db)


class Refusals(unittest.TestCase):
    """Files the scripts must not touch."""

    def test_foreign_and_missing_files(self):
        """An unstamped file and a missing file are refused, untouched."""
        foreign = os.path.join(TEST_DIR, "foreign.db")
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE notes (id INTEGER)")
        conn.commit()
        conn.close()
        size = os.path.getsize(foreign)
        err = lib(foreign, "tag", "1", "X", expect=1)
        self.assertIn("not a shared database", err)
        self.assertEqual(os.path.getsize(foreign), size)
        missing = os.path.join(TEST_DIR, "missing.db")
        lib(missing, "tag", "1", "X", expect=1)
        self.assertFalse(os.path.exists(missing))
        run("dbcheck.py", "--db", missing, expect=1)


class DbcheckFaults(Base):
    """dbcheck.py finds what a bad write leaves behind."""

    def test_injected_faults(self):
        """Each fault is reported under its kind."""
        db = new_db("faults")
        out = lib(db, "new", "Title\n! one\n! two")
        note = out["note_id"]
        uid1, uid2 = [a["uid"] for a in out["actions"]]
        self.assert_consistent(db)
        conn = raw(db)
        conn.execute("UPDATE action_uid_seq SET next=1")
        conn.execute("UPDATE notes SET title='stale', body_text='old'")
        conn.execute("UPDATE note_task SET seen_title='other' WHERE uid=?",
                     (uid1,))
        conn.execute("DELETE FROM note_task WHERE uid=?", (uid2,))
        conn.execute("UPDATE tasks SET deleted=0")   # undo the trigger
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("INSERT INTO note_task (uid, task_id, note_id, ord) "
                     "VALUES (50, 999, ?, 9)", (note,))
        conn.close()
        out, _ = run("dbcheck.py", "--db", db, "--json", expect=1)
        kinds = set(f["kind"] for f in out["findings"])
        for kind in ("uid_seq", "title", "body_text", "uid_unlinked",
                     "note_task_task", "foreign_key", "seen_mismatch"):
            self.assertIn(kind, kinds, out)
        self.assertNotEqual(c_check(db), [])

    def test_file_row_faults(self):
        """A row nothing names, a record naming a missing row, a picture
        row that is not a PNG, and a wrong size are each reported."""
        db = new_db("files")
        png = os.path.join(TEST_DIR, "faults.png")
        with open(png, "wb") as f:
            f.write(tiny_png())
        out = lib(db, "new", "Pictures\nbody")
        note = out["note_id"]
        lib(db, "add-image", str(note), png)
        self.assert_consistent(db)
        conn = raw(db)
        row = conn.execute("SELECT id FROM note_file").fetchone()[0]
        conn.execute("INSERT INTO note_file (note_id, name, size, data)"
                     " VALUES (?, 'stray.bin', 3, x'010203')", (note,))
        out, _ = run("dbcheck.py", "--db", db, "--json", "--strict",
                     expect=1)
        self.assertEqual([f["kind"] for f in out["findings"]],
                         ["file_unnamed"])
        conn.execute("DELETE FROM note_file WHERE name='stray.bin'")
        conn.execute("UPDATE note_file SET data=x'00', size=9 WHERE id=?",
                     (row,))
        out, _ = run("dbcheck.py", "--db", db, "--json", expect=1)
        self.assertEqual(sorted(f["kind"] for f in out["findings"]),
                         ["file_size", "image_not_png"])
        conn.execute("DELETE FROM note_file")
        out, _ = run("dbcheck.py", "--db", db, "--json", expect=1)
        self.assertEqual([f["kind"] for f in out["findings"]],
                         ["file_missing"])
        # The save stores a picture's row before the blob names it, so a
        # resave of the note cannot repair a missing row — it is reported,
        # and the note still opens for every other change.
        self.assertEqual(lib(db, "append", str(note), "more")["saved"],
                         True)
        conn.close()


class EmptyContent(Base):
    """dbcheck.py on notes with no content yet."""

    def test_null_and_empty_content_are_not_findings(self):
        """NULL / empty content: no blob_normalized (nothing to store)."""
        db = new_db("empty")
        conn = raw(db)
        for content in (None, b""):
            conn.execute("INSERT INTO notes (content, created_at, updated_at,"
                         " body_text) VALUES (?, 1, 1, '')", (content,))
        conn.close()
        out, _ = run("dbcheck.py", "--db", db, "--json", "--strict")
        self.assertTrue(out["ok"], out)
        self.assertNotIn("blob_normalized",
                         [f["kind"] for f in out["findings"]])


class Repairs(Base):
    """The FIRST_AID.md repairs work."""

    def test_uid_twice_and_stale_columns(self):
        """A blob copied between notes is repaired by resave --renumber."""
        db = new_db("repair")
        a = lib(db, "new", "Alpha\n! one\n! two")
        b = lib(db, "new", "Beta")
        conn = raw(db)
        conn.execute("UPDATE notes SET content=(SELECT content FROM notes "
                     "WHERE id=?) WHERE id=?", (a["note_id"], b["note_id"]))
        out, _ = run("dbcheck.py", "--db", db, "--json", expect=1)
        kinds = set(f["kind"] for f in out["findings"])
        self.assertTrue({"uid_twice", "title", "body_text"} <= kinds, out)
        uids = [x["uid"] for x in a["actions"]]
        fixed = lib(db, "resave", str(b["note_id"]), "--renumber",
                    *[str(u) for u in uids])
        self.assertEqual(fixed["created"], 2)
        self.assertFalse(set(x["uid"] for x in fixed["actions"]) & set(uids))
        self.assertEqual(conn.execute("SELECT title FROM notes WHERE id=?",
                                      (b["note_id"],)).fetchone()[0],
                         "Alpha")
        conn.close()
        self.assert_consistent(db)


KILL_MID_COPY = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import backup

def crash(copy, directory, now):
    # The copy is made and verified; the process dies before it is named.
    os.kill(os.getpid(), signal.SIGKILL)

backup.publish = crash
backup.main(["--db", sys.argv[2]])
"""


class Backups(Base):
    """backup.py: the module's scheme — private directory, verify, link to
    a UTC name, retention — in the default directory beside the file."""

    def setUp(self):
        """A database in its own folder (so its backups/ is its own)."""
        folder = os.path.join(TEST_DIR, "bk-%s" % self._testMethodName)
        os.makedirs(folder)
        self.db = os.path.join(folder, "shared_data.db")
        subprocess.run([os.environ["SKILL_DBTOOL"], "create", self.db],
                       check=True)
        lib(self.db, "new", "Backed up\n! item")
        self.dir = os.path.join(folder, "backups")

    def entries(self):
        """
        entries — the backup directory's entries, sorted.

        Output:
          list of names.
        """
        return sorted(os.listdir(self.dir))

    def test_backup(self):
        """Default directory, UTC name, verified, live file intact, the
        apps' schedule untouched."""
        t0 = time.time()
        out, _ = run("backup.py", "--db", self.db, "--json")
        self.assertEqual(os.path.dirname(out["backup"]), self.dir)
        name = os.path.basename(out["backup"])
        self.assertRegex(name, r"^shared_data-\d{8}-\d{6}Z(_\d\d)?\.db$")
        utc = [time.strftime("%Y%m%d-%H%M%SZ", time.gmtime(t))
               for t in (t0, time.time())]
        self.assertIn(name[len("shared_data-"):][:16], utc)
        out2, _ = run("backup.py", "--db", self.db, "--json")
        self.assertNotEqual(out["backup"], out2["backup"])
        self.assertEqual(self.entries(), sorted(
            os.path.basename(o["backup"]) for o in (out, out2)))
        # A VACUUM INTO copy is in rollback-journal mode (the apps' own
        # backups too); shared_db_open switches it to WAL when it is
        # opened.  That is an info note, not a finding; all else is clean.
        out3, _ = run("dbcheck.py", "--db", out["backup"], "--json",
                      "--strict")
        self.assertEqual([(f["severity"], f["kind"])
                          for f in out3["findings"]],
                         [("info", "journal_mode")])
        self.assertEqual(c_check(out["backup"]), [])
        conn = raw(out["backup"])
        self.assertEqual(conn.execute("SELECT title FROM notes").fetchone(),
                         ("Backed up",))
        conn.close()
        conn = raw(self.db)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM shared_settings").fetchone()[0], 0)
        conn.close()
        self.assert_consistent(self.db)

    def test_retention_and_leftovers(self):
        """backup_keep is applied to backup-shaped names only; stale
        private directories go, fresh ones and other names stay; --dir
        is never pruned."""
        conn = raw(self.db)
        conn.execute("INSERT INTO shared_settings VALUES ('backup_keep', "
                     "'2')")
        conn.close()
        os.makedirs(self.dir)
        keep = ["shared_data-20200101-000000.db", "notes.txt",
                ".in-progress-abc", ".in-progress-fresh1"]
        for name in keep[:2]:
            open(os.path.join(self.dir, name), "w").close()
        stale = os.path.join(self.dir, ".in-progress-Stale9")
        for d in (stale, os.path.join(self.dir, keep[2]),
                  os.path.join(self.dir, keep[3])):
            os.makedirs(d)
            open(os.path.join(d, "copy.db"), "w").close()
        old = time.time() - 2 * 3600
        for d in (stale, os.path.join(self.dir, keep[2])):
            os.utime(os.path.join(d, "copy.db"), (old, old))
            os.utime(d, (old, old))
        made = [run("backup.py", "--db", self.db, "--json")[0]["backup"]
                for _ in range(3)]
        self.assertEqual(self.entries(), sorted(
            keep + [os.path.basename(p) for p in made[1:]]))
        other = os.path.join(TEST_DIR, "bk-keep-all")
        for _ in range(3):
            run("backup.py", "--db", self.db, "--dir", other)
        self.assertEqual(len(os.listdir(other)), 3)

    def test_killed_mid_copy(self):
        """A run killed after VACUUM INTO leaves no backup-shaped file,
        only a private directory, which a later run removes once stale."""
        res = subprocess.run([sys.executable, "-B", "-c", KILL_MID_COPY,
                              SCRIPTS, self.db])
        self.assertEqual(res.returncode, -9)
        left = self.entries()
        self.assertEqual(len(left), 1)
        self.assertRegex(left[0], r"^\.in-progress-[A-Za-z0-9]{6}$")
        self.assertEqual(os.listdir(os.path.join(self.dir, left[0])),
                         ["copy.db"])
        out, _ = run("backup.py", "--db", self.db, "--json")
        self.assertIn(left[0], self.entries())     # not an hour old yet
        old = time.time() - 2 * 3600
        tmp = os.path.join(self.dir, left[0])
        os.utime(os.path.join(tmp, "copy.db"), (old, old))
        os.utime(tmp, (old, old))
        out2, _ = run("backup.py", "--db", self.db, "--json")
        self.assertEqual(self.entries(), sorted(
            os.path.basename(o["backup"]) for o in (out, out2)))
        self.assert_consistent(self.db)


if __name__ == "__main__":
    unittest.main()
