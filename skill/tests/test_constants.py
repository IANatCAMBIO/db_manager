"""
test_constants.py — every value scripts/shared_db.py and dbcheck.py
mirror from the C module equals the module's own: the #defines of
src/shared_db.h (macros expanded the way the preprocessor expands them,
function-like ones with their argument substituted), and from
src/shared_db.c the invariants[] SQL, the cloud_folders[] list, the
backup_policy[] table and the backup name's time format.  Every #define
of the header is either mirrored or listed in NOT_MIRRORED with its
reason, so a new constant cannot drift unnoticed.  And no shared SQL
fragment is spelled a second way: the skill's scripts use the constants, and every documentation file that shows one
(skill reference, READMEs, PLAN.md) shows it exactly.
"""

import os
import re
import unittest

import dbcheck
import notes_lib
import shared_db

HERE = os.path.dirname(os.path.abspath(__file__))
# The shared module's sources: the Makefile says where (SKILL_SHARED_SRC);
# by hand, the shared_data checkout beside cambio_db.
SRC = os.environ.get("SKILL_SHARED_SRC") or \
    os.path.join(HERE, "..", "..", "..", "shared_data", "src")
SKILL = os.path.join(HERE, "..")
REPO = os.path.join(HERE, "..", "..")
# The shared module's own repository (its README, BUILD.md and PLAN.md
# quote the module's values too).
MODULE_REPO = os.path.join(SRC, "..")

