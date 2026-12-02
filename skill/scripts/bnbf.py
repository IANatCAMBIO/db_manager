#!/usr/bin/env python3
"""
bnbf.py — the BNBF note-content format (notes.content) and the Notes
block document, in Python 3 stdlib only.

Two levels, both byte-compatible with the Notes app's C code
(notes/src/bnbf.c and document.c on the notes main branch):

  RECORDS   read_records() / write_records(): the raw record stream.
            write_records(read_records(blob)) == blob for every blob the
            C reader accepts (version 9, and 8 with its pictures inline).

  DOCUMENT  Document.from_bnbf() / Document.to_bnbf(): the block model the
            app edits.  A blob the app wrote round-trips byte-identical;
            other shapes are normalized exactly as the app normalizes them
            (counted in Document.report).  Derived values (title,
            plain text, action items, #tags) and the action-line rewrites
            the app performs are here too, so notes_lib.py can change a
            note exactly as the app would.

Run as a script for a quick look at a blob:
    bnbf.py dump FILE        records, one per line
    bnbf.py doc FILE         blocks, title and action items
See ../reference/BNBF.md for the byte-level specification.
"""

import datetime
import functools
import os
import struct
import sys
import unicodedata
import zoneinfo

import shared_db

# ---------------------------------------------------------------------------
# Format constants (bnbf.h)
# ---------------------------------------------------------------------------

MAGIC = b"BNBF"
BNBF_VERSION = 9                      # what the writer emits
BNBF_VERSION_INLINE_IMAGES = 8        # the last version with its pictures'
                                      # bytes inline; the reader still takes it

REC_END = 0x00
REC_TEXT = 0x01
REC_IMAGE = 0x02                      # a picture: its note_file row
REC_TABLE = 0x03
REC_CHECK = 0x04
REC_ACTION = 0x05
REC_FILE = 0x06                       # an attached file: its row + name

# The name every picture's note_file row carries (db.h ON_IMAGE_FILE_NAME).
IMAGE_FILE_NAME = "image.png"

# What a '!' line reads once its task was deleted elsewhere (serialize.h):
# completed first -> ON_ACTION_DONE_MARK, still open -> ON_ACTION_DROPPED_MARK.
ACTION_DONE_MARK = "\u2705 "
ACTION_DROPPED_MARK = "\U0001faa6 "

FMT_BOLD = 1 << 0
FMT_ITALIC = 1 << 1
FMT_UNDERLINE = 1 << 2
FMT_STRIKE = 1 << 3
FMT_H1 = 1 << 4
FMT_H2 = 1 << 5
FMT_CODEBLOCK = 1 << 6
FMT_LIST_BULLET = 1 << 7
FMT_LIST_NUMBER = 1 << 8
FMT_TAG = 1 << 9
FMT_LIST_CHECK = 1 << 10
FMT_TAGLINE = 1 << 11                 # the note's tag line, its first (para)

FMT_INLINE_MASK = FMT_BOLD | FMT_ITALIC | FMT_UNDERLINE | FMT_STRIKE
FMT_PARA_MASK = (FMT_H1 | FMT_H2 | FMT_CODEBLOCK | FMT_LIST_BULLET
                 | FMT_LIST_NUMBER | FMT_LIST_CHECK | FMT_TAGLINE)
FMT_RUN_MASK = FMT_INLINE_MASK | FMT_TAG

TABLE_FLAG_HEADER = 1                 # tflags bit 0: first row is a header

BULLET_PREFIX = "• "             # what a bulleted line carries in text
OBJ_CHAR = "￼"                   # stands for an inline object (an
                                      # image or an attached file) in text

TITLE_MAX_CHARS = 80

# Block kinds (document.h OnBlockKind; values are not stored anywhere).
# TAGS is the note's tag line: block 0 only, the title is the block after.
PARA, H1, H2, BULLET, NUMBER, CHECK, CODE, IMAGE, TABLE, TAGS = range(10)
KIND_NAMES = ["para", "h1", "h2", "bullet", "number", "check", "code",
              "image", "table", "tags"]

# Inline object kinds (document.h OnObjectKind).
OBJECT_IMAGE, OBJECT_FILE = range(2)

# GLib's g_ascii_isspace(): space, \t, \n, \f, \r — not \v.
ASCII_SPACE = " \t\n\f\r"

# C isspace() (what sscanf's %d skips): GLib's set plus \v.
C_SPACE = " \t\n\v\f\r"

# Where the model breaks a line (document.c line_break): "\n", "\r" (alone
# or before "\n") and U+2029.  Text holding one cannot be ONE line.
LINE_BREAKS = "\n\r\u2029"


class BnbfError(Exception):
    """A blob the reader refuses, or a document operation refused."""


# ===========================================================================
# Small helpers
# ===========================================================================

def ascii_strip(s):
    """
    ascii_strip — g_strstrip(): remove leading and trailing ASCII
    whitespace (GLib's set, see ASCII_SPACE) and nothing else.

    Inputs:
      s — a string.

    Output:
      the stripped string.
    """
    return s.strip(ASCII_SPACE)


def make_valid(data):
    """
    make_valid — g_utf8_make_valid() over `data`: valid UTF-8 is decoded
    as is; each byte where an invalid sequence (or a NUL) starts becomes
    U+FFFD and decoding resumes at the next byte.

    Inputs:
      data — bytes.

    Output:
      (text, repaired) — the decoded str and whether anything was replaced.
    """
    out = []
    pos = 0
    repaired = False
    while pos < len(data):
        chunk = data[pos:]
        nul = chunk.find(b"\0")
        limit = nul if nul >= 0 else len(chunk)
        try:
            out.append(chunk[:limit].decode("utf-8"))
            if nul < 0:
                break
            bad = limit
        except UnicodeDecodeError as e:
            out.append(chunk[:e.start].decode("utf-8"))
            bad = e.start
        out.append("�")
        repaired = True
        pos += bad + 1
    return "".join(out), repaired


def unichar_isspace(c):
    """
    unichar_isspace — g_unichar_isspace(): a tab, newline, carriage return
    or form feed, or a Unicode space / line / paragraph separator.  NOT
    the vertical tab, unlike str.isspace().

    Inputs:
      c — one character.

    Output:
      bool.
    """
    return c in "\t\n\r\f" or unicodedata.category(c) in ("Zs", "Zl", "Zp")


def unichar_isalnum(c):
    """
    unichar_isalnum — g_unichar_isalnum(): a letter (categories L*) or a
    number (Nd, Nl, No).

    Inputs:
      c — one character.

    Output:
      bool.
    """
    return unicodedata.category(c) in ("Lu", "Ll", "Lt", "Lm", "Lo",
                                       "Nd", "Nl", "No")


def text_bytes(s):
    """
    text_bytes — a model string as the UTF-8 bytes the writer stores.

    Inputs:
      s — str (always valid Unicode scalar values in the model).

    Output:
      bytes.
    """
    return s.encode("utf-8")


# ===========================================================================
# RECORDS
# ===========================================================================

class Record:
    """
    One BNBF record, holding every byte needed to write it back exactly.

    Fields by type:
      TEXT   flags (u32), data (bytes — the run, NOT validated)
      IMAGE  display_width (u32); file_id (the note_file row, 0 = not
             stored yet) in a version 9 blob, else data (the PNG bytes
             inline; None in version 9)
      FILE   file_id (int > 0), name (bytes — the file's name, NOT
             validated)
      TABLE  tflags (u32), rows, cols, cells (list of rows*cols bytes,
             row-major)
      CHECK  state (the raw byte; nonzero = checked)
      ACTION uid (int > 0)
      END    nothing (the end marker)
    """

    def __init__(self, rtype, **fields):
        """
        Record — build a record of `rtype` (REC_*) with its fields.

        Inputs:
          rtype  — record type byte.
          fields — the fields listed in the class comment.

        Output:
          the record.
        """
        self.type = rtype
        self.flags = fields.get("flags", 0)
        self.data = fields.get("data", b"")
        self.display_width = fields.get("display_width", 0)
        self.file_id = fields.get("file_id", 0)
        self.name = fields.get("name", b"")
        self.tflags = fields.get("tflags", 0)
        self.rows = fields.get("rows", 0)
        self.cols = fields.get("cols", 0)
        self.cells = fields.get("cells", [])
        self.state = fields.get("state", 0)
        self.uid = fields.get("uid", 0)

    def describe(self):
        """
        describe — one human-readable line for `bnbf.py dump`.

        Inputs:
          none.

        Output:
          str.
        """
        if self.type == REC_TEXT:
            return "TEXT  flags=0x%03x %r" % (self.flags,
                                              make_valid(self.data)[0])
        if self.type == REC_IMAGE:
            if self.data is None:
                return "IMAGE width=%d row=%d" % (self.display_width,
                                                  self.file_id)
            return "IMAGE width=%d %d bytes inline" % (self.display_width,
                                                       len(self.data))
        if self.type == REC_FILE:
            return "FILE  row=%d %r" % (self.file_id,
                                        make_valid(self.name)[0])
        if self.type == REC_TABLE:
            return "TABLE tflags=%s %dx%d %r" % (
                self.tflags, self.rows, self.cols,
                [make_valid(c)[0] for c in self.cells])
        if self.type == REC_CHECK:
            return "CHECK %d" % self.state
        if self.type == REC_ACTION:
            return "ACTION uid=%d" % self.uid
        return "END"


