# Recipes — tested SQL for common reads and writes

Every block marked `-- recipe:` is executed by `tests/test_recipes.py`
against a staged database (`make test`), so these run as written.
Parameters are `:name` placeholders; bind them (Python dict / `.param set`)
rather than pasting values into the SQL.

Contents: Running SQL safely · Reading (items of notes with a tag, tasks
with a tag, due this week, one item, pending sync, search, tags, notes with
a tag) · Writing task rows (done, reopen, due, rename, tag, untag,
tombstone, create) · Writing note metadata (field tags, Trash) · Tags
(emoji, favorites) · When to use notes_lib.py instead

## Running SQL safely

Path: `python3 scripts/shared_db.py path`.  Reads need nothing special;
take a read-only connection.  Every WRITE: busy timeout, foreign keys on,
`BEGIN IMMEDIATE … COMMIT`, short.

```sh
DB=$(python3 scripts/shared_db.py path | cut -f1)
sqlite3 -readonly "$DB" "SELECT … "                       # a read
sqlite3 "$DB" <<'SQL'                                      # a write
.timeout 5000
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;
UPDATE … ;
COMMIT;
SQL
```

From Python (binds parameters; the scripts' own rules):

```python
import sys; sys.path.insert(0, "<skill>/scripts")
import shared_db
conn = shared_db.open_db()                 # resolved path, stamps checked, WAL, busy timeout
with shared_db.write_txn(conn):            # BEGIN IMMEDIATE … COMMIT / ROLLBACK
    conn.execute("UPDATE tasks SET … WHERE id = :id", {"id": 42})
```

Dates: `CAST(strftime('%s', '2026-10-20', 'utc') AS INTEGER)` is the LOCAL
midnight the apps store; `date(NULLIF(due, 0), 'unixepoch', 'localtime')`
reads it (NULLIF: 0 means "no date", not 1970-01-01).

## Reading

Notes and Tasks share ONE set of tags (`tags`): a note carries a tag
through a `#word` in its text (`note_tags.in_text`; rows with
`in_field` are the move from folders' old Tags field until Notes writes
them into the text), a task through `task_tags`.  Names compare case-insensitively
(`COLLATE NOCASE` on the column, so `= :tag` matches any case).  There
are no folders and no lists: a former folder or list is a tag of the same
name.

### Open action items of the notes carrying a tag

```sql
-- recipe: open_items_of_notes_with_tag
SELECT a.uid, a.text, date(NULLIF(a.due, 0), 'unixepoch', 'localtime') AS due, a.note_id
FROM action_items a
WHERE a.visible AND NOT a.done
  AND a.note_id IN (SELECT nt.note_id FROM note_tags nt JOIN tags g ON g.id = nt.tag_id
                    WHERE g.name = :tag)
ORDER BY a.updated_at DESC, a.note_id, a.ord;
```

`visible` is 0 for a note in the Trash.  Drop `NOT done` for done ones
too; `done` is 0/1.  An item's TASK carries tags of its own — always
"Action Items", the note's tags (it follows them as the note gains and
loses tags), and any set in Tasks: for those, `open_tasks_with_tag`.

### Open tasks carrying a tag (Tasks' view of that tag)

```sql
-- recipe: open_tasks_with_tag
SELECT t.id, t.title, date(NULLIF(t.due, 0), 'unixepoch', 'localtime') AS due,
       t.status, nt.uid AS action_uid
FROM tasks t
JOIN task_tags tt ON tt.task_id = t.id JOIN tags g ON g.id = tt.tag_id
LEFT JOIN note_task nt ON nt.task_id = t.id
WHERE g.name = :tag AND t.deleted = 0 AND t.status <> 2
ORDER BY t.position;
```

### Open tasks due this week (Monday–Sunday, items included)

```sql
-- recipe: due_this_week
SELECT t.id, t.title,
       (SELECT group_concat(g.name, ', ') FROM task_tags tt JOIN tags g ON g.id = tt.tag_id
        WHERE tt.task_id = t.id) AS tags,
       date(NULLIF(t.due, 0), 'unixepoch', 'localtime') AS due,
       t.status, nt.uid AS action_uid
FROM tasks t
LEFT JOIN note_task nt ON nt.task_id = t.id
WHERE t.deleted = 0 AND t.status <> 2 AND t.due <> 0
  AND t.due >= CAST(strftime('%s', date('now', 'localtime', 'weekday 0', '-6 days'), 'utc') AS INTEGER)
  AND t.due <  CAST(strftime('%s', date('now', 'localtime', 'weekday 0', '+1 day'), 'utc') AS INTEGER)
ORDER BY t.due, t.priority DESC, t.position;
```

For "overdue or due this week" drop the `>=` line.  `action_uid` is set
for items that live in a note.

### One action item, with its task and note

```sql
-- recipe: item_by_uid
SELECT nt.uid, nt.note_id, n.title AS note, t.id AS task_id, t.title,
       t.status, date(NULLIF(t.due, 0), 'unixepoch', 'localtime') AS due,
       (SELECT group_concat(g.name, ', ') FROM task_tags tt JOIN tags g ON g.id = tt.tag_id
        WHERE tt.task_id = t.id) AS tags,
       t.priority, t.notes
FROM note_task nt
JOIN tasks t ON t.id = nt.task_id
JOIN notes n ON n.id = nt.note_id
WHERE nt.uid = :uid;
```