# shared_db.h name -> its Python mirror (object-like macros).
MIRRORED = {
    "SHARED_DB_APPLICATION_ID": shared_db.APPLICATION_ID,
    "SHARED_DB_SCHEMA_VERSION": shared_db.SCHEMA_VERSION,
    "SHARED_DB_BUSY_TIMEOUT_MS": shared_db.BUSY_TIMEOUT_MS,
    "SHARED_DB_ENV_VAR": shared_db.ENV_VAR,
    "SHARED_DB_DIR_RELATIVE": shared_db.DIR_RELATIVE,
    "SHARED_DB_FILE_NAME": shared_db.FILE_NAME,
    "SHARED_DB_POINTER_NAME": shared_db.POINTER_NAME,
    "SHARED_DB_BACKUP_DIR_NAME": shared_db.BACKUP_DIR_NAME,
    "SHARED_DB_BACKUP_PREFIX": shared_db.BACKUP_PREFIX,
    "SHARED_DB_BACKUP_TMP_PREFIX": shared_db.BACKUP_TMP_PREFIX,
    "SHARED_DB_TMP_STALE_SEC": shared_db.TMP_STALE_SEC,
    "SHARED_DB_TASK_STATUS_NEW": shared_db.STATUS_NEW,
    "SHARED_DB_TASK_STATUS_IN_PROGRESS": shared_db.STATUS_IN_PROGRESS,
    "SHARED_DB_TASK_STATUS_DONE": shared_db.STATUS_DONE,
    "SHARED_DB_SQL_UNTICK_STATUS": shared_db.SQL_UNTICK_STATUS,
    "SHARED_DB_SQL_ACTION_PENDING": shared_db.SQL_ACTION_PENDING,
    "SHARED_DB_NOTE_DEFAULT_TITLE": shared_db.NOTE_DEFAULT_TITLE,
    "SHARED_DB_TASK_RECUR_DUE_TIME": shared_db.TASK_RECUR_DUE_TIME,
    "SHARED_DB_TASK_DUE_TIME_DEFAULT": shared_db.TASK_DUE_TIME_DEFAULT,
    "SHARED_DB_TASK_SCHEDULED_DURATION_DEFAULT":
        shared_db.TASK_SCHEDULED_DURATION_DEFAULT,
    "SHARED_DB_ACTION_LIST_NAME": shared_db.ACTION_LIST_NAME,
    "SHARED_DB_ACTION_LIST_EMOJI": shared_db.ACTION_LIST_EMOJI,
    "SHARED_DB_RECUR_TAG_NAME": shared_db.RECUR_TAG_NAME,
    "SHARED_DB_RECUR_TAG_EMOJI": shared_db.RECUR_TAG_EMOJI,
    "SHARED_DB_NOTE_VISIBLE_SQL": shared_db.NOTE_VISIBLE_SQL,
    "SHARED_DB_POLL_SECONDS": shared_db.POLL_SECONDS,
    "SHARED_DB_REV_TASKS": shared_db.REV_TASKS,
    "SHARED_DB_REV_NOTES": shared_db.REV_NOTES,
    "SHARED_DB_REV_BROWSER": shared_db.REV_BROWSER,
    "SHARED_DB_SITE_DEFAULT": shared_db.SITE_DEFAULT,
    "SHARED_DB_SITE_ASK": shared_db.SITE_ASK,
    "SHARED_DB_SITE_ALLOW": shared_db.SITE_ALLOW,
    "SHARED_DB_SITE_DENY": shared_db.SITE_DENY,
    "SHARED_SETTING_BACKUP_ENABLED": shared_db.SETTING_BACKUP_ENABLED,
    "SHARED_SETTING_BACKUP_DIR": shared_db.SETTING_BACKUP_DIR,
    "SHARED_SETTING_BACKUP_INTERVAL_MIN":
        shared_db.SETTING_BACKUP_INTERVAL_MIN,
    "SHARED_SETTING_BACKUP_KEEP": shared_db.SETTING_BACKUP_KEEP,
    "SHARED_SETTING_BACKUP_LAST_AT": shared_db.SETTING_BACKUP_LAST_AT,
    "SHARED_SETTING_BACKUP_CLAIM_AT": shared_db.SETTING_BACKUP_CLAIM_AT,
    "SHARED_SETTING_BACKUP_LAST_ERROR": shared_db.SETTING_BACKUP_LAST_ERROR,
    "SHARED_BACKUP_ENABLED_DEFAULT": shared_db.BACKUP_ENABLED_DEFAULT,
    "SHARED_BACKUP_INTERVAL_MIN_DEFAULT":
        shared_db.BACKUP_INTERVAL_MIN_DEFAULT,
    "SHARED_BACKUP_INTERVAL_MIN_MAX": shared_db.BACKUP_INTERVAL_MIN_MAX,
    "SHARED_BACKUP_INTERVAL_MIN_STEP": shared_db.BACKUP_INTERVAL_MIN_STEP,
    "SHARED_BACKUP_KEEP_DEFAULT": shared_db.BACKUP_KEEP_DEFAULT,
    "SHARED_BACKUP_KEEP_MIN": shared_db.BACKUP_KEEP_MIN,
    "SHARED_BACKUP_KEEP_MAX": shared_db.BACKUP_KEEP_MAX,
    "SHARED_BACKUP_CLAIM_LEASE_SEC": shared_db.BACKUP_CLAIM_LEASE_SEC,
    "SHARED_BACKUP_POLL_MIN": shared_db.BACKUP_POLL_MIN,
}

# shared_db.h function-like macro -> its Python mirror (a function of the
# same arguments) and the arguments it is checked with.
MIRRORED_FUNCTIONS = {
    "SHARED_DB_SQL_TOMBSTONE_WHERE": (shared_db.sql_tombstone_where,
                                      ["?2", ":task_id", "OLD.task_id"]),
}

# shared_db.h #defines deliberately NOT mirrored, with the reason.  A new
# #define must go into MIRRORED (or MIRRORED_FUNCTIONS) or here.
NOT_MIRRORED = {
    "SHARED_DB_H": "the include guard",
    "SHARED_DB_STR_": "a preprocessor helper (stringize)",
    "SHARED_DB_STR": "a preprocessor helper (stringize after expansion)",
    "SHARED_DB_CREATE_TMP_INFIX": ("only the module creates a database "
                                   "file; the scripts never do"),
}

