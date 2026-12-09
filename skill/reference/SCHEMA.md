# The shared database, schema version 211

One SQLite file shared by Notes, Tasks and Browser.  The DDL lives in exactly one
place, `shared_data/src/shared_db.c` (`SCHEMA_SQL`); `sqlite3 FILE .schema`
prints it from a file.  This page says what every object MEANS.

Contents: Identity · Units and conventions · Tags · Notes tables · Tasks
tables · The link (note_task) · Browser tables · Settings · Change
revisions · Views · Triggers · Indexes · Ownership · Invariants

## Identity

| what | value |
|---|---|
| `PRAGMA application_id` | `0x43414D42` (1128353090, "CAMB") |
| `PRAGMA user_version` | `208` (one set of tags for both apps; no folders, no lists; since 201 a task may carry no tag; since 206 a recurring task is never Done — its iterations are logged in `task_completion`; since 207 a schedule is a count of days, weeks, months or years from the due date, every occurrence due at 08:00; since 208 the Browser app's bookmarks, history and per-site choices are here too; since 209 its autofill addresses and cards; since 210 its bookmarks are a tree of folder rows; since 211 each site's camera, microphone, screen-sharing and pop-up permissions.  An app opening a file at an older version read-write migrates it in place: a verified backup first, then one transaction — see "The migration from 100" and the steps after it) |
| journal mode | WAL (persistent; `-wal` and `-shm` sidecars live beside the file) |
| default path | `~/Library/Application Support/camb.io/shared_data.db` |
| path resolution | `$CAMBIO_SHARED_DB` → the one-line pointer file `~/Library/Application Support/camb.io/location` → the default |
| backups | `backups/` in the directory of the OPEN database file (the default file → `camb.io/backups`; a file elsewhere → beside itself), or `shared_settings.backup_dir`; named `shared_data-YYYYMMDD-HHMMSSZ[_NN].db` in UTC |

A file without BOTH stamps is refused by the apps and by every script.
The apps create a missing file ATOMICALLY: it is built complete (schema,
stamps, WAL) under a hidden temporary name beside it and then `link()`ed
into place.  So a file at the path is always complete, and these are
never legitimate and are refused, untouched: an empty (0-byte) file; a
file with no schema and no stamps; a missing file with a non-empty `-wal`
beside it (the database was moved without its log).  The scripts never
create the file at all.

## Units and conventions

- **Timestamps** (`*_at`, `notes.created_at`): unix seconds (UTC epoch).
- **Dates** (`tasks.due`): unix seconds of LOCAL
  MIDNIGHT of the day; 0 = none.  Compute with
  `CAST(strftime('%s', '2026-10-20', 'utc') AS INTEGER)` (SQLite's `'utc'`
  modifier reads its input as LOCAL time, so this is local midnight); read
  back with `date(NULLIF(due, 0), 'unixepoch', 'localtime')`.
- **Times of day** (`due_time`): minutes past local midnight.
- **Durations** (`scheduled_duration`): minutes.
- **Booleans**: INTEGER 0/1.
- **Soft deletes**: `deleted = 1` (tasks) is a TOMBSTONE — hidden
  everywhere, kept for sync/undo.  Notes use `trashed = 1` (restorable)
  and are only really deleted when the Trash is emptied.
- `NULL` `parent_id` means "top level".
- **Names** of tags compare case-insensitively (`COLLATE NOCASE`, ASCII
  letters): `= :name` matches any case.

## Tags (both apps)

Notes and Tasks organise everything by ONE set of tags.  There are no
folders and no lists.

### tags

| column | type, default | meaning |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | never reused |
| name | TEXT NOT NULL UNIQUE COLLATE NOCASE, CHECK trim(name) <> '' | never renamed; "Work" and "work" are one tag (the first spelling stays); may hold spaces |
| emoji | TEXT '' | display prefix, shown by both apps |
| favorite_tasks | INTEGER 0 | 1 = in Tasks' Favorites bar and view |
| favorite_notes | INTEGER 0 | 1 = in Notes' Favorites bar |

### note_tags — a note's tags

| column | meaning |
|---|---|
| note_id | → notes(id) ON DELETE CASCADE |
| tag_id | → tags(id) ON DELETE CASCADE; PK (note_id, tag_id), WITHOUT ROWID |
| in_field | 1 = in the old Tags field: the move from folders gave it; Notes writes these into the text at launch (a `#word` on the note's bottom line) and clears them |
| in_text | 1 = a `#word` tag in the note's text (DERIVED from the content's tag runs, rewritten by a save when they change) |