class RecordStream:
    """
    What read_records() found: the header version, the records in order
    (the END record included when present), the reader's error (None when
    it stopped cleanly) and any bytes after the END record.
    """

    def __init__(self, version, records, error, trailing, header_ok=True):
        """
        RecordStream — bundle the reader's results.

        Inputs:
          version   — format version from the header (0 when unreadable):
                      BNBF_VERSION or BNBF_VERSION_INLINE_IMAGES.
          records   — list of Record.
          error     — the C reader's message, or None.
          trailing  — bytes after END (b"" normally).
          header_ok — False when the magic or version was refused (no
                      record was read at all).

        Output:
          the stream.
        """
        self.header_ok = header_ok
        self.version = version
        self.records = records
        self.error = error
        self.trailing = trailing

    @property
    def saw_end(self):
        """
        saw_end — did the walk reach an END record?

        Output:
          bool.
        """
        return bool(self.records) and self.records[-1].type == REC_END


def read_records(blob):
    """
    read_records — walk a blob exactly as on_bnbf_open / on_bnbf_next do:
    the same header checks, the same per-record framing and truncation
    rules, stopping at END, at the end of the data, or at the first
    malformed record.

    Inputs:
      blob — bytes (the notes.content value).

    Output:
      RecordStream.  stream.error is None for a well-formed blob; a blob
      that simply runs out without END has error None and saw_end False
      (the document loader reports that as "missing end marker").
    """
    n = len(blob)
    if n < 8 or blob[:4] != MAGIC:
        return RecordStream(0, [], "bad or missing BNBF header", b"", False)
    version = struct.unpack_from("<I", blob, 4)[0]
    if version not in (BNBF_VERSION, BNBF_VERSION_INLINE_IMAGES):
        return RecordStream(version, [], "unsupported BNBF version", b"",
                            False)

    pos = 8
    records = []

    def u32():
        """
        u32 — the next little-endian u32 of the blob, advancing pos.

        Inputs:
          none (reads blob at the enclosing pos).

        Output:
          int, or None when fewer than 4 bytes remain (pos unchanged).
        """
        nonlocal pos
        if pos + 4 > n:
            return None
        v = struct.unpack_from("<I", blob, pos)[0]
        pos += 4
        return v

    def u64():
        """
        u64 — the next little-endian u64 of the blob, advancing pos.

        Inputs:
          none (reads blob at the enclosing pos).

        Output:
          int, or None when fewer than 8 bytes remain (pos unchanged).
        """
        nonlocal pos
        if pos + 8 > n:
            return None
        v = struct.unpack_from("<Q", blob, pos)[0]
        pos += 8
        return v

    while pos < n:
        rtype = blob[pos]
        pos += 1
        if rtype == REC_END:
            records.append(Record(REC_END))
            return RecordStream(version, records, None, blob[pos:])
        if rtype == REC_TEXT:
            flags = u32()
            length = u32() if flags is not None else None
            if length is None or pos + length > n:
                return RecordStream(version, records,
                                    "truncated TEXT record", b"")
            records.append(Record(REC_TEXT, flags=flags,
                                  data=blob[pos:pos + length]))
            pos += length
        elif rtype == REC_IMAGE and version == BNBF_VERSION_INLINE_IMAGES:
            width = u32()
            length = u32() if width is not None else None
            if length is None or pos + length > n:
                return RecordStream(version, records,
                                    "truncated IMAGE record", b"")
            records.append(Record(REC_IMAGE, display_width=width,
                                  data=blob[pos:pos + length]))
            pos += length
        elif rtype == REC_IMAGE:
            file_id = u64()
            width = u32() if file_id is not None else None
            if width is None:
                return RecordStream(version, records,
                                    "truncated IMAGE record", b"")
            if file_id > 0x7FFFFFFFFFFFFFFF:
                return RecordStream(version, records, "bad IMAGE record",
                                    b"")
            records.append(Record(REC_IMAGE, display_width=width,
                                  file_id=file_id, data=None))
        elif rtype == REC_FILE:
            file_id = u64()
            length = u32() if file_id is not None else None
            if length is None or pos + length > n:
                return RecordStream(version, records,
                                    "truncated FILE record", b"")
            if file_id == 0 or file_id > 0x7FFFFFFFFFFFFFFF:
                return RecordStream(version, records, "bad FILE record", b"")
            records.append(Record(REC_FILE, file_id=file_id,
                                  name=blob[pos:pos + length]))
            pos += length
        elif rtype == REC_CHECK:
            if pos >= n:
                return RecordStream(version, records,
                                    "truncated CHECK record", b"")
            records.append(Record(REC_CHECK, state=blob[pos]))
            pos += 1
        elif rtype == REC_ACTION:
            uid = u64()
            if uid is None:
                return RecordStream(version, records,
                                    "truncated ACTION record", b"")
            if uid == 0 or uid > 0x7FFFFFFFFFFFFFFF:
                return RecordStream(version, records,
                                    "bad ACTION record", b"")
            records.append(Record(REC_ACTION, uid=uid))
        elif rtype == REC_TABLE:
            tflags = u32()
            if tflags is None:
                return RecordStream(version, records,
                                    "truncated TABLE record", b"")
            rows = u32()
            cols = u32() if rows is not None else None
            if (cols is None or rows == 0 or cols == 0
                    or rows > 1024 or cols > 1024):
                return RecordStream(version, records,
                                    "bad TABLE record", b"")
            if rows * cols * 4 > n - pos:
                return RecordStream(version, records,
                                    "truncated TABLE cell", b"")
            cells = []
            for _ in range(rows * cols):
                length = u32()
                if length is None or pos + length > n:
                    return RecordStream(version, records,
                                        "truncated TABLE cell", b"")
                cells.append(blob[pos:pos + length])
                pos += length
            records.append(Record(REC_TABLE, tflags=tflags, rows=rows,
                                  cols=cols, cells=cells))
        else:
            return RecordStream(version, records, "unknown record type", b"")
    return RecordStream(version, records, None, b"")


def write_records(stream):
    """
    write_records — the exact inverse of read_records for a stream it
    accepted: header, every record in its version's framing, trailing
    bytes.

    Inputs:
      stream — RecordStream (version 8 or 9, error None).

    Output:
      bytes.

    Raises BnbfError for a stream the reader refused.
    """
    if stream.error is not None:
        raise BnbfError("cannot re-encode a refused blob: " + stream.error)
    out = bytearray(MAGIC)
    out += struct.pack("<I", stream.version)
    for rec in stream.records:
        out.append(rec.type)
        if rec.type == REC_TEXT:
            out += struct.pack("<II", rec.flags, len(rec.data)) + rec.data
        elif rec.type == REC_IMAGE and \
                stream.version == BNBF_VERSION_INLINE_IMAGES:
            out += struct.pack("<II", rec.display_width, len(rec.data))
            out += rec.data
        elif rec.type == REC_IMAGE:
            out += struct.pack("<QI", rec.file_id, rec.display_width)
        elif rec.type == REC_FILE:
            out += struct.pack("<QI", rec.file_id, len(rec.name)) + rec.name
        elif rec.type == REC_TABLE:
            out += struct.pack("<III", rec.tflags, rec.rows, rec.cols)
            for cell in rec.cells:
                out += struct.pack("<I", len(cell)) + cell
        elif rec.type == REC_CHECK:
            out.append(rec.state)
        elif rec.type == REC_ACTION:
            out += struct.pack("<Q", rec.uid)
    out += stream.trailing
    return bytes(out)


class Writer:
    """
    The record writer (on_bnbf_writer_*): the current version's header,
    records appended in order, END on finish.
    """

    def __init__(self):
        """
        Writer — a fresh blob with its header written.

        Output:
          the writer.
        """
        self.out = bytearray(MAGIC + struct.pack("<I", BNBF_VERSION))

    def text(self, flags, data):
        """
        text — a TEXT record (an empty one IS written).

        Inputs:
          flags — u32 FMT_* bits.
          data  — bytes of the run.

        Output:
          none.
        """
        self.out += struct.pack("<BII", REC_TEXT, flags, len(data)) + data

    def image(self, file_id, display_width):
        """
        image — an IMAGE record: the note_file row holding the picture
        (0 for one not stored yet) and its display width.

        Inputs:
          file_id       — the row's id, or 0.
          display_width — u32 (0 = default sizing).

        Output:
          none.
        """
        self.out += struct.pack("<BQI", REC_IMAGE, file_id, display_width)

    def file(self, file_id, name):
        """
        file — a FILE record: the note_file row holding the attached file
        and the file's name.

        Inputs:
          file_id — the row's id (> 0).
          name    — the name, UTF-8 bytes.

        Output:
          none.
        """
        self.out += struct.pack("<BQI", REC_FILE, file_id, len(name)) + name

    def check(self, checked):
        """
        check — a CHECK record.

        Inputs:
          checked — bool.

        Output:
          none.
        """
        self.out += bytes([REC_CHECK, 1 if checked else 0])

    def action(self, uid):
        """
        action — an ACTION record naming the line that follows.

        Inputs:
          uid — positive int (the note_task.uid).

        Output:
          none.
        """
        self.out += struct.pack("<BQ", REC_ACTION, uid)

    def table(self, header, rows, cols, cells):
        """
        table — a TABLE record.

        Inputs:
          header — bool, first row is a header row.
          rows, cols — dimensions.
          cells  — rows*cols bytes values, row-major.

        Output:
          none.
        """
        self.out += struct.pack("<BIII", REC_TABLE,
                                TABLE_FLAG_HEADER if header else 0,
                                rows, cols)
        for cell in cells:
            self.out += struct.pack("<I", len(cell)) + cell

    def finish(self):
        """
        finish — append END and return the blob.

        Output:
          bytes.
        """
        self.out.append(REC_END)
        return bytes(self.out)


