#!/usr/bin/env python3
"""
dbcheck.py — check the shared Notes + Tasks database, read-only.

Runs every check shared_db_check (shared_data/src/shared_db.c) runs —
quick_check (integrity_check with --full), foreign_key_check, both stamps,
WAL mode, and the cross-table invariants, with the same messages — and
then what only a reader of the note blobs can see:

  - every note's content decodes (bnbf.py, the app's own rules);
  - notes.title / notes.body_text / note_tags agree with the content;
  - note_file: every row a note's content names (a picture, an attached
    file) exists and is the note's, a picture's row holds a PNG, no row
    names row 0, and a row nothing names is reported (Notes' launch sweep
    removes it);
  - action uids: each uid in a blob has its note_task row pointing at that
    note, no uid is in two notes, every live linked task that Notes knows
    as live still has its line (not checked for a note whose content
    cannot be read), action_uid_seq.next is above every uid in use;
  - the seen_* baseline: a line that disagrees with seen_* (a write that
    bypassed the save), and pending pulls (SHARED_DB_SQL_ACTION_PENDING:
    a task changed outside Notes that Notes — or `notes_lib.py sync` — has
    not applied yet).

All of it in one read transaction (one snapshot); a note that cannot be
checked is reported and the run goes on.  Severities: error (the
file breaks an invariant: exit 1), warning (stale or unusual, the apps
cope: exit 0 unless --strict), info (normal pending work).

Usage: dbcheck.py [--db PATH] [--full] [--json] [--strict]
Exit status: 0 healthy, 1 errors found (or warnings with --strict) or the
file could not be opened, 2 usage.
"""

import argparse
import json
import sys

import bnbf
import shared_db

# The invariants of shared_db.c, same SQL, same messages (kind, sql).
INVARIANTS = [
    ("note_task_task",
     "SELECT printf('note_task uid %d: task %d does not exist', nt.uid,"
     " nt.task_id) FROM note_task nt WHERE NOT EXISTS (SELECT 1 FROM tasks t"
     " WHERE t.id = nt.task_id) ORDER BY nt.uid"),
    ("note_task_note",
     "SELECT printf('note_task uid %d: note %d does not exist', nt.uid,"
     " nt.note_id) FROM note_task nt WHERE NOT EXISTS (SELECT 1 FROM notes n"
     " WHERE n.id = nt.note_id) ORDER BY nt.uid"),
    ("uid_seq",
     "SELECT 'action_uid_seq has no row (id = 1)' WHERE NOT EXISTS (SELECT 1"
     " FROM action_uid_seq WHERE id = 1) UNION ALL SELECT"
     " printf('action_uid_seq.next is %d but the largest note_task uid is"
     " %d', s.next, m.u) FROM action_uid_seq s, (SELECT MAX(uid) AS u FROM"
     " note_task) m WHERE s.id = 1 AND m.u IS NOT NULL AND s.next <= m.u"),
    ("subtask_parent",
     "SELECT printf('task %d: parent task %d does not exist', c.id,"
     " c.parent_id) FROM tasks c WHERE c.parent_id IS NOT NULL AND NOT EXISTS"
     " (SELECT 1 FROM tasks p WHERE p.id = c.parent_id) ORDER BY c.id"),
    ("subtask_depth",
     "SELECT printf('task %d: its parent %d is itself a subtask of %d',"
     " c.id, p.id, p.parent_id) FROM tasks c JOIN tasks p ON p.id ="
     " c.parent_id WHERE p.parent_id IS NOT NULL ORDER BY c.id"),
    ("tag_unused",
     "SELECT printf('tag %d (%s): no note or task carries it', g.id, g.name)"
     " FROM tags g WHERE NOT EXISTS (SELECT 1 FROM note_tags WHERE tag_id ="
     " g.id) AND NOT EXISTS (SELECT 1 FROM task_tags WHERE tag_id = g.id)"
     " ORDER BY g.id"),
    ("change_rev",
     "SELECT printf('change_rev has no row \"%s\"', v.name) FROM (SELECT '"
     + shared_db.REV_TASKS + "' AS name UNION ALL SELECT '"
     + shared_db.REV_NOTES + "' UNION ALL SELECT '"
     + shared_db.REV_BROWSER + "') v WHERE NOT EXISTS (SELECT 1 FROM"
     " change_rev c WHERE c.name = v.name)"),
]


