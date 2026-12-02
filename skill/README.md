# cambio_data — the agent skill for the camb.io database

An agent skill (for Claude Code) that lets an AI agent read and change the
one SQLite file the Notes app, the Tasks app and camb.io Database Manager
share, directly and safely, while the apps run.  It lives in the
`cambio_db` repository beside the app that keeps the database.  The agent
reads `SKILL.md` (when to use it, the safety protocol) and the
`reference/` pages, queries with SQL and changes note content through the
Python scripts in `scripts/`.

| path | what |
|---|---|
| `SKILL.md` | entry point for the agent: safety protocol, which tool for what |
| `reference/SCHEMA.md` | every table, column, unit, trigger, invariant |
| `reference/RECIPES.md` | tested SQL for common reads and writes |
| `reference/BNBF.md` | the note-content blob, byte by byte |
| `reference/FIRST_AID.md` | symptom → diagnosis → fix |
| `scripts/shared_db.py` | path resolution, refusals, connections, the module's constants |
| `scripts/notes_lib.py` | create / append / edit notes and action items as Notes does |
| `scripts/dbcheck.py` | read-only health check (the module's checks plus the blobs) |
| `scripts/backup.py` | verified backup, the apps' scheme |
| `scripts/bnbf.py` | the blob codec and document model |
| `scripts/import_apple_notes.py` | Apple Notes importer |
| `tests/` | the tests (`make test`) and their two C helpers |

## Installation

Prerequisites: macOS, Python 3.9 or newer (standard library only — the
scripts need no build and no packages).  Building and running the tests
needs more; see BUILD.md.

The skill is installed by making this directory visible to Claude Code as
`~/.claude/skills/cambio_data` (a symlink).  `make install` in the
`cambio_db` repository root does that together with installing the app;
`make install` here does the symlink alone.

## Configuration

None of its own.  The scripts find the database the way the apps do:
`$CAMBIO_SHARED_DB`, else the pointer file
`~/Library/Application Support/camb.io/location`, else
`~/Library/Application Support/camb.io/shared_data.db`
(`python3 scripts/shared_db.py path` prints which).  Backups go where the
apps put theirs (`shared_settings.backup_dir`, else `backups/` beside the
database file).  The scripts never create the database: camb.io Database
Manager does, at its first launch.

## First run

```sh
python3 scripts/shared_db.py path       # which file
python3 scripts/dbcheck.py              # is it healthy?
python3 scripts/notes_lib.py show 1     # one note, as JSON
```

For development, never point the scripts at live data: `make test` runs
everything on staged files under `dev/test/`.
