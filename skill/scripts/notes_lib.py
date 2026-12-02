#!/usr/bin/env python3
"""
notes_lib.py — change a note's CONTENT (and the action items its '!' lines
are) in the shared database exactly as the Notes app does, in ONE
BEGIN IMMEDIATE transaction per command.

Every content change runs the app's save sequence (notes serialize.c
on_note_document_save + db.c on_db_note_save_actions, with the seen_*
baseline of shared_data/PLAN.md "No lost updates"):

  1. load the blob into a document (bnbf.py) — a malformed blob is
     refused, never overwritten;
  2. PULL (on_note_document_reconcile): rows of this note that need a
     pull (SHARED_DB_SQL_ACTION_PENDING: the task differs from its seen_*
     baseline, or someone else tombstoned it) are rendered into the lines
     first, and a task deleted elsewhere unmarks its line (drops the '!');
     a title or due date the line refuses stays as the line has it, and
     the save pushes the line's value back;
  3. the edit;
  4. SAVE — only when the pull or the edit changed something (as the app):
     uids for new / duplicated action lines (action_uid_seq); a note_file
     row for every picture not stored yet; the blob, notes.title,
     notes.body_text, updated_at; the note_file rows the content no
     longer names deleted; then each line's task: created when new (the
     schema tags it "Action Items" ❗, it takes the note's tags, and its
     notes start as the line's context — the lines before it and the
     line itself), else a field is written only where the line differs
     from seen_*; a task Notes tombstoned whose line is back is revived
     with the subtasks tombstoned with it; tasks whose line is gone are
     tombstoned with their subtasks and seen_deleted = 1; the note's TEXT
     tags (note_tags.in_text) follow its #tags when they changed, and its
     live tasks gain and lose what the note's tag set gained and lost.

A note's first line is its TAG LINE: its #tags, the title is the line
after it (show --md prints it first; body_text starts with it).  A tag
given from outside (`tag`, `new --tag`) goes on the end of the tag line
as Notes writes it: any name, made a #word (tag_word: "Old Projects" →
#OldProjects).  A #word in the body is a tag too; `untag` takes a tag out
wherever it is.  Content you give (`new`, `append`, `replace`) never
includes the tag line: `replace` keeps the note's.  Rows with in_field
are the move from folders' old Tags field.  Tags are shared with Tasks
(one `tags` table); the schema's triggers delete a tag once no note or
task carries it.

A picture is a note_file row of the note (`image.png`, the PNG bytes)
that the content names; `add-image` writes the row and the content in
one transaction, and a save deletes the rows the content stops naming.

Usage (global options first; NOTE is a notes.id, UID a note_task.uid):
  notes_lib.py [--db PATH] [--dry-run] COMMAND ...
    show NOTE [--md]                 the note as JSON (or notes-markdown)
    new [--tag NAME]... [--markdown] TEXT|-
    append NOTE [--markdown] TEXT|-
    replace NOTE [--markdown] [--force] TEXT|-
    action-add NOTE [--due DATE] TEXT
    action-done UID | action-undone UID
    action-due UID DATE|-            DATE: YYYY-MM-DD or M/D/YY; - clears
    action-text UID TEXT
    tag NOTE NAME                    #NAME on the tag line (any name,
                                     made a #word: tag_word)
    untag NOTE NAME                  every #NAME taken out of the note
    add-image NOTE FILE              any image macOS can read (sips -> PNG),
                                     stored as a note_file row
    set-modified NOTE UNIX           notes.updated_at (importers)
    sync [--note NOTE]               pull pending task changes into notes
    resave NOTE [--renumber UID...] [--tags]
                                     load, pull and save even when nothing
                                     changed (repairs title/body_text/
                                     tasks/seen_*); a renumbered line gets
                                     a new uid; --tags also rewrites the
                                     note's text tags from its #tags
Every command prints one JSON object.  Exit status: 0 done, 1 refused or
failed (nothing written), 2 usage.  --dry-run does the whole transaction,
prints the result and ROLLS BACK.
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

import bnbf
import shared_db


class NotesError(Exception):
    """A refused or failed command; nothing was written."""


def now():
    """
    now — the timestamp both apps write: UNIX seconds.

    Output:
      int.
    """
    return int(time.time())


def due_str(due):
    """
    due_str — a due time as a local "YYYY-MM-DD" (ISO, zero-padded).

    Inputs:
      due — local-midnight UNIX time, 0 = none.

    Output:
      str, or None for 0 (or a time no calendar day can show).
    """
    day = bnbf.local_date(due) if due else None
    return day.isoformat() if day is not None else None


def parse_date_arg(text):
    """
    parse_date_arg — a command-line date through the app's one parser
    ("YYYY-MM-DD" or "M/D/YY"); "-" means none.

    Inputs:
      text — the argument.

    Output:
      local-midnight UNIX time, 0 for "-"; raises NotesError when bad.
    """
    if text == "-":
        return 0
    due = bnbf.parse_due_date(bnbf.ascii_strip(text))
    if due is None:
        raise NotesError("bad date %r (use YYYY-MM-DD, or - to clear)" % text)
    return due


# ===========================================================================
# Loading, pulling, saving
# ===========================================================================

def load_document(conn, note_id):
    """
    load_document — note `note_id`'s stored content as a document.

    Inputs:
      conn    — connection.
      note_id — notes.id.

    Output:
      bnbf.Document, its tag line at block 0 (an empty one for a note with
      no content yet, as on_note_document_load gives it); raises
      NotesError when the note does not exist or its blob is malformed (it
      is then never saved over).  Pictures' bytes are not read: the model
      here never renders them, their rows stay where they are.
    """
    row = conn.execute("SELECT content FROM notes WHERE id=?",
                       (note_id,)).fetchone()
    if row is None:
        raise NotesError("no such note: %s" % note_id)
    doc = bnbf.Document.from_bnbf(row[0])
    if doc.error is not None:
        raise NotesError("note %d cannot be read (%s); it has not been "
                         "changed" % (note_id, doc.error))
    doc.add_tag_line()
    return doc


def task_done(status):
    """
    task_done — the one done test: status == Done (2).

    Inputs:
      status — tasks.status.

    Output:
      bool.
    """
    return status == shared_db.STATUS_DONE


# The note's rows that need a pull (the module's one predicate).
# How many lines before an action line the task created for it copies
# (db.h ON_ACTION_CONTEXT_BEFORE).
ACTION_CONTEXT_BEFORE = 4

PULL_SQL = (
    "SELECT nt.uid, t.title, t.status, t.due, t.deleted,"
    "  nt.seen_title, nt.seen_done, nt.seen_due"
    " FROM note_task nt JOIN tasks t ON t.id = nt.task_id"
    " WHERE nt.note_id = ? AND " + shared_db.SQL_ACTION_PENDING +
    " ORDER BY nt.ord")


def pull_note(conn, note_id, doc):
    """
    pull_note — on_note_document_reconcile(): bring outside task changes
    into the document (PLAN "Notes pulls outside changes eagerly").  For
    each of the note's rows that need a pull: a task deleted elsewhere
    unmarks its line and its note_task row is deleted; otherwise each
    field that differs from seen_* is re-rendered into the line where the
    line differs (text, then strike, then due) and seen_* takes the task's
    values.  A rewrite the line refuses (a blank title, a line break, NUL
    or undecodable bytes in it, one that would read back differently, a
    due time the line cannot show) leaves the line as it is; the save
    must then follow, and pushes the line's value back to the task.

    Inputs:
      conn    — connection inside a write transaction.
      note_id — the note.
      doc     — its document (changed in place).

    Output:
      True when the note must be saved: the document changed or a render
      was refused.
    """
    need = False
    for (uid, title, status, due, deleted, seen_title, seen_done,
         seen_due) in conn.execute(PULL_SQL, (note_id,)).fetchall():
        ord_ = doc.action_ord(uid)
        if deleted:
            if ord_ >= 0:
                # The line says how its work ended: the task's status, which
                # a tombstone keeps.
                doc.unmark_action(doc.action_blocks()[ord_],
                                  bnbf.ACTION_DONE_MARK if task_done(status)
                                  else bnbf.ACTION_DROPPED_MARK)
                need = True
            conn.execute("DELETE FROM note_task WHERE uid=?", (uid,))
            continue
        text, line_due, line_done = (doc.block_action(
            doc.action_blocks()[ord_]) if ord_ >= 0 else (None, 0, False))
        done = task_done(status)
        if title != seen_title and ord_ >= 0 and text != title:
            try:
                doc.action_text(ord_, title)
            except bnbf.BnbfError:
                pass                  # the push writes the line back
            need = True
        if done != bool(seen_done) and ord_ >= 0 and line_done != done:
            doc.action_strike(ord_, done)
            need = True
        if due != seen_due and ord_ >= 0 and line_due != due:
            try:
                doc.action_due(ord_, due)
            except bnbf.BnbfError:
                pass                  # a time the line cannot show
            need = True
        # seen_title is copied in SQL, so a title that is not valid UTF-8
        # is stored back byte for byte (and no longer differs).
        conn.execute("UPDATE note_task SET seen_title = (SELECT title FROM"
                     " tasks WHERE id = note_task.task_id), seen_done=?,"
                     " seen_due=? WHERE uid=?", (1 if done else 0, due, uid))
    return need


def alloc_uid(conn):
    """
    alloc_uid — the next action uid from the high-water mark
    (action_uid_seq.next, only ever incremented, so a retired uid is never
    reused).  Must run inside the caller's write transaction.

    Inputs:
      conn — connection inside a write transaction.

    Output:
      int uid.
    """
    row = conn.execute("SELECT next FROM action_uid_seq WHERE id=1").fetchone()
    if row is None or row[0] <= 0:
        raise NotesError("action_uid_seq has no valid row; run dbcheck.py")
    conn.execute("UPDATE action_uid_seq SET next=? WHERE id=1", (row[0] + 1,))
    return row[0]


# The UPDATEs that write a line's done state onto a task (Notes' task_push):
# done -> Done, stamping completed_at on entry; not done -> the module's
# untick rule (Done -> In Progress, others unchanged).
TICK_SQL = (
    "UPDATE tasks SET completed_at = CASE WHEN status <> %d THEN ?"
    " ELSE completed_at END, status = %d, updated_at = ? WHERE id = ?"
    % (shared_db.STATUS_DONE, shared_db.STATUS_DONE))
UNTICK_SQL = ("UPDATE tasks SET " + shared_db.SQL_UNTICK_STATUS +
              ", updated_at = ? WHERE id = ?")


def create_task(conn, uid, note_id, ord_, item):
    """
    create_task — Notes' task_create: a new task for a new action line,
    appended as a top-level task (after every other) with the line's
    title, due date and done state (status Done and completed_at now, else
    New), created_at now, its notes the line's context (a one-time copy)
    and every other column at its schema DEFAULT; then the note_task link
    with seen_* = the line, which tags it "Action Items" (the schema's
    note_task_action_tag trigger); last, the note's tags as they are now.

    Inputs:
      conn    — connection inside a write transaction.
      uid     — the line's uid.
      note_id — the note.
      ord_    — the line's position among the note's items.
      item    — dict with text, done, due, context.

    Output:
      the new tasks.id.
    """
    stamp = now()
    task_id = conn.execute(
        "INSERT INTO tasks (parent_id, title, due, status, completed_at,"
        " position, updated_at, created_at, notes) VALUES (NULL, ?1, ?2,"
        " ?3, ?4, (SELECT COALESCE(MAX(position), 0) + 1 FROM tasks"
        "  WHERE parent_id IS NULL), ?5, ?5, ?6)",
        (item["text"], item["due"],
         shared_db.STATUS_DONE if item["done"] else shared_db.STATUS_NEW,
         stamp if item["done"] else 0, stamp,
         item.get("context", ""))).lastrowid
    conn.execute(
        "INSERT INTO note_task (uid, task_id, note_id, ord, seen_title, "
        "seen_done, seen_due, seen_deleted) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
        (uid, task_id, note_id, ord_, item["text"],
         1 if item["done"] else 0, item["due"]))
    conn.execute("INSERT OR IGNORE INTO task_tags (task_id, tag_id)"
                 " SELECT ?, tag_id FROM note_tags WHERE note_id = ?",
                 (task_id, note_id))
    return task_id


def push_item(conn, row, it, note_id, stamp):
    """
    push_item — Notes' push for one line that has a note_task row: a task
    deleted elsewhere is left to its note's pull; a task Notes tombstoned
    (seen_deleted = 1) whose line is back is revived together with the
    subtasks tombstoned in the same operation (same parent, same
    updated_at stamp); seen_deleted is cleared whenever set; each field
    whose line value differs from seen_* is written (and only those), and
    seen_* follows; the link's note and ord follow the line.

    Inputs:
      conn    — connection inside a write transaction.
      row     — (note_id, ord, seen_title, seen_done, seen_due,
                 seen_deleted, task_id, deleted, updated_at) of the link.
      it      — the line: dict uid, ord, text, done, due.
      note_id — the note the line is in.
      stamp   — now.

    Output:
      "revived", "updated" or None (nothing written to the task).
    """
    (row_note, row_ord, seen_title, seen_done, seen_due, seen_deleted,
     task_id, deleted, tomb_at) = row
    if deleted and not seen_deleted:
        return None                   # deleted elsewhere: the pull's
    outcome = None
    if deleted:
        conn.execute("UPDATE tasks SET deleted=0, updated_at=?1 WHERE"
                     " id = ?2 OR (parent_id = ?2 AND deleted = 1 AND"
                     " updated_at = ?3)", (stamp, task_id, tomb_at))
        outcome = "revived"
    link = row_note != note_id or row_ord != it["ord"] or bool(seen_deleted)
    if it["text"] != seen_title:
        conn.execute("UPDATE tasks SET title=?, updated_at=? WHERE id=?",
                     (it["text"], stamp, task_id))
    if bool(it["done"]) != bool(seen_done):
        if it["done"]:
            conn.execute(TICK_SQL, (stamp, stamp, task_id))
        else:
            conn.execute(UNTICK_SQL, (stamp, task_id))
    if it["due"] != seen_due:
        conn.execute("UPDATE tasks SET due=?, updated_at=? WHERE id=?",
                     (it["due"], stamp, task_id))
    if (it["text"], bool(it["done"]), it["due"]) != \
            (seen_title, bool(seen_done), seen_due):
        outcome = outcome or "updated"
        link = True
    if link:
        conn.execute("UPDATE note_task SET note_id=?, ord=?, seen_title=?,"
                     " seen_done=?, seen_due=?, seen_deleted=0 WHERE uid=?",
                     (note_id, it["ord"], it["text"],
                      1 if it["done"] else 0, it["due"], it["uid"]))
    return outcome


def save_actions(conn, note_id, items):
    """
    save_actions — on_db_note_save_actions(): bring the task rows in line
    with the note's action lines, writing ONLY what changed on the note's
    side (the seen_* rule): create, push (push_item), and tombstone each
    live task of this note that Notes knew as live (seen_deleted = 0)
    whose line is gone — with its subtasks, one updated_at — remembering
    it as Notes' doing (seen_deleted = 1).

    Inputs:
      conn    — connection inside a write transaction.
      note_id — the note.
      items   — list of dicts uid, ord, text, done, due (ord order).

    Output:
      dict of counts: created, updated, tombstoned, revived.
    """
    counts = {"created": 0, "updated": 0, "tombstoned": 0, "revived": 0}
    kept = set()
    stamp = now()
    for it in items:
        kept.add(it["uid"])
        row = conn.execute(
            "SELECT nt.note_id, nt.ord, nt.seen_title, nt.seen_done,"
            " nt.seen_due, nt.seen_deleted, t.id, t.deleted, t.updated_at"
            " FROM note_task nt JOIN tasks t ON t.id = nt.task_id"
            " WHERE nt.uid = ?", (it["uid"],)).fetchone()
        if row is None:
            create_task(conn, it["uid"], note_id, it["ord"], it)
            counts["created"] += 1
            continue
        outcome = push_item(conn, row, it, note_id, stamp)
        if outcome is not None:
            counts[outcome] += 1
    for uid, task_id in conn.execute(
            "SELECT nt.uid, nt.task_id FROM note_task nt"
            " JOIN tasks t ON t.id = nt.task_id"
            " WHERE nt.note_id = ? AND t.deleted = 0 AND nt.seen_deleted = 0",
            (note_id,)).fetchall():
        if uid in kept:
            continue
        conn.execute("UPDATE tasks SET deleted=1, updated_at=?1 WHERE " +
                     shared_db.sql_tombstone_where("?2"), (stamp, task_id))
        conn.execute("UPDATE note_task SET seen_deleted=1 WHERE uid=?",
                     (uid,))
        counts["tombstoned"] += 1
    return counts


def tag_id(conn, name):
    """
    tag_id — the id of the tag `name` (names compare case-insensitively:
    an existing spelling wins), made when there is none.

    Inputs:
      conn — connection inside a write transaction.
      name — the name, trimmed, not empty.

    Output:
      tags.id.
    """
    conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM tags WHERE name=?",
                        (name,)).fetchone()[0]


def set_text_tags(conn, note_id, names):
    """
    set_text_tags — on_db_note_set_text_tags(): the note's TEXT tags
    become exactly `names` (tags made as needed); a tag the text no longer
    has keeps its row while the old field has it, and goes otherwise (the
    schema prunes a tag nothing carries).  The old Tags field (in_field)
    is not touched.  The note's live tasks follow (tasks_follow_tags):
    each gains the tags the note's set gained and loses the ones it lost;
    a tag set in Tasks alone stays.

    Inputs:
      conn    — connection inside a write transaction.
      note_id — the note.
      names   — tag names without '#'.

    Output:
      none.
    """
    before = set(r[0] for r in conn.execute(
        "SELECT tag_id FROM note_tags WHERE note_id=?", (note_id,)))
    keep = set()
    for name in names:
        tid = tag_id(conn, name)
        keep.add(tid)
        conn.execute("INSERT INTO note_tags (note_id, tag_id, in_text)"
                     " VALUES (?, ?, 1) ON CONFLICT (note_id, tag_id)"
                     " DO UPDATE SET in_text = 1", (note_id, tid))
    for tid, in_field in conn.execute(
            "SELECT tag_id, in_field FROM note_tags WHERE note_id=? AND"
            " in_text=1", (note_id,)).fetchall():
        if tid in keep:
            continue
        if in_field:
            conn.execute("UPDATE note_tags SET in_text=0 WHERE note_id=? AND"
                         " tag_id=?", (note_id, tid))
        else:
            conn.execute("DELETE FROM note_tags WHERE note_id=? AND"
                         " tag_id=?", (note_id, tid))
    after = set(r[0] for r in conn.execute(
        "SELECT tag_id FROM note_tags WHERE note_id=?", (note_id,)))
    for tid in sorted(after - before):
        conn.execute("INSERT OR IGNORE INTO task_tags (task_id, tag_id)"
                     " SELECT nt.task_id, ? FROM note_task nt JOIN tasks t"
                     " ON t.id = nt.task_id WHERE nt.note_id = ? AND"
                     " t.deleted = 0", (tid, note_id))
    for tid in sorted(before - after):
        conn.execute("DELETE FROM task_tags WHERE tag_id = ? AND task_id IN"
                     " (SELECT task_id FROM note_task WHERE note_id = ?)",
                     (tid, note_id))


def note_tag_list(conn, note_id):
    """
    note_tag_list — a note's tags, by name: each with its sources ("field":
    the old Tags field, until Notes writes it into the text).

    Inputs:
      conn    — connection.
      note_id — the note.

    Output:
      list of {"name", "emoji", "field", "text"}.
    """
    return [{"name": r[0], "emoji": r[1], "field": bool(r[2]),
             "text": bool(r[3])} for r in conn.execute(
                 "SELECT g.name, g.emoji, nt.in_field, nt.in_text FROM"
                 " note_tags nt JOIN tags g ON g.id = nt.tag_id"
                 " WHERE nt.note_id=? ORDER BY g.name COLLATE NOCASE",
                 (note_id,))]


def note_result(note_id, doc, items, counts, saved):
    """
    note_result — the JSON result of a content command.

    Inputs:
      note_id — the note.
      doc     — its document.
      items   — its action lines (dicts uid, ord, text, done, due).
      counts  — save_actions' counts.
      saved   — whether the note was written.

    Output:
      dict: note_id, title, saved, actions, plus the counts.
    """
    out = {"note_id": note_id, "title": doc.title(), "saved": saved,
           "actions": [{"uid": it["uid"], "ord": it["ord"],
                        "text": it["text"], "done": it["done"],
                        "due": due_str(it["due"])} for it in items]}
    out.update(counts)
    return out


def save_note(conn, note_id, doc, old_tags, retag=False):
    """
    save_note — THE save (on_note_document_save, one transaction with the
    caller's pull and edit): uids first (a duplicated uid keeps the first
    line; a line without one gets a new uid), a note_file row for every
    picture not stored yet, then the blob, title, body_text and
    updated_at, the note_file rows the content no longer names deleted,
    then the action rows, then the text tags when the #tags changed (or
    always, with retag).

    Inputs:
      conn     — connection inside a write transaction.
      note_id  — the note.
      doc      — the document to store.
      old_tags — the #tags the stored document had ([] for a new note).
      retag    — rewrite the text tags from the #tags even when they did
                 not change (repairs links that drifted from the text).

    Output:
      note_result's dict.
    """
    seen = set()
    items = []
    for ord_, i in enumerate(doc.action_blocks()):
        b = doc.blocks[i]
        if b.action_uid in seen:
            b.action_uid = 0
        if b.action_uid == 0:
            b.action_uid = alloc_uid(conn)
        seen.add(b.action_uid)
        text, due, done = doc.block_action(i)
        first = max(doc.title_block(), i - ACTION_CONTEXT_BEFORE)
        items.append({"uid": b.action_uid, "ord": ord_, "text": text,
                      "due": due, "done": done,
                      "context": doc.plain_range(first, i)})
    for image in doc.image_objects():
        if image.file_id == 0:
            if image.png is None:
                raise NotesError("note %d: a picture has neither bytes nor "
                                 "a row; nothing saved" % note_id)
            image.file_id = conn.execute(
                "INSERT INTO note_file (note_id, name, size, data)"
                " VALUES (?, ?, ?, ?)", (note_id, bnbf.IMAGE_FILE_NAME,
                                         len(image.png), image.png)).lastrowid
    title = doc.title()
    cur = conn.execute(
        "UPDATE notes SET title=?, content=?, body_text=?, updated_at=? "
        "WHERE id=?", (title, doc.to_bnbf(), doc.plain_text(), now(),
                       note_id))
    if cur.rowcount != 1:
        raise NotesError("note %d is gone; nothing saved" % note_id)
    keep = doc.file_ids()
    conn.execute("DELETE FROM note_file WHERE note_id = ? AND id NOT IN (%s)"
                 % ",".join("?" * len(keep)), [note_id] + keep)
    counts = save_actions(conn, note_id, items)
    tags = doc.tags()
    if retag or tags != old_tags:
        set_text_tags(conn, note_id, tags)
    return note_result(note_id, doc, items, counts, True)


def edit_note(conn, note_id, edit, force=False, retag=False):
    """
    edit_note — one content change of an existing note: load, pull, edit,
    and save when the pull or the edit changed something (as the app
    saves only then) — the whole of it inside the caller's write
    transaction.

    Inputs:
      conn    — connection inside a write transaction.
      note_id — the note.
      edit    — function(doc) that changes the document (raise NotesError
                or bnbf.BnbfError to refuse).
      force   — save even when nothing changed (resave).
      retag   — passed to save_note.

    Output:
      note_result's dict ("saved" says whether anything was written).
    """
    doc = load_document(conn, note_id)
    old_tags = doc.tags()
    need = pull_note(conn, note_id, doc)
    before = doc.to_bnbf()
    edit(doc)
    if force or need or doc.to_bnbf() != before:
        return save_note(conn, note_id, doc, old_tags, retag)
    return note_result(note_id, doc, doc.actions(),
                       {"created": 0, "updated": 0, "tombstoned": 0,
                        "revived": 0}, False)


def create_note(conn, tags, doc):
    """
    create_note — a new note holding `doc` (the app's
    on_note_new_from_document: created_at and updated_at now), its tag
    line added with `tags` on it (Document.add_tag), saved with its action
    items and text tags.

    Inputs:
      conn — connection inside a write transaction.
      tags — #tag words (tag_word).
      doc  — the content.

    Output:
      save_note's dict, plus "tags" (note_tag_list).
    """
    stamp = now()
    note_id = conn.execute(
        "INSERT INTO notes (title, created_at, updated_at) VALUES (?, ?, ?)",
        (shared_db.NOTE_DEFAULT_TITLE, stamp, stamp)).lastrowid
    doc.add_tag_line()
    for word in tags:
        doc.add_tag(word)
    for b in doc.blocks:
        b.action_uid = 0
    out = save_note(conn, note_id, doc, [])
    out["tags"] = note_tag_list(conn, note_id)
    return out


def note_for_uid(conn, uid):
    """
    note_for_uid — the note holding the live action item `uid`.

    Inputs:
      conn — connection.
      uid  — note_task.uid.

    Output:
      note id; raises NotesError when no live item has that uid.
    """
    row = conn.execute(
        "SELECT nt.note_id FROM note_task nt JOIN tasks t ON t.id = "
        "nt.task_id WHERE nt.uid = ? AND t.deleted = 0", (uid,)).fetchone()
    if row is None:
        raise NotesError("no live action item with uid %s" % uid)
    return row[0]


def edit_action(conn, uid, edit):
    """
    edit_action — change one action item by uid: its line is rewritten in
    its note (after the pull) and the save pushes the change to the task.

    Inputs:
      conn — connection inside a write transaction.
      uid  — note_task.uid.
      edit — function(doc, ord) applying a bnbf action rewrite.

    Output:
      save_note's dict.
    """
    note_id = note_for_uid(conn, uid)

    def apply(doc):
        """
        apply — find the uid's line now (after the pull) and edit it.

        Inputs:
          doc — the note's Document.

        Output:
          none; raises NotesError when the uid has no line in the note.
        """
        ord_ = doc.action_ord(uid)
        if ord_ < 0:
            raise NotesError("item %d has no line in note %d (run dbcheck.py)"
                             % (uid, note_id))
        edit(doc, ord_)
    return edit_note(conn, note_id, apply)


def sync_notes(conn, note_id=None):
    """
    sync_notes — what Notes does on launch and on every outside change
    (on_action_sync_run): pull pending task changes into every affected
    note, saving it when the pull changed it (or a render was refused).

    Inputs:
      conn    — connection inside a write transaction.
      note_id — only this note (None = every note with pending rows).

    Each note is its own unit, as in the app (on_action_sync_note runs
    one transaction per note): it runs inside a SAVEPOINT, and a note that
    fails — unreadable content, a refused save, an SQL error — is rolled
    back to that savepoint (its seen_* updates included) while the other
    notes go on.

    Output:
      list of note_result dicts, one per note with pending rows; a note
      that failed is listed as {"note_id", "error"} and left as it was.
    """
    ids = [r[0] for r in conn.execute(
        "SELECT DISTINCT nt.note_id FROM note_task nt JOIN tasks t ON"
        " t.id = nt.task_id WHERE (?1 IS NULL OR nt.note_id = ?1) AND " +
        shared_db.SQL_ACTION_PENDING + " ORDER BY nt.note_id",
        (note_id,)).fetchall()]
    out = []
    for nid in ids:
        conn.execute("SAVEPOINT sync_note")
        try:
            out.append(edit_note(conn, nid, lambda doc: None))
        except (NotesError, sqlite3.Error) as e:
            conn.execute("ROLLBACK TO sync_note")
            out.append({"note_id": nid, "error": str(e)})
        conn.execute("RELEASE sync_note")
    return out


# ===========================================================================
# notes-markdown: one line per block, readable and round-trippable
# ===========================================================================

INLINE_MARKERS = [("**", bnbf.FMT_BOLD), ("~~", bnbf.FMT_STRIKE),
                  ("<u>", bnbf.FMT_UNDERLINE), ("</u>", bnbf.FMT_UNDERLINE),
                  ("*", bnbf.FMT_ITALIC)]


def tag_char(c):
    """
    tag_char — on_document_tag_char(): letters, digits, '_' and '-'.

    Inputs:
      c — one character.

    Output:
      bool.
    """
    return c.isalnum() or c in "_-"


def parse_inline(line):
    """
    parse_inline — notes-markdown inline markup to runs: **bold**,
    *italic*, ~~strike~~, <u>underline</u>, #tag (a '#' at a word start
    followed by tag characters), backslash escapes a marker.  A marker
    without a partner on the line is literal text.

    Inputs:
      line — one line.

    Output:
      bnbf.Text.
    """
    tokens = []                       # ("m", flag) or ("t", str)
    i = 0
    buf = []
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            buf.append(line[i + 1])
            i += 2
            continue
        hit = None
        for mark, flag in INLINE_MARKERS:
            if line.startswith(mark, i):
                hit = (mark, flag)
                break
        if hit is not None:
            if buf:
                tokens.append(("t", "".join(buf)))
                buf = []
            tokens.append(("m", hit[0], hit[1]))
            i += len(hit[0])
            continue
        if c == "#" and (i == 0 or line[i - 1].isspace()) and \
                i + 1 < len(line) and tag_char(line[i + 1]):
            j = i + 1
            while j < len(line) and tag_char(line[j]):
                j += 1
            if buf:
                tokens.append(("t", "".join(buf)))
                buf = []
            tokens.append(("tag", line[i:j]))
            i = j
            continue
        buf.append(c)
        i += 1
    if buf:
        tokens.append(("t", "".join(buf)))

    # A marker is markup only when it has a partner; pair them in order.
    def key(mark):
        """
        key — the pairing key of a markup marker: <u> and </u> pair with each
        other, every other marker with itself.

        Inputs:
          mark — the marker text.

        Output:
          str.
        """
        return "<u>" if mark in ("<u>", "</u>") else mark
    live = set()
    pending = {}
    for k, tok in enumerate(tokens):
        if tok[0] != "m":
            continue
        name = key(tok[1])
        if name == "<u>":
            if tok[1] == "<u>":
                pending.setdefault(name, []).append(k)
            elif pending.get(name):
                live.update((pending[name].pop(), k))
            continue
        if pending.get(name):
            live.update((pending[name].pop(), k))
        else:
            pending.setdefault(name, []).append(k)
    t = bnbf.Text()
    flags = 0
    for k, tok in enumerate(tokens):
        if tok[0] == "m":
            if k in live:
                flags ^= tok[2]
            else:
                t.append(tok[1], flags)
        elif tok[0] == "tag":
            t.append(tok[1], flags | bnbf.FMT_TAG)
        else:
            t.append(tok[1], flags)
    return t


def markdown_to_document(text):
    """
    markdown_to_document — notes-markdown to a document, ONE LINE = ONE
    BLOCK (a blank line is an empty line, as in the note), never a tag
    line (tags go through --tag and `tag`):
      "# x" H1, "## x" H2, "- x" / "* x" bullet, "N. x" numbered,
      "- [ ] x" / "- [x] x" task, lines between ``` fences code (raw),
      anything else a paragraph (so "! x due 2026-10-01" is an action
      item; "!~~x~~" a done one).  A leading backslash keeps a line that
      would otherwise read as markup a plain paragraph.

    Inputs:
      text — str.

    Output:
      bnbf.Document.
    """
    lines = bnbf.Document.from_text(text).blocks
    doc = bnbf.Document()
    doc.blocks = []
    in_code = False
    for line_block in lines:
        line = line_block.text.chars
        if line.strip() == "```":
            in_code = not in_code
            continue
        if in_code:
            b = bnbf.Block(bnbf.CODE)
            b.text.append(line, 0)
            doc.blocks.append(b)
            continue
        kind, rest = bnbf.PARA, line
        if line.startswith("\\"):
            rest = line[1:]
        elif line.startswith("## "):
            kind, rest = bnbf.H2, line[3:]
        elif line.startswith("# "):
            kind, rest = bnbf.H1, line[2:]
        elif line[:6] in ("- [ ] ", "- [x] ", "- [X] ", "* [ ] ", "* [x] "):
            kind, rest = bnbf.CHECK, line[6:]
        elif line[:2] in ("- ", "* ", bnbf.BULLET_PREFIX):
            kind, rest = bnbf.BULLET, line[2:]
        elif bnbf.list_prefix_chars(line) > 0:
            kind, rest = bnbf.NUMBER, line[bnbf.list_prefix_chars(line):]
        b = bnbf.Block(kind)
        b.text = parse_inline(rest)
        b.checked = kind == bnbf.CHECK and line[3] in "xX"
        doc.blocks.append(b)
    if not doc.blocks:
        doc.blocks.append(bnbf.Block(bnbf.PARA))
    return doc