class Findings:
    """The accumulated findings, each {severity, kind, message}."""

    def __init__(self):
        """
        Findings — empty.

        Output:
          the list holder.
        """
        self.items = []

    def add(self, severity, kind, message):
        """
        add — record one finding.

        Inputs:
          severity — "error", "warning" or "info".
          kind     — short machine-readable category.
          message  — human-readable text.

        Output:
          none.
        """
        self.items.append({"severity": severity, "kind": kind,
                           "message": message})

    def count(self, severity):
        """
        count — findings of one severity.

        Inputs:
          severity — as add.

        Output:
          int.
        """
        return sum(1 for f in self.items if f["severity"] == severity)


def rows_as_findings(conn, sql, kind, out, prefix="", skip=None):
    """
    rows_as_findings — every row's first column is one error finding (a
    row equal to `skip` excepted); a query failing because the file is
    damaged is itself an integrity error.

    Inputs:
      conn   — connection.
      sql    — the query.
      kind   — finding kind.
      out    — Findings.
      prefix — message prefix.
      skip   — row text meaning "no finding" (e.g. "ok"), or None.

    Output:
      none.
    """
    try:
        for row in conn.execute(sql):
            text = "" if row[0] is None else str(row[0])
            if skip is None or text != skip:
                out.add("error", kind, prefix + text)
    except Exception as e:      # sqlite3.DatabaseError on a damaged file
        out.add("error", "integrity",
                "the file is damaged: %s (while running: %.60s)" % (e, sql))


def check_module(conn, full, out):
    """
    check_module — the checks of shared_db_check.

    Inputs:
      conn — connection inside a read transaction.
      full — integrity_check instead of quick_check.
      out  — Findings.

    Output:
      none.
    """
    pragma = "integrity_check" if full else "quick_check"
    rows_as_findings(conn, "PRAGMA " + pragma, "integrity", out,
                     pragma + ": ", "ok")
    rows_as_findings(
        conn, "SELECT printf('%s rowid %d: no row in %s for foreign key %d',"
        " \"table\", rowid, parent, fkid) FROM pragma_foreign_key_check",
        "foreign_key", out)
    app, ver, _ = shared_db.read_stamps(conn)
    if app != shared_db.APPLICATION_ID:
        out.add("error", "stamp", "application_id is 0x%08X, expected 0x%08X"
                % (app, shared_db.APPLICATION_ID))
    if ver != shared_db.SCHEMA_VERSION:
        out.add("error", "stamp", "user_version is %d, expected %d"
                % (ver, shared_db.SCHEMA_VERSION))
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    if mode != "wal":
        # Normal for a backup copy (made in rollback-journal mode); an app
        # switches a file to WAL when it opens it.  Not an error, as in the
        # C module's check on a read-only connection.
        out.add("info", "journal_mode",
                "journal_mode is \"%s\" (normal for a backup copy; an app "
                "switches it to WAL when it opens it)" % mode)
    for kind, sql in INVARIANTS:
        rows_as_findings(conn, sql, kind, out)


def nocase(name):
    """
    nocase — a tag name as the tags table compares it (COLLATE NOCASE:
    ASCII letters folded, nothing else).

    Inputs:
      name — str.

    Output:
      str.
    """
    return name.translate(NOCASE_TABLE)


NOCASE_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                             "abcdefghijklmnopqrstuvwxyz")


