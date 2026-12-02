# BNBF — the note content blob (`notes.content`)

Byte-level specification, written from the Notes app's own code
(`notes/src/bnbf.[ch]`, `document.[ch]`, `serialize.c`, branch `main`).
`scripts/bnbf.py` implements all of it and is tested byte for byte against
that C code (`make test` here).

**Do not hand-write blobs.**  Use `notes_lib.py` (or `bnbf.py`'s
`Document`) for every content change: a blob is only half of a note —
`title`, `body_text`, the `note_task` rows, the tasks and the `note_file`
rows must change in the same transaction (see SCHEMA.md).

Contents: 1 Layout · 2 Records · 3 Lines and paragraph styles ·
4 From records to blocks (loading) · 5 From blocks to records (saving) ·
6 Derived values (title, body_text, tags) · 7 Action lines ·
8 Rewriting an action line · 9 Worked example

## 1. Layout

All integers little-endian.

```
offset 0   4 bytes   magic "BNBF"
offset 4   u32       format version: 9 is written; 8 is still read
offset 8   records…  each starts with a one-byte type
           u8 0x00   END — anything after it is ignored
```

A blob with a bad magic, a version other than 8 or 9, an unknown record
type, a truncated record, or one that runs out without END is MALFORMED:
the app refuses to open the note for editing and never saves over it
(`notes_lib.py` and `dbcheck.py` do the same).  `notes.content` may also
be NULL (an empty note).

**Versions.**  Every note the app has stored is version 9 (Notes moves a
version 8 note once, at the first launch that can write 9, keeping its
modified time).  The one difference is the IMAGE record: version 8 holds
the picture's PNG bytes inline; version 9 names the `note_file` row that
holds them.  Nothing older than 8 is read by any current build.

## 2. Records

