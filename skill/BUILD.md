# Building and testing the cambio_data skill

The scripts are Python 3 standard library only and need no build.  What
is built is the test machinery: two C helpers that let the tests compare
the Python code with the C code the apps run.

## Dependencies

| what | why | how to get it |
|---|---|---|
| Xcode command line tools (clang, git) | compiles the helpers; extracts Notes sources | `xcode-select --install` |
| Python 3.9+ (`zoneinfo`) | the scripts and tests | macOS / MacPorts `python3` |
| MacPorts `glib2`, `pkgconf` | the Notes model code the harness compiles | `sudo port install glib2 pkgconf` |
| MacPorts `sqlite3` | the shared module (`shared_data/build/libshared_db.a`); the harness includes its `shared_db.h` for the default note title | `sudo port install sqlite3` |
| the shared_data repository | the module the tests check the scripts against | a checkout at `../../shared_data` (or set `SHARED_DATA_DIR=`) |
| the notes repository | `bnbf.c` / `document.c` | a checkout at `../../notes` (or set `NOTES_REPO=/path/to/notes/.git`) |

pkg-config is found on `PATH`, else `/opt/local/bin/pkg-config`
(`PKGCONF=` overrides it).

## Targets

| target | does |
|---|---|
| `make` | builds `dev/bin/bnbf_harness` (the Notes model code driven from the command line) and `dev/bin/dbtool` (the shared module: `create` / `check`) |
| `make test` | builds, then runs every test in `tests/` on staged databases under `dev/test/` (`CAMBIO_SHARED_DB` points there, so nothing can reach live data) |
| `make clean` | removes `dev/` |
| `make install` | symlinks this directory to `~/.claude/skills/cambio_data`, where Claude Code finds it (the repository root's `make install` does this too) |
| `make run` | prints what to do instead (the scripts are run by an agent) |

From the repository root, `make test-skill` runs `make -C skill test`
and `make install` installs the app and the skill.

## How the Notes sources are taken

`bnbf.c`, `bnbf.h`, `document.c`, `document.h` are extracted READ-ONLY
with `git show $(NOTES_REF):src/…` into `dev/notes_src/` — not from the
notes working tree, which another work package may be editing.
`NOTES_REF` defaults to `main`.  `dev/notes_src/.notes_ref` records the
ref and the commit it named; when either changes (another `NOTES_REF=`,
or new commits on the branch), the next `make` extracts the sources again
and rebuilds the harness.  When the format and the codec are changed
together, before the Notes change is committed, `make test
NOTES_WORKTREE=/path/to/notes` takes the four files from that working
tree instead (the stamp then records their hash, so an edit there
rebuilds the harness too).

## Platform notes

- macOS only: the location check uses `statfs` (`MNT_LOCAL`), and the
  tests use `sips` to make a JPEG.
- Due dates follow GLib's time-zone rules (see `reference/BNBF.md` §7);
  `test_bnbf.LocalTime` runs the harness under several `$TZ` values.
- The fuzz sizes can be lowered for a quick run:
  `SKILL_FUZZ_BLOBS=300 SKILL_FUZZ_OPS=60 make test`.
- Tests leave `dev/test/` behind for inspection; `make test` empties it
  first, `make clean` removes it.