# ===========================================================================
# LINE PARSERS (bnbf.c)
# ===========================================================================

def list_prefix_chars(head):
    """
    list_prefix_chars — on_list_prefix_chars(): length in characters of a
    literal list prefix at the start of `head` ("• " or "12. "), else 0.

    Inputs:
      head — str, the start of a line.

    Output:
      int.
    """
    if head.startswith(BULLET_PREFIX):
        return 2
    d = 0
    while d < len(head) and "0" <= head[d] <= "9":
        d += 1
    if d > 0 and head[d:d + 2] == ". ":
        return d + 2
    return 0


def _scan_int(s, i):
    """
    _scan_int — sscanf's %d at index i: skip C whitespace, an optional
    sign, then at least one decimal digit.

    Inputs:
      s — str.
      i — start index.

    Output:
      (value, next_index), or (None, i) when no number is there.
    """
    j = i
    while j < len(s) and s[j] in C_SPACE:
        j += 1
    k = j
    if k < len(s) and s[k] in "+-":
        k += 1
    start = k
    while k < len(s) and "0" <= s[k] <= "9":
        k += 1
    if k == start:
        return None, i
    return int(s[j:k]), k


def _scan_date(s, sep, order):
    """
    _scan_date — sscanf(s, "%d<sep>%d<sep>%d%c", ...) == 3: three integers
    separated by `sep` and NOTHING after the third.

    Inputs:
      s     — str.
      sep   — "-" or "/".
      order — "ymd" or "mdy": which value each %d fills.

    Output:
      (y, m, d), or None when the pattern does not match exactly.
    """
    vals = []
    i = 0
    for n in range(3):
        v, i = _scan_int(s, i)
        if v is None:
            return None
        vals.append(v)
        if n < 2:
            if i >= len(s) or s[i] != sep:
                return None
            i += 1
    if i != len(s):
        return None
    got = dict(zip(order, vals))
    return got["y"], got["m"], got["d"]


@functools.lru_cache(maxsize=8)
def _zone(tz):
    """
    _zone — the time zone GLib's g_time_zone_new_local() takes for a $TZ
    value: the named zone (or a zoneinfo file for an absolute path, a
    leading ':' ignored); unset or empty → /etc/localtime; a name that is
    no zone → UTC.

    Inputs:
      tz — the $TZ value, or None.

    Output:
      tzinfo.
    """
    name = (tz or "").lstrip(":")
    try:
        if not name:
            with open("/etc/localtime", "rb") as f:
                return zoneinfo.ZoneInfo.from_file(f)
        if name.startswith("/"):
            with open(name, "rb") as f:
                return zoneinfo.ZoneInfo.from_file(f)
        return zoneinfo.ZoneInfo(name)
    except (OSError, ValueError, zoneinfo.ZoneInfoNotFoundError):
        return datetime.timezone.utc


def local_zone():
    """
    local_zone — the local time zone the app uses, for the current $TZ.

    Output:
      tzinfo.
    """
    return _zone(os.environ.get("TZ"))


# GLib (gtimezone.c MAX_TZYEAR) expands a zone's daylight-saving rules
# only for periods that begin before this year; later it keeps standard
# time.
GLIB_MAX_TZYEAR = 2999

EPOCH = datetime.datetime(1970, 1, 1)


def _glib_offset(local):
    """
    _glib_offset — the UTC offset GLib uses where Python's zone says
    `local`: Python's, except that a daylight-saving period beginning in
    GLIB_MAX_TZYEAR or later is not applied (standard time instead).

    Inputs:
      local — an aware datetime in the local zone.

    Output:
      datetime.timedelta.
    """
    offset = local.utcoffset()
    if not local.dst() or local.year < GLIB_MAX_TZYEAR:
        return offset
    if local.year == GLIB_MAX_TZYEAR:
        # Kept only while the period that began the year before lasts.
        day = local.replace(month=1, day=1, hour=0, minute=0, second=0)
        while day.date() <= local.date() and day.dst():
            day += datetime.timedelta(days=1)
        if day.date() > local.date():
            return offset
    return offset - local.dst()


def local_midnight(y, m, d):
    """
    local_midnight — g_date_time_new_local(y, m, d, 0, 0, 0) as a UNIX
    time: local midnight of that day, for any year 1..9999.  When a
    daylight-saving change makes midnight ambiguous (an overlap) or skips
    it (a gap), GLib takes the LATER of the two readings: an overlap's
    second midnight (fold 1), a gap's midnight at the offset before the
    change (fold 0, i.e. the first instant of the day).  Offsets as
    _glib_offset.  Measured against the C code (test_bnbf.LocalTime).

    Inputs:
      y, m, d — a valid date.

    Output:
      int seconds.
    """
    zone = local_zone()
    naive = datetime.datetime(y, m, d)
    return max(int(((naive - EPOCH) - _glib_offset(
        naive.replace(fold=f, tzinfo=zone))).total_seconds())
        for f in (0, 1))


def parse_due_date(s):
    """
    parse_due_date — bnbf.c parse_due_date(): ISO "YYYY-MM-DD" or
    "M/D/YY" / "M/D/YYYY" (a year below 100 means 2000+), a real calendar
    date with year 1..9999.

    Inputs:
      s — the date text (already ASCII-stripped).

    Output:
      local-midnight UNIX time, or None.
    """
    ymd = _scan_date(s, "-", "ymd") or _scan_date(s, "/", "mdy")
    if ymd is None:
        return None
    y, m, d = ymd
    if y < 100:
        y += 2000
    if not (1 <= y <= 9999 and 1 <= m <= 12):
        return None
    days = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0))
            else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    if not 1 <= d <= days:
        return None
    return local_midnight(y, m, d)


def split_due(rest):
    """
    split_due — on_action_split_due(): the LAST word-boundary "due" in
    `rest` whose remainder parses as a date.

    Inputs:
      rest — the text after an action line's '!'.

    Output:
      (due_start, due) — the index of the "due" word and the
      local-midnight time — or None when there is no due date.
    """
    limit = len(rest)
    while limit > 0:
        p = rest.rfind("due", 0, limit)
        if p < 0:
            return None
        before_ok = p == 0 or rest[p - 1] in ASCII_SPACE
        after_ok = p + 3 < len(rest) and rest[p + 3] in ASCII_SPACE
        if before_ok and after_ok:
            due = parse_due_date(ascii_strip(rest[p + 3:]))
            if due is not None:
                return p, due
        limit = p
    return None


def local_date(t):
    """
    local_date — the local calendar day of a UNIX time, as
    g_date_time_new_from_unix_local() sees it (offsets as _glib_offset).

    Inputs:
      t — UNIX time.

    Output:
      datetime.date, or None when the day is outside years 1..9999.
    """
    utc = datetime.timezone.utc
    since = datetime.timedelta(seconds=t)
    try:
        try:
            local = (EPOCH.replace(tzinfo=utc) + since).astimezone(
                local_zone())
        except OverflowError:
            # The first or last day: the UTC instant is outside years
            # 1..9999; no offset changes within two days of it.
            near = datetime.timedelta(days=2 if t < 0 else -2)
            local = (EPOCH.replace(tzinfo=utc) + (since + near)).astimezone(
                local_zone())
        return (EPOCH + (since + _glib_offset(local))).date()
    except (OverflowError, ValueError):
        return None


def format_due(due):
    """
    format_due — the suffix the app appends for a due date:
    g_date_time_format(" due %Y-%m-%d") in local time (GLib's %Y does not
    pad: year 999 is "999").

    Inputs:
      due — UNIX time.

    Output:
      str, or None when the time is not representable (year 1..9999).
    """
    day = local_date(due)
    if day is None:
        return None
    return " due %d-%02d-%02d" % (day.year, day.month, day.day)


def action_text_refused(text):
    """
    action_text_refused — would on_document_action_text() refuse `text`
    outright?  Empty; a line break (LINE_BREAKS); U+FFFC; or what valid
    UTF-8 without NUL cannot hold — a NUL, or a lone surrogate (bytes
    that were not UTF-8, decoded with surrogateescape).

    Inputs:
      text — str.

    Output:
      bool.
    """
    return (not text or OBJ_CHAR in text or "\0" in text
            or any(c in LINE_BREAKS or "\ud800" <= c <= "\udfff"
                   for c in text))


def action_mark(chars):
    """
    action_mark — on_block_action_mark() over a line's text: the index of
    the '!' that makes the line an action item, or -1.  The '!' must start
    a word; on its own (indentation aside) anything may follow, inside the
    line a letter or digit must follow at once — so "great work !!!" and
    "we shipped ! and went home" stay prose.  The block's kind (PARA, H1,
    H2 only) is the caller's test.

    Inputs:
      chars — the line's text.

    Output:
      int index, or -1.
    """
    word = True
    indent = True
    for i, c in enumerate(chars):
        if c == "!" and word:
            rest = chars[i + 1:]
            if indent or (rest and unichar_isalnum(rest[0])):
                return i
        word = unichar_isspace(c)
        indent = indent and word
    return -1