| type | name | payload (after the type byte) |
|---|---|---|
| 0x00 | END | — |
| 0x01 | TEXT | `u32 flags`, `u32 n`, `n` bytes of UTF-8 (a "run") |
| 0x02 | IMAGE | version 9: `i64 id` (the picture's `note_file` row; 0 only in a fragment on the pasteboard, never in a stored note), `u32 display_width`.  Version 8: `u32 display_width`, `u32 n`, `n` bytes of PNG |
| 0x03 | TABLE | `u32 tflags` (bit 0 = first row is a header), `u32 rows`, `u32 cols` (each 1..1024), then `rows*cols` cells row-major, each `u32 n` + `n` bytes UTF-8 |
| 0x04 | CHECK | `u8 state` (0 unchecked, nonzero checked) — a task-list checkbox |
| 0x05 | ACTION | `u64 uid` (1..2^63-1) — the `note_task.uid` of the action line that follows |
| 0x06 | FILE | `i64 id` (1..2^63-1: the file's `note_file` row), `u32 n`, `n` bytes UTF-8 (the file's name, no path) — an attached file, an object in its line like an inline image |

Reader limits: a TABLE whose `rows*cols*4` exceeds the remaining bytes is
"truncated TABLE cell"; rows or cols of 0 or above 1024 is "bad TABLE
record"; uid 0 or above 2^63-1 is "bad ACTION record"; a FILE id of 0 or
above 2^63-1 is "bad FILE record"; an IMAGE id above 2^63-1 is "bad IMAGE
record".  Table cells are read up to their first NUL byte.

`display_width` is how wide the user chose to show the picture (0 =
default thumbnail sizing); the row holds the PNG at its original
resolution, never re-encoded.  Every picture's row is named `image.png`
(SCHEMA.md, `note_file`).

### TEXT flags (u32 bitmask)

| bit | value | name | kind |
|---|---|---|---|
| 0 | 0x001 | BOLD | inline |
| 1 | 0x002 | ITALIC | inline |
| 2 | 0x004 | UNDERLINE | inline |
| 3 | 0x008 | STRIKE | inline — on an action line it means DONE |
| 4 | 0x010 | H1 | paragraph |
| 5 | 0x020 | H2 | paragraph |
| 6 | 0x040 | CODEBLOCK | paragraph (one code line) |
| 7 | 0x080 | LIST_BULLET | paragraph |
| 8 | 0x100 | LIST_NUMBER | paragraph |
| 9 | 0x200 | TAG | inline-ish: the characters of a `#tag` token |
| 10 | 0x400 | LIST_CHECK | paragraph (task-list line) |
| 11 | 0x800 | TAGLINE | paragraph: the note's tag line, its FIRST line |

INLINE = bits 0-3, RUN = INLINE + TAG (what may vary within a line),
PARA = bits 4-8, 10 and 11 (at most one per line).  Other bits are dropped
on load.

## 3. Lines and paragraph styles

Nothing marks a paragraph.  A LINE is the text between two `\n` (which
live inside TEXT records, anywhere in one).  The loader also breaks at
`\r\n`, a lone `\r` and U+2029 (the saver writes `\n`).  The paragraph
style is a flag bit carried by EVERY character of its line, including its
terminating `\n`; the FIRST piece of a line decides its style.

| line kind | how it is stored |
|---|---|
| tag line | the FIRST line, every run under TAGLINE: the note's #tags (TAG runs) and spaces, nothing else; empty for an untagged note.  A TAGLINE line anywhere else is a paragraph |
| paragraph | runs with no PARA bit |
| heading 1 / 2 | every run of the line (and its `\n`) under H1 / H2 |
| bullet | text starts with the literal prefix `"• "` (U+2022 + space), all under LIST_BULLET |
| numbered | text starts with `"N. "`, all under LIST_NUMBER; N is the line's position in its run of consecutive numbered lines (1, 2, 3…; a non-numbered line restarts) |
| task | CHECK record, then a TEXT `" "` and the text, all under LIST_CHECK |
| code | each code line its own line under CODEBLOCK; consecutive code lines show as one block |
| image | an IMAGE record alone on its line (otherwise it is an INLINE image inside the text) |
| attached file | a FILE record inside a line (always inline; several in a row sit side by side) |
| table | a TABLE record alone on its line |

The last line has no `\n`.  A blob that ends in `\n` therefore has an
empty last line.  An EMPTY last line that is a heading, code or tag line
is recorded by an empty TEXT record (`n = 0`) under its paragraph flag.

**The tag line.**  A stored note's first line is its tag line: the title
is the line after it.  Typing on it gives tags only; a #tag typed on a
body line is moved onto it by the editor; a tag given from outside
(`notes_lib.py tag`, a drop on a tag) is appended to it.  The app never
splits, joins, re-kinds or removes it.  A note with no content yet, or a
fragment, has none; the loader gives it an empty one
(`on_document_add_tag_line`; `Document.add_tag_line`).

## 4. From records to blocks (loading)

The app's model (`OnDocument`) is a list of BLOCKS, one per line: TAGS
(block 0 only), PARA, H1, H2, BULLET, NUMBER, CHECK, CODE, IMAGE, TABLE.
A text block holds its text WITHOUT the list prefix, checkbox or newline,
plus runs of RUN flags; an inline object is U+FFFC in the text plus the
object — a picture (its row id, its PNG bytes when in memory, its width)
or an attached file (its row id and name).  Each block also keeps
`eol_flags` (the RUN bits its newline carried — fidelity only) and
`action_uid`.

Loading is a state machine (`bnbf.py _Loader`, document.c LOADER): TEXT
records are cut at line breaks; CHECK starts a task line; IMAGE on an
empty line is an image block, otherwise inline; FILE is always inline;
TABLE is a block of its own; ACTION remembers a uid for the line that
follows; a TAGLINE line is a TAGS block when it is the first, a PARA line
otherwise.  Invalid UTF-8 (and NUL) in a TEXT record becomes U+FFFD, byte
by byte (a FILE name is repaired the same way, uncounted).  Shapes the
format allows but the model does not are normalized and COUNTED (bnbf.py
`Document.report`):

| counter | meaning |
|---|---|
| mixed_para | the line's runs disagree on the paragraph bit (first wins), or an image/table line's newline carried one |
| unknown_flags | bits outside PARA+RUN (dropped) |
| bullet_no_prefix / number_renumbered / styled_prefix | list prefix missing, wrong number, or carrying inline flags |
| check_no_space / check_no_tag / check_no_box / split_check | task line without its space / LIST_CHECK / CHECK record; CHECK mid-line splits the line |
| split_table | a TABLE sharing a line splits it |
| image_inline | an image inside a line (informational: round-trips exactly) |
| run_split | two consecutive TEXT records with equal flags (merged on save) |
| cr_newlines | `\r\n`, `\r` or U+2029 line breaks |
| action_dup | an ACTION uid seen before in this blob: dropped (that line gets a new uid on save) |
| action_stray | an ACTION record mid-line, doubled, or on a line that is not a real action line |
| stray_tag_line | a TAGLINE line that is not the first: it becomes a PARA line |
| bad_utf8 | invalid UTF-8 replaced |

A blob the app wrote loads CLEAN and saves back byte-identical.  The
counters say what the loader met, not whether the bytes change:
`image_inline` round-trips exactly, while a clean load can still be
stored differently (e.g. text runs split at other places).  So dbcheck's
warning `blob_normalized` compares BYTES: it is raised only when saving
the loaded document (`to_bnbf()`) would not reproduce the stored blob.  A
version 8 blob always differs (its pictures move into rows).

The model carries no PNG bytes for a picture read from a version 9 blob
until its host fetches them from the row: the app does so when it opens a
note (`on_document_fetch_images`); `notes_lib.py` never does — it never
renders a picture, and the row stays where it is.

## 5. From blocks to records (saving)

The saver writes the header (version 9), then for each block, in order:

1. if the block has a uid AND is a REAL action line (§7): an ACTION record;
2. the block: TAGS → runs under TAGLINE; CHECK → CHECK record, `" "`,
   runs; BULLET → `"• "`, runs; NUMBER → `"N. "` (its position), runs;
   IMAGE → IMAGE record (row id, width); TABLE → TABLE record (tflags
   bit 0, cells); PARA/H1/H2/CODE → runs.  Every text run is written
   under `para_flag | run_flags`; an inline picture is an IMAGE record
   and an attached file a FILE record between the runs around its U+FFFC
   (the U+FFFC itself is not written);
3. between blocks a `"\n"` under `para_flag | eol_flags`; after the last
   block nothing, except an empty last H1/H2/CODE/TAGS line which gets an
   empty TEXT record under its flag;
4. END.

Adjacent text with EQUAL flags is merged into one TEXT record, across
block boundaries too (the maximal-run form).  ACTION, CHECK, IMAGE, FILE
and TABLE records break a run.

**Before the blob**, a save stores every picture not stored yet (a
pasted or dropped one, `notes_lib.py add-image`'s, a version 8 note being
moved): its PNG goes into a new `note_file` row of the note, named
`image.png`, and the IMAGE record names that row — so a stored blob never
names row 0.  **After** it, the save deletes the note's rows that the
content no longer names (the app also keeps rows its undo history could
bring back; `notes_lib.py` has no history).  The same transaction.

## 6. Derived values

These are stored in `notes` and must be rewritten with every content
change (notes_lib does):

- **`notes.title`** — the first block AFTER THE TAG LINE that holds
  anything: an image or table line gives `""`; a text line gives its text
  with a picture's U+FFFC dropped and an attached file's read as its
  name, a bullet with `"• "` in front, a numbered line with `"1. "`; then
  ASCII-whitespace trimmed (space, tab, `\n`, `\f`, `\r`); if empty →
  `"New Note"`; cut to 80 characters.
- **`notes.body_text`** — one line per block joined by `\n`, the tag line
  first: list prefixes rendered (`"• "`, `"N. "`), a picture's U+FFFC
  dropped, a file's U+FFFC its name, an image line empty, a table line its
  cells each followed by one space.  Task lines have no box marker.  This
  is what search reads.  NULL means "not filled yet" (the app fills it
  lazily).
- **#tags** — each span of consecutive TAG-flagged runs, anywhere in the
  note (the tag line holds them; a `#word` left in the body counts too),
  trimmed, leading `#` dropped; distinct, in order.  `note_tags` mirrors
  them.

## 7. Action lines

- An ACTION LINE is a PARA, H1 or H2 block with an ACTION MARK: a `!`
  that begins a word — it may open the line (any indentation before it)
  or stand inside it, where a letter or digit must follow at once (as one
  follows a `#tag`'s `#`), so `great work !!!` and `we shipped ! and went
  home` stay prose and `note: !call Priya` is an item.  List, task, code
  and tag lines never count (their first character is the prefix, or
  they hold tags).  The REST of the line is everything after the mark.
- It is a REAL item when the rest is more than whitespace and a
  `due <date>`: `!`, `!   ` and `! due 2026-01-01` are not items.
- `ord` = position among the note's real action lines (0-based) — this is
  `note_task.ord`.
- **text** = after the `!` and its leading whitespace, up to the due
  suffix, trailing whitespace trimmed.
- **due** = the LAST word-boundary `due` (whitespace or line start before
  it, whitespace after it) whose remainder, trimmed, is exactly a date:
  `YYYY-MM-DD` or `M/D/YY` / `M/D/YYYY` (any year below 100 is 20YY);
  numbers may be signed or space-prefixed as C `sscanf("%d")` allows;
  year 1..9999 and a real calendar day.  Stored as LOCAL MIDNIGHT unix
  seconds, as GLib computes it under `$TZ`: where a daylight-saving change
  skips or repeats midnight, the LATER reading (a skipped midnight at the
  offset before the change; a repeated one's second occurrence), and no
  daylight-saving period that begins in year 2999 or later.  "send due
  diligence due 2026-07-07" → text "send due diligence", due 2026-07-07.
- **done** = every non-whitespace character after the `!` (the due suffix
  included) carries STRIKE.  A line whose due suffix is not struck is OPEN.
- **uid** = the ACTION record before the line; 0 (none) until the first
  save, which allocates one from `action_uid_seq` (and gives a uid
  duplicated by a paste to the second line).

Whitespace here is GLib's (`g_unichar_isspace`: tab, newline, carriage
return, form feed and the Unicode separators — NOT the vertical tab;
`bnbf.unichar_isspace`), and "letter or digit" is `g_unichar_isalnum`.

## 8. Rewriting an action line (what Notes does to sync a task's change)

`bnbf.py Document` has each of these:

- **strike(done)**: set or clear STRIKE on everything after the `!`.
- **due(t)**: delete everything after the item text (old suffix and its
  spacing), then for t ≠ 0 append `" due Y-MM-DD"` (local date; GLib's
  `%Y` does not pad, so year 999 is `999`) with STRIKE iff the item
  text's last character is struck.  Refused for a time outside years
  1..9999.
- **text(s)**: replace the item text span with `s` trimmed, STRIKE as the
  old text's last character; keeps what stands before the `!`, the `!`,
  its spacing and the due suffix.  REFUSED when `s` is empty, holds a line
  break the loader breaks at (`\n`, `\r`, U+2029), a NUL, bytes that are
  not UTF-8, or U+FFFC, the old text holds an inline object, or the new
  line would not read back as `s` (e.g. `s` ends in `due 2026-01-01`, or
  `s` is only `due`).
- **unmark** (task deleted outside Notes): delete the `!` and the
  whitespace after it (repeatedly, while a `!` still follows), put a mark
  in its place — `✅ ` (U+2705) when the task was completed first, `🪦 `
  (U+1FAA6) when it was still open — and forget the uid; the rest of the
  line, its formatting included, stays as plain text.  The mark is
  ordinary text: nothing parses it.

## 9. Worked example

A note tagged #work; two lines, the second a done item with a due date,
uid 7:

```
#work                               (the tag line)
Call notes
! send report due 2026-10-20        (all after "!" struck)
```

```
0000  42 4e 42 46 09 00 00 00 01 00 0a 00 00 05 00 00  BNBF............
0010  00 23 77 6f 72 6b 01 00 08 00 00 01 00 00 00 0a  .#work..........
0020  01 00 00 00 00 0b 00 00 00 43 61 6c 6c 20 6e 6f  .........Call no
0030  74 65 73 0a 05 07 00 00 00 00 00 00 00 01 00 00  tes.............
0040  00 00 01 00 00 00 21 01 08 00 00 00 1b 00 00 00  ......!.........
0050  20 73 65 6e 64 20 72 65 70 6f 72 74 20 64 75 65   send report due
0060  20 32 30 32 36 2d 31 30 2d 32 30 00                2026-10-20.
```

```
header  BNBF, version 9
TEXT    flags 0xa00  "#work"                            (TAGLINE | TAG)
TEXT    flags 0x800  "\n"                               (TAGLINE)
TEXT    flags 0x000  "Call notes\n"
ACTION  uid 7
TEXT    flags 0x000  "!"
TEXT    flags 0x008  " send report due 2026-10-20"     (STRIKE)
END
```

title `Call notes`; body_text `"#work\nCall notes\n! send report due
2026-10-20"`; tags `["work"]`; one item: ord 0, uid 7, text `send report`,
due 2026-10-20, done.

A picture on a line of its own, stored in row 41 and shown 320 px wide,
is the record `02 29 00 00 00 00 00 00 00 40 01 00 00` (type, i64 41,
u32 320); the bytes are `SELECT data FROM note_file WHERE id = 41`.

`python3 scripts/bnbf.py dump FILE` and `bnbf.py doc FILE` print this
view of any blob (`sqlite3 … "SELECT writefile('/tmp/x', content) FROM
notes WHERE id=N"` extracts one from a COPY of the database).
