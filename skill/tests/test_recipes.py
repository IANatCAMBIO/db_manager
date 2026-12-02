"""
test_recipes.py — every `-- recipe:` SQL block of reference/RECIPES.md is
executed against a staged database built with notes_lib.py, and its
result checked.  A recipe without an expectation here fails the test, so
the document cannot gain untested SQL.
"""

import os
import re
import sqlite3
import time

import bnbf
from fixture import HERE, lib, new_db, raw
from test_notes_lib import Base

RECIPES = os.path.join(HERE, "..", "reference", "RECIPES.md")


def load_recipes():
    """
    load_recipes — the recipe blocks of RECIPES.md.

    Output:
      dict name -> list of SQL statements (split at ';' + newline).
    """
    text = open(RECIPES, encoding="utf-8").read()
    out = {}
    for block in re.findall(r"```sql\n(.*?)```", text, re.S):
        m = re.match(r"-- recipe: (\w+)\n", block)
        if m:
            body = block[m.end():]
            out[m.group(1)] = [s.strip() for s in re.split(r";\s*\n", body)
                               if s.strip()]
    return out


def today():
    """
    today — local midnight of today, as the apps store a due date.

    Inputs:
      none.

    Output:
      int UNIX time.
    """
    t = time.localtime()
    return bnbf.local_midnight(t.tm_year, t.tm_mon, t.tm_mday)