# Each shared SQL fragment: a loose pattern that finds any spelling of it
# (whitespace, spacing, the id), and the exact text a match must be.
FRAGMENTS = [
    ("SHARED_DB_SQL_ACTION_PENDING",
     r"t\.deleted\s*=\s*1\s*OR\s*t\.title",
     lambda m: shared_db.SQL_ACTION_PENDING),
    ("SHARED_DB_SQL_UNTICK_STATUS",
     r"CASE\s+WHEN\s+status\s*=\s*\w+\s+THEN\s+\w+\s+ELSE\s+status",
     lambda m: shared_db.SQL_UNTICK_STATUS),
    ("SHARED_DB_SQL_TOMBSTONE_WHERE",
     r"\(\s*id\s*=\s*([^\s()]+)\s+OR\s+parent_id\s*=\s*[^\s()]+\s*\)"
     r"\s*AND\s+deleted\s*=\s*0",
     lambda m: shared_db.sql_tombstone_where(m.group(1))),
]

# Code that must use the constants instead of spelling a fragment (the
# mirror itself, shared_db.py, defines them), and documentation that may
# show a fragment only exactly as the module defines it.
CODE_FILES = ["skill/scripts/notes_lib.py", "skill/scripts/dbcheck.py",
              "skill/scripts/backup.py", "skill/scripts/bnbf.py",
              "skill/scripts/import_apple_notes.py"]
DOC_FILES = ["skill/SKILL.md", "skill/README.md", "skill/BUILD.md",
             "skill/reference/SCHEMA.md", "skill/reference/RECIPES.md",
             "skill/reference/FIRST_AID.md", "skill/reference/BNBF.md",
             "shared_data/README.md", "shared_data/BUILD.md",
             "shared_data/PLAN.md"]


def read_repo(path):
    """
    read_repo — a file of this repository as text, or of the shared
    module's repository for a path under `shared_data/`.

    Inputs:
      path — relative to the repository root (`shared_data/…`: relative to
             the module repository's root).

    Output:
      str.
    """
    if path.startswith("shared_data/"):
        full = os.path.join(MODULE_REPO, path[len("shared_data/"):])
    else:
        full = os.path.join(REPO, path)
    with open(full, encoding="utf-8") as f:
        return f.read()


def normalized(text):
    """
    normalized — runs of white space as one space (Markdown wraps lines).

    Inputs:
      text — str.

    Output:
      str.
    """
    return re.sub(r"\s+", " ", text)

TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"'
                   r'|SHARED_DB_STR\(\s*(\w+)\s*\)'
                   r'|0[xX][0-9a-fA-F]+|\d+\.\d+|\d+'
                   r'|[A-Za-z_]\w*'
                   r'|\S')