def action_rest_real(rest):
    """
    action_rest_real — does an action line's rest-of-line hold a REAL item
    (more than whitespace and a "due <date>")?

    Inputs:
      rest — text after the '!'.

    Output:
      bool.
    """
    split = split_due(rest)
    if split is not None:
        rest = rest[:split[0]]
    return ascii_strip(rest) != ""


# ===========================================================================
# DOCUMENT MODEL
# ===========================================================================

class InlineObject:
    """
    An object inside a line of text (OnInlineObject): the U+FFFC at
    `offset` stands for it — a picture (OBJECT_IMAGE) or an attached file
    (OBJECT_FILE).  Both are note_file rows of the note (`file_id`); a
    picture carries its PNG bytes too when they are in memory.
    """

    def __init__(self, kind, offset, png=None, file_id=0, display_width=0,
                 name=None):
        """
        InlineObject — one inline object.

        Inputs:
          kind          — OBJECT_IMAGE or OBJECT_FILE.
          offset        — character offset of its U+FFFC in the text.
          png           — IMAGE: the PNG bytes, verbatim; None when they are
                          not in memory (a document read from a blob: the
                          row has them).
          file_id       — the note_file row: IMAGE 0 until a save stores it;
                          FILE always > 0.
          display_width — IMAGE: u32, 0 = default sizing.
          name          — FILE: the file's name (no path, never empty).

        Output:
          the object.
        """
        self.kind = kind
        self.offset = offset
        self.png = png
        self.file_id = file_id
        self.display_width = display_width
        self.name = name


class Text:
    """
    The text of a text block or table cell (OnText): characters, the runs
    of inline flags that tile them (adjacent equal flags merged, no empty
    run) and inline objects (pictures, attached files).  Offsets are
    CHARACTER offsets; the C model's byte offsets map one to one because
    the text is always valid UTF-8.
    """

    def __init__(self):
        """
        Text — empty text.

        Output:
          the text.
        """
        self.chars = ""
        self.runs = []                # [length, flags] lists
        self.objects = []             # InlineObject, ascending offset

    def _normalize(self):
        """
        _normalize — drop empty runs, merge equal neighbours (runs_normalize).

        Output:
          none.
        """
        out = []
        for n, f in self.runs:
            if n == 0:
                continue
            if out and out[-1][1] == f:
                out[-1][0] += n
            else:
                out.append([n, f])
        self.runs = out

    def _split_at(self, pos):
        """
        _split_at — make `pos` a run boundary (runs_split_at).

        Inputs:
          pos — character offset.

        Output:
          index of the run starting at pos (len(runs) at the end).
        """
        at = 0
        for i, run in enumerate(self.runs):
            if at == pos:
                return i
            if pos < at + run[0]:
                tail = [at + run[0] - pos, run[1]]
                run[0] = pos - at
                self.runs.insert(i + 1, tail)
                return i + 1
            at += run[0]
        return len(self.runs)

    def insert(self, off, s, flags):
        """
        insert — on_text_insert(): `s` at `off` under `flags`
        (FMT_RUN_MASK bits kept); later inline objects shift.

        Inputs:
          off   — character offset <= len(chars).
          s     — str to insert.
          flags — run flags.

        Output:
          none.
        """
        if not s:
            return
        i = self._split_at(off)
        self.runs.insert(i, [len(s), flags & FMT_RUN_MASK])
        self._normalize()
        self.chars = self.chars[:off] + s + self.chars[off:]
        for obj in self.objects:
            if obj.offset >= off:
                obj.offset += len(s)

    def append(self, s, flags):
        """
        append — insert at the end.

        Inputs:
          s, flags — as insert.

        Output:
          none.
        """
        self.insert(len(self.chars), s, flags)

    def is_blank(self):
        """
        is_blank — text_is_blank(): nothing but whitespace (or nothing).

        Output:
          bool.
        """
        return all(unichar_isspace(c) for c in self.chars)

    def delete(self, off, n):
        """
        delete — on_text_delete(): remove `n` characters at `off`; inline
        objects inside the span go, later ones shift.

        Inputs:
          off, n — character span.

        Output:
          none.
        """
        if n == 0:
            return
        first = self._split_at(off)
        last = self._split_at(off + n)
        del self.runs[first:last]
        self._normalize()
        self.chars = self.chars[:off] + self.chars[off + n:]
        kept = []
        for obj in self.objects:
            if off <= obj.offset < off + n:
                continue
            if obj.offset >= off + n:
                obj.offset -= n
            kept.append(obj)
        self.objects = kept

    def set_flags(self, off, n, mask, on):
        """
        set_flags — on_text_set_flags(): set or clear `mask` over a span.

        Inputs:
          off, n — character span.
          mask   — FMT_* bits (only FMT_RUN_MASK bits apply).
          on     — True to set, False to clear.

        Output:
          none.
        """
        if n == 0:
            return
        mask &= FMT_RUN_MASK
        first = self._split_at(off)
        last = self._split_at(off + n)
        for run in self.runs[first:last]:
            run[1] = (run[1] | mask) if on else (run[1] & ~mask)
        self._normalize()

    def flags_at(self, off):
        """
        flags_at — on_text_flags_at(): the run flags of the character at
        `off`, or of the last character when off is the length (0 when
        empty).

        Inputs:
          off — character offset.

        Output:
          int flags.
        """
        at = 0
        last = 0
        for n, f in self.runs:
            if off < at + n:
                return f
            at += n
            last = f
        return last

    def _add_object(self, obj):
        """
        _add_object — text_insert_object(): take an object into the list,
        kept sorted by offset.

        Inputs:
          obj — InlineObject whose U+FFFC is already in the text.

        Output:
          none.
        """
        k = 0
        while k < len(self.objects) and self.objects[k].offset < obj.offset:
            k += 1
        self.objects.insert(k, obj)

    def add_image(self, off, png, display_width, file_id=0):
        """
        add_image — on_text_add_image(): an inline picture whose U+FFFC is
        already at off.

        Inputs:
          off, png, display_width, file_id — as InlineObject.

        Output:
          none.
        """
        self._add_object(InlineObject(OBJECT_IMAGE, off, png=png,
                                      file_id=file_id,
                                      display_width=display_width))

    def add_file(self, off, file_id, name):
        """
        add_file — on_text_add_file(): an attached file whose U+FFFC is
        already at off.

        Inputs:
          off, file_id, name — as InlineObject.

        Output:
          none.
        """
        self._add_object(InlineObject(OBJECT_FILE, off, file_id=file_id,
                                      name=name))

    def walk(self):
        """
        walk — on_text_walk(): the text in order as the writers see it.

        Output:
          list of ("text", str, flags), ("image", InlineObject) and
          ("file", InlineObject) items; a text stretch may be empty;
          U+FFFC placeholders are in none of them.
        """
        items = []
        at = 0
        k = 0
        for n, f in self.runs:
            cur, end = at, at + n
            while k < len(self.objects) and self.objects[k].offset < end:
                obj = self.objects[k]
                items.append(("text", self.chars[cur:obj.offset], f))
                items.append(("image" if obj.kind == OBJECT_IMAGE else "file",
                              obj))
                cur = obj.offset + 1
                k += 1
            items.append(("text", self.chars[cur:end], f))
            at = end
        return items

    def plain(self):
        """
        plain — the characters as a plain line (append_text_line): the
        U+FFFC of a picture dropped, that of an attached file read as the
        file's name.

        Output:
          str.
        """
        return "".join(i[1] if i[0] == "text"
                       else i[1].name if i[0] == "file" else ""
                       for i in self.walk())


class Block:
    """
    One block (OnBlock): kind, text (text kinds), checked (CHECK),
    eol_flags (the inline flags its newline carries), png/file_id/
    display_width (IMAGE: the PNG bytes when in memory, the note_file row
    holding them — 0 until a save stores it — and the width), rows/cols/
    header/cells (TABLE) and action_uid (the note_task.uid of an action
    line; 0 = none).
    """

    def __init__(self, kind):
        """
        Block — an empty block of `kind` (a text kind gets empty text; a
        table gets 1x1 empty cells).

        Inputs:
          kind — PARA … TABLE.

        Output:
          the block.
        """
        self.kind = kind
        self.text = Text() if kind not in (IMAGE, TABLE) else None
        self.checked = False
        self.eol_flags = 0
        self.png = None
        self.file_id = 0
        self.display_width = 0
        self.rows = 1 if kind == TABLE else 0
        self.cols = 1 if kind == TABLE else 0
        self.header = False
        self.cells = [Text()] if kind == TABLE else None
        self.action_uid = 0

    @staticmethod
    def image(png, display_width=0, file_id=0):
        """
        image — an IMAGE block.

        Inputs:
          png           — the PNG bytes, verbatim; None when they are not
                          in memory (the row has them).
          display_width — 0 = default sizing.
          file_id       — the note_file row, 0 = not stored yet.

        Output:
          Block.
        """
        b = Block(IMAGE)
        b.png = png
        b.file_id = file_id
        b.display_width = display_width
        return b

    @staticmethod
    def table(rows, cols):
        """
        table — a rows x cols TABLE block of empty cells (min 1x1).

        Inputs:
          rows, cols — dimensions.

        Output:
          Block.
        """
        b = Block(TABLE)
        b.rows = max(1, rows)
        b.cols = max(1, cols)
        b.cells = [Text() for _ in range(b.rows * b.cols)]
        return b

    def is_text(self):
        """
        is_text — on_block_kind_is_text().

        Output:
          bool.
        """
        return self.kind not in (IMAGE, TABLE)

    def action_mark(self):
        """
        action_mark — on_block_action_mark(): the index of the '!' that
        makes this line an action item, or -1.  Only PARA, H1 and H2 lines
        can be one (a list, task or code line's first character is its
        prefix; the tag line holds tags).

        Output:
          int index, or -1.
        """
        if self.kind not in (PARA, H1, H2) or self.text is None:
            return -1
        return action_mark(self.text.chars)

    def is_action(self):
        """
        is_action — on_block_is_action(): the line carries an action mark.

        Output:
          bool.
        """
        return self.action_mark() >= 0

    def is_real_action(self):
        """
        is_real_action — block_is_real_action(): an action line whose rest
        after the '!' is more than whitespace and a "due <date>".  THE test
        for "this line is an item" (and for writing its ACTION record).

        Output:
          bool.
        """
        mark = self.action_mark()
        return mark >= 0 and action_rest_real(self.text.chars[mark + 1:])