def escape_markdown(s):
    """
    escape_markdown — protect characters parse_inline would read as
    markup: a backslash, '*', "~~", "<u>", "</u>" and a '#' that starts a
    word followed by a tag character each get a backslash.

    Inputs:
      s — plain text of one run.

    Output:
      str.
    """
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c in "\\*" or s.startswith(("~~", "<u>", "</u>"), i) or (
                c == "#" and (i == 0 or s[i - 1].isspace())
                and i + 1 < len(s) and tag_char(s[i + 1])):
            out.append("\\")
        out.append(c)
        i += 1
    return "".join(out)


def inline_markdown(t):
    """
    inline_markdown — a text's runs as notes-markdown: the markers
    export.c writes (**, *, <u></u>, ~~), #tag runs literal, other text
    escaped, inline images as "![image]()", attached files as
    "[file: NAME]".

    Inputs:
      t — bnbf.Text.

    Output:
      str.
    """
    out = []
    for item in t.walk():
        if item[0] == "image":
            out.append("![image]()")
            continue
        if item[0] == "file":
            out.append("[file: %s]" % item[1].name)
            continue
        s, f = item[1], item[2]
        if not s:
            continue
        body = s if f & bnbf.FMT_TAG else escape_markdown(s)
        out.append(("**" if f & bnbf.FMT_BOLD else "")
                   + ("*" if f & bnbf.FMT_ITALIC else "")
                   + ("<u>" if f & bnbf.FMT_UNDERLINE else "")
                   + ("~~" if f & bnbf.FMT_STRIKE else "")
                   + body
                   + ("~~" if f & bnbf.FMT_STRIKE else "")
                   + ("</u>" if f & bnbf.FMT_UNDERLINE else "")
                   + ("*" if f & bnbf.FMT_ITALIC else "")
                   + ("**" if f & bnbf.FMT_BOLD else ""))
    return "".join(out)


