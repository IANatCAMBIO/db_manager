#!/usr/bin/env python3
"""
run_tests.py — run every skill test (tests/test_*.py) with unittest.

Run through `make test` in skill/, which builds the C helpers and sets
SKILL_TEST_DIR (a scratch directory under skill/dev/test), SKILL_HARNESS
(the C model harness), SKILL_DBTOOL (the shared module as a command) and
CAMBIO_SHARED_DB (a file inside SKILL_TEST_DIR).  Refuses to run unless
both directories are inside dev/test, so neither a test nor a script that
resolves the database path can reach a file outside the sandbox.

Exit status: 0 when every test passed, 1 otherwise.
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    """
    main — check the sandbox variables, put scripts/ and tests/ on the
    path, discover and run the tests.

    Output:
      exit status (0 all passed, 1 failures or a missing sandbox).
    """
    test_dir = os.environ.get("SKILL_TEST_DIR", "")
    shared = os.environ.get("CAMBIO_SHARED_DB", "")
    helpers = [os.environ.get(v, "") for v in ("SKILL_HARNESS",
                                               "SKILL_DBTOOL")]
    if not (test_dir.startswith("/") and "/dev/test" in test_dir
            and shared.startswith(test_dir.rstrip("/") + "/")
            and all(helpers)):
        sys.stderr.write("run_tests.py: run me through `make test` "
                         "(SKILL_TEST_DIR must be under dev/test, "
                         "CAMBIO_SHARED_DB inside it, SKILL_HARNESS and "
                         "SKILL_DBTOOL set)\n")
        return 1
    sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
    sys.path.insert(0, HERE)
    suite = unittest.defaultTestLoader.discover(HERE, pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
