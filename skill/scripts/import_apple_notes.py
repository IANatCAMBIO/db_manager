#!/usr/bin/env python3
"""
import_apple_notes.py — migrate Apple Notes into Notes (the shared
database): a port of notes/tools/import-apple-notes.sh onto notes_lib.

Two phases:
  EXPORT  Notes.app's AppleScript interface writes every note's HTML body,
          its attachments and a manifest (folder path, modified date) into
          a work directory.  macOS asks once for permission to control
          Notes.app.  "Recently Deleted" is skipped.
  IMPORT  each body is converted to text with textutil, attachments that
          are images become PNG (sips) and are appended at the end of the
          note (their inline position is not recoverable), non-image
          attachments are skipped and counted; the note is created with
          its Apple modified date and, as #tags on its bottom line, the
          tag "Apple Notes Import" and every folder on its Apple folder
          path (Work/Clients → Work, Clients), each made a #word as Notes
          writes a given tag (#AppleNotesImport #Work #Clients) — ONE short write
          transaction per note.  '!' lines become
          action items exactly as typed ones do.

A verified backup is taken first, exactly as backup.py takes it (by
default into "backups" beside the database file, or the apps' configured
backup folder; --backup-dir DIR for another place), unless --no-backup.
Re-running imports duplicates: delete the notes tagged #AppleNotesImport
(in the app) first.

Usage:
  import_apple_notes.py [--db PATH] [--backup-dir DIR | --no-backup]
                        [--dest-root NAME] [--from-dir DIR | --export-only DIR]
    --from-dir DIR     import a previous export (skip the AppleScript)
    --export-only DIR  export into DIR and stop (inspect, then --from-dir)
Exit status: 0 done (per-note failures are reported and counted), 1 the
export, the backup or the database failed, 2 usage.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import time

import backup
import bnbf
import notes_lib
import shared_db

DEST_ROOT = "Apple Notes Import"

# The exporter, unchanged from import-apple-notes.sh: walks every account
# and folder (rebuilding nested paths through each folder's containers),
# writes <n>.html, <n>-att<i> and a manifest line "n<TAB>path<TAB>Y-M-D
# H:M:S" per note.
APPLESCRIPT = r'''
on run argv
    set outDir to item 1 of argv
    set counter to 0
    set manifest to ""
    tell application "Notes"
        repeat with acc in accounts
            repeat with f in folders of acc
                set fName to name of f
                if fName is not "Recently Deleted" then
                    set fPath to fName
                    set parentRef to f
                    repeat
                        try
                            set parentRef to container of parentRef
                            if class of parentRef is folder then
                                set fPath to (name of parentRef) & "/" & fPath
                            else
                                exit repeat
                            end if
                        on error
                            exit repeat
                        end try
                    end repeat
                    repeat with n in notes of f
                        set counter to counter + 1
                        set htmlBody to body of n
                        set d to modification date of n
                        set dstr to (year of d as string) & "-" ¬
                            & ((month of d) as integer) & "-" & (day of d) ¬
                            & " " & (hours of d) & ":" & (minutes of d) ¬
                            & ":" & (seconds of d)
                        set p to outDir & "/" & counter & ".html"
                        set fp to open for access (POSIX file p) ¬
                            with write permission
                        set eof of fp to 0
                        write htmlBody to fp as «class utf8»
                        close access fp
                        set attIdx to 0
                        repeat with a in attachments of n
                            set attIdx to attIdx + 1
                            try
                                set ap to outDir & "/" & counter ¬
                                    & "-att" & attIdx
                                save a in POSIX file ap
                            on error
                            end try
                        end repeat
                        set manifest to manifest & counter & tab ¬
                            & fPath & tab & dstr & linefeed
                    end repeat
                end if
            end repeat
        end repeat
    end tell
    set mp to outDir & "/manifest.tsv"
    set fp to open for access (POSIX file mp) with write permission
    set eof of fp to 0
    write manifest to fp as «class utf8»
    close access fp
    return counter
end run
'''


def export(work):
    """
    export — run the AppleScript exporter into `work`, reporting progress
    by counting the .html files as they appear.

    Inputs:
      work — an existing, empty directory.

    Output:
      none; raises RuntimeError when the export failed.
    """
    sys.stderr.write("Exporting from Notes.app (macOS may ask for "
                     "permission)...\n")
    proc = subprocess.Popen(["osascript", "-", work], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL)
    proc.stdin.write(APPLESCRIPT.encode("utf-8"))
    proc.stdin.close()
    while proc.poll() is None:
        n = sum(1 for f in os.listdir(work) if f.endswith(".html"))
        sys.stderr.write("\r  exported %d note(s)..." % n)
        time.sleep(1)
    sys.stderr.write("\n")
    if proc.returncode != 0:
        raise RuntimeError("Notes.app export failed (permission denied?)")


def read_manifest(work):
    """
    read_manifest — the export's manifest lines.

    Inputs:
      work — export directory.

    Output:
      list of (number, folder path, modified "Y-M-D H:M:S" or "").
    """
    path = os.path.join(work, "manifest.tsv")
    if not os.path.isfile(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if parts and parts[0]:
                parts += [""] * (3 - len(parts))
                out.append((parts[0], parts[1], parts[2]))
    return out


def html_to_text(path):
    """
    html_to_text — a note body as plain text (macOS textutil).

    Inputs:
      path — the .html file.

    Output:
      str; raises RuntimeError when textutil fails.
    """
    res = subprocess.run(["textutil", "-convert", "txt", "-stdout", path],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", "replace").strip())
    return res.stdout.decode("utf-8", "replace")


def parse_modified(text):
    """
    parse_modified — the manifest's "Y-M-D H:M:S" (local time, numbers not
    zero-padded) as UNIX seconds.

    Inputs:
      text — the date field.

    Output:
      int, or None when empty or unparsable.
    """
    try:
        return int(time.mktime(time.strptime(text.strip(),
                                             "%Y-%m-%d %H:%M:%S")))
    except ValueError:
        return None


def folder_tags(dest_root, folder):
    """
    folder_tags — the #tag words of an imported note (notes_lib.tag_word):
    the import's own tag, then each component of its Apple folder path (a
    component with no tag character skipped).

    Inputs:
      dest_root — the import's tag.
      folder    — the Apple folder path ("A/B").

    Output:
      list of words.
    """
    words = []
    for name in [dest_root] + folder.split("/"):
        try:
            words.append(notes_lib.tag_word(name))
        except notes_lib.NotesError:
            pass
    return words


def import_one(conn, work, num, folder, modified, dest_root, counts):
    """
    import_one — one note: text, image attachments, its folder_tags,
    modified date — in ONE write transaction.

    Inputs:
      conn      — read-write connection, no transaction open.
      work      — export directory.
      num       — the note's file number.
      folder    — its Apple folder path.
      modified  — its manifest date text.
      dest_root — the import's tag.
      counts    — dict of counters, updated.

    Output:
      none; raises on failure (nothing of this note is written).
    """
    doc = bnbf.Document.from_text(html_to_text(os.path.join(work,
                                                            num + ".html")))
    prefix = num + "-att"
    atts = sorted((f for f in os.listdir(work) if f.startswith(prefix)
                   and f[len(prefix):].isdigit()),
                  key=lambda f: int(f[len(prefix):]))
    images = 0
    for att in atts:
        try:
            doc.append_image(notes_lib.image_to_png(os.path.join(work, att)))
            images += 1
        except notes_lib.NotesError:
            counts["skipped_attachments"] += 1
    with shared_db.write_txn(conn):
        note = notes_lib.create_note(conn, folder_tags(dest_root, folder),
                                     doc)
        stamp = parse_modified(modified)
        if stamp is not None:
            conn.execute("UPDATE notes SET updated_at=? WHERE id=?",
                         (stamp, note["note_id"]))
    counts["images"] += images


def import_all(db_path, work, dest_root):
    """
    import_all — import every manifest entry, one transaction per note.

    Inputs:
      db_path   — database path (None = resolved).
      work      — export directory.
      dest_root — the import's tag.

    Output:
      dict of counts: imported, failed, images, skipped_attachments.
    """
    entries = read_manifest(work)
    counts = {"imported": 0, "failed": 0, "images": 0,
              "skipped_attachments": 0}
    conn = shared_db.open_db(db_path)
    try:
        for k, (num, folder, modified) in enumerate(entries):
            sys.stderr.write("\r  importing %d/%d..." % (k + 1, len(entries)))
            try:
                import_one(conn, work, num, folder, modified, dest_root,
                           counts)
                counts["imported"] += 1
            except Exception as e:     # one bad note must not stop the rest
                counts["failed"] += 1
                sys.stderr.write("\nwarning: note %s (folder %s) not "
                                 "imported: %s\n" % (num, folder, e))
    finally:
        conn.close()
    sys.stderr.write("\n")
    return counts


def main(argv=None):
    """
    main — parse, back up, export (unless --from-dir), import, report.

    Inputs:
      argv — arguments (None = sys.argv[1:]).

    Output:
      exit status (see the module docstring).
    """
    p = argparse.ArgumentParser(prog="import_apple_notes.py")
    p.add_argument("--db")
    p.add_argument("--dest-root", default=DEST_ROOT)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--backup-dir")
    g.add_argument("--no-backup", action="store_true")
    g2 = p.add_mutually_exclusive_group()
    g2.add_argument("--from-dir")
    g2.add_argument("--export-only")
    args = p.parse_args(argv)

    if args.export_only:
        os.makedirs(args.export_only, exist_ok=True)
        try:
            export(args.export_only)
        except RuntimeError as e:
            sys.stderr.write("error: %s\n" % e)
            return 1
        print("exported %d note(s) to %s" % (
            len(read_manifest(args.export_only)), args.export_only))
        return 0
    try:
        if not args.no_backup:
            copy, prune_error = backup.make_backup(args.db, args.backup_dir)
            print("backup: %s" % copy)
            if prune_error is not None:
                sys.stderr.write("warning: retention: %s\n" % prune_error)
        with tempfile.TemporaryDirectory() as tmp:
            work = args.from_dir or tmp
            if not args.from_dir:
                export(work)
            if not read_manifest(work):
                print("No notes exported (empty Notes.app, or permission "
                      "was denied).")
                return 0
            counts = import_all(args.db, work, args.dest_root)
    except (shared_db.SharedDbError, RuntimeError, OSError) as e:
        sys.stderr.write("error: %s\n" % e)
        return 1
    root = folder_tags(args.dest_root, "")
    print("Done: %(imported)d note(s) and %(images)d image(s) imported" %
          counts + (" tagged #%s" % root[0] if root else ""))
    if counts["failed"]:
        print("  %d note(s) failed" % counts["failed"])
    if counts["skipped_attachments"]:
        print("  %d non-image attachment(s) skipped"
              % counts["skipped_attachments"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