# What every PNG starts with (a picture's note_file row holds one).
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def check_note(note_id, title, content, body, tags, files, links, where,
               out):
    """
    check_note — one note: its content decodes, the app would store it
    byte for byte as it is, its title / body_text / note_tags agree, the
    note_file rows it names are its own (and those it owns are named),
    and each action line's uid is linked to this note with a seen_*
    baseline that matches the line.  Only the TEXT tags (in_text) follow
    the content; the Tags field's are the user's.

    Inputs:
      note_id, title, content, body — the notes row.
      tags  — the names of the note's text tags (note_tags.in_text).
      files — note_file id -> (note_id, name, first 8 bytes, size agrees)
              for every row of the file (see check_notes).
      links — uid -> (uid, note_id, seen_title, seen_done, seen_due,
              seen_deleted, task id, task deleted) (see check_notes).
      where — uid -> note id of the lines seen so far (filled here).
      out   — Findings.

    Output:
      (action lines, largest uid); None when the content cannot be read.
    """
    doc = bnbf.Document.from_bnbf(content)
    if doc.error is not None:
        out.add("error", "blob", "note %d: content cannot be read: %s"
                % (note_id, doc.error))
        return None
    # NULL or empty content is a note with no text yet, as the app reads
    # it; only a real blob can be stored differently.
    if content and doc.to_bnbf() != content:
        out.add("warning", "blob_normalized",
                "note %d: the app would store this content differently on "
                "its next save: %s" % (note_id, ", ".join(
                    "%s %d" % (k, v) for k, v in doc.report.items()
                    if v and k != "image_inline") or "record layout"))
    if title != doc.title():
        out.add("warning", "title", "note %d: title %r, content says %r"
                % (note_id, title, doc.title()))
    if body is not None and body != doc.plain_text():
        out.add("warning", "body_text", "note %d: body_text is stale "
                "(search sees old text)" % note_id)
    if set(map(nocase, tags)) != set(map(nocase, doc.tags())):
        out.add("warning", "note_tags", "note %d: its text tags are %r, the "
                "text's #tags are %r" % (note_id, sorted(tags),
                                          sorted(doc.tags())))
    named = set(doc.file_ids())
    for fid in sorted(named):
        row = files.get(fid)
        if row is None or row[0] != note_id:
            out.add("error", "file_missing", "note %d: its content names "
                    "note_file row %d, which %s" % (
                        note_id, fid, "does not exist" if row is None
                        else "belongs to note %d" % row[0]))
    for image in doc.image_objects():
        row = files.get(image.file_id)
        if image.file_id == 0:
            out.add("error", "file_row_zero", "note %d: a picture names "
                    "no row (row 0); a save stores pictures first"
                    % note_id)
        elif row is not None and row[0] == note_id and \
                not row[2].startswith(PNG_SIGNATURE):
            out.add("warning", "image_not_png", "note %d: picture row %d "
                    "does not hold a PNG" % (note_id, image.file_id))
    for fid, row in sorted(files.items()):
        if row[0] != note_id:
            continue
        if fid not in named:
            out.add("warning", "file_unnamed", "note %d: note_file row %d "
                    "(%s) is named by nothing in the content; Notes' launch "
                    "sweep removes it" % (note_id, fid, row[1]))
        if not row[3]:
            out.add("error", "file_size", "note_file row %d: size differs "
                    "from length(data)" % fid)
    items = 0
    max_uid = 0
    for a in doc.actions():
        items += 1
        uid = a["uid"]
        if uid == 0:
            out.add("warning", "uid_missing",
                    "note %d: action line %d (%r) has no uid; the next "
                    "save creates its task" % (note_id, a["ord"], a["text"]))
            continue
        max_uid = max(max_uid, uid)
        if uid in where:
            out.add("error", "uid_twice", "uid %d is in notes %d and %d"
                    % (uid, where[uid], note_id))
            continue
        where[uid] = note_id
        link = links.get(uid)
        if link is None:
            out.add("error", "uid_unlinked",
                    "note %d: action line %d (%r) carries uid %d, which "
                    "has no note_task row" % (note_id, a["ord"], a["text"],
                                              uid))
            continue
        (_, link_note, s_title, s_done, s_due, s_del, task_id,
         t_deleted) = link
        if link_note != note_id:
            out.add("error", "uid_wrong_note",
                    "uid %d: line in note %d, note_task says note %d"
                    % (uid, note_id, link_note))
        if t_deleted and s_del:
            out.add("warning", "line_of_tombstone",
                    "note %d: line %r is back but task %d is still "
                    "tombstoned; the next save revives it"
                    % (note_id, a["text"], task_id))
            continue
        if t_deleted:
            continue                  # pending_delete, reported already
        line = (a["text"], 1 if a["done"] else 0, a["due"])
        seen = (s_title, 1 if s_done else 0, s_due)
        if line != seen:
            out.add("warning", "seen_mismatch",
                    "note %d uid %d: line %r differs from its seen_* "
                    "baseline %r (a write bypassed the save; the next save "
                    "pushes the line)" % (note_id, uid, line, seen))
    return items, max_uid