### Changes Notes has not applied to its notes yet

```sql
-- recipe: pending_sync
SELECT nt.uid, nt.note_id, t.title, nt.seen_title, (t.status = 2) AS done,
       nt.seen_done, t.due, nt.seen_due, t.deleted
FROM note_task nt JOIN tasks t ON t.id = nt.task_id
WHERE (nt.seen_deleted = 0 AND (t.deleted = 1 OR t.title <> nt.seen_title OR (t.status = 2) <> (nt.seen_done <> 0) OR t.due <> nt.seen_due));
```

The WHERE clause is the module's one definition of "needs a pull"
(`SHARED_DB_SQL_ACTION_PENDING`; `python3 scripts/shared_db.py constants`
prints it) — use it verbatim.

Empty when every note shows its tasks' current values.  Rows here are
applied by the running Notes app within about a second, at its next
launch, or now by `notes_lib.py sync`.

### Search notes (title and text)

```sql
-- recipe: search_notes
SELECT id, title, date(updated_at, 'unixepoch', 'localtime') AS updated
FROM notes
WHERE trashed = 0
  AND (title LIKE '%' || :term || '%' OR body_text LIKE '%' || :term || '%')
ORDER BY updated_at DESC;
```

LIKE is case-insensitive for ASCII only.  `body_text` NULL means the
app has not cached that note's text yet: `notes_lib.py show ID` reads it
from the blob.  AND several terms by repeating the condition.

### Every tag, with what carries it

```sql
-- recipe: tags
SELECT g.id, g.emoji, g.name, g.favorite_notes, g.favorite_tasks,
       (SELECT COUNT(*) FROM note_tags nt JOIN notes n ON n.id = nt.note_id
        WHERE nt.tag_id = g.id AND n.trashed = 0) AS notes,
       (SELECT COUNT(*) FROM task_tags tt JOIN tasks t ON t.id = tt.task_id
        WHERE tt.tag_id = g.id AND t.status <> 2) AS open_tasks
FROM tags g ORDER BY g.name COLLATE NOCASE;
```

A tag exists while a note (trashed too) or a live task carries it; the
schema deletes it when the last one lets go.  Each app's sidebar shows
the tags its own items carry; the emoji is shared, the favorite flag is
per app.

### Notes carrying a tag

```sql
-- recipe: notes_with_tag
SELECT n.id, n.title, nt.in_field, nt.in_text FROM notes n
JOIN note_tags nt ON nt.note_id = n.id JOIN tags g ON g.id = nt.tag_id
WHERE g.name = :tag AND n.trashed = 0 ORDER BY n.updated_at DESC;
```

`in_text`: a `#word` in its text has it; `in_field`: the old Tags field
(the move from folders), until Notes writes it into the text at launch.

## Writing task rows

These change TASKS, which is safe by SQL: Tasks writes only the columns
its user changes, and Notes pulls a linked task's new title / done / due
into its note line (see "How a row edit reaches the note").  Run each in
`BEGIN IMMEDIATE … COMMIT`.  Never `DELETE` a task row: tombstone it
(`tombstone_task` below).  The `change_rev` triggers record every write
for the apps' refresh by themselves; never update `change_rev`.

### Mark done (by action uid; for a plain task use `id = :task_id`)

```sql
-- recipe: mark_done
UPDATE tasks SET
  completed_at = CASE WHEN status <> 2 THEN CAST(strftime('%s', 'now') AS INTEGER)
                      ELSE completed_at END,
  status = 2,
  updated_at = CAST(strftime('%s', 'now') AS INTEGER)
WHERE id = (SELECT task_id FROM note_task WHERE uid = :uid) AND deleted = 0;
```

### Reopen (Done → In Progress; a New task stays New)

The SET is the module's `SHARED_DB_SQL_UNTICK_STATUS`, the one un-strike
rule both apps use.

```sql
-- recipe: reopen
UPDATE tasks SET
  status = CASE WHEN status = 2 THEN 1 ELSE status END,
  updated_at = CAST(strftime('%s', 'now') AS INTEGER)
WHERE id = (SELECT task_id FROM note_task WHERE uid = :uid) AND deleted = 0;
```

### Change the due date (`:date` = 'YYYY-MM-DD'; set `due = 0` to clear)

```sql
-- recipe: set_due
UPDATE tasks SET
  due = CAST(strftime('%s', :date, 'utc') AS INTEGER),
  updated_at = CAST(strftime('%s', 'now') AS INTEGER)
WHERE id = :task_id AND deleted = 0;
```

### Rename

```sql
-- recipe: rename
UPDATE tasks SET title = :title, updated_at = CAST(strftime('%s', 'now') AS INTEGER)
WHERE id = :task_id AND deleted = 0;
```