def document_to_markdown(doc):
    """
    document_to_markdown — the document as notes-markdown, one line per
    block (markdown_to_document reads it back); the tag line comes first,
    as its #tags; images show as "![image]()", attached files as
    "[file: NAME]" and tables as pipe rows, which do NOT read back.

    Inputs:
      doc — bnbf.Document.

    Output:
      str.
    """
    out = []
    number = 0
    in_code = False
    for b in doc.blocks:
        number = bnbf.block_number(number, b.kind)
        if in_code and b.kind != bnbf.CODE:
            out.append("```")
            in_code = False
        if b.kind == bnbf.CODE:
            if not in_code:
                out.append("```")
                in_code = True
            out.append(b.text.chars)
        elif b.kind == bnbf.IMAGE:
            out.append("![image]()")
        elif b.kind == bnbf.TABLE:
            for r in range(b.rows):
                out.append("| " + " | ".join(
                    b.cells[r * b.cols + c].chars.replace("\n", "<br>")
                    for c in range(b.cols)) + " |")
        else:
            body = inline_markdown(b.text)
            prefix = {bnbf.H1: "# ", bnbf.H2: "## ", bnbf.BULLET: "- ",
                      bnbf.NUMBER: "%d. " % number,
                      bnbf.CHECK: "- [x] " if b.checked else "- [ ] "
                      }.get(b.kind, "")
            if b.kind == bnbf.PARA and (
                    body.startswith(("# ", "## ", "- ", "* ", "```", "\\",
                                     bnbf.BULLET_PREFIX))
                    or bnbf.list_prefix_chars(body) > 0):
                prefix = "\\"
            out.append(prefix + body)
    if in_code:
        out.append("```")
    return "\n".join(out)