def para_flag(kind):
    """
    para_flag — on_block_kind_para_flag(): the paragraph bit a kind is
    stored under (0 for PARA, IMAGE and TABLE).

    Inputs:
      kind — block kind.

    Output:
      int.
    """
    return {H1: FMT_H1, H2: FMT_H2, BULLET: FMT_LIST_BULLET,
            NUMBER: FMT_LIST_NUMBER, CHECK: FMT_LIST_CHECK,
            CODE: FMT_CODEBLOCK, TAGS: FMT_TAGLINE}.get(kind, 0)


def block_number(previous, kind):
    """
    block_number — on_block_number(): a NUMBER line's number given the
    previous line's (0 for none); 0 for any other kind.

    Inputs:
      previous — the previous block's number.
      kind     — this block's kind.

    Output:
      int.
    """
    return previous + 1 if kind == NUMBER else 0


# The loader's counters, in OnDocLoadReport's order (the harness prints
# them as an array in this order).
REPORT_KEYS = ["mixed_para", "unknown_flags", "bullet_no_prefix",
               "number_renumbered", "styled_prefix", "check_no_space",
               "check_no_tag", "check_no_box", "split_check", "split_table",
               "image_inline", "run_split", "cr_newlines",
               "action_dup", "action_stray", "stray_tag_line", "bad_utf8"]


def line_break(s, p):
    """
    line_break — the next line break in s[p:]: "\\n", "\\r\\n", a lone
    "\\r" or U+2029.

    Inputs:
      s — str.
      p — start index.

    Output:
      (index, length) of the break, or (len(s), 0) when there is none.
    """
    for q in range(p, len(s)):
        if s[q] in LINE_BREAKS:
            return q, 2 if s[q:q + 2] == "\r\n" else 1
    return len(s), 0