CHECK: at least one of the two is set.  A content save touches only
`in_text`; nothing writes `in_field` any more.  A note may have no
tags.

### task_tags — a task's tags

`task_id` → tasks(id) ON DELETE CASCADE · `tag_id` → tags(id) ON DELETE
CASCADE · PK (task_id, tag_id), WITHOUT ROWID.  Any number per task, and
EVERY live task has at least one.

### The rules (triggers, for every writer)

- a tag exists while a NOTE (trashed or not) or a LIVE task carries it:
  the last `note_tags` or `task_tags` row naming it going drops it;
  tombstoning a task drops its `task_tags` rows.  So never insert a
  `tags` row without a link row in the same transaction;
- a task may carry no tag (since 201): Tasks lists it under All Tasks
  alone;
- a task a `note_task` row is inserted for gets the tag `Action Items`
  (emoji `❗`, made when missing), and so does a task revived (`deleted`
  back to 0) without a tag;
- a live task whose `recur_interval` becomes nonzero gets the tag
  `Recurring` (emoji `🔄`, made when missing); one whose `recur_interval`
  goes back to 0 loses it; a recurring task revived from a tombstone gets
  it back (since 206);
- a change to a `tags` row moves BOTH change revisions.

A task you create by hand needs a tag in the same transaction.  Each
app's sidebar lists the tags ITS items carry; completion offers all.

## Notes tables

### notes

| column | type, default | meaning |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | |
| title | TEXT 'New Note' | DERIVED from content (first line, ≤ 80 chars; BNBF.md §6) |
| content | BLOB | the BNBF blob (BNBF.md); NULL = empty note |
| created_at | INTEGER NOT NULL | unix seconds |
| updated_at | INTEGER NOT NULL | unix seconds; every save stamps it |
| pinned | INTEGER 0 | pinned in the library |
| body_text | TEXT | DERIVED plain text (search reads it); NULL = not filled yet |
| trashed | INTEGER 0 | 1 = in the Trash (keeps its tags; Restore brings it back with them) |

A note is VISIBLE iff `trashed = 0` (`SHARED_DB_NOTE_VISIBLE_SQL`).

### note_file — a file attached to a note, or one of its pictures

`id` INTEGER PK AUTOINCREMENT · `note_id` → notes(id) ON DELETE CASCADE ·
`name` TEXT NOT NULL (the file's name, no path, never blank; every
picture's row is named `image.png`) · `size` INTEGER NOT NULL
(`length(data)`) · `data` BLOB NOT NULL (the file's bytes; a picture's PNG,
at its original resolution).  Index `idx_note_file_note(note_id)`.

The bytes live here and nowhere else: the note's content holds a record
naming the row's `id` (BNBF's FILE record for an attached file, its IMAGE
record for a picture — since BNBF version 9; BNBF.md).  A row belongs to
ONE note and goes with it — deleting a note, or emptying the Trash,
deletes its rows in the same statement; a trashed note keeps them.  A save
deletes a row when the note's content stops naming it (after any undo
history that could bring the reference back is gone), and Notes sweeps
rows no stored note names at launch.  Ids are never reused.  Notes and
`notes_lib.py` write the table (`add-image` inserts a picture's row in
the same transaction as the content that names it); it has no
`change_rev` triggers.  A row that nothing names, or a record naming a
row that is not the note's, is a `dbcheck.py` finding.

### action_uid_seq

One row, `id = 1` (CHECK), `next INTEGER NOT NULL` (starts at 1): the
high-water mark action uids are allocated from — read `next`, write
`next + 1`, inside the writing transaction.  Only ever increases, so a uid
is never reused.

## Tasks tables

### tasks