# ===========================================================================
# Reading
# ===========================================================================

def show_note(conn, note_id, markdown):
    """
    show_note — one note as a dict: metadata, tags, the text (body_text, or
    notes-markdown) and its action items with their task fields.

    Inputs:
      conn     — connection.
      note_id  — notes.id.
      markdown — True for notes-markdown instead of plain text.

    Output:
      dict.
    """
    row = conn.execute(
        "SELECT id, title, created_at, updated_at, pinned, trashed"
        " FROM notes WHERE id=?", (note_id,)).fetchone()
    if row is None:
        raise NotesError("no such note: %s" % note_id)
    doc = load_document(conn, note_id)
    tasks = dict((r[0], r[1:]) for r in conn.execute(
        "SELECT nt.uid, t.id, t.status, t.deleted, t.title, t.due"
        " FROM note_task nt JOIN tasks t ON t.id = nt.task_id"
        " WHERE nt.note_id = ?", (note_id,)).fetchall())
    actions = []
    for a in doc.actions():
        task = tasks.get(a["uid"])
        actions.append({"uid": a["uid"], "ord": a["ord"], "text": a["text"],
                        "done": a["done"], "due": due_str(a["due"]),
                        "task_id": task[0] if task else None,
                        "status": task[1] if task else None,
                        "task_deleted": bool(task[2]) if task else None,
                        "in_sync": bool(task) and task[3] == a["text"]
                        and task[4] == a["due"]
                        and task_done(task[1]) == a["done"]})
    return {"id": row[0], "title": row[1],
            "created_at": row[2], "updated_at": row[3],
            "pinned": bool(row[4]), "trashed": bool(row[5]),
            "tags": note_tag_list(conn, note_id),
            "format": "markdown" if markdown else "text",
            "text": document_to_markdown(doc) if markdown
            else doc.plain_text(),
            "actions": actions}


