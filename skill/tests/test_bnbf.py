"""
test_bnbf.py — bnbf.py checked against the Notes app's own C model code
(bnbf.c + document.c of the notes ref the Makefile extracts, driven by
bnbf_harness):

  - a corpus the C code GENERATES through its document API (every block
    kind): record-level and document-level round trips are byte-identical
    and every derived value matches;
  - thousands of RANDOM blobs (all record types, versions 8 and 9 and
    refused ones, odd shapes, bad UTF-8, truncation): the Python loader
    normalizes exactly as the C loader does — same report, same saved
    bytes, same derived values;
  - random sequences of the action-line rewrites applied by both sides;
  - due dates in years 1..9999 and at midnights a daylight-saving change
    skips, in several time zones (the C side run under the same $TZ).
"""

import json
import os
import random
import struct
import subprocess
import unittest

import bnbf

HARNESS = os.environ.get("SKILL_HARNESS", "")
TEST_DIR = os.environ.get("SKILL_TEST_DIR", "")

FUZZ_BLOBS = int(os.environ.get("SKILL_FUZZ_BLOBS", "3000"))
FUZZ_OPS = int(os.environ.get("SKILL_FUZZ_OPS", "600"))


def harness(*args):
    """
    harness — run the C harness (under this process's environment, $TZ
    included) and return its stdout.

    Inputs:
      args — command-line arguments.

    Output:
      str; raises on a nonzero exit.
    """
    return subprocess.run([HARNESS] + list(args), check=True,
                          stdout=subprocess.PIPE).stdout.decode("utf-8")


def py_summary(doc):
    """
    py_summary — the Python side of the harness's JSON summary.

    Inputs:
      doc — bnbf.Document.

    Output:
      dict with the same keys and shapes as the C summary (less "file").
    """
    return {
        "error": doc.error,
        "report": [doc.report[k] for k in bnbf.REPORT_KEYS],
        "blocks": len(doc.blocks),
        "title": doc.title(),
        "plain": doc.plain_text(),
        "tags": doc.tags(),
        "actions": [[a["text"], a["due"], 1 if a["done"] else 0, a["uid"],
                     a["block"]] for a in doc.actions()],
    }


def c_load(paths):
    """
    c_load — load blobs in C: summaries by path, saved bytes in PATH.c.

    Inputs:
      paths — list of blob files.

    Output:
      dict path -> summary dict.
    """
    out = {}
    for i in range(0, len(paths), 500):
        for line in harness("load", *paths[i:i + 500]).split("\n"):
            if not line:
                continue
            row = json.loads(line)
            out[row.pop("file")] = row
    return out


# --------------------------------------------------------------------------
# Random blobs
# --------------------------------------------------------------------------

TEXT_PIECES = [
    b"hello", b" ", b"\n", b"\r", b"\r\n", " ".encode(), b"!", b"! ",
    b"!  ", b"due", b" due 2026-10-05", b" due 1/2/26", b" due 2026-02-30",
    b"due 13/40/2026", b" due  2026-1-9 ", b" due 99-1-1", b" due +2026-3-3",
    b" due 2026-03-03x", "• ".encode(), b"3. ", b"12. ", b"1.", b"#tag",
    b"#t-2", "￼".encode(), "é".encode(), "\U0001f600".encode(),
    b" due 1850-03-01", b" due 999-12-31", b" due 1/1/1", b" due 1-1-1",
    b" due 9999-12-31", b" due 1883-11-18",
    b"\xff", b"\xc3", b"\xed\xa0\x80", b"\x00", b"\x0b", b"\t", b"\x0c",
    "￾".encode(), b"word", b"  ", b"x due 7/7/2026", b"due 2026-07-07",
]

FLAG_POOL = [0, 0, 0, bnbf.FMT_BOLD, bnbf.FMT_ITALIC, bnbf.FMT_STRIKE,
             bnbf.FMT_STRIKE, bnbf.FMT_TAG, bnbf.FMT_UNDERLINE,
             bnbf.FMT_H1, bnbf.FMT_H2, bnbf.FMT_CODEBLOCK,
             bnbf.FMT_LIST_BULLET, bnbf.FMT_LIST_NUMBER,
             bnbf.FMT_LIST_CHECK, bnbf.FMT_H1 | bnbf.FMT_H2,
             bnbf.FMT_STRIKE | bnbf.FMT_H2, bnbf.FMT_BOLD | bnbf.FMT_TAG,
             1 << 12, bnbf.FMT_LIST_CHECK | bnbf.FMT_STRIKE,
             bnbf.FMT_TAGLINE, bnbf.FMT_TAGLINE, bnbf.FMT_TAGLINE | bnbf.FMT_TAG,
             bnbf.FMT_TAGLINE | bnbf.FMT_H1]