For a Notes item the new title must work as a note line: not blank, one
line, not ending in `due <date>`.  Otherwise Notes cannot render it, keeps
the line's old text and writes that back to the task.  `notes_lib.py
action-text UID TEXT` checks this up front.

### Tag a task (the tag is created when no tag has that name)

```sql
-- recipe: tag_task
INSERT OR IGNORE INTO tags (name) VALUES (trim(:tag));
INSERT OR IGNORE INTO task_tags (task_id, tag_id)
SELECT :task_id, id FROM tags WHERE name = trim(:tag);
```

Only for a LIVE task (a tag nothing carries must not be left behind).
Names compare case-insensitively: `work` tags with an existing `Work`,
whichever app made it.

### Take a tag off a task

```sql
-- recipe: untag_task
DELETE FROM task_tags WHERE task_id = :task_id
  AND tag_id = (SELECT id FROM tags WHERE name = :tag);
```

A task's last tag comes off like any other (schema 201): the task then
carries none and Tasks lists it under All Tasks alone.  The tag itself
goes when no note or task carries it.

### Delete (tombstone) a task, with its subtasks

```sql
-- recipe: tombstone_task
UPDATE tasks SET deleted = 1, updated_at = CAST(strftime('%s', 'now') AS INTEGER)
WHERE (id = :task_id OR parent_id = :task_id) AND deleted = 0;
```

ONE statement, so the task and its subtasks share one `updated_at` (the
rule every writer follows; the apps' undo revives the subtasks by it).
For a Notes item this is "deleted outside Notes": Notes unmarks its line
(drops the `!`) at its next pull.  To remove an item AND its line, edit
the note instead (`notes_lib.py replace`, or ask the user to delete the
line in Notes).

### Create a plain task (not in any note), with its tag

```sql
-- recipe: create_task
INSERT INTO tasks (title, due, position, updated_at)
VALUES (:title, :due,
        (SELECT COALESCE(MAX(position), 0) + 1 FROM tasks WHERE parent_id IS NULL),
        CAST(strftime('%s', 'now') AS INTEGER));
INSERT OR IGNORE INTO tags (name) VALUES (trim(:tag));
INSERT INTO task_tags (task_id, tag_id)
SELECT (SELECT MAX(id) FROM tasks), id FROM tags WHERE name = trim(:tag);
```

Every task needs a tag, given in the same transaction (`MAX(id)` is the
new task: the write transaction holds the lock).  It goes last in Tasks'
one order of top-level tasks.  Every other column takes its schema
DEFAULT (status New, due_time 17:00, …).  A SUBTASK adds
`parent_id = :parent` — the parent must be top level and live — and gets
the parent's tags.  To create a NOTES action item, add a `!` line to a
note instead: `notes_lib.py action-add NOTE TEXT [--due DATE]`.

## Writing note metadata (not content)

A note's tags are the `#word`s of its text, so tagging a note is a
content change: `notes_lib.py tag NOTE NAME` (any name, written as a
#word on the note's tag line, its first — "Old Projects" is
#OldProjects) and `notes_lib.py untag NOTE NAME`.  There is no SQL
recipe for it.

### Move a note to the Trash, and back (never DELETE notes)

```sql
-- recipe: trash_note
UPDATE notes SET trashed = 1 WHERE id = :note_id;
```

```sql
-- recipe: restore_note
UPDATE notes SET trashed = 0 WHERE id = :note_id;
```

A note keeps its tags in the Trash and comes back with them.  Its action
items stay live tasks (they leave `visible` listings); they are
tombstoned only when the Trash is emptied in the app.

## Tags

### A tag's emoji (both apps show it)

```sql
-- recipe: set_tag_emoji
UPDATE tags SET emoji = :emoji WHERE name = :tag;
```

### Favorite a tag in Notes (`favorite_tasks` for Tasks)

```sql
-- recipe: favorite_tag_in_notes
UPDATE tags SET favorite_notes = :favorite WHERE name = :tag;
```

A favorite tag is a button in that app's Favorites bar.  A tag is never
renamed (both apps refer to it by name).

## How a row edit reaches the note

Example: `mark_done` on uid 12.  The task now has `status = 2` while
`note_task.seen_done = 0`.  The running Notes app notices the commit
(PRAGMA data_version, polled about once a second), selects the rows whose
task differs from seen_*, strikes the item's line (an open editor is
updated live and autosaves; a closed note is rewritten in the
background), sets `seen_done = 1` and saves the note in one transaction.
If Notes is not running, the note's text lags until Notes starts or
`notes_lib.py sync` runs; `pending_sync` lists what is waiting.  The
write also bumped `change_rev` ('tasks') through its trigger, which is how
the apps know WHICH data changed.  A
deleted task (`deleted = 1`) unmarks its line the same way.

## When to use notes_lib.py instead of SQL

Anything that changes a note's CONTENT: creating a note, appending,
rewriting, adding or editing a `!` line, `#word` tags.  The blob, `title`,
`body_text`, `note_task`, the uid sequence, the tasks and seen_* must
change together, in one transaction, exactly as Notes does it; raw SQL
cannot keep them consistent.  For Notes items, prefer `notes_lib.py
action-done / action-undone / action-due / action-text` over the task-row
recipes: the line and the task change at once and the text is validated.
