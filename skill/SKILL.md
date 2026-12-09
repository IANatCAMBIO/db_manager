---
name: cambio_data
description: Read and change the user's camb.io data — the one SQLite database the Notes app, the Tasks app and camb.io Database Manager share — directly and safely. Use whenever the user asks about their notes, tags, '!' action items, tasks, due dates, follow-ups, to-dos, what is due this week, or what they are tracking for a customer / deployment / project tag ("what are my open items for Stride?", "mark the Acme follow-up done", "tag that task Work", "make a note of this meeting", "import my Apple Notes"), and when either app's data looks wrong (locked database, missing items, a note that will not open, restoring a backup). Lives in the cambio_db repository beside the app that keeps the database.
---

# camb.io data: Notes + Tasks in one SQLite file

Notes (notes, tags, `!` action lines) and Tasks (tasks, subtasks,
recurrence) share ONE SQLite file — and one set of TAGS, which is how both
organise everything: there are no folders and no lists.  A Notes action
item IS an ordinary `tasks` row; a `note_task` row links it to the note
line it was written in, and edits in either app show in the other.  There is no CLI:
you read with SQL and change things with the scripts here, under the
safety protocol below — the apps may be running and writing the same file
while you work.

**Where the file is** (`python3 scripts/shared_db.py path` prints it):
`$CAMBIO_SHARED_DB` if set → else the path inside the one-line pointer file
`~/Library/Application Support/camb.io/location` → else
`~/Library/Application Support/camb.io/shared_data.db`.  It is stamped
(`application_id` 0x43414D42, `user_version` 211 — `SCHEMA_VERSION` in
`scripts/shared_db.py`, kept equal to the apps') and in WAL mode;
anything else is refused, with the apps' own messages.  Only camb.io
Database Manager (`cambio_db`, the menu-bar app this skill lives beside)
creates the file, atomically (built complete, then linked into place), so
an empty (0-byte) file, a schema-less file or a missing file with a
non-empty `-wal` beside it is never legitimate — refused, untouched; see
FIRST_AID.md.  The manager also checks the file's integrity and makes the
hourly backups.  `python3 scripts/shared_db.py constants` prints the
values the apps agree on (status codes, the "needs a pull" SQL, backup
policy).

`scripts/` is Python 3 standard library only — scripting glue an agent
runs without a build step (C is the apps' language; nothing here needs
compiling).  Paths below are relative to this skill's directory.

## Safety protocol

1. **Read freely, read-only.**  `sqlite3 -readonly "$DB" …` or
   `shared_db.open_db(readonly=True)`.
2. **Every write is one short `BEGIN IMMEDIATE … COMMIT`** with a busy
   timeout (5000 ms) and `PRAGMA foreign_keys = ON`.  The scripts do this
   for you; for raw SQL use the templates in `reference/RECIPES.md`.  No
   prompts, sleeps or network calls inside a transaction.
3. **Never** delete, move or rename the database or its `-wal` / `-shm`
   files, never `VACUUM` it in place, never create or stamp a database by
   hand, never copy it while the apps run (use `backup.py`).
4. **Never hard-delete** what the apps soft-delete: tasks are tombstoned
   (`deleted = 1`; a task WITH its subtasks, one statement, one
   `updated_at` — RECIPES.md `tombstone_task`), notes go to the Trash
   (`trashed = 1`); never `DELETE FROM tasks|notes|tags`, never empty the
   Trash.  A tag is never deleted or renamed by hand: it goes by itself
   once nothing carries it.
5. **Note CONTENT changes only through `scripts/notes_lib.py`** (or its
   Python API).  The blob, `title`, `body_text`, the action rows, the uid
   sequence and the seen_* baseline must change together, as Notes does.
6. **Back up before any bulk or destructive change** (more than a handful
   of rows or notes, any repair): `python3 scripts/backup.py` and tell the
   user the path.  It makes the copy exactly as the apps do, into their
   backup folder (`backups/` beside the database file unless the apps were
   told otherwise), named `shared_data-YYYYMMDD-HHMMSSZ.db` in UTC; the
   apps' retention may later prune it — use `--dir DIR` for a copy that
   must be kept.
7. **Show the plan and get a yes** before a bulk or destructive change:
   exactly which items/notes change and how (uid, old → new).  A handful
   of plain edits the user asked for: just do them and report.
8. **Check after writing**: `python3 scripts/dbcheck.py` at the end of a
   write session; report anything it finds (FIRST_AID.md says what each
   finding means).

## Which tool for what

| task | use |
|---|---|
| any question (items of a tag, due this week, search, tags) | SQL — `reference/RECIPES.md` (tested queries) |
| create a note, append, replace content, add an item, edit an item's text/done/due, a note's tags, add an image | `scripts/notes_lib.py` |
| task-only changes (tag / untag a task, priority, notes, create a plain task, complete a plain task) | SQL — RECIPES.md "Writing task rows" |
| a note's tags | `notes_lib.py tag / untag` (they are #words in its text) |
| note metadata (trash / restore a note, a tag's emoji or favorite) | SQL — RECIPES.md "Writing note metadata", "Tags" |
| make the notes show task changes now (Notes not running) | `notes_lib.py sync` |
| verified backup | `scripts/backup.py` |
| health check / after writing | `scripts/dbcheck.py [--full] [--json]` |
| decode a blob by hand | `scripts/bnbf.py dump|doc FILE` |
| Apple Notes import | `scripts/import_apple_notes.py` (backs up first) |
| something is wrong | `reference/FIRST_AID.md` |

`notes_lib.py` commands (each prints JSON; `--dry-run` rolls back; exit 1
= refused, nothing written):

```sh
L="python3 scripts/notes_lib.py"
$L show NOTE [--md]                         # text or notes-markdown + items with uids
$L new --tag Salt --tag Stride [--markdown] - <<< "Title line
! follow up with Ian due 2026-10-20"
$L append NOTE [--markdown] TEXT|-          # on a fresh line; the rest untouched
$L action-add NOTE [--due 2026-10-20] TEXT
$L action-done UID | action-undone UID | action-due UID DATE|- | action-text UID TEXT
$L tag NOTE NAME | untag NOTE NAME         # a #tag on the tag line (any name: "Old Projects" → #OldProjects)
$L add-image NOTE FILE                      # stored as a note_file row the content names
$L replace NOTE [--markdown] [--force] TEXT|-   # whole content: see rule 3 below
$L set-modified NOTE UNIX | sync [--note NOTE]
$L resave NOTE [--renumber UID…] [--tags]   # repair: save even if unchanged
```

A command saves the note only when something changed (as the app); the
JSON says `"saved": true|false`.

notes-markdown (`--markdown`, `show --md`) is one line per note line:
`# ` / `## ` headings, `- ` bullets, `1. ` numbered, `- [ ] ` / `- [x] `
tasks, ``` fences for code, inline `**bold**` `*italic*` `~~strike~~`
`<u>u</u>` and `#tag`; a picture shows as `![image]()`, an attached file
as `[file: NAME]` (neither reads back).  `show --md` prints the note's TAG
LINE first (its #tags, or an empty line); content you give never includes
one — tags go through `--tag` / `tag`, and `replace` keeps the note's.
An action item is a plain or heading line whose `!` begins a word — at
the start (any indentation) or inside the line before a letter or digit:
`! text[ due YYYY-MM-DD]`, struck through (`!~~text~~`) = done.

## The data model in brief (details: `reference/SCHEMA.md`)

- **Tags** (`tags`) are both apps': a name (never renamed, compared
  case-insensitively), an emoji both show, a favorite flag per app.  A
  note carries a tag through a `#word` in its text (`note_tags.in_text`),
  on its TAG LINE — its first line, the title is the line after it; a tag
  given from outside goes on the end of the tag line as a #word
  (`notes_lib.py tag`, a drop on a tag in Notes), and a #word typed in the
  body is a tag until the editor moves it up.  `in_field` rows are the
  move from folders' old Tags field.  A task carries tags through
  `task_tags`: a Notes item's task has "Action Items", its note's tags
  (and follows them as the note gains and loses tags) and whatever is set
  in Tasks; a recurring task has "Recurring" (the schema).  Notes may
  have no tag.  A tag lives while a note (trashed too) or a live task
  carries it.  The former folders and lists became tags of the same
  names (a note in `Salt/Deployments/Stride` has the tags Salt,
  Deployments and Stride); all tags are equal.
- **Notes**: content is a BNBF blob (`reference/BNBF.md`, version 9);
  `title` = the line after the tag line, `body_text` = plain text, the
  tag line first (search).  Trash is soft.  A picture's PNG and an
  attached file's bytes are each a `note_file` row of the note that the
  blob names by id (the blob stays small); a save stores a new picture's
  row first and deletes the rows the content stops naming.
- **Calendar**: events live in the macOS Calendar, not in the file.
  `cal_task(task_id → calendar event)` is the Tasks sync's binding for a
  scheduled task; `cal_note(event_id, occurrence → note_id)` is the note
  Notes opens for a day-planner event.  Both read-only for scripts.
- **Action items**: a `!` line ⇔ a task row + `note_task(uid, task_id,
  note_id, ord, seen_*)`.  Shared fields: title ↔ line text, status 2 ↔
  struck, due ↔ `due <date>`.  Everything else on the task (notes,
  priority, tags after creation, subtasks, recurrence…) belongs to Tasks.
  New items carry the tag "Action Items" ❗ (the schema adds it).  Address
  items by `uid` (stable), never by position.
- **Tasks**: status 0 New / 1 In Progress / 2 Done; `due` = local-midnight
  unix seconds (0 = none); soft-deleted with `deleted = 1`.
- View **`action_items`**: every live item with `text, done, due, uid,
  note_id, ord, updated_at, visible` — joined with the note's tags
  (`open_items_of_notes_with_tag`) or the task's (`open_tasks_with_tag`),
  the starting point for "what am I tracking for X".

## How changes reach the running apps

Both apps poll `PRAGMA data_version` about once a second (and when they
become active); the `change_rev` table then says WHICH data changed —
24 triggers bump its `'tasks'` / `'notes'` rows on every row change (a

tag's own row bumps both), so
your writes (SQL or scripts) bump them automatically.  Nothing to signal,
and never write `change_rev` yourself.
Notes additionally PULLS task changes into its note lines: a task whose
title/done/due differs from `note_task.seen_*` gets its line rewritten
(live in an open editor), and a task deleted elsewhere gets its line
unmarked (the `!` dropped, text kept).  "Differs" is ONE predicate,
`SHARED_DB_SQL_ACTION_PENDING` (RECIPES.md `pending_sync` uses it
verbatim).  A title the line cannot show (blank, a line break, a NUL,
bytes that are not UTF-8, ending in `due <date>`) is not rendered; Notes
writes the line's text back to the task instead.  So a task-row UPDATE by SQL is
safe and reaches the note; while Notes is not running, `notes_lib.py sync`
does the same.  One caveat: a CONTENT change (notes_lib, `sync`
included) to a note that is open in the Notes editor collides with the
user's editing.  Notes no longer overwrites it silently — it notices the
outside change and keeps it unless the user picks "Keep Mine", which
then writes the editor's text over yours — but the user has to resolve
it.  So still ask the user to close that note first (or quit Notes)
before changing its content or running `sync` on it.

## Rules for writes (from the old notes skill, still true)

1. Back up before any bulk change; tell the user the backup path.
2. Bulk change: show the table (uid, old → new), get a yes, then
   do it; report the count, the backup path and dbcheck's verdict.
3. `replace` swaps the WHOLE content: only on a note you just created or
   when the user asks for a rewrite.  It keeps tasks of items whose text
   is unchanged, tombstones the others, and refuses (without `--force`) to
   drop images or tables.  To add, use `append` / `action-add`.
4. `action-text` renames the item only: it keeps what stands before the
   `!`, the `!`, the done state and the due suffix — pass just the new
   text.  Refused: blank text, a
   line break, or text ending in `due <date>` (use `action-due`).
5. Never empty the Trash or hard-delete; trashing (`trashed = 1`) is the
   delete.
6. Re-read after writing when it matters (`notes_lib.py show NOTE`, or the
   `item_by_uid` recipe).

## Things that look like bugs and are not

- An item title that starts with a name and ` - ` ("Stride - rerun the
  reports") is the user's: the move from folders to tags wrote each
  item's folder into its title once, and titles are free text since.
- Each app's sidebar lists only the tags its own items carry, so a tag
  can exist that one app does not show.
- Only a PLAIN or HEADING line whose `!` begins a word is an item (at the
  line's start, or inside it before a letter or digit — `note: !call
  Priya`); a `!` after a bullet, number or checkbox prefix, in code or on
  the tag line is text, as is one between words (`great work !!!`); `!`
  alone or `! due 2026-10-01` alone is no item.
- A line reading `✅ text` or `🪦 text` was an item whose task was deleted
  in Tasks (completed first, or still open): Notes unmarked it and said
  how its work ended.  The marks are plain text.
- `title` includes `#tag` text and a bullet's `• `; `body_text` can be
  NULL for a note the app has not cached yet (`notes_lib.py show` reads
  the blob).
- A backup copy shows an info-level `journal_mode` note in dbcheck: copies
  are made in rollback mode; an app switches one to WAL when it opens it.
- `pending_pull` in dbcheck is normal while Notes is not running.
- A backup folder may hold `.in-progress-XXXXXX` directories: a backup
  being made, or a crashed run's leftover that the next backup removes
  after an hour.  Not backups; leave them.
- A task Notes tombstoned (its line removed in Notes) that someone
  restored in Tasks stays live with no line; dbcheck does not flag it.

## Reference

- `reference/SCHEMA.md` — every table, column, unit, enum, view, trigger,
  ownership and invariant.
- `reference/RECIPES.md` — tested SQL, write templates, how a row edit
  reaches a note.
- `reference/BNBF.md` — the note blob byte by byte, title/body_text and
  action-line rules.
- `reference/FIRST_AID.md` — locked database, refused file, corruption,
  repairs, restoring a backup.