class Recipes(Base):
    """Run each recipe and check its effect."""

    def setUp(self):
        """Notes with given tags, #tags and items, built through notes_lib."""
        self.db = new_db("recipes")
        self.recipes = load_recipes()
        d = time.strftime("%Y-%m-%d", time.localtime(today()))
        self.stride = lib(self.db, "new", "--tag", "Salt", "--tag",
                          "Deployments", "--tag", "Stride", "-",
                          stdin="Stride kickoff\n! send report due %s\n"
                          "! book room\n! finished thing\n" % d)
        self.reports = lib(self.db, "new", "--tag", "Stride", "--tag",
                           "Reports", "Weekly\n! rerun reports due 2099-01-05")
        self.acme = lib(self.db, "new", "--tag", "Acme", "--markdown",
                        "Acme notes #acme\n! call Acme")
        lib(self.db, "action-done",
            str(self.stride["actions"][2]["uid"]))
        self.conn = raw(self.db)
        self.used = set()

    def tearDown(self):
        """Close the assertion connection."""
        self.conn.close()

    def q(self, name, /, **params):
        """
        q — run a recipe (all its statements, one write transaction) and
        return the last statement's rows.

        Inputs:
          name   — recipe name (positional only: a recipe may itself
                   take a :name parameter).
          params — its parameters.

        Output:
          list of tuples.
        """
        rows = []
        self.used.add(name)
        self.conn.execute("BEGIN IMMEDIATE")
        for sql in self.recipes[name]:
            rows = self.conn.execute(sql, params).fetchall()
        self.conn.execute("COMMIT")
        return rows

    def uid(self, note, k):
        """
        uid — the uid of item k of a note created in setUp.

        Inputs:
          note — notes_lib's result for the note.
          k    — the item's position among its action lines.

        Output:
          int uid.
        """
        return note["actions"][k]["uid"]

    def task_of(self, uid):
        """
        task_of — the task id behind an action uid.

        Inputs:
          uid — note_task.uid.

        Output:
          int task id.
        """
        return self.conn.execute("SELECT task_id FROM note_task WHERE uid=?",
                                 (uid,)).fetchone()[0]

    def visible(self, note):
        """
        visible — the action_items view's `visible` for a note's items.

        Inputs:
          note — notes_lib's result for the note.

        Output:
          the distinct values (a list).
        """
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT visible FROM action_items WHERE note_id=?",
            (note["note_id"],))]

    def test_all_recipes(self):
        """Each recipe returns or changes exactly what RECIPES.md says."""
        today_s = time.strftime("%Y-%m-%d", time.localtime(today()))
        rows = self.q("open_items_of_notes_with_tag", tag="stride")
        self.assertEqual(sorted(r[1] for r in rows),
                         ["book room", "rerun reports", "send report"])
        rows = self.q("open_tasks_with_tag", tag="action items")
        self.assertEqual(sorted(r[1] for r in rows),
                         ["book room", "call Acme", "rerun reports",
                          "send report"])
        rows = self.q("due_this_week")
        self.assertEqual([(r[1], r[2], r[3], r[5]) for r in rows],
                         [("send report",
                           "Action Items, Salt, Deployments, Stride", today_s,
                           self.uid(self.stride, 0))])
        rows = self.q("item_by_uid", uid=self.uid(self.stride, 2))
        self.assertEqual((rows[0][2], rows[0][3], rows[0][5], rows[0][7]),
                         ("Stride kickoff",
                          self.task_of(self.uid(self.stride, 2)), 2,
                          "Action Items, Salt, Deployments, Stride"))
        self.assertEqual(self.q("pending_sync"), [])
        rows = self.q("search_notes", term="RERUN")
        self.assertEqual([r[1] for r in rows], ["Weekly"])
        rows = self.q("tags")
        # Open tasks per tag: an item's task carries its note's tags too.
        self.assertEqual([(r[1], r[2], r[5], r[6]) for r in rows], [
            ("", "acme", 1, 1), ("❗", "Action Items", 0, 4),
            ("", "Deployments", 1, 2), ("", "Reports", 1, 1),
            ("", "Salt", 1, 2), ("", "Stride", 2, 3)])
        self.assertEqual([r[1:] for r in self.q("notes_with_tag", tag="acme")],
                         [("Acme notes #acme", 0, 1)])

        # Writes: rows first, then the notes follow through sync.
        book = self.uid(self.stride, 1)
        self.q("mark_done", uid=book)
        self.assertEqual(len(self.q("pending_sync")), 1)
        self.q("reopen", uid=self.uid(self.stride, 2))
        self.q("set_due", task_id=self.task_of(book), date="2026-12-31")
        self.q("rename", task_id=self.task_of(self.uid(self.acme, 0)),
               title="call Acme back")
        self.q("create_task", title="plain task", due=today(), tag=" Work ")
        plain = self.conn.execute(
            "SELECT id FROM tasks WHERE title = 'plain task'").fetchone()[0]
        self.assertEqual(self.conn.execute(
            "SELECT g.name FROM task_tags tt JOIN tags g"
            " ON g.id = tt.tag_id WHERE tt.task_id = ?", (plain,)).fetchall(),
            [("Work",)])
        sub = self.conn.execute(
            "INSERT INTO tasks (parent_id, title, updated_at) "
            "VALUES (?, 'sub', 1)", (plain,)).lastrowid
        self.conn.execute(
            "INSERT INTO task_tags (task_id, tag_id) SELECT ?, tag_id"
            " FROM task_tags WHERE task_id = ?", (sub, plain))
        self.q("tombstone_task", task_id=plain)
        both = self.conn.execute(
            "SELECT deleted, updated_at FROM tasks WHERE id IN (?, ?)",
            (plain, sub)).fetchall()
        self.assertEqual(len(set(both)), 1)
        self.assertEqual(both[0][0], 1)
        reports = self.task_of(self.uid(self.reports, 0))
        self.q("tag_task", task_id=reports, tag="work")
        self.q("untag_task", task_id=reports, tag="Work")
        self.q("untag_task", task_id=reports, tag="Action Items")
        for tag in ("Stride", "Reports"):      # the note's, taken at creation
            self.q("untag_task", task_id=reports, tag=tag)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_tags WHERE task_id = ?",
            (reports,)).fetchone()[0], 0)      # the last tag comes off (201)
        lib(self.db, "sync")
        shown = lib(self.db, "show", str(self.stride["note_id"]))
        self.assertEqual([(a["text"], a["done"], a["due"])
                          for a in shown["actions"]],
                         [("send report", False, today_s),
                          ("book room", True, "2026-12-31"),
                          ("finished thing", False, None)])
        self.assertEqual(lib(self.db, "show", str(self.acme["note_id"]))[
            "actions"][0]["text"], "call Acme back")
        self.assertEqual(self.conn.execute(
            "SELECT status, due_time, deleted FROM tasks WHERE "
            "title = 'plain task'").fetchone(), (0, 1020, 1))
        self.assertIsNone(self.conn.execute(
            "SELECT group_concat(g.name, ',') FROM task_tags tt"
            " JOIN tags g ON g.id = tt.tag_id WHERE tt.task_id = ?",
            (reports,)).fetchone()[0])      # untagged, and sync leaves it so
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM tags WHERE name = 'Work'").fetchone())

        # Note metadata: the Trash (tags kept), a tag's emoji and favorite
        # flag.
        note_tags = lambda note: self.conn.execute(
            "SELECT g.name, nt.in_field, nt.in_text FROM note_tags nt"
            " JOIN tags g ON g.id = nt.tag_id WHERE nt.note_id = ?"
            " ORDER BY g.name COLLATE NOCASE", (note["note_id"],)).fetchall()
        self.q("trash_note", note_id=self.reports["note_id"])
        self.assertEqual(self.visible(self.reports), [0])
        self.q("restore_note", note_id=self.reports["note_id"])
        self.assertEqual(self.visible(self.reports), [1])
        self.assertEqual(note_tags(self.reports),
                         [("Reports", 0, 1), ("Stride", 0, 1)])
        self.q("set_tag_emoji", tag="stride", emoji="🚀")
        self.q("favorite_tag_in_notes", tag="Stride", favorite=1)
        self.assertEqual(self.conn.execute(
            "SELECT emoji, favorite_notes, favorite_tasks FROM tags"
            " WHERE name = 'Stride'").fetchone(), ("🚀", 1, 0))
        self.assertEqual(sorted(set(self.recipes) - self.used), [],
                         "untested recipes")
        self.assert_consistent(self.db)