# ===========================================================================
# Command line
# ===========================================================================

def read_content(arg):
    """
    read_content — a content argument: the literal text, or stdin for "-".

    Inputs:
      arg — the argument.

    Output:
      str.
    """
    if arg == "-":
        return sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
    return arg


def to_document(text, markdown):
    """
    to_document — content text as a document: plain lines, one PARA block
    each (on_document_from_text), or notes-markdown.

    Inputs:
      text     — str.
      markdown — bool.

    Output:
      bnbf.Document.
    """
    return markdown_to_document(text) if markdown else \
        bnbf.Document.from_text(text)


def image_to_png(path):
    """
    image_to_png — an image file as PNG bytes: a PNG verbatim, anything
    else converted with macOS `sips` (the app stores PNG, encoded once).

    Inputs:
      path — image file.

    Output:
      bytes; raises NotesError when the file is not a readable image.
    """
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "image.png")
        res = subprocess.run(["sips", "-s", "format", "png", path, "--out",
                              out], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        if res.returncode != 0 or not os.path.isfile(out):
            raise NotesError("%s is not a readable image" % path)
        with open(out, "rb") as f:
            png = f.read()
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise NotesError("%s is not a readable image" % path)
    return png


def tag_word(name):
    """
    tag_word — on_document_tag_word(): a tag name as a #tag's word.  A
    leading '#' and every character that is not a tag character
    (tag_char) are dropped, and a name of several words is joined with
    each word capitalized ("Old Projects" → "OldProjects", "Captain's
    Log" → "CaptainsLog"); one word is kept as it is.

    Inputs:
      name — as typed.

    Output:
      str; raises NotesError when nothing is left.
    """
    bare = name[1:] if name.startswith("#") else name
    words = ["".join(c for c in w if tag_char(c))
             for w in re.split(r"[ \t\n\r]+", bare)]
    words = [w for w in words if w]
    if not words:
        raise NotesError("bad tag name %r" % name)
    if len(words) == 1:
        return words[0]
    return "".join(w[0].upper() + w[1:] for w in words)


def prepare_inputs(args):
    """
    prepare_inputs — everything slow or blocking a command needs, done
    BEFORE its write transaction opens (the write lock is held for the
    whole transaction): stdin is read, an image converted to PNG.

    Inputs:
      args — argparse namespace (changed in place: args.content holds the
             text, args.png the image bytes).

    Output:
      none; raises NotesError or OSError.
    """
    if getattr(args, "content", None) is not None:
        args.content = read_content(args.content)
    if args.cmd == "add-image":
        args.png = image_to_png(args.file)


def run_command(conn, args):
    """
    run_command — perform one parsed command inside a write transaction
    (or a plain read for `show`).

    Inputs:
      conn — read-write connection.
      args — argparse namespace, after prepare_inputs.

    Output:
      the JSON-able result.
    """
    cmd = args.cmd
    if cmd == "show":
        return show_note(conn, args.note, args.md)
    if cmd == "new":
        return create_note(conn, [tag_word(t) for t in args.tag],
                           to_document(args.content, args.markdown))
    if cmd == "append":
        add = to_document(args.content, args.markdown)
        return edit_note(conn, args.note, lambda d: d.append_document(add))
    if cmd == "replace":
        new = to_document(args.content, args.markdown)

        def replace(doc):
            """
            replace — swap the note's content below its tag line for the new
            document, keeping the uid of every line whose item text is
            unchanged (so its task survives); refuses to drop images, attached
            files or tables unless --force.

            Inputs:
              doc — the note's Document.

            Output:
              none; raises NotesError when it would drop images, files or
              tables unasked.
            """
            rich = any(b.kind in (bnbf.IMAGE, bnbf.TABLE) or
                       (b.text is not None and b.text.objects)
                       for b in doc.blocks)
            if rich and not args.force:
                raise NotesError("note %d holds images, files or tables that "
                                 "a replace would delete; pass --force if "
                                 "that is intended" % args.note)
            # Keep uids for lines whose item text is unchanged, so their
            # tasks (and everything Tasks added to them) survive.
            old = dict((a["text"], a["uid"]) for a in doc.actions())
            for a in new.actions():
                uid = old.pop(a["text"], 0)
                new.blocks[a["block"]].action_uid = uid
            doc.blocks = [doc.blocks[0]] + new.blocks
        return edit_note(conn, args.note, replace)
    if cmd == "action-add":
        def add_item(doc):
            """
            add_item — append "! text" (and its due date) and check that it
            reads back as exactly that one action item.

            Inputs:
              doc — the note's Document.

            Output:
              none; raises NotesError for text the line refuses or misreads.
            """
            if bnbf.action_text_refused(args.text):
                raise NotesError("an action item is one line of text "
                                 "(no line break, NUL or U+FFFC)")
            before = len(doc.action_blocks())
            doc.append_text("! " + args.text)
            if len(doc.action_blocks()) != before + 1 or \
                    doc.block_action(doc.action_blocks()[-1])[0] != \
                    bnbf.ascii_strip(args.text):
                raise NotesError("%r does not read back as an action item "
                                 "(empty, or it ends in a due date — use "
                                 "--due)" % args.text)
            if args.due:
                doc.action_due(before, parse_date_arg(args.due))
        return edit_note(conn, args.note, add_item)
    if cmd in ("action-done", "action-undone"):
        done = cmd == "action-done"
        return edit_action(conn, args.uid,
                           lambda d, o: d.action_strike(o, done))
    if cmd == "action-due":
        due = parse_date_arg(args.date)
        return edit_action(conn, args.uid, lambda d, o: d.action_due(o, due))
    if cmd == "action-text":
        return edit_action(conn, args.uid,
                           lambda d, o: d.action_text(o, args.text))
    if cmd == "tag":
        name = tag_word(args.name)
        return edit_note(conn, args.note, lambda d: d.add_tag(name))
    if cmd == "untag":
        name = tag_word(args.name)

        def untag(doc):
            """
            untag — take the #name tags out of the note, wherever they are.

            Inputs:
              doc — the note's Document.

            Output:
              none; raises NotesError when the note has no such tag.
            """
            if doc.remove_tag(name) == 0:
                raise NotesError("note %d has no #%s" % (args.note, name))
        return edit_note(conn, args.note, untag)
    if cmd == "add-image":
        return edit_note(conn, args.note, lambda d: d.append_image(args.png))
    if cmd == "set-modified":
        if conn.execute("UPDATE notes SET updated_at=? WHERE id=?",
                        (args.unix, args.note)).rowcount != 1:
            raise NotesError("no such note: %d" % args.note)
        return {"note_id": args.note, "updated_at": args.unix}
    if cmd == "sync":
        return {"synced": sync_notes(conn, args.note)}
    if cmd == "resave":
        def renumber(doc):
            """
            renumber — clear the named uids on their lines so the save allocates
            new ones (the repair for a uid used twice).

            Inputs:
              doc — the note's Document.

            Output:
              none; raises NotesError when a uid has no line in the note.
            """
            for uid in args.renumber:
                ord_ = doc.action_ord(uid)
                if ord_ < 0:
                    raise NotesError("note %d has no line with uid %d"
                                     % (args.note, uid))
                doc.blocks[doc.action_blocks()[ord_]].action_uid = 0
        return edit_note(conn, args.note, renumber, force=True,
                         retag=args.tags)
    raise NotesError("unknown command %s" % cmd)


def build_parser():
    """
    build_parser — the command line (see the module docstring).

    Output:
      argparse.ArgumentParser.
    """
    p = argparse.ArgumentParser(prog="notes_lib.py",
                                description="Change notes and action items "
                                "in the shared Notes + Tasks database.")
    p.add_argument("--db", help="database file (default: resolved like the "
                   "apps: $CAMBIO_SHARED_DB, camb.io/location, default)")
    p.add_argument("--dry-run", action="store_true",
                   help="do everything, print the result, roll back")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("note", type=int)
    s.add_argument("--md", action="store_true")
    s = sub.add_parser("new")
    s.add_argument("--tag", action="append", default=[],
                   help="a #tag on the note's tag line, any name "
                   "(repeatable)")
    s.add_argument("--markdown", action="store_true")
    s.add_argument("content")
    for name in ("append", "replace"):
        s = sub.add_parser(name)
        s.add_argument("note", type=int)
        s.add_argument("--markdown", action="store_true")
        if name == "replace":
            s.add_argument("--force", action="store_true")
        s.add_argument("content")
    s = sub.add_parser("action-add")
    s.add_argument("note", type=int)
    s.add_argument("--due")
    s.add_argument("text")
    for name in ("action-done", "action-undone"):
        sub.add_parser(name).add_argument("uid", type=int)
    s = sub.add_parser("action-due")
    s.add_argument("uid", type=int)
    s.add_argument("date")
    s = sub.add_parser("action-text")
    s.add_argument("uid", type=int)
    s.add_argument("text")
    for name in ("tag", "untag"):
        s = sub.add_parser(name)
        s.add_argument("note", type=int)
        s.add_argument("name")
    s = sub.add_parser("add-image")
    s.add_argument("note", type=int)
    s.add_argument("file")
    s = sub.add_parser("set-modified")
    s.add_argument("note", type=int)
    s.add_argument("unix", type=int)
    s = sub.add_parser("sync")
    s.add_argument("--note", type=int)
    s = sub.add_parser("resave")
    s.add_argument("note", type=int)
    s.add_argument("--renumber", type=int, nargs="*", default=[])
    s.add_argument("--tags", action="store_true",
                   help="also rewrite the text tags from the note's #tags")
    return p


def main(argv=None):
    """
    main — parse, open the database, run the command in ONE write
    transaction (rolled back on --dry-run or any error), print JSON.

    Inputs:
      argv — arguments (None = sys.argv[1:]).

    Output:
      exit status: 0 done, 1 refused or failed, 2 usage (argparse).
    """
    args = build_parser().parse_args(argv)
    # A title read back from the file may hold undecodable bytes (see
    # shared_db.text_factory): print them escaped rather than fail.
    sys.stdout.reconfigure(errors="backslashreplace")
    try:
        prepare_inputs(args)
        conn = shared_db.open_db(args.db, readonly=args.cmd == "show")
    except (NotesError, shared_db.SharedDbError, OSError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    try:
        if args.cmd == "show":
            result = run_command(conn, args)
        else:
            with shared_db.write_txn(conn, dry_run=args.dry_run):
                result = run_command(conn, args)
            if args.dry_run:
                result = {"dry_run": True, "would_be": result}
    except (NotesError, bnbf.BnbfError, sqlite3.Error, OSError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    finally:
        conn.close()
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