def check_notes(conn, out):
    """
    check_notes — the pending pulls (the module's one predicate), every
    note (check_note) with its note_tags, then the links whose line is missing and the uid
    high-water mark against the blobs.

    Inputs:
      conn — connection inside a read transaction.
      out  — Findings.

    Output:
      dict of counts for the summary.
    """
    links = {}
    for row in conn.execute(
            "SELECT nt.uid, nt.note_id, nt.seen_title, nt.seen_done,"
            " nt.seen_due, nt.seen_deleted, t.id, t.deleted"
            " FROM note_task nt JOIN tasks t ON t.id = nt.task_id"):
        links[row[0]] = row
    pending = 0
    for uid, task_id, deleted in conn.execute(
            "SELECT nt.uid, t.id, t.deleted FROM note_task nt JOIN tasks t"
            " ON t.id = nt.task_id WHERE " + shared_db.SQL_ACTION_PENDING +
            " ORDER BY nt.uid"):
        pending += 1
        if deleted:
            out.add("info", "pending_delete",
                    "uid %d (task %d) was deleted outside Notes; the line is "
                    "unmarked on the next sync" % (uid, task_id))
        else:
            out.add("info", "pending_pull",
                    "uid %d (task %d) changed outside Notes; the line is "
                    "updated on the next sync" % (uid, task_id))
    tags = {}                         # note id -> its text tags' names
    for note_id, name in conn.execute(
            "SELECT nt.note_id, t.name FROM note_tags nt JOIN tags t"
            " ON t.id = nt.tag_id WHERE nt.in_text = 1"):
        tags.setdefault(note_id, []).append(name)
    files = {}                        # note_file id -> (note, name, head, ok)
    for fid, note_id, name, head, ok in conn.execute(
            "SELECT id, note_id, name, substr(data, 1, 8),"
            " size = length(data) FROM note_file"):
        files[fid] = (note_id, name, bytes(head or b""), bool(ok))
    where = {}                        # uid -> note id (from blobs)
    unreadable = set()                # notes whose lines are unknown
    notes = items = max_uid = 0
    for note_id, title, content, body in conn.execute(
            "SELECT id, title, content, body_text FROM notes ORDER BY id"):
        notes += 1
        try:
            got = check_note(note_id, title, content, body,
                             tags.get(note_id, []), files, links, where, out)
        except Exception as e:        # a shape no rule foresaw: report it
            out.add("error", "blob", "note %d: content cannot be checked: "
                    "%s: %s" % (note_id, type(e).__name__, e))
            got = None
        if got is None:
            unreadable.add(note_id)
            continue
        items += got[0]
        max_uid = max(max_uid, got[1])
    for uid, link in links.items():
        if not link[7] and not link[5] and uid not in where and \
                link[1] not in unreadable:
            out.add("error", "line_missing",
                    "uid %d: task %d is live and linked to note %d, but no "
                    "line of that note carries the uid"
                    % (uid, link[6], link[1]))
    row = conn.execute("SELECT next FROM action_uid_seq WHERE id=1").fetchone()
    if row is not None and max_uid and row[0] <= max_uid:
        out.add("error", "uid_seq",
                "action_uid_seq.next is %d but a note blob carries uid %d"
                % (row[0], max_uid))
    return {"notes": notes, "action_lines": items, "pending_sync": pending}


def run_checks(conn, full):
    """
    run_checks — every check in one read snapshot.

    Inputs:
      conn — read-only connection (open_db).
      full — integrity_check instead of quick_check.

    Output:
      (Findings, counts dict).
    """
    out = Findings()
    conn.execute("BEGIN")
    try:
        check_module(conn, full, out)
        if out.count("error") and any(f["kind"] == "integrity"
                                      for f in out.items):
            counts = {}
        else:
            counts = check_notes(conn, out)
    finally:
        conn.execute("COMMIT")
    return out, counts


def main(argv=None):
    """
    main — parse, open read-only, check, report.

    Inputs:
      argv — arguments (None = sys.argv[1:]).

    Output:
      exit status (see the module docstring).
    """
    p = argparse.ArgumentParser(prog="dbcheck.py")
    p.add_argument("--db")
    p.add_argument("--full", action="store_true",
                   help="integrity_check instead of quick_check")
    p.add_argument("--json", action="store_true")
    p.add_argument("--strict", action="store_true",
                   help="warnings fail the check too")
    args = p.parse_args(argv)
    # Titles read from the file may hold undecodable bytes
    # (shared_db.text_factory): print them escaped rather than fail.
    sys.stdout.reconfigure(errors="backslashreplace")
    try:
        conn = shared_db.open_db(args.db, readonly=True)
    except (shared_db.SharedDbError, OSError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    try:
        findings, counts = run_checks(conn, args.full)
    finally:
        conn.close()
    errors = findings.count("error")
    warnings = findings.count("warning")
    ok = errors == 0 and not (args.strict and warnings)
    if args.json:
        json.dump({"ok": ok, "errors": errors, "warnings": warnings,
                   "counts": counts, "findings": findings.items},
                  sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    else:
        for f in findings.items:
            print("%-7s %-16s %s" % (f["severity"], f["kind"], f["message"]))
        print("%s: %d error(s), %d warning(s); %s" % (
            "OK" if ok else "FAILED", errors, warnings,
            ", ".join("%s %d" % kv for kv in counts.items())))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
