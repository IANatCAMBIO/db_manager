"""
test_import.py — import_apple_notes.py's import phase on a synthetic
export (the AppleScript phase talks to the user's real Notes.app, so it is
never run by the tests): folder tags, text, '!' items, image attachments,
skipped non-images, modified dates, and the backup taken first.
"""

import os
import time

from fixture import TEST_DIR, lib, new_db, raw, run, tiny_png
from test_notes_lib import Base


class ImportFromDir(Base):
    """Import a prepared export directory."""

    def test_import(self):
        """Two notes land where the shell importer would put them."""
        db = new_db("import")
        work = os.path.join(TEST_DIR, "export")
        os.makedirs(work)
        with open(os.path.join(work, "1.html"), "w") as f:
            f.write("<html><body><div>Groceries</div><div>milk</div>"
                    "<div>! buy bread due 2026-10-30</div></body></html>")
        with open(os.path.join(work, "2.html"), "w") as f:
            f.write("<html><body><p>Trip</p><p>café notes</p>"
                    "</body></html>")
        with open(os.path.join(work, "2-att1"), "wb") as f:
            f.write(tiny_png())
        with open(os.path.join(work, "2-att2"), "w") as f:
            f.write("not an image")
        with open(os.path.join(work, "manifest.tsv"), "w") as f:
            f.write("1\tiCloud/Home\t2025-3-4 5:06:07\n"
                    "2\tTravel\t2024-12-25 23:59:00\n")
        # No --backup-dir: the copy lands in "backups" beside the file.
        backups = os.path.join(os.path.dirname(db), "backups")
        before = set(os.listdir(backups)) if os.path.isdir(backups) else set()
        out, err = run("import_apple_notes.py", "--db", db, "--from-dir",
                       work)
        self.assertIn("Done: 2 note(s) and 1 image(s)", out)
        self.assertIn("1 non-image attachment(s) skipped", out)
        made = set(os.listdir(backups)) - before
        self.assertEqual(len(made), 1)
        self.assertIn("backup: %s" % os.path.join(backups, made.pop()), out)
        conn = raw(db)
        rows = conn.execute("SELECT id, title, updated_at FROM notes "
                            "ORDER BY id").fetchall()
        self.assertEqual([r[1] for r in rows], ["Groceries", "Trip"])
        self.assertEqual(rows[0][2], int(time.mktime(
            time.strptime("2025-3-4 5:06:07", "%Y-%m-%d %H:%M:%S"))))
        shown = lib(db, "show", str(rows[0][0]))
        names = lambda tags: [(t["name"], t["text"]) for t in tags]
        self.assertEqual(names(shown["tags"]), [
            ("AppleNotesImport", True), ("Home", True), ("iCloud", True)])
        self.assertEqual(shown["actions"][0]["text"], "buy bread")
        self.assertEqual(shown["actions"][0]["due"], "2026-10-30")
        self.assertEqual(names(lib(db, "show", str(rows[1][0]))["tags"]),
                         [("AppleNotesImport", True), ("Travel", True)])
        conn.close()
        self.assert_consistent(db)