ROW_POOL = [0, 1, 7, 41, 1 << 40, 0x7FFFFFFFFFFFFFFF, 1 << 63]


def random_text(rng, n):
    """
    random_text — up to n random pieces glued together.

    Inputs:
      rng — random.Random.
      n   — maximum number of pieces.

    Output:
      bytes.
    """
    return b"".join(rng.choice(TEXT_PIECES)
                    for _ in range(rng.randint(0, n)))


def random_blob(rng):
    """
    random_blob — one random BNBF blob: any record type, version 9 mostly,
    8 (pictures inline) often, a refused version now and then, sometimes
    no END, trailing bytes or a truncated tail.

    Inputs:
      rng — random.Random.

    Output:
      bytes.
    """
    version = rng.choice([9] * 6 + [8] * 4 + [7, 6, 10])
    out = bytearray(b"BNBF" + struct.pack("<I", version))
    for _ in range(rng.randint(0, 14)):
        kind = rng.choice("TTTTTTTICAAXF")
        if kind == "T":
            data = random_text(rng, 4)
            out += struct.pack("<BII", 1, rng.choice(FLAG_POOL),
                               len(data)) + data
        elif kind == "I" and version == bnbf.BNBF_VERSION_INLINE_IMAGES:
            png = bytes(rng.randint(0, 255) for _ in range(rng.randint(0, 6)))
            out += struct.pack("<BII", 2, rng.choice([0, 0, 200]), len(png))
            out += png
        elif kind == "I":
            out += struct.pack("<BQI", 2, rng.choice(ROW_POOL),
                               rng.choice([0, 0, 200]))
        elif kind == "F":
            name = random_text(rng, 2)
            out += struct.pack("<BQI", 6, rng.choice(ROW_POOL), len(name))
            out += name
        elif kind == "C":
            out += bytes([4, rng.choice([0, 1, 2])])
        elif kind == "A":
            out += struct.pack("<BQ", 5, rng.choice([1, 2, 3, 3, 9, 1 << 40]))
        elif kind == "X":
            rows, cols = rng.randint(1, 2), rng.randint(1, 3)
            out += struct.pack("<BIII", 3, rng.choice([0, 1, 3]), rows, cols)
            for _ in range(rows * cols):
                cell = random_text(rng, 2)
                out += struct.pack("<I", len(cell)) + cell
    roll = rng.random()
    if roll < 0.85:
        out.append(0)
        if rng.random() < 0.05:
            out += b"junk"
    elif roll < 0.95 and len(out) > 9:
        del out[rng.randint(8, len(out) - 1):]
    return bytes(out)


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class GeneratedCorpus(unittest.TestCase):
    """Blobs the C document API wrote: exact round trips both levels."""

    @classmethod
    def setUpClass(cls):
        """Generate the corpus once with the C harness."""
        cls.dir = os.path.join(TEST_DIR, "gen")
        os.makedirs(cls.dir, exist_ok=True)
        harness("gen", cls.dir)
        cls.paths = sorted(os.path.join(cls.dir, f)
                           for f in os.listdir(cls.dir)
                           if f.endswith(".bnbf"))
        cls.c = c_load(cls.paths)

    def test_corpus_covers_every_block_kind(self):
        """The kitchen-sink blob holds every block kind and record type."""
        kinds = set()
        types = set()
        for p in self.paths:
            blob = open(p, "rb").read()
            kinds |= {b.kind for b in bnbf.Document.from_bnbf(blob).blocks}
            types |= {r.type for r in bnbf.read_records(blob).records}
        self.assertEqual(kinds, set(range(10)))
        self.assertEqual(types, set(range(7)))

    def test_record_round_trip(self):
        """write_records(read_records(blob)) == blob."""
        for p in self.paths:
            blob = open(p, "rb").read()
            stream = bnbf.read_records(blob)
            self.assertIsNone(stream.error, p)
            self.assertEqual(bnbf.write_records(stream), blob, p)

    def test_document_round_trip_and_derived(self):
        """Document load/save is byte-identical; derived values match C."""
        for p in self.paths:
            blob = open(p, "rb").read()
            doc = bnbf.Document.from_bnbf(blob)
            self.assertEqual(doc.to_bnbf(), blob, p)
            self.assertEqual(open(p + ".c", "rb").read(), blob, p)
            self.assertEqual(py_summary(doc), self.c[p], p)