class _Loader:
    """The loader state machine of document.c (on_document_from_bnbf)."""

    def __init__(self, doc):
        """
        _Loader — state for one load.

        Inputs:
          doc — the Document being filled (blocks empty).

        Output:
          the loader.
        """
        self.doc = doc
        self.rep = doc.report
        self.cur = None
        self.line_para = 0
        self.para_seen = False
        self.mixed = False
        self.from_check = False
        self.strip_space = False
        self.number_run = 0
        self.pending_uid = 0
        self.uids = set()

    def para_bit(self, flags):
        """
        para_bit — the single paragraph bit of a record's flags; several
        set at once mark the line mixed and the lowest bit wins (as C).

        Inputs:
          flags — the record's flags.

        Output:
          int: one FMT_PARA_MASK bit, or 0.
        """
        para = flags & FMT_PARA_MASK
        if para & (para - 1):
            self.mixed = True
            para &= -para
        return para

    def note_para(self, para):
        """
        note_para — record one piece's paragraph style: the first piece of a
        line decides the line's style; a later different one marks it mixed.

        Inputs:
          para — the piece's paragraph bit (para_bit).

        Output:
          none.
        """
        if not self.para_seen:
            self.line_para = para
        elif para != self.line_para:
            self.mixed = True
        self.para_seen = True

    def strip_prefix(self, t, n):
        """
        strip_prefix — remove an n-character list prefix ("• ", "1. ") from
        the start of a line's text, counting a styled prefix in the report.

        Inputs:
          t — the line's Text.
          n — prefix length in characters.

        Output:
          none.
        """
        at = 0
        for length, flags in t.runs:
            if at >= n:
                break
            if flags != 0:
                self.rep["styled_prefix"] += 1
                break
            at += length
        t.delete(0, n)

    def finish_line(self):
        """
        finish_line — close the current line: decide its block kind from
        its paragraph style (check, headings, code, bullet, number with its
        prefix stripped), attach the pending action uid, count every
        irregularity in the report, and append the block to the document.

        Inputs:
          none (loader state).

        Output:
          none.
        """
        b = self.cur if self.cur is not None else Block(PARA)
        rep = self.rep
        if self.strip_space:
            rep["check_no_space"] += 1
            self.strip_space = False
        if self.mixed:
            rep["mixed_para"] += 1
        if b.is_text():
            para = self.line_para
            if self.from_check:
                if para != FMT_LIST_CHECK:
                    rep["check_no_tag"] += 1
                b.kind = CHECK
            elif para == FMT_LIST_CHECK:
                rep["check_no_box"] += 1
                b.kind = CHECK
            elif para == FMT_H1:
                b.kind = H1
            elif para == FMT_H2:
                b.kind = H2
            elif para == FMT_CODEBLOCK:
                b.kind = CODE
            elif para == FMT_TAGLINE:
                if not self.doc.blocks:
                    b.kind = TAGS
                else:
                    rep["stray_tag_line"] += 1    # stays PARA
            elif para == FMT_LIST_BULLET:
                b.kind = BULLET
                if b.text.chars.startswith(BULLET_PREFIX):
                    self.strip_prefix(b.text, len(BULLET_PREFIX))
                else:
                    rep["bullet_no_prefix"] += 1
            elif para == FMT_LIST_NUMBER:
                b.kind = NUMBER
                s = b.text.chars
                chars = list_prefix_chars(s) if "0" <= s[:1] <= "9" \
                    and s else 0
                if chars > 0:
                    value = min(int(s[:chars - 2]), 0x7FFFFFFFFFFFFFFF)
                    if value != self.number_run + 1:
                        rep["number_renumbered"] += 1
                    self.strip_prefix(b.text, chars)
                else:
                    rep["number_renumbered"] += 1
        elif self.line_para != 0:
            rep["mixed_para"] += 1

        b.action_uid = self.pending_uid
        if self.pending_uid != 0 and not b.is_real_action():
            rep["action_stray"] += 1
        self.pending_uid = 0

        self.number_run = block_number(self.number_run, b.kind)
        self.doc.blocks.append(b)
        self.cur = None
        self.line_para = 0
        self.para_seen = False
        self.mixed = False
        self.from_check = False

    def ensure_text(self):
        """
        ensure_text — make the current block a text block: a new PARA when
        there is none, an image promoted to an inline image of a PARA, a table
        finished and followed by a new PARA.

        Inputs:
          none (loader state).

        Output:
          the current text Block.
        """
        if self.cur is None:
            self.cur = Block(PARA)
        elif self.cur.kind == IMAGE:
            img = self.cur
            self.cur = Block(PARA)
            self.cur.text.append(OBJ_CHAR, 0)
            self.cur.text.add_image(0, img.png, img.display_width,
                                    img.file_id)
            self.rep["image_inline"] += 1
        elif self.cur.kind == TABLE:
            self.rep["split_table"] += 1
            self.finish_line()
            self.cur = Block(PARA)
        return self.cur

    def text_piece(self, s, flags):
        """
        text_piece — add one newline-free stretch of a TEXT record to the
        current line (after a check box, its one separating space is dropped).

        Inputs:
          s     — the text (may be empty: nothing happens).
          flags — the record's flags.

        Output:
          none.
        """
        if not s:
            return
        if flags & ~(FMT_PARA_MASK | FMT_RUN_MASK):
            self.rep["unknown_flags"] += 1
        self.note_para(self.para_bit(flags))
        b = self.ensure_text()
        if self.strip_space:
            self.strip_space = False
            if s[0] == " ":
                s = s[1:]
            else:
                self.rep["check_no_space"] += 1
        b.text.append(s, flags & FMT_RUN_MASK)

    def line_end(self, flags):
        """
        line_end — the newline of a TEXT record: its run flags become the
        line's end-of-line flags and the line is finished.

        Inputs:
          flags — the record's flags.

        Output:
          none.
        """
        if flags & ~(FMT_PARA_MASK | FMT_RUN_MASK):
            self.rep["unknown_flags"] += 1
        self.note_para(self.para_bit(flags))
        if self.cur is None:
            self.cur = Block(PARA)
        self.cur.eol_flags = flags & FMT_RUN_MASK
        self.finish_line()

    def image_record(self, rec):
        """
        image_record — an IMAGE record: an image block when it stands on an
        empty line, else an inline image (U+FFFC) in the current text.  A
        version 9 record names the row holding the bytes (png None); a
        version 8 record carries them.

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        if self.strip_space:
            self.strip_space = False
            self.rep["check_no_space"] += 1
        if self.cur is None and not self.from_check:
            self.cur = Block.image(rec.data, rec.display_width, rec.file_id)
        else:
            b = self.ensure_text()
            off = len(b.text.chars)
            b.text.append(OBJ_CHAR, b.text.flags_at(off))
            b.text.add_image(off, rec.data, rec.display_width, rec.file_id)
            self.rep["image_inline"] += 1

    def file_record(self, rec):
        """
        file_record — a FILE record: an object in the line it sits on, like
        an inline image (several in a row sit side by side).  A name that
        is not valid UTF-8 is repaired (uncounted, as in C); an empty one
        becomes "file".

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        if self.strip_space:
            self.strip_space = False
            self.rep["check_no_space"] += 1
        b = self.ensure_text()
        off = len(b.text.chars)
        b.text.append(OBJ_CHAR, b.text.flags_at(off))
        b.text.add_file(off, rec.file_id, make_valid(rec.name)[0] or "file")

    def table_record(self, rec):
        """
        table_record — a TABLE record: always a block of its own (a busy
        line is finished first); cells are decoded as valid UTF-8.

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        if self.strip_space:
            self.strip_space = False
            self.rep["check_no_space"] += 1
        if self.cur is not None or self.from_check:
            self.rep["split_table"] += 1
            self.finish_line()
        b = Block.table(rec.rows, rec.cols)
        b.header = (rec.tflags or 0) & TABLE_FLAG_HEADER != 0
        for i, raw in enumerate(rec.cells):
            text, bad = make_valid(raw.split(b"\0", 1)[0])
            if bad:
                self.rep["bad_utf8"] += 1
            cell = b.cells[i]
            cell.chars = text
            cell.runs = [[len(text), 0]] if text else []
        self.cur = b

    def check_record(self, rec):
        """
        check_record — a CHECK record: starts a task line (finishing a busy
        line first) with the box's state.

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        if self.cur is not None or self.from_check:
            self.rep["split_check"] += 1
            if self.strip_space:
                self.rep["check_no_space"] += 1
            self.strip_space = False
            self.finish_line()
        self.cur = Block(CHECK)
        self.cur.checked = rec.state != 0
        self.from_check = True
        self.strip_space = True

    def action_record(self, rec):
        """
        action_record — an ACTION record: the uid of the line it precedes;
        a uid seen before in this blob is dropped (counted), one that does not
        precede a fresh line is counted as stray.

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        if rec.uid in self.uids:
            self.rep["action_dup"] += 1
            return
        self.uids.add(rec.uid)
        if self.cur is not None or self.from_check or self.pending_uid != 0:
            self.rep["action_stray"] += 1
        self.pending_uid = rec.uid

    def load(self, blob):
        """
        load — the whole walk over a blob's records (C's
        on_document_from_bnbf), dispatching each record to its handler; leaves
        doc.blocks, doc.report and doc.error filled.

        Inputs:
          blob — the stored content (None or empty: an empty document).

        Output:
          none.
        """
        if blob:
            stream = read_records(blob)
            if not stream.header_ok:
                self.doc.error = stream.error
            else:
                prev_text = False
                prev_flags = 0
                for rec in stream.records:
                    if rec.type == REC_END:
                        break
                    flags = rec.flags if rec.type == REC_TEXT else 0
                    if rec.type == REC_TEXT and prev_text and \
                            flags == prev_flags:
                        self.rep["run_split"] += 1
                    prev_text = rec.type == REC_TEXT
                    prev_flags = flags
                    if rec.type == REC_TEXT:
                        self.text_record(rec)
                    elif rec.type == REC_IMAGE:
                        self.image_record(rec)
                    elif rec.type == REC_TABLE:
                        self.table_record(rec)
                    elif rec.type == REC_FILE:
                        self.file_record(rec)
                    elif rec.type == REC_CHECK:
                        self.check_record(rec)
                    elif rec.type == REC_ACTION:
                        self.action_record(rec)
                if stream.error is not None:
                    self.doc.error = stream.error
                elif not stream.saw_end:
                    self.doc.error = "missing end marker"
        self.finish_line()

    def text_record(self, rec):
        """
        text_record — a TEXT record: decoded as valid UTF-8 and cut at every
        line break (\n, \r\n, \r, U+2029) into pieces and line ends.

        Inputs:
          rec — the Record.

        Output:
          none.
        """
        s, bad = make_valid(rec.data)
        if bad:
            self.rep["bad_utf8"] += 1
        if not rec.data and self.cur is None:
            self.note_para(self.para_bit(rec.flags))
            self.cur = Block(PARA)
        p = 0
        while p < len(s):
            q, brk = line_break(s, p)
            self.text_piece(s[p:q], rec.flags)
            if q == len(s):
                break
            if s[q] != "\n":
                self.rep["cr_newlines"] += 1
            self.line_end(rec.flags)
            p = q + brk


class Document:
    """
    A note as blocks (OnDocument).  `blocks` always holds at least one;
    `report` counts what the loader normalized; `error` is the reader's
    message for a malformed blob (the blocks then hold what parsed before
    it, and such a document must never be saved over the note).

    A stored note's block 0 is its TAG LINE (a TAGS block: the note's
    #tags; the title is the block after it).  from_bnbf gives exactly what
    the blob holds, as the C loader does; the host adds the line to a note
    that has none (add_tag_line — notes_lib's load, as the app's), and a
    fragment (from_text, a paste) may lack one.
    """

    def __init__(self):
        """
        Document — an empty note: one empty PARA block.

        Output:
          the document.
        """
        self.blocks = [Block(PARA)]
        self.report = dict((k, 0) for k in REPORT_KEYS)
        self.error = None

    # ------------------------------------------------------------------ io

    @classmethod
    def from_bnbf(cls, blob):
        """
        from_bnbf — on_document_from_bnbf(): a document from a blob.
        None or empty data is an empty note.

        Inputs:
          blob — bytes or None.

        Output:
          Document (check .error before trusting it).
        """
        d = cls()
        d.blocks = []
        _Loader(d).load(blob or b"")
        return d

    @classmethod
    def from_text(cls, text):
        """
        from_text — on_document_from_text(): PARA blocks, one per line
        (broken at \\n, \\r\\n, \\r, U+2029); invalid UTF-8 becomes U+FFFD
        and U+FFFC is dropped.

        Inputs:
          text — str or bytes.

        Output:
          Document.
        """
        if isinstance(text, str):
            text = text.encode("utf-8", "surrogatepass")
        s = make_valid(text)[0].replace(OBJ_CHAR, "")
        d = cls()
        d.blocks = []
        p = 0
        while True:
            q, brk = line_break(s, p)
            b = Block(PARA)
            b.text.append(s[p:q], 0)
            d.blocks.append(b)
            if q == len(s):
                break
            p = q + brk
        return d

    def is_clean(self):
        """
        is_clean — on_document_load_report_is_clean(): nothing normalized
        (image_inline does not count), no error.

        Output:
          bool.
        """
        return self.error is None and all(
            v == 0 for k, v in self.report.items() if k != "image_inline")

    def has_tag_line(self):
        """
        has_tag_line — has_tag_line(): is block 0 a TAGS block?

        Output:
          bool.
        """
        return bool(self.blocks) and self.blocks[0].kind == TAGS

    def title_block(self):
        """
        title_block — on_document_title_block(): the index of the title
        line: 1 when block 0 is the tag line, else 0.

        Output:
          int.
        """
        return 1 if self.has_tag_line() else 0

    def add_tag_line(self):
        """
        add_tag_line — on_document_add_tag_line(): give a document without
        a tag line (a note with no content yet, a document from from_text)
        an empty one at block 0; a no-op when it has one.

        Output:
          none.
        """
        if not self.has_tag_line():
            self.blocks.insert(0, Block(TAGS))

    def to_bnbf(self):
        """
        to_bnbf — on_document_to_bnbf(): the document as a blob, adjacent
        same-flag text merged into maximal TEXT records (across blocks too).

        Output:
          bytes.
        """
        w = Writer()
        pend = []
        pend_flags = [0]

        def flush():
            """
            flush — write the pending text run (if any) as one TEXT record.

            Inputs:
              none (the enclosing pend / pend_flags).

            Output:
              none.
            """
            if pend:
                w.text(pend_flags[0], text_bytes("".join(pend)))
                del pend[:]

        def sv_text(flags, s):
            """
            sv_text — queue text for a TEXT record, merging it with the pending
            run when the flags are equal (else the pending run is written first).

            Inputs:
              flags — the record flags (paragraph | run).
              s     — the text (empty: nothing).

            Output:
              none.
            """
            if not s:
                return
            if pend and pend_flags[0] != flags:
                flush()
            pend_flags[0] = flags
            pend.append(s)

        def sv_runs(t, para):
            """
            sv_runs — write a Text's runs under a paragraph style, each inline
            object as its own IMAGE or FILE record.

            Inputs:
              t    — the Text.
              para — the paragraph flag.

            Output:
              none.
            """
            for item in t.walk():
                if item[0] == "text":
                    sv_text(para | item[2], item[1])
                elif item[0] == "image":
                    flush()
                    w.image(item[1].file_id, item[1].display_width)
                else:
                    flush()
                    w.file(item[1].file_id, text_bytes(item[1].name))

        number_run = 0
        n = len(self.blocks)
        for i, b in enumerate(self.blocks):
            para = para_flag(b.kind)
            number_run = block_number(number_run, b.kind)
            if b.action_uid != 0 and b.is_real_action():
                flush()
                w.action(b.action_uid)
            if b.kind == CHECK:
                flush()
                w.check(b.checked)
                sv_text(para, " ")
                sv_runs(b.text, para)
            elif b.kind == BULLET:
                sv_text(para, BULLET_PREFIX)
                sv_runs(b.text, para)
            elif b.kind == NUMBER:
                sv_text(para, "%d. " % number_run)
                sv_runs(b.text, para)
            elif b.kind == IMAGE:
                flush()
                w.image(b.file_id, b.display_width)
            elif b.kind == TABLE:
                flush()
                w.table(b.header, b.rows, b.cols,
                        [text_bytes(c.chars) for c in b.cells])
            else:
                sv_runs(b.text, para)
            if i + 1 < n:
                sv_text(para | b.eol_flags, "\n")
            elif para != 0 and b.text is not None and b.text.chars == "":
                flush()
                w.text(para, b"")
        flush()
        return w.finish()

    # ------------------------------------------------------- derived reads

    def plain_text(self):
        """
        plain_text — on_document_plain_text(): one line per block (the tag
        line first), list prefixes rendered, a picture's U+FFFC dropped and
        an attached file's read as its name, table cells each followed by
        a space.  This is what notes.body_text holds.

        Output:
          str.
        """
        return self.plain_range(0, len(self.blocks) - 1)

    def plain_range(self, first, last):
        """
        plain_range — on_document_plain_range(): blocks first..last
        (inclusive; last is clamped) as plain text, one line per block,
        each rendered as plain_text renders it (a numbered line keeps the
        number of the run it belongs to).

        Inputs:
          first, last — block indices.

        Output:
          str.
        """
        out = []
        number_run = 0
        for i, b in enumerate(self.blocks):
            if i > last:
                break
            number_run = block_number(number_run, b.kind)
            if i < first:
                continue
            if b.kind == BULLET:
                out.append(BULLET_PREFIX + b.text.plain())
            elif b.kind == NUMBER:
                out.append("%d. " % number_run + b.text.plain())
            elif b.kind == IMAGE:
                out.append("")
            elif b.kind == TABLE:
                out.append("".join(c.chars + " " for c in b.cells))
            else:
                out.append(b.text.plain())
        return "\n".join(out)

    def title(self, fallback=shared_db.NOTE_DEFAULT_TITLE,
              max_chars=TITLE_MAX_CHARS):
        """
        title — on_document_title(): the first line after the tag line
        that holds anything, as plain text (a bullet keeps "• ", a
        numbered line reads "1. "), ASCII-stripped; `fallback` when that
        is empty or an image/table line; cut to max_chars characters.
        This is notes.title.

        Inputs:
          fallback  — title for an empty note
                      (shared_db.NOTE_DEFAULT_TITLE).
          max_chars — the cut.

        Output:
          str.
        """
        title = None
        for b in self.blocks[self.title_block():]:
            if b.kind in (IMAGE, TABLE):
                title = ""
                break
            if b.text.chars:
                prefix = (BULLET_PREFIX if b.kind == BULLET
                          else "1. " if b.kind == NUMBER else "")
                title = prefix + b.text.plain()
                break
        title = ascii_strip(title) if title is not None else ""
        if not title:
            return fallback
        return title[:max_chars]

    def tags(self):
        """
        tags — on_document_collect_tags(): distinct #tag names (spans of
        consecutive TAG runs, ASCII-stripped, leading '#' dropped) in
        document order.

        Output:
          list of str.
        """
        names = []
        for b in self.blocks:
            if b.text is None:
                continue
            for span in _tag_spans(b.text):
                bare = _tag_span_name(b.text, span)
                if bare is not None and bare not in names:
                    names.append(bare)
        return names

    def image_objects(self):
        """
        image_objects — every picture in the document, in order: IMAGE
        blocks and inline image objects (each with png, file_id and
        display_width).  What a save stores rows for (file_id 0).

        Output:
          list of Block / InlineObject.
        """
        out = []
        for b in self.blocks:
            if b.kind == IMAGE:
                out.append(b)
            elif b.text is not None:
                out.extend(o for o in b.text.objects
                           if o.kind == OBJECT_IMAGE)
        return out

    def file_ids(self):
        """
        file_ids — on_document_file_ids(): the note_file row of every
        attached file and every stored picture (file_id > 0), in order;
        ids may repeat.  A save keeps exactly these rows.

        Output:
          list of int.
        """
        ids = []
        for b in self.blocks:
            if b.kind == IMAGE and b.file_id > 0:
                ids.append(b.file_id)
            elif b.text is not None:
                ids.extend(o.file_id for o in b.text.objects
                           if o.file_id > 0)
        return ids

    def action_blocks(self):
        """
        action_blocks — on_document_action_blocks(): block indices of the
        real action lines, in order.  Position k in this list is the item's
        `ord` (note_task.ord).

        Output:
          list of int.
        """
        return [i for i, b in enumerate(self.blocks) if b.is_real_action()]

    def action_ord(self, uid):
        """
        action_ord — on_document_action_ord(): the ord of the line carrying
        uid, or -1.

        Inputs:
          uid — note_task.uid.

        Output:
          int.
        """
        for k, i in enumerate(self.action_blocks()):
            if self.blocks[i].action_uid == uid:
                return k
        return -1

    def block_action(self, i):
        """
        block_action — on_document_block_action(): the item fields of
        block i — text (after '!' and its leading spaces, before any
        "due <date>", trailing spaces trimmed), due (local midnight, 0 =
        none) and done (every non-space character after '!' struck,
        the due suffix included).

        Inputs:
          i — block index.

        Output:
          (text, due, done), or None when block i is not a real action.
        """
        b = self.blocks[i]
        if not b.is_real_action():
            return None
        t = b.text
        mark = b.action_mark()
        start, end, _ = _action_text_span(t, mark)
        split = split_due(t.chars[mark + 1:])
        due = split[1] if split is not None else 0
        done = True
        for k in range(mark + 1, len(t.chars)):
            if t.chars[k] in ASCII_SPACE:
                continue
            if not t.flags_at(k) & FMT_STRIKE:
                done = False
                break
        return t.chars[start:end], due, done

    def actions(self):
        """
        actions — every real action line as a dict, in ord order:
        {ord, block, uid, text, due, done}.

        Output:
          list of dict.
        """
        out = []
        for k, i in enumerate(self.action_blocks()):
            text, due, done = self.block_action(i)
            out.append({"ord": k, "block": i,
                        "uid": self.blocks[i].action_uid,
                        "text": text, "due": due, "done": done})
        return out

    # ---------------------------------------------------------- operations

    def _action_block(self, ord_):
        """
        _action_block — block index of the ord-th real action line.

        Inputs:
          ord_ — item ordinal.

        Output:
          int; raises BnbfError when there is no such item.
        """
        blocks = self.action_blocks()
        if not 0 <= ord_ < len(blocks):
            raise BnbfError("no action item %d in this note" % ord_)
        return blocks[ord_]

    def action_strike(self, ord_, done):
        """
        action_strike — on_document_action_strike(): strike (done) or
        un-strike everything after the '!'.

        Inputs:
          ord_ — item ordinal.
          done — bool.

        Output:
          none.
        """
        b = self.blocks[self._action_block(ord_)]
        mark = b.action_mark()
        if len(b.text.chars) > mark + 1:
            b.text.set_flags(mark + 1, len(b.text.chars) - mark - 1,
                             FMT_STRIKE, done)

    def action_due(self, ord_, due):
        """
        action_due — on_document_action_due(): drop everything after the
        item text, then append " due YYYY-MM-DD" for a nonzero due, under
        the item text's strike state.

        Inputs:
          ord_ — item ordinal.
          due  — local-midnight UNIX time, 0 = clear.

        Output:
          none; raises BnbfError when `due` is not representable.
        """
        b = self.blocks[self._action_block(ord_)]
        t = b.text
        _, end, struck = _action_text_span(t, b.action_mark())
        suffix = None
        if due != 0:
            suffix = format_due(due)
            if suffix is None:
                raise BnbfError("due time %d is not representable" % due)
        if len(t.chars) > end:
            t.delete(end, len(t.chars) - end)
        if suffix is not None:
            t.insert(end, suffix, FMT_STRIKE if struck else 0)

    def action_text(self, ord_, text):
        """
        action_text — on_document_action_text(): replace the item text,
        keeping the '!', its spacing and any due suffix; the new text
        (outer ASCII spaces trimmed) takes the old text's strike state.

        Inputs:
          ord_ — item ordinal.
          text — the new text.

        Output:
          none; raises BnbfError when refused: action_text_refused, an
          inline image in the old text, or a text that would not read
          back as itself (e.g. it ends in "due <date>").
        """
        i = self._action_block(ord_)
        if action_text_refused(text):
            raise BnbfError("refused action text %r" % text)
        t = self.blocks[i].text
        mark = self.blocks[i].action_mark()
        start, end, struck = _action_text_span(t, mark)
        if OBJ_CHAR in t.chars[start:end]:
            raise BnbfError("the item text holds an inline object")
        line = Text()
        line.append(t.chars[:start], 0)
        line.append(text, 0)
        line.append(t.chars[end:], 0)
        s2, e2, _ = _action_text_span(line, mark)
        core = ascii_strip(text)
        same = (action_rest_real(line.chars[mark + 1:]) and core != ""
                and line.chars[s2:e2] == core)
        if not same:
            raise BnbfError("action text %r would not read back as itself"
                            % text)
        if end > start:
            t.delete(start, end - start)
        t.insert(start, core, FMT_STRIKE if struck else 0)

    def unmark_action(self, i, mark=None):
        """
        unmark_action — action_unmark() (serialize.c): turn action line i
        into a plain line: delete its '!' (wherever on the line it is) and
        the whitespace after it, again while a '!' follows, put `mark` in
        its place, and forget the uid.  What Notes does when the task was
        deleted elsewhere: ACTION_DONE_MARK for a task completed first,
        ACTION_DROPPED_MARK for one still open, so the line says how its
        work ended; None leaves the line bare.

        Inputs:
          i    — block index of an action line.
          mark — the text to put where the '!' was, or None.

        Output:
          none.
        """
        b = self.blocks[i]
        t = b.text
        at = b.action_mark()
        n = at
        while n < len(t.chars) and t.chars[n] == "!":
            n += 1
            while n < len(t.chars) and t.chars[n] in ASCII_SPACE:
                n += 1
        t.delete(at, n - at)
        if mark is not None:
            t.insert(at, mark, 0)
        b.action_uid = 0

    def append_block_index(self):
        """
        append_block_index — where appended content starts: the last block
        when it is an EMPTY PARA, else a new PARA after it.

        Output:
          the index of the block to fill.
        """
        last = self.blocks[-1]
        if last.kind == PARA and last.text.chars == "":
            return len(self.blocks) - 1
        self.blocks.append(Block(PARA))
        return len(self.blocks) - 1

    def append_document(self, other):
        """
        append_document — append another document's blocks on a fresh line
        (document_append_text, generalized from plain lines to any blocks):
        the first block lands in append_block_index(); uids are cleared.

        Inputs:
          other — Document whose blocks are consumed.

        Output:
          none.
        """
        at = self.append_block_index()
        for k, b in enumerate(other.blocks):
            b.action_uid = 0
            if k == 0:
                self.blocks[at] = b
            else:
                self.blocks.append(b)

    def append_text(self, text):
        """
        append_text — append plain text as PARA lines starting on a fresh
        line (notes_lib.py append; the C harness's append_text is the
        reference it is checked against).

        Inputs:
          text — str.

        Output:
          none.
        """
        self.append_document(Document.from_text(text))

    def add_tag(self, word):
        """
        add_tag — on_document_append_tag(): "#word" at the end of the tag
        line, after a space, unless a #tag of the note already has that
        word in any case.  A document without a tag line is given one
        first (as the app's new-note path does).

        Inputs:
          word — a #tag's word (notes_lib.tag_word), without '#'.

        Output:
          True when the text changed.
        """
        self.add_tag_line()
        if any(t.casefold() == word.casefold() for t in self.tags()):
            return False
        line = self.blocks[0].text
        if line.chars and not unichar_isspace(line.chars[-1]):
            line.append(" ", 0)
        line.append("#" + word, FMT_TAG)
        return True

    def remove_tag(self, word):
        """
        remove_tag — on_document_remove_tag(): every #tag with that word,
        in any case, leaves its line (tag line or body) with the
        whitespace that set it off; a body line left blank by it is
        removed, the title line never.

        Inputs:
          word — tag name without '#'.

        Output:
          the number of tags removed.
        """
        folded = word.casefold()
        removed = 0
        for i in range(len(self.blocks) - 1, -1, -1):
            t = self.blocks[i].text
            if t is None:
                continue
            hit = False
            for span in reversed(_tag_spans(t)):
                bare = _tag_span_name(t, span)
                if bare is not None and bare.casefold() == folded:
                    _delete_tag_span(t, span)
                    hit = True
                    removed += 1
            if hit:
                self._remove_blank_body_line(i)
        return removed

    def _remove_blank_body_line(self, i):
        """
        _remove_blank_body_line — remove_blank_body_line(): drop body line
        i when it is a blank PARA — never the tag line or the title line,
        and never the last body line (a document is never empty).

        Inputs:
          i — block index.

        Output:
          True when the block was removed.
        """
        b = self.blocks[i]
        if (i > self.title_block() and b.kind == PARA and b.text.is_blank()
                and len(self.blocks) > self.title_block() + 1):
            del self.blocks[i]
            return True
        return False

    def append_image(self, png):
        """
        append_image — an image block on a fresh line (an empty last text
        line becomes the image).

        Inputs:
          png — PNG bytes, stored verbatim.

        Output:
          none.
        """
        last = self.blocks[-1]
        if last.text is not None and last.text.chars == "":
            self.blocks[-1] = Block.image(png, 0)
        else:
            self.blocks.append(Block.image(png, 0))


def _action_text_span(t, mark):
    """
    _action_text_span — action_text_span(): the item text's span inside an
    action line (after its '!' and the leading spaces, up to any due
    suffix, trailing spaces trimmed) and whether that text ends struck.

    Inputs:
      t    — Text of an action line.
      mark — the index of its '!' (Block.action_mark).

    Output:
      (start, end, struck).
    """
    rest = t.chars[mark + 1:]
    split = split_due(rest)
    text_end = split[0] if split is not None else len(rest)
    while text_end > 0 and rest[text_end - 1] in ASCII_SPACE:
        text_end -= 1
    lead = 0
    while lead < text_end and rest[lead] in ASCII_SPACE:
        lead += 1
    start, end = mark + 1 + lead, mark + 1 + text_end
    if end <= start:
        return start, end, False
    return start, end, bool(t.flags_at(end - 1) & FMT_STRIKE)


def _tag_spans(t):
    """
    _tag_spans — tag_spans(): the #tags of a text as character spans, each
    the span of CONSECUTIVE TAG-carrying runs (a style applied inside a
    tag splits it into several runs that are still one tag).

    Inputs:
      t — Text.

    Output:
      list of (start, end).
    """
    spans = []
    at = 0
    span = 0
    in_tag = False
    for r in t.runs + [None]:
        tagged = r is not None and (r[1] & FMT_TAG) != 0
        if tagged and not in_tag:
            span = at
            in_tag = True
        elif not tagged and in_tag:
            spans.append((span, at))
            in_tag = False
        if r is not None:
            at += r[0]
    return spans


def _tag_span_name(t, span):
    """
    _tag_span_name — tag_span_name(): a tag's name: its span's text,
    ASCII-stripped, without the leading '#'.

    Inputs:
      t    — Text.
      span — (start, end) in it.

    Output:
      str, or None when nothing is left.
    """
    name = ascii_strip(t.chars[span[0]:span[1]])
    bare = name[1:] if name.startswith("#") else name
    return bare or None


def _delete_tag_span(t, span):
    """
    _delete_tag_span — delete_tag_span(): delete a tag's span with the
    whitespace before it, or — at the start of the line — the whitespace
    after it.

    Inputs:
      t    — Text.
      span — (start, end) of the tag.

    Output:
      none.
    """
    start, end = span
    while start > 0 and unichar_isspace(t.chars[start - 1]):
        start -= 1
    while start == 0 and end < len(t.chars) and unichar_isspace(t.chars[end]):
        end += 1
    t.delete(start, end - start)


# ===========================================================================
# Command line
# ===========================================================================

def _main(argv):
    """
    _main — `bnbf.py dump FILE` / `bnbf.py doc FILE` (FILE "-" = stdin).

    Inputs:
      argv — sys.argv.

    Output:
      exit status: 0 ok, 1 malformed blob, 2 usage.
    """
    if len(argv) != 3 or argv[1] not in ("dump", "doc"):
        sys.stderr.write("usage: bnbf.py dump|doc FILE\n")
        return 2
    path = argv[2]
    blob = (sys.stdin.buffer.read() if path == "-"
            else open(path, "rb").read())
    if argv[1] == "dump":
        stream = read_records(blob)
        print("version %d" % stream.version)
        for rec in stream.records:
            print(rec.describe())
        if stream.error:
            print("ERROR: " + stream.error)
            return 1
        return 0
    doc = Document.from_bnbf(blob)
    for i, b in enumerate(doc.blocks):
        body = (b.text.chars if b.text is not None
                else "row %d" % b.file_id if b.kind == IMAGE
                else "%dx%d" % (b.rows, b.cols))
        print("%3d %-6s uid=%-4d %r" % (i, KIND_NAMES[b.kind],
                                        b.action_uid, body))
    print("title: %r" % doc.title())
    for a in doc.actions():
        print("action %(ord)d uid=%(uid)d done=%(done)s due=%(due)d "
              "%(text)r" % a)
    if not doc.is_clean():
        print("normalized: %r" % dict((k, v) for k, v in doc.report.items()
                                      if v))
    if doc.error:
        print("ERROR: " + doc.error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
