"""
fixture.py — shared helpers for the skill's database tests: fresh current-version
databases made by the C module (dbtool create), the scripts run as an
agent runs them (subprocess, JSON out), the C module's own check
(dbtool check), and the C model's reading of every stored blob.
"""

import json
import os
import sqlite3
import subprocess
import sys
import zlib
import struct

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
TEST_DIR = os.environ.get("SKILL_TEST_DIR", "")
DBTOOL = os.environ.get("SKILL_DBTOOL", "")
HARNESS = os.environ.get("SKILL_HARNESS", "")

_counter = [0]


def new_db(name):
    """
    new_db — a fresh, stamped, empty shared database under the sandbox.

    Inputs:
      name — a label for the file name.

    Output:
      absolute path.
    """
    _counter[0] += 1
    path = os.path.join(TEST_DIR, "%s-%d.db" % (name, _counter[0]))
    subprocess.run([DBTOOL, "create", path], check=True)
    return path


def run(script, *args, stdin=None, expect=0):
    """
    run — a skill script as a subprocess.

    Inputs:
      script — file name in scripts/.
      args   — its arguments.
      stdin  — text fed to stdin, or None.
      expect — the exit status required.

    Output:
      (parsed JSON stdout or the raw text when it is not JSON, stderr).
    """
    res = subprocess.run([sys.executable, "-B",
                          os.path.join(SCRIPTS, script)] + list(args),
                         input=stdin.encode() if stdin is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != expect:
        raise AssertionError("%s %s exited %d (wanted %d): %s%s" % (
            script, args, res.returncode, expect,
            res.stdout.decode(), res.stderr.decode()))
    out = res.stdout.decode()
    try:
        return json.loads(out), res.stderr.decode()
    except ValueError:
        return out, res.stderr.decode()


def lib(db, *args, **kw):
    """
    lib — notes_lib.py against `db`.

    Inputs:
      db   — database path.
      args — the command.
      kw   — passed to run (stdin, expect).

    Output:
      parsed JSON (or stderr text when a failure is expected).
    """
    out, err = run("notes_lib.py", "--db", db, *args, **kw)
    return out if kw.get("expect", 0) == 0 else err


def raw(db):
    """
    raw — a plain sqlite3 connection for assertions and for simulating
    the other app (autocommit; foreign keys ON like the apps).

    Inputs:
      db — database path.

    Output:
      sqlite3.Connection.
    """
    conn = sqlite3.connect(db, isolation_level=None, timeout=5)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def c_check(db):
    """
    c_check — shared_db_check through the C module.

    Inputs:
      db — database path.

    Output:
      list of finding lines ([] when healthy).
    """
    res = subprocess.run([DBTOOL, "check", db], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    lines = [l for l in res.stdout.decode().split("\n") if l]
    if res.returncode != 0 and not lines:
        raise AssertionError("dbtool check failed: " + res.stderr.decode())
    return lines


def c_notes(db):
    """
    c_notes — every note's blob read by the Notes C model (bnbf_harness
    load): its summary and whether the C saver writes the blob back
    byte-identical.

    Inputs:
      db — database path.

    Output:
      dict note id -> (summary dict, identical bool).
    """
    conn = raw(db)
    out = {}
    d = os.path.join(TEST_DIR, "blobs-%d" % _counter[0])
    os.makedirs(d, exist_ok=True)
    rows = conn.execute("SELECT id, content FROM notes").fetchall()
    conn.close()
    paths = []
    for note_id, content in rows:
        p = os.path.join(d, "n%d.bnbf" % note_id)
        with open(p, "wb") as f:
            f.write(content or b"")
        paths.append((note_id, p))
    if not paths:
        return out
    lines = subprocess.run([HARNESS, "load"] + [p for _, p in paths],
                           check=True, stdout=subprocess.PIPE
                           ).stdout.decode().split("\n")
    by_file = {}
    for line in lines:
        if line:
            row = json.loads(line)
            by_file[row.pop("file")] = row
    for note_id, p in paths:
        same = open(p, "rb").read() == open(p + ".c", "rb").read()
        out[note_id] = (by_file[p], same)
    return out


def tiny_png():
    """
    tiny_png — a valid 1x1 PNG built with zlib (no image library needed).

    Output:
      bytes.
    """
    def chunk(kind, data):
        """
        chunk — one PNG chunk: length, type, data and CRC.

        Inputs:
          kind — the 4-byte chunk type.
          data — its data.

        Output:
          bytes.
        """
        body = kind + data
        return struct.pack(">I", len(data)) + body + \
            struct.pack(">I", zlib.crc32(body) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
            + chunk(b"IEND", b""))