| column | type, default | meaning |
|---|---|---|
| id | INTEGER PK | |
| parent_id | INTEGER → tasks(id) | NULL = top level; ONE level only |
| title | TEXT '' | |
| notes | TEXT '' | the task's free-text notes |
| due | INTEGER 0 | local-midnight unix date; 0 = none |
| status | INTEGER 0 | 0 New, 1 In Progress, 2 Done (only 2 is "done") |
| priority | INTEGER 0 | 1 = high, sorts first; local only |
| position | INTEGER 0 | order among siblings: the top-level tasks share ONE order (every tag's view shows its tasks in it) |
| updated_at | INTEGER 0 | unix seconds; stamped by every change of a synced field |
| deleted | INTEGER 0 | tombstone (never hard-deleted while a note_task row points at it) |
| completed_at | INTEGER 0 | when it LAST entered Done, or (a recurring task) last completed an iteration; never cleared |
| recur_interval | INTEGER 0 | repeat every N units; 0 = does not recur |
| recur_unit | INTEGER 0 | 0 day, 1 week, 2 month, 3 year |
| due_time | INTEGER 1020 | the time of day the due date means, minutes (17:00) |
| scheduled_start | INTEGER 0 | day-planner start, unix seconds; 0 = unscheduled; local only |
| scheduled_duration | INTEGER 60 | planner session length, minutes |

Status rules: marking done sets status 2 and stamps `completed_at` when it
was not already 2; un-done sets 1 only if it was 2 (a New task stays New)
— the module's `SHARED_DB_SQL_UNTICK_STATUS`,
`status = CASE WHEN status = 2 THEN 1 ELSE status END`.
In the Tasks app, a subtask becoming Done also moves a New parent to In
Progress.

A RECURRING task (`recur_interval <> 0`) is never Done: its due date and
`due_time` are the NEXT iteration, and completing it logs a
`task_completion` row, stamps `completed_at`, sets status 1 (In Progress;
a recurring task is New until its first iteration is completed) and moves
`due` / `due_time` to the next occurrence — one repeat on from the due
date, then past now.  The schedule has no date or time of its own: it is
anchored on the due date, and every occurrence is due at 08:00
(`due_time` 480, the module's `SHARED_DB_TASK_RECUR_DUE_TIME`).  Only the
Tasks app knows the calendar arithmetic, so a script (or Notes, striking the line) that sets a
recurring task to status 2 leaves it there; Tasks completes that
iteration at its next launch or refresh.  Never set a recurring task's
status to 2 from a script when you can avoid it; prefer leaving it.

### attachments

`id` INTEGER PK · `task_id` → tasks(id) ON DELETE CASCADE · `path` TEXT NOT
NULL (absolute file path) · `added_at` INTEGER 0.

### task_completion — a recurring task's completed iterations

`id` INTEGER PK · `task_id` → tasks(id) ON DELETE CASCADE · `completed_at`
INTEGER NOT NULL (unix seconds) · `occurrence` INTEGER 0 (the due moment
the iteration was for, `due` + `due_time` as unix seconds; 0 = the task
had no due date).  Newest last by id.  Index `idx_task_completion_task
(task_id)`.  Written by Tasks when a recurring task is completed; the
rows go with the task.  Read-only for scripts.

### sync_state

`key` TEXT PK · `value` TEXT — Tasks' own key/value state.  Not for
scripts.

### cal_task — a scheduled session's calendar event

`task_id` INTEGER PK · `calendar_id` · `event_id` (the macOS Calendar's
identifiers) · `pushed_start` · `pushed_duration` · `pushed_title` — a
scheduled task's binding to the event mirroring it; deliberately no FK.
Owned by the Tasks sync — read only.

### cal_note — the note taken for a calendar event

`event_id` TEXT · `occurrence` INTEGER (the occurrence's start, unix; PK
both) · `note_id` INTEGER → notes(id) ON DELETE CASCADE.  Written by Notes
when a day-planner event is double-clicked: the occurrence's note, opened
again on the next double-click while it is out of the Trash.  Index
`idx_cal_note_note(note_id)`.  Not for scripts.

The events themselves are not in the file: both apps read them from the
macOS Calendar.

## The link: note_task

```
note_task(uid INTEGER PK, task_id INTEGER NOT NULL UNIQUE → tasks(id) ON DELETE CASCADE,
          note_id INTEGER NOT NULL → notes(id) ON DELETE CASCADE, ord INTEGER NOT NULL,
          seen_title TEXT '', seen_done INTEGER 0, seen_due INTEGER 0, seen_deleted INTEGER 0)
```

A task "is a Notes action item" iff a `note_task` row points at it (there
is no origin column).

| column | meaning |
|---|---|
| uid | the item's stable identity, ALSO stored in the note blob (ACTION record before its line) |
| task_id | the task row the line is |
| note_id | the note holding the line |
| ord | the line's position among the note's real action lines (0-based) |
| seen_title / seen_done / seen_due | the values the note line and the task last AGREED on (the baseline) |
| seen_deleted | 1 = Notes itself tombstoned the task (its line was removed in Notes) |

A row NEEDS A PULL (Notes must bring the task's values into the line, or
unmark it) exactly when this holds — the module's one definition,
`SHARED_DB_SQL_ACTION_PENDING` (aliases `nt` = note_task, `t` = tasks
joined on `t.id = nt.task_id`):

```sql
(nt.seen_deleted = 0 AND (t.deleted = 1 OR t.title <> nt.seen_title OR (t.status = 2) <> (nt.seen_done <> 0) OR t.due <> nt.seen_due))
```

## Browser tables

The Browser app's data, written and read by Browser alone (since 208).
Each table has the three `change_rev_<table>_*` triggers raising the
`'browser'` row, so a second Browser process (or a script) writing is seen
by the first.

### browser_bookmark

| column | type | meaning |
|---|---|---|
One row per bookmark AND per folder (since 210): a folder is a row whose
`url` is `''`.

| column | type | meaning |
|---|---|---|
| id | INTEGER PK AUTOINCREMENT | never reused |
| title | TEXT '' | what the Bookmarks menu and the Library show; a folder's name |
| url | TEXT '' | the page; `''` = this row is a folder |
| position | INTEGER 0 | order among its siblings |
| created_at | INTEGER 0 | unix seconds |
| parent_id | INTEGER → browser_bookmark(id) ON DELETE CASCADE | the folder it is in; NULL = the top level.  Deleting a folder deletes everything in it |

Index `idx_browser_bookmark_parent(parent_id, position)`.

### browser_history

ONE row per URL visited (private windows write nothing):

| column | type | meaning |
|---|---|---|
| id | INTEGER PK | |
| url | TEXT NOT NULL UNIQUE, CHECK not blank | the page |
| title | TEXT '' | the page's last title |
| visits | INTEGER 1 | how many times |
| first_visit | INTEGER 0 | unix seconds |
| last_visit | INTEGER 0 | unix seconds; index `idx_browser_history_last` |

### browser_site

A choice made for one host, `WITHOUT ROWID`; a row exists only while a
choice differs from the default:

| column | type | meaning |
|---|---|---|
| host | TEXT PK, CHECK not blank | the site, lower case, as in the URL |
| block_ads | INTEGER 1 | 0 = the site is allowed to show ads (the content blocker is off there) |
| zoom | INTEGER 100 | page zoom in percent |
| camera, microphone, screen, popups | INTEGER 0, CHECK 0..3 | (since 211) what the site may use: 0 = the default Browser's Settings give every site (`shared_settings` `browser_permission_<column>`: `ask`, `allow` or `deny`; unset = ask, deny for pop-ups), 1 = ask, 2 = allow, 3 = deny (`SITE_*` in `scripts/shared_db.py`) |

### browser_address, browser_card

Form autofill (since 209).  `browser_address`: one saved address,
`id` INTEGER PK AUTOINCREMENT, then TEXT '' columns `given_name`,
`family_name`, `organization`, `street` (lines separated by newlines),
`city`, `region`, `postal_code`, `country`, `email`, `phone`, and
`created_at` (unix seconds).  `browser_card`: one payment card, `id`
INTEGER PK AUTOINCREMENT, `holder` TEXT '', `last4` TEXT (CHECK four
characters), `exp_month` INTEGER (CHECK 1..12), `exp_year` INTEGER (CHECK
2000..2199), `created_at`.  **The card number is never in the database**:
Browser keeps it in the login Keychain under the row's id.

Browser's own settings (home page, search engine, which filter lists are
on) are `shared_settings` keys with the prefix `browser_`.

## Settings: shared_settings

`key` TEXT PK · `value` TEXT NOT NULL — the backup policy both apps obey:

| key | meaning | default |
|---|---|---|
| backup_enabled | "1"/"0" periodic backups | 1 |
| backup_dir | absolute directory; unset/"" = `backups/` beside the open file | |
| backup_interval_min | minutes between backups (0..10080); 0 = manual only | 60 |
| backup_keep | backups retained (1..500) | 48 |
| backup_last_at | unix seconds of the last SUCCESSFUL backup (written only then) | |
| backup_claim_at | unix seconds an app claimed the due periodic backup — a 10-minute LEASE: the other app skips while it is younger; removed on success, kept on failure (the retry waits out the lease) | |
| backup_last_error | the last failure, removed by a success | |

A value that is unset or not an integer means the default; values are
held to their ranges (`shared_db.py constants` prints the table).

**How a backup is made** (apps and `backup.py` alike): stale
`.in-progress-XXXXXX` directories (exactly that shape, newest mtime over an
hour) are removed; a fresh private `.in-progress-XXXXXX` directory gets a
`VACUUM INTO` copy, which is verified (integrity_check, both stamps) and
then `link()`ed to its final UTC name (a taken name gets `_NN`); the
private directory is removed.  No placeholder file is ever created; a crash
leaves only a private directory, which no retention count includes.
Retention deletes the oldest files beyond `backup_keep`, sorted by name,
only names of exactly the backup shape.

## Change revisions: change_rev

`change_rev(name TEXT PK, rev INTEGER NOT NULL)` holds three rows,
`'tasks'`, `'notes'` and `'browser'`.  39 triggers `change_rev_<table>_{ins,upd,del}` (none on `note_file`, `cal_task`, `cal_note`) add 1 on
every INSERT / UPDATE / DELETE: to `'tasks'` for `tasks`, `attachments`,
`note_task`, `task_tags`, `task_completion`; to `'notes'` for `notes`, `note_tags`; to BOTH
for `tags` (an emoji set in one app redraws the other); to `'browser'` for
`browser_bookmark`, `browser_history`, `browser_site`, `browser_address`,
`browser_card`.  They fire for
EVERY writer, so an agent's SQL or script writes bump the revs
automatically — never update `change_rev` yourself.  Each app refreshes
only when a rev it depends on changed (Tasks: `tasks`; Notes: `notes`,
and `tasks` for action items and tags).

## Views

**action_items** — every LIVE action item (`tasks.deleted = 0`); the one
shape item listings read:

| column | meaning |
|---|---|
| note_id, ord, uid | from note_task |
| text | tasks.title |
| done | tasks.status = 2 |
| due | tasks.due |
| updated_at | the NOTE's updated_at |
| visible | the note is visible (not in the Trash) |

An item's tags: the NOTE's (`note_tags`) or the TASK's (`task_tags`,
always including `Action Items`) — RECIPES.md shows both joins.

