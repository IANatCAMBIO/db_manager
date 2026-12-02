/* ===========================================================================
 * dbtool.c — the shared module (src/shared_db.c) as a command, so the
 * skill's tests use exactly the code the apps use:
 *
 *   dbtool create PATH   create a new, stamped, empty database (schema
 *                        v100) with shared_db_open; PATH must not exist
 *   dbtool check PATH    run shared_db_check (integrity_check) on a
 *                        read-only connection; print one finding per line
 *
 * Exit status: 0 created / healthy, 1 refused, failed or findings,
 * 2 usage.
 * =========================================================================== */

#include "shared_db.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

/*
 * create — the `create` mode.
 *
 * Inputs:
 *   path — database file to create.
 *
 * Output:
 *   exit status.
 */
static int
create(const char *path)
{
    struct stat st;
    if (stat(path, &st) == 0) {
        fprintf(stderr, "dbtool: %s already exists\n", path);
        return 1;
    }
    char *err = NULL;
    shared_db *db = shared_db_open(path, &err);
    if (db == NULL) {
        fprintf(stderr, "dbtool: %s\n", err != NULL ? err : "failed");
        free(err);
        return 1;
    }
    shared_db_close(db);
    return 0;
}

/*
 * check — the `check` mode.
 *
 * Inputs:
 *   path — existing database file.
 *
 * Output:
 *   exit status: 0 no findings, 1 findings or failure.
 */
static int
check(const char *path)
{
    char *err = NULL;
    shared_db *db = shared_db_open_readonly(path, &err);
    if (db == NULL) {
        fprintf(stderr, "dbtool: %s\n", err != NULL ? err : "failed");
        free(err);
        return 1;
    }
    shared_db_findings found;
    int rc = shared_db_check(db, 1, &found, &err);
    if (rc != 0) {
        fprintf(stderr, "dbtool: %s\n", err != NULL ? err : "check failed");
        free(err);
        shared_db_close(db);
        return 1;
    }
    for (size_t i = 0; i < found.count; i++) {
        printf("%d\t%s\n", (int)found.items[i].kind,
               found.items[i].message);
    }
    rc = found.count == 0 ? 0 : 1;
    shared_db_findings_free(&found);
    shared_db_close(db);
    return rc;
}

/*
 * main — dispatch create / check.
 *
 * Inputs:
 *   argc, argv — the command line.
 *
 * Output:
 *   exit status as in the file comment.
 */
int
main(int argc, char **argv)
{
    if (argc == 3 && strcmp(argv[1], "create") == 0) {
        return create(argv[2]);
    }
    if (argc == 3 && strcmp(argv[1], "check") == 0) {
        return check(argv[2]);
    }
    fprintf(stderr, "usage: dbtool create PATH | dbtool check PATH\n");
    return 2;
}