class RandomBlobs(unittest.TestCase):
    """Random blobs: Python normalizes exactly as the C loader does."""

    def test_fuzz_against_c(self):
        """Same report, error, derived values and saved bytes as C."""
        rng = random.Random(20261012)
        d = os.path.join(TEST_DIR, "fuzz")
        os.makedirs(d, exist_ok=True)
        paths = []
        for i in range(FUZZ_BLOBS):
            p = os.path.join(d, "f%05d.bnbf" % i)
            with open(p, "wb") as f:
                f.write(random_blob(rng))
            paths.append(p)
        c = c_load(paths)
        clean = 0
        for p in paths:
            blob = open(p, "rb").read()
            stream = bnbf.read_records(blob)
            if stream.error is None and stream.header_ok:
                self.assertEqual(bnbf.write_records(stream), blob, p)
            doc = bnbf.Document.from_bnbf(blob)
            self.assertEqual(py_summary(doc), c[p], p)
            self.assertEqual(doc.to_bnbf(), open(p + ".c", "rb").read(), p)
            clean += doc.is_clean()
        # The corpus must exercise both clean and normalized documents.
        self.assertGreaterEqual(clean, max(1, FUZZ_BLOBS // 100))
        self.assertGreaterEqual(len(paths) - clean, max(1, FUZZ_BLOBS // 100))


class ActionOps(unittest.TestCase):
    """The action-line rewrites and append: same results as C."""

    def test_ops_against_c(self):
        """Random op sequences on random documents give identical bytes."""
        rng = random.Random(4242)
        d = os.path.join(TEST_DIR, "ops")
        os.makedirs(d, exist_ok=True)
        texts = ["new text", "  padded  ", "x due 2026-01-01", "", "a\nb",
                 "a\rb", "a\r\nb", "a\u2029b", "a\u2028b",
                 "due", "!bang", "été", "ends with due",
                 "#tag", "￼", " due 2026-05-05"]
        dues = [0, bnbf.local_midnight(2026, 10, 20),
                bnbf.local_midnight(1999, 1, 31), 10 ** 12, -86400,
                bnbf.local_midnight(1850, 3, 1),
                bnbf.local_midnight(999, 12, 31),
                bnbf.local_midnight(1, 1, 1),
                bnbf.local_midnight(9999, 12, 31)]
        for case in range(FUZZ_OPS):
            if case % 3 == 0:
                lines = []
                for _ in range(rng.randint(1, 6)):
                    lines.append(rng.choice(
                        ["Title", "! item one", "!  item two due 2026-03-04",
                         "! ", "plain", "! x due 1/2/27", "!y", ""]))
                doc = bnbf.Document.from_text("\n".join(lines))
            else:
                doc = bnbf.Document.from_bnbf(random_blob(rng))
                if doc.error is not None:
                    continue
            src = os.path.join(d, "o%04d.bnbf" % case)
            blob = doc.to_bnbf()
            with open(src, "wb") as f:
                f.write(blob)
            # Both sides start from the same bytes (a normalized document
            # need not be a fixed point of save + load).
            doc = bnbf.Document.from_bnbf(blob)
            ops = []
            expect = []
            for _ in range(rng.randint(1, 5)):
                n = len(doc.action_blocks())
                ord_ = rng.randint(-1, n)
                what = rng.choice(["strike", "due", "text", "append"])
                try:
                    if what == "strike":
                        flag = rng.randint(0, 1)
                        ops.append("strike\t%d\t%d" % (ord_, flag))
                        doc.action_strike(ord_, bool(flag))
                    elif what == "due":
                        due = rng.choice(dues)
                        ops.append("due\t%d\t%d" % (ord_, due))
                        doc.action_due(ord_, due)
                    elif what == "text":
                        t = rng.choice(texts)
                        ops.append("text\t%d\t%s" % (ord_,
                                                     t.encode().hex()))
                        doc.action_text(ord_, t)
                    else:
                        t = rng.choice(["! appended", "line\n! two due "
                                        "2026-12-01", "plain", ""])
                        ops.append("append\t" + t.encode().hex())
                        doc.append_text(t)
                    expect.append("1")
                except bnbf.BnbfError:
                    expect.append("0")
            opsf = src + ".ops"
            with open(opsf, "w") as f:
                f.write("\n".join(ops) + "\n")
            out = src + ".out"
            got = harness("ops", src, opsf, out).split()
            self.assertEqual(got, expect, (src, ops))
            self.assertEqual(doc.to_bnbf(), open(out, "rb").read(),
                             (src, ops))


def run_ops(doc, ops, name):
    """
    run_ops — apply `ops` to a copy of `doc` in C (bnbf_harness ops).

    Inputs:
      doc  — bnbf.Document (saved as the starting blob).
      ops  — harness operation lines.
      name — file stem under the test directory.

    Output:
      (list of "1"/"0" per op, the C result blob).
    """
    d = os.path.join(TEST_DIR, "tz")
    os.makedirs(d, exist_ok=True)
    src = os.path.join(d, name + ".bnbf")
    with open(src, "wb") as f:
        f.write(doc.to_bnbf())
    with open(src + ".ops", "w") as f:
        f.write("\n".join(ops) + "\n")
    got = harness("ops", src, src + ".ops", src + ".out").split()
    with open(src + ".out", "rb") as f:
        return got, f.read()


class LocalTime(unittest.TestCase):
    """Local midnights as GLib computes them, every year, DST included."""

    ZONES = ["America/New_York", "America/Sao_Paulo", "America/Havana",
             "Asia/Beirut", "Australia/Lord_Howe", "Europe/London",
             "Asia/Kolkata", "UTC"]
    # Midnights a DST change skips (Sao Paulo 2018-11-04, Beirut
    # 2013-03-31) or repeats (Havana 2011-11-13), and the years 1..9999.
    DATES = [(2018, 11, 4), (2013, 3, 31), (2011, 11, 13), (2026, 10, 20),
             (1850, 3, 1), (1883, 11, 18), (1900, 1, 1), (999, 12, 31),
             (100, 2, 28), (9999, 12, 31), (2024, 2, 29)]
    # Rendered only: a two-digit year reads back as 20YY (BNBF.md §7).
    RENDER_ONLY = [(1, 1, 1), (99, 7, 4)]

    def setUp(self):
        """Remember $TZ."""
        self.saved_tz = os.environ.get("TZ")

    def tearDown(self):
        """Restore $TZ."""
        if self.saved_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.saved_tz

    def test_parse_and_render_against_c(self):
        """Every zone: the C loader's due equals local_midnight, and the
        C renderer writes the same suffix (years unpadded)."""
        for zone in self.ZONES:
            os.environ["TZ"] = zone
            with self.subTest(zone=zone):
                lines = ["Dates"] + ["! d%d due %d-%02d-%02d" % (k, y, m, d)
                                     for k, (y, m, d) in
                                     enumerate(self.DATES)]
                lines += ["! r%d" % k for k in range(len(self.RENDER_ONLY))]
                doc = bnbf.Document.from_text("\n".join(lines))
                p = os.path.join(TEST_DIR, "tz-%s.bnbf" % zone.replace(
                    "/", "_"))
                with open(p, "wb") as f:
                    f.write(doc.to_bnbf())
                c = c_load([p])[p]
                self.assertEqual(py_summary(doc), c)
                self.assertEqual([a[1] for a in
                                  c["actions"][:len(self.DATES)]],
                                 [bnbf.local_midnight(*ymd)
                                  for ymd in self.DATES])
                render = list(reversed(self.DATES)) + self.RENDER_ONLY
                ops = ["due\t%d\t%d" % (k, bnbf.local_midnight(*ymd))
                       for k, ymd in enumerate(render)]
                for k, ymd in enumerate(render):
                    doc.action_due(k, bnbf.local_midnight(*ymd))
                got, blob = run_ops(bnbf.Document.from_text(
                    "\n".join(lines)), ops, zone.replace("/", "_"))
                self.assertEqual(got, ["1"] * len(ops))
                self.assertEqual(doc.to_bnbf(), blob)
                self.assertIn(" due 999-12-31\n", doc.plain_text())
                self.assertIn("! r0 due 1-01-01\n", doc.plain_text())


class ParsersAndHelpers(unittest.TestCase):
    """Spot checks of the line parsers documented in BNBF.md."""

    def test_due_parser(self):
        """The last word-boundary due with a parsable date wins."""
        t = bnbf.local_midnight(2026, 7, 7)
        self.assertEqual(bnbf.split_due(" send due diligence due 2026-07-07"),
                         (20, t))
        self.assertEqual(bnbf.split_due(" x due 7/7/26"), (3, t))
        self.assertIsNone(bnbf.split_due(" x due 2026-02-30"))
        self.assertIsNone(bnbf.split_due(" overdue 2026-07-07"))
        self.assertIsNone(bnbf.split_due(" x due 2026-07-07 later"))

    def test_refused_action_texts(self):
        """Line breaks, NUL and undecodable bytes are refused outright."""
        doc = bnbf.Document.from_text("! item")
        for text in ("a\nb", "a\rb", "a\u2029b", "a\0b",
                     b"a\xffb".decode("utf-8", "surrogateescape"), "",
                     "a\ufffcb"):
            with self.subTest(text=text):
                self.assertTrue(bnbf.action_text_refused(text))
                with self.assertRaises(bnbf.BnbfError):
                    doc.action_text(0, text)
        self.assertFalse(bnbf.action_text_refused("a\u2028b"))
        self.assertEqual(doc.block_action(0)[0], "item")

    def test_tags_live_on_the_tag_line(self):
        """A given tag goes on the end of the tag line (made when the
        document has none), once in any case; a tag taken out leaves its
        line with the whitespace that set it off, and a body line left
        blank goes — the title line never."""
        doc = bnbf.Document.from_text("T\n! item")
        doc.add_tag("x")
        self.assertEqual(doc.plain_text(), "#x\nT\n! item")
        self.assertEqual(doc.title(), "T")
        self.assertTrue(doc.add_tag("Y"))
        self.assertFalse(doc.add_tag("X"))
        self.assertEqual(doc.plain_text(), "#x #Y\nT\n! item")
        self.assertEqual(doc.tags(), ["x", "Y"])
        self.assertEqual(doc.remove_tag("x"), 1)
        self.assertEqual(doc.plain_text(), "#Y\nT\n! item")
        self.assertEqual(doc.remove_tag("y"), 1)
        self.assertEqual(doc.plain_text(), "\nT\n! item")
        self.assertEqual(doc.remove_tag("y"), 0)
        # Body tags: the line keeps its words, a line of only tags goes,
        # the title line stays even when emptied.
        doc = bnbf.Document.from_bnbf(bnbf.Document.from_text(
            "T #old\nbody #old more\n#old\nlast").to_bnbf())
        for b in doc.blocks:
            at = b.text.chars.find("#old")
            while at >= 0:
                b.text.set_flags(at, 4, bnbf.FMT_TAG, True)
                at = b.text.chars.find("#old", at + 1)
        doc.add_tag_line()
        self.assertEqual(doc.tags(), ["old"])
        self.assertEqual(doc.remove_tag("OLD"), 3)
        self.assertEqual(doc.plain_text(), "\nT\nbody more\nlast")

    def test_action_mark_anywhere_a_word_begins(self):
        """The '!' of an item may follow indentation or stand inside the
        line before a letter or digit; between words it is prose."""
        doc = bnbf.Document.from_text(
            "  ! indented\nnote: !call Priya\ngreat work !!!\n"
            "we shipped ! and went home\n! plain")
        self.assertEqual([a["text"] for a in doc.actions()],
                         ["indented", "call Priya", "plain"])
        self.assertEqual(doc.actions()[1]["block"], 1)
        doc.action_strike(1, True)
        self.assertTrue(doc.actions()[1]["done"])
        doc.action_text(1, "call Priya back")
        self.assertEqual(doc.blocks[1].text.chars, "note: !call Priya back")
        doc.unmark_action(1, bnbf.ACTION_DONE_MARK)
        self.assertEqual(doc.blocks[1].text.chars,
                         "note: " + bnbf.ACTION_DONE_MARK + "call Priya back")
        self.assertEqual([a["text"] for a in doc.actions()],
                         ["indented", "plain"])

    def test_from_text_drops_object_char(self):
        """U+FFFC from outside is dropped; bad UTF-8 becomes U+FFFD."""
        doc = bnbf.Document.from_text(b"a\xef\xbf\xbcb\xff")
        self.assertEqual(doc.blocks[0].text.chars, "ab�")


if __name__ == "__main__":
    unittest.main()