## Triggers

**note_task_tombstone** — `BEFORE DELETE ON note_task`: the task AND its
subtasks are tombstoned in one statement with one `updated_at`
(`deleted = 1, updated_at = now WHERE (id = OLD.task_id OR parent_id =
OLD.task_id) AND deleted = 0`).  Fires for cascaded deletes too (a note
hard-deleted, the Trash emptied).  So deleting a note_task row by
hand also tombstones its task and subtasks.

**task_tags_tombstone** — `AFTER UPDATE OF deleted ON tasks WHEN
NEW.deleted <> 0`: the task's `task_tags` rows are deleted.

**tags_prune_task**, **tags_prune_note** — `AFTER DELETE ON task_tags` /
`note_tags`: the tag is deleted when neither table names it any more
(fires for an untag, the tombstone trigger above, and a purged task's or
deleted note's cascade).

**note_task_action_tag** — `AFTER INSERT ON note_task`, for a live task:
tags it `Action Items` (emoji `❗` when the tag is new).

**task_tags_revive** — `AFTER UPDATE OF deleted ON tasks`, a task revived
with no tag (only Notes revives: an undo brings an item's line back, and
its subtasks with it): tags it `Action Items` the same way.

**tasks_recur_tag_ins**, **tasks_recur_tag_on** — `AFTER INSERT ON tasks`
/ `AFTER UPDATE OF recur_interval ON tasks` for a live task whose
`recur_interval` is nonzero: tags it `Recurring` (emoji `🔄` when the tag
is new).  **tasks_recur_tag_off** — `AFTER UPDATE OF recur_interval ON
tasks` when it goes from nonzero to 0: the `Recurring` link row is deleted
(and `tags_prune_task` drops the tag when nothing else carries it).
**tasks_recur_tag_revive** — `AFTER UPDATE OF deleted ON tasks`, a
recurring task revived: tagged `Recurring` again.

**change_rev_*** — the 33 revision triggers above.

## Indexes

`idx_tasks_parent(parent_id) WHERE parent_id IS NOT NULL`,
`idx_tasks_due(due)`, `idx_tasks_scheduled(scheduled_start)`,
`idx_notes_live(updated_at) WHERE trashed
= 0`, `idx_note_tags_tag(tag_id, note_id)`,
`idx_task_tags_tag(tag_id, task_id)`, `idx_note_task_note(note_id)`,
`idx_task_completion_task(task_id)`,
`idx_browser_bookmark_folder(folder, position)`,
`idx_browser_history_last(last_visit)`, plus
the automatic ones for UNIQUE/PK constraints.

## Ownership — who writes what

| data | written by |
|---|---|
| notes, note_tags, note_file, action_uid_seq | Notes (and `notes_lib.py`) |
| attachments, sync_state, cal_task, task_tags, task_completion | Tasks |
| tags | both (a tag's emoji from either; each app its own favorite flag) |
| tasks: `title` ↔ line text, `status = 2` ↔ struck, `due` ↔ `due <date>` | SHARED, two-way |
| tasks: everything else (notes, priority, due_time, recurrence, tags after creation, parent_id, subtasks, attachments, scheduling) | Tasks only — Notes never writes them |
| note_task (incl. seen_*) | Notes (and `notes_lib.py`); Tasks never |
| browser_bookmark, browser_history, browser_site, browser_address, browser_card | Browser |
| shared_settings | every app (the backup policy; Browser's own `browser_*` keys) |

New items get the tag `Action Items` (by the schema); tags given in Tasks
stick (Notes never writes a task's tags after creation).  Tasks' In
Progress (1) is "not done" to Notes.

## Invariants

What `shared_db_check` / `dbcheck.py` verify, and what every writer keeps:

1. Both stamps; WAL mode; `integrity_check` ok; `foreign_key_check` empty.
2. Every `note_task.task_id` names a task; every `note_task.note_id` names
   a note.
3. `action_uid_seq` has its row and `next` > every uid in `note_task` and
   in every blob.
4. Every `tasks.parent_id` names a task that is itself top level; every
   tag is carried by a note or a task.
5. Every uid in a blob (on a real action line) has a `note_task` row with
   that note_id; no uid in two notes; every LIVE linked task that Notes
   knows as live (`seen_deleted = 0`) has its line — not checked for a
   note whose content cannot be read (its `blob` error comes first); a
   live task with `seen_deleted = 1` was restored outside Notes after
   Notes removed its line, and is left alone.
6. `notes.title` and `notes.body_text` agree with the content.
7. After a save, each linked line equals its seen_* (title, done, due).
8. All three `change_rev` rows exist.

**No lost updates.**  Each side writes only what changed on ITS side:
Tasks writes only the columns the user changed; Notes pushes a field only
when the line's value differs from seen_*, then sets seen_* to it.  When a
task differs from seen_* (changed by Tasks or by SQL), Notes PULLS: it
re-renders the line, sets seen_* to the task's values, and saves — on its
next data_version poll (≈1 s), at launch, or via `notes_lib.py sync`.
"Differs" is exactly the needs-a-pull predicate above.  A value the line
cannot show (a title that is blank, holds a line break, a NUL or bytes
that are not UTF-8, or ends in `due <date>`) leaves the line as it is and
the save writes the line's value back to the task.  Notes saves the note
only when the pull or the edit changed something.

**Delete semantics.**  `tasks.deleted = 1` with `seen_deleted = 0` = deleted
outside Notes → Notes drops the `!` (the line stays as text), deletes the
`note_task` row and the uid.  Notes removing a line tombstones the task
WITH ITS SUBTASKS (`UPDATE tasks SET deleted = 1, updated_at = :now WHERE
(id = :task OR parent_id = :task) AND deleted = 0`) and sets
`seen_deleted = 1`; the line coming back (undo) revives the task and the
subtasks tombstoned in that same operation (`parent_id = :task AND
deleted = 1 AND updated_at =` the parent's tombstone stamp), and clears
`seen_deleted`.  Anyone else tombstoning a Notes-born task does the same
subtask rule.  Tasks never purges a task with a
`note_task` row.  Nothing ever hard-deletes a note or task row a tombstone
or the Trash should handle.

## The migration from 100

Version 100 kept notes in a tree of folders and tasks in lists (in list
groups), with Notes' `#word` tags in a table of their own.  The first
read-write open by an app (or `shared_db_open`) takes it to 201 (the
steps below, then "The migration from 200"):

1. A verified backup into the backup folder — no backup, no migration.
2. Foreign keys off, then ONE `BEGIN IMMEDIATE` transaction.
3. Tags, merged by case-insensitive name, the earliest source winning
   the spelling and emoji: list names, list-group names, every folder on
   a note's path, the `#word` tags, `Action Items`.
4. Links: each note gets every folder on its path as a FIELD tag and
   keeps its `#word` tags as TEXT tags; each live task its list's and
   group's tags, a Notes item `Action Items`, a task left without one
   `Untagged`.
5. A note in a trashed folder (or below one) becomes a trashed note.
6. Each live Notes item in a folder gets the folder's name before its
   title (`Stride - rerun the reports`) unless the title already starts
   with it (Unicode case-folded) and `-` or `:`; Notes rewrites the line
   at its next pull.
7. `tasks` and `notes` are rebuilt without `list_id`, `pinned`,
   `folder_id`, `sort_order` (ids kept); the top-level tasks get one order
   (the lists by name, each list's order kept).
8. `foreign_key_check` and `integrity_check` must pass, else ROLLBACK.

A file at 101 or 102 (unreleased development versions) is refused:
reseed it.

## The migration from 200

Version 200 kept a live task's last tag with the `task_tags_keep_one`
trigger.  201 drops that trigger (a task may carry no tag; Tasks lists
such a task under All Tasks alone) and changes nothing else: the same
verified backup first, then one transaction that drops the trigger and
stamps `user_version` 201.

## The migration from 202

203 adds `note_file` (above) and its index; nothing existing changes.

## The migration from 203

204 adds `gcal_event.attendees` (TEXT, default '': empty until Tasks' next
sync pass) and `gcal_note` with its index; nothing existing changes.

## The migration from 204

205: the apps read the macOS Calendar instead of syncing with Google.  It
drops the Google event cache (`gcal_calendar`, `gcal_event`), `gcal_note`
(its ids were Google's) and the `gcal_account` row of `sync_state`;
renames `gcal_task` to `cal_task`, rows kept (Tasks finds each event again
by its Google id); creates `cal_note`.

## The migration from 205

206: a recurring task is never Done.  It creates `task_completion` with
its index and change_rev triggers and the four `tasks_recur_tag_*`
triggers; drops `tasks.recur_lead` and `tasks.recur_next` (the reset lead
and the next-occurrence stamp of the old roll-forward pass); and tags
every live recurring task `Recurring` (emoji `🔄`).  A recurring task
sitting at status 2 is left as it is: the Tasks app completes that
iteration at its next launch.

## The migration from 206

207: a schedule is a count of days, weeks, months or years and nothing
else.  The minute and hour units are gone (a task on either becomes
daily, `recur_interval` 1), `recur_unit` is renumbered without them (day
0, week 1, month 2, year 3), every recurring task's `due_time` becomes 480
(08:00), and `tasks.recur_start` and `tasks.recur_time` (the schedule's
own start date and time of day) are dropped: the schedule is anchored on
the due date, which is always the next iteration.

## The migration from 207

208: the Browser app's tables `browser_bookmark`, `browser_history` and
`browser_site` are created with their indexes and `change_rev` triggers,
and the `change_rev` row `'browser'` is added.  Nothing else changes.

## The migration from 208

209: Browser's autofill tables `browser_address` and `browser_card` are
created with their `change_rev` triggers (raising `'browser'`).  Nothing
else changes.

## The migration from 209

210: `browser_bookmark` becomes a tree.  The table is rebuilt without its
`folder` column and with `parent_id`; every row keeps its id, and each
distinct folder path (`"Work / Clients"`) becomes a chain of folder rows
(`url = ''`), one per level, shared where paths share a prefix, with the
bookmarks filed under the deepest.  Its index and triggers are recreated.

## The migration from 210

211: `browser_site` gains `camera`, `microphone`, `screen` and `popups`
(INTEGER, default 0 = the default for every site, CHECK 0..3).  Every
existing row keeps its other columns.  Nothing else changes.