def c_unescape(literal):
    """
    c_unescape — a C string literal's bytes (\\xHH, \\", \\\\, \\n, \\t).

    Inputs:
      literal — the literal including its quotes.

    Output:
      bytes.
    """
    body = literal[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out += c.encode("utf-8")
            i += 1
            continue
        nxt = body[i + 1]
        if nxt == "x":
            m = re.match(r"[0-9a-fA-F]+", body[i + 2:])
            out.append(int(m.group(0), 16))
            i += 2 + len(m.group(0))
            continue
        out += {"n": b"\n", "t": b"\t"}.get(nxt, nxt.encode())
        i += 2
    return bytes(out)


def strip_comments(text):
    """
    strip_comments — C source without /* */ and // comments (none of the
    parsed strings contain comment markers).

    Inputs:
      text — source.

    Output:
      str.
    """
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


class Macros:
    """The object-like #defines of a header, evaluated on demand."""

    def __init__(self, text):
        """
        Macros — collect `#define NAME body` lines (continuations joined).

        Inputs:
          text — header source.

        Output:
          the table.
        """
        self.raw = {}
        self.functions = {}
        text = strip_comments(text).replace("\\\n", " ")
        for m in re.finditer(r"^#define\s+(\w+)(?!\()[ \t]*(.*)$", text, re.M):
            self.raw[m.group(1)] = m.group(2).strip()
        for m in re.finditer(r"^#define\s+(\w+)\((\w+)\)[ \t]*(.*)$", text,
                             re.M):
            self.functions[m.group(1)] = (m.group(2), m.group(3).strip())
        self.names = set(re.findall(r"^#define\s+(\w+)", text, re.M))

    def expand(self, body):
        """
        expand — evaluate a macro body: adjacent strings concatenate,
        SHARED_DB_STR(X) is X's digits, a name is its macro's value.

        Inputs:
          body — macro body text.

        Output:
          str (any string piece present), int or float.
        """
        pieces = []
        for m in TOKEN.finditer(body):
            tok = m.group(0)
            if tok.startswith('"'):
                pieces.append(c_unescape(tok).decode("utf-8"))
            elif m.group(1):
                pieces.append(str(self.value(m.group(1))))
            elif re.fullmatch(r"0[xX][0-9a-fA-F]+", tok):
                pieces.append(int(tok, 16))
            elif re.fullmatch(r"\d+\.\d+", tok):
                pieces.append(float(tok))
            elif tok.isdigit():
                pieces.append(int(tok))
            elif re.fullmatch(r"[A-Za-z_]\w*", tok):
                pieces.append(self.value(tok))
            else:
                raise AssertionError("cannot evaluate %r" % body)
        if len(pieces) == 1:
            return pieces[0]
        return "".join(str(p) for p in pieces)

    def call(self, name, arg):
        """
        call — a one-parameter function-like macro's value with `arg` (a
        string literal's contents) substituted for its parameter.

        Inputs:
          name — macro name.
          arg  — the argument's text (given as a C string literal).

        Output:
          as expand.
        """
        param, body = self.functions[name]
        literal = '"%s"' % arg.replace("\\", "\\\\").replace('"', '\\"')
        # Token by token, so the parameter's name inside a string literal
        # is left alone (as the preprocessor does).
        return self.expand(" ".join(
            literal if m.group(0) == param else m.group(0)
            for m in TOKEN.finditer(body)))

    def value(self, name):
        """
        value — one macro's value.

        Inputs:
          name — macro name.

        Output:
          as expand.
        """
        return self.expand(self.raw[name])


def c_array(source, name):
    """
    c_array — the text between `name[] = {` and the closing `};`.

    Inputs:
      source — C source without comments.
      name   — array name.

    Output:
      str.
    """
    start = source.index(name + "[] = {")
    return source[start:source.index("};", start)]


class Constants(unittest.TestCase):
    """The Python mirror equals the C module."""

    @classmethod
    def setUpClass(cls):
        """Read and parse the header and the source once."""
        with open(os.path.join(SRC, "shared_db.h"), encoding="utf-8") as f:
            cls.h = Macros(f.read())
        with open(os.path.join(SRC, "shared_db.c"), encoding="utf-8") as f:
            cls.c = strip_comments(f.read())

    def test_header_values(self):
        """Each mirrored #define has the same value in Python."""
        for name, mine in MIRRORED.items():
            with self.subTest(name=name):
                theirs = self.h.value(name)
                self.assertEqual(type(mine), type(theirs))
                self.assertEqual(mine, theirs)
        for name, (mine, args) in MIRRORED_FUNCTIONS.items():
            for arg in args:
                with self.subTest(name=name, arg=arg):
                    self.assertEqual(mine(arg), self.h.call(name, arg))
        # Everything shared_db.py prints under a header name is checked.
        for name, mine in shared_db.constants().items():
            if name.isupper():
                self.assertEqual(mine, self.h.value(name), name)

    def test_every_define_is_mirrored_or_excused(self):
        """No #define of shared_db.h is silently left out of the mirror."""
        covered = set(MIRRORED) | set(MIRRORED_FUNCTIONS) | set(NOT_MIRRORED)
        self.assertEqual(sorted(self.h.names - covered), [],
                         "mirror these in shared_db.py (and MIRRORED) or "
                         "list them in NOT_MIRRORED with the reason")
        self.assertEqual(sorted(covered - self.h.names), [],
                         "no longer in shared_db.h")

    def test_source_tables(self):
        """invariants[], cloud_folders[], backup_policy[], name format."""
        entries = re.findall(r"\{\s*SHARED_DB_FINDING_(\w+)\s*,(.*?)\}",
                             c_array(self.c, "invariants"), re.S)
        self.assertEqual([(k.lower(), self.h.expand(sql))
                          for k, sql in entries], dbcheck.INVARIANTS)
        folders = [c_unescape(lit).decode() for lit in re.findall(
            r'"(?:[^"\\]|\\.)*"', c_array(self.c, "cloud_folders"))]
        self.assertEqual(folders, shared_db.CLOUD_FOLDERS)
        policy = {}
        for row in re.findall(r"\{\s*(SHARED_SETTING_\w+)\s*,([^}]*)\}",
                              c_array(self.c, "backup_policy")):
            vals = [v.strip() for v in row[1].split(",")]
            num = [None if v.startswith("INT64_") else self.h.expand(v)
                   for v in vals]
            policy[self.h.value(row[0])] = (num[0], num[1], num[2],
                                            bool(num[3]))
        self.assertEqual(policy, shared_db.BACKUP_POLICY)
        fmt = re.search(r'strftime\(stamp, sizeof stamp, "([^"]+)"',
                        self.c[self.c.index("publish_backup("):])
        self.assertEqual(fmt.group(1), shared_db.BACKUP_TIME_FORMAT)

    def test_pending_predicate_is_the_one(self):
        """notes_lib, dbcheck and RECIPES.md select pending rows with it."""
        pending = shared_db.SQL_ACTION_PENDING
        self.assertIn(pending, notes_lib.PULL_SQL)
        for path in ("skill/scripts/notes_lib.py", "skill/scripts/dbcheck.py",
                     "skill/reference/RECIPES.md",
                     "skill/reference/SCHEMA.md"):
            with self.subTest(path=path):
                want = pending if path.endswith(".md") else \
                    "shared_db.SQL_ACTION_PENDING"
                self.assertIn(want, read_repo(path))

    def test_fragments_are_never_spelled_again(self):
        """Code uses the constants; docs show a fragment only exactly."""
        for path in CODE_FILES + DOC_FILES:
            text = normalized(read_repo(path))
            for name, pattern, exact in FRAGMENTS:
                for m in re.finditer(pattern, text):
                    with self.subTest(path=path, fragment=name,
                                      at=m.group(0)):
                        self.assertNotIn(path, CODE_FILES,
                                         "use %s's mirror, not a spelling"
                                         % name)
                        # The match must lie inside an exact occurrence.
                        inside = any(
                            o.start() <= m.start() and m.end() <= o.end()
                            for o in re.finditer(re.escape(exact(m)), text))
                        self.assertTrue(inside, "%s spells %s differently: "
                                        "%r" % (path, name, m.group(0)))

    def test_reference_states_the_module_values(self):
        """SCHEMA.md / RECIPES.md show the defaults and fragments exactly."""
        schema = normalized(read_repo("skill/reference/SCHEMA.md"))
        recipes = normalized(read_repo("skill/reference/RECIPES.md"))
        for column, value in (
                ("due_time", shared_db.TASK_DUE_TIME_DEFAULT),
                ("scheduled_duration",
                 shared_db.TASK_SCHEDULED_DURATION_DEFAULT)):
            with self.subTest(column=column):
                self.assertIn("| %s | INTEGER %d |" % (column, value), schema)
        self.assertIn("| title | TEXT '%s' |" % shared_db.NOTE_DEFAULT_TITLE,
                      schema)
        self.assertIn('"%s"' % shared_db.NOTE_DEFAULT_TITLE,
                      read_repo("skill/reference/BNBF.md"))
        for text in (schema, recipes):
            self.assertIn(shared_db.SQL_UNTICK_STATUS, text)
            self.assertIn(shared_db.NOTE_VISIBLE_SQL, text)
        self.assertIn(shared_db.sql_tombstone_where("OLD.task_id"), schema)
        self.assertIn(shared_db.sql_tombstone_where(":task_id"), recipes)


if __name__ == "__main__":
    unittest.main()
