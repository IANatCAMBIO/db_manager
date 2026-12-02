/* ===========================================================================
 * bnbf_harness.c — drive the Notes app's own BNBF model code (bnbf.c and
 * document.c, taken from the notes repo as the Makefile says) so the
 * skill's Python codec can be checked against it.
 *
 * Modes:
 *   bnbf_harness gen DIR
 *       write one blob per document built through the document API —
 *       every block kind (the tag line too), inline styles, tags, images
 *       (as the rows they are stored in), an attached file, tables,
 *       action lines (uid, done, due) — as DIR/gen-NN.bnbf.
 *   bnbf_harness load FILE...
 *       for every blob FILE: load it (on_document_from_bnbf), write the
 *       re-serialized blob to FILE.c, and print one JSON line with the
 *       load report, title, plain text, tags and action items.
 *   bnbf_harness ops FILE OPS OUT
 *       load FILE, apply the operations listed in OPS (one per line,
 *       tab-separated, text arguments hex-encoded UTF-8), write the blob
 *       to OUT and print one line per operation: 1 applied, 0 refused.
 *       Operations: strike ORD 0|1, due ORD UNIX, text ORD HEX,
 *       append HEX, fromtext HEX (replace the document).
 *
 * Exit status: 0 on success, 2 on a usage or I/O error.
 * =========================================================================== */

#include "document.h"
#include "shared_db.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/*
 * json_str — print `s` as a JSON string literal (UTF-8 passed through,
 * control characters, quote and backslash escaped).
 *
 * Inputs:
 *   s — NUL-terminated UTF-8 (NULL prints null).
 *
 * Output:
 *   none (writes to stdout).
 */
static void
json_str(const gchar *s)
{
    if (s == NULL) {
        fputs("null", stdout);
        return;
    }
    putchar('"');
    for (const guchar *p = (const guchar *)s; *p != '\0'; p++) {
        if (*p == '"' || *p == '\\') {
            printf("\\%c", *p);
        } else if (*p < 0x20) {
            printf("\\u%04x", *p);
        } else {
            putchar(*p);
        }
    }
    putchar('"');
}

/*
 * write_file — write `n` bytes to `path`.
 *
 * Inputs:
 *   path — destination file.
 *   data — bytes.
 *   n    — their count.
 *
 * Output:
 *   TRUE on success, FALSE (with a message on stderr) on failure.
 */
static gboolean
write_file(const gchar *path, const guint8 *data, gsize n)
{
    GError *err = NULL;
    if (!g_file_set_contents(path, (const gchar *)data, (gssize)n, &err)) {
        fprintf(stderr, "bnbf_harness: %s\n", err->message);
        g_error_free(err);
        return FALSE;
    }
    return TRUE;
}

/*
 * save_doc — serialize `doc` to `path`.
 *
 * Inputs:
 *   doc  — the document.
 *   path — destination file.
 *
 * Output:
 *   TRUE on success.
 */
static gboolean
save_doc(const OnDocument *doc, const gchar *path)
{
    gsize n = 0;
    guint8 *blob = on_document_to_bnbf(doc, &n);
    gboolean ok = write_file(path, blob, n);
    g_free(blob);
    return ok;
}

/*
 * para — append a text block of `kind` holding `text` under `flags`.
 *
 * Inputs:
 *   doc   — the document.
 *   kind  — block kind.
 *   text  — its text.
 *   flags — run flags of the whole text.
 *
 * Output:
 *   the new block's index.
 */
static guint
para(OnDocument *doc, OnBlockKind kind, const gchar *text, guint32 flags)
{
    guint at = on_document_n_blocks(doc);
    OnBlock *b = on_block_new_text(kind);
    on_text_append(b->text, text, strlen(text), flags);
    on_document_insert_block(doc, at, b);
    return at;
}

/*
 * styled — append `text` under `flags` to the end of block `i`.
 *
 * Inputs:
 *   doc   — the document.
 *   i     — block index (a text block).
 *   text  — what to append.
 *   flags — its run flags.
 *
 * Output:
 *   none.
 */
static void
styled(OnDocument *doc, guint i, const gchar *text, guint32 flags)
{
    OnText *t = on_document_block(doc, i)->text;
    OnPos pos = { i, -1, t->text->len };
    on_document_insert_text(doc, pos, text, strlen(text), flags);
}

/* A tiny PNG-like payload (the model never decodes it).                    */
static const guint8 fake_png[] = { 0x89, 'P', 'N', 'G', '\r', '\n', 0x1a,
                                   '\n', 0, 0, 0, 0xd, 'I', 'H', 'D', 'R' };

/*
 * gen_docs — build the generated corpus (see the file comment).
 *
 * Inputs:
 *   dir — output directory (exists).
 *
 * Output:
 *   0 on success, 2 on an I/O error.
 */
static int
gen_docs(const gchar *dir)
{
    GPtrArray *docs = g_ptr_array_new();
    GBytes *png = g_bytes_new_static(fake_png, sizeof fake_png);

    /* 0: every block kind, in one note.                                    */
    OnDocument *d = on_document_new();
    styled(d, 0, "Kitchen sink title", 0);
    para(d, ON_BLOCK_H1, "Heading one", 0);
    para(d, ON_BLOCK_H2, "Heading two", 0);
    guint p = para(d, ON_BLOCK_PARA, "plain ", 0);
    styled(d, p, "bold", ON_FMT_BOLD);
    styled(d, p, " ", 0);
    styled(d, p, "italic", ON_FMT_ITALIC);
    styled(d, p, " ", 0);
    styled(d, p, "under", ON_FMT_UNDERLINE);
    styled(d, p, " ", 0);
    styled(d, p, "struck", ON_FMT_STRIKE);
    styled(d, p, " ", 0);
    styled(d, p, "#tag-one", ON_FMT_TAG);
    styled(d, p, " ", 0);
    styled(d, p, "all", ON_FMT_BOLD | ON_FMT_ITALIC | ON_FMT_UNDERLINE);
    para(d, ON_BLOCK_BULLET, "bullet a", 0);
    para(d, ON_BLOCK_BULLET, "bullet b", ON_FMT_BOLD);
    para(d, ON_BLOCK_NUMBER, "first", 0);
    para(d, ON_BLOCK_NUMBER, "second", 0);
    para(d, ON_BLOCK_PARA, "", 0);
    para(d, ON_BLOCK_NUMBER, "restart", 0);
    guint c = para(d, ON_BLOCK_CHECK, "unchecked task", 0);
    guint c2 = para(d, ON_BLOCK_CHECK, "checked task", 0);
    on_document_set_checked(d, c2, TRUE);
    (void)c;
    para(d, ON_BLOCK_CODE, "int main(void)", 0);
    para(d, ON_BLOCK_CODE, "{ return 0; }", 0);
    OnBlock *picture = on_block_new_image(png, 320);
    picture->file_id = 41;               /* stored: the blob names the row */
    on_document_insert_block(d, on_document_n_blocks(d), picture);
    OnBlock *tb = on_block_new_table(2, 3);
    tb->header = TRUE;
    const gchar *cells[] = { "h1", "h2", "h3", "a", "multi\nline", "" };
    for (gint i = 0; i < 6; i++) {
        OnText *t = g_ptr_array_index(tb->cells, i);
        g_string_append(t->text, cells[i]);
        if (t->text->len > 0) {
            OnRun r = { t->text->len, 0 };
            g_array_append_val(t->runs, r);
        }
    }
    on_document_insert_block(d, on_document_n_blocks(d), tb);
    guint inl = para(d, ON_BLOCK_PARA, "before ", 0);
    {
        OnText *t = on_document_block(d, inl)->text;
        gsize off = t->text->len;
        on_text_append(t, ON_OBJ_CHAR, ON_OBJ_CHAR_LEN, 0);
        on_text_add_image(t, off, png, 0);
        g_array_index(t->objects, OnInlineObject, 0).file_id = 42;
        on_text_append(t, " after ", 7, ON_FMT_ITALIC);
        off = t->text->len;
        on_text_append(t, ON_OBJ_CHAR, ON_OBJ_CHAR_LEN, 0);
        on_text_add_file(t, off, 7, "report \xc3\xa9.pdf");
        on_text_append(t, " tail", 5, 0);
    }
    guint a = para(d, ON_BLOCK_PARA, "! open item due 2026-11-05", 0);
    on_document_block(d, a)->action_uid = 7;
    guint a2 = para(d, ON_BLOCK_H2, "!done item", ON_FMT_STRIKE);
    on_document_block(d, a2)->action_uid = 8;
    para(d, ON_BLOCK_PARA, "! due 2026-01-01", 0);
    para(d, ON_BLOCK_PARA, "!", 0);
    para(d, ON_BLOCK_BULLET, "! not an item in a bullet", 0);
    para(d, ON_BLOCK_CODE, "! not an item in code", 0);
    on_document_set_eol_flags(d, 1, ON_FMT_BOLD);
    para(d, ON_BLOCK_H1, "", 0);         /* empty trailing heading         */
    g_ptr_array_add(docs, d);

    /* 1: the empty note.                                                   */
    g_ptr_array_add(docs, on_document_new());

    /* 2: from text, with every line-break spelling and an action item.     */
    g_ptr_array_add(docs, on_document_from_text(
        "Meeting with Stride\r\n! send the report due 10/7/26\r"
        "third line\xe2\x80\xa9" "fourth\n\n! later"));

    /* 3: only an image; 4: only a table; 5: trailing empty code line.      */
    OnBlock *alone = on_block_new_image(png, 0);
    alone->file_id = 43;
    g_ptr_array_add(docs, on_document_new_from_block(alone));
    g_ptr_array_add(docs, on_document_new_from_block(
        on_block_new_table(1, 1)));
    d = on_document_new();
    styled(d, 0, "code below", 0);
    para(d, ON_BLOCK_CODE, "", 0);
    g_ptr_array_add(docs, d);

    /* 6: action rewrites through the operations.                           */
    d = on_document_from_text("Title\n! first item\n!  second item  due "
                              "2026-03-04\n! third");
    on_document_action_strike(d, 0, TRUE);
    on_document_action_due(d, 0, 1785902400);
    on_document_action_text(d, 1, "renamed second");
    on_document_action_strike(d, 2, TRUE);
    on_document_action_strike(d, 2, FALSE);
    on_document_action_due(d, 1, 0);
    g_ptr_array_add(docs, d);

    int rc = 0;
    for (guint i = 0; i < docs->len && rc == 0; i++) {
        gchar *path = g_strdup_printf("%s/gen-%02u.bnbf", dir, i);
        if (!save_doc(g_ptr_array_index(docs, i), path)) {
            rc = 2;
        }
        g_free(path);
    }
    for (guint i = 0; i < docs->len; i++) {
        on_document_free(g_ptr_array_index(docs, i));
    }
    g_ptr_array_free(docs, TRUE);
    g_bytes_unref(png);
    return rc;
}

/*
 * print_summary — one JSON line describing a loaded document.
 *
 * Inputs:
 *   file — the blob's path (echoed).
 *   doc  — the loaded document.
 *   rep  — its load report.
 *
 * Output:
 *   none (writes to stdout).
 */
static void
print_summary(const gchar *file, const OnDocument *doc,
              const OnDocLoadReport *rep)
{
    guint counts[] = {                   /* bnbf.py REPORT_KEYS' order     */
        rep->mixed_para, rep->unknown_flags, rep->bullet_no_prefix,
        rep->number_renumbered, rep->styled_prefix, rep->check_no_space,
        rep->check_no_tag, rep->check_no_box, rep->split_check,
        rep->split_table, rep->image_inline, rep->run_split,
        rep->cr_newlines, rep->action_dup, rep->action_stray,
        rep->stray_tag_line, rep->bad_utf8,
    };
    fputs("{\"file\":", stdout);
    json_str(file);
    fputs(",\"error\":", stdout);
    json_str(rep->error);
    fputs(",\"report\":[", stdout);
    for (gsize i = 0; i < G_N_ELEMENTS(counts); i++) {
        printf("%s%u", i > 0 ? "," : "", counts[i]);
    }
    printf("],\"blocks\":%u,\"title\":", on_document_n_blocks(doc));
    gchar *title = on_document_title(doc, SHARED_DB_NOTE_DEFAULT_TITLE,
                                     ON_TITLE_MAX_CHARS);
    json_str(title);
    g_free(title);
    fputs(",\"plain\":", stdout);
    gchar *plain = on_document_plain_text(doc);
    json_str(plain);
    g_free(plain);
    fputs(",\"tags\":[", stdout);
    GList *tags = on_document_collect_tags(doc);
    for (GList *l = tags; l != NULL; l = l->next) {
        if (l != tags) {
            putchar(',');
        }
        json_str(l->data);
    }
    g_list_free_full(tags, g_free);
    fputs("],\"actions\":[", stdout);
    GArray *blocks = on_document_action_blocks(doc);
    for (guint i = 0; i < blocks->len; i++) {
        guint bi = g_array_index(blocks, guint, i);
        gchar *text = NULL;
        gint64 due = 0;
        gboolean done = FALSE;
        on_document_block_action(doc, bi, &text, &due, &done);
        printf("%s[", i > 0 ? "," : "");
        json_str(text);
        printf(",%lld,%d,%lld,%u]", (long long)due, done ? 1 : 0,
               (long long)on_document_block(doc, bi)->action_uid, bi);
        g_free(text);
    }
    g_array_unref(blocks);
    fputs("]}\n", stdout);
}

/*
 * load_files — the `load` mode over argv[first..argc).
 *
 * Inputs:
 *   argc, argv — the command line.
 *   first      — index of the first FILE.
 *
 * Output:
 *   0 on success, 2 on an I/O error.
 */
static int
load_files(int argc, char **argv, int first)
{
    for (int i = first; i < argc; i++) {
        gchar *data = NULL;
        gsize n = 0;
        GError *err = NULL;
        if (!g_file_get_contents(argv[i], &data, &n, &err)) {
            fprintf(stderr, "bnbf_harness: %s\n", err->message);
            g_error_free(err);
            return 2;
        }
        OnDocLoadReport rep;
        OnDocument *doc = on_document_from_bnbf((const guint8 *)data, n, &rep);
        gchar *out = g_strdup_printf("%s.c", argv[i]);
        gboolean ok = save_doc(doc, out);
        print_summary(argv[i], doc, &rep);
        g_free(out);
        on_document_free(doc);
        g_free(data);
        if (!ok) {
            return 2;
        }
    }
    return 0;
}

/*
 * unhex — decode a hex string into a new NUL-terminated string.
 *
 * Inputs:
 *   hex — even-length hex digits.
 *
 * Output:
 *   new string (g_free it).
 */
static gchar *
unhex(const gchar *hex)
{
    gsize n = strlen(hex) / 2;
    gchar *out = g_malloc(n + 1);
    for (gsize i = 0; i < n; i++) {
        out[i] = (gchar)((g_ascii_xdigit_value(hex[2 * i]) << 4)
                         | g_ascii_xdigit_value(hex[2 * i + 1]));
    }
    out[n] = '\0';
    return out;
}

/*
 * append_text — the reference for the skill's append (bnbf.py
 * Document.append_text, behind `notes_lib.py append`), written on the
 * document API: plain text as PARA blocks starting on a fresh line (an
 * empty last PARA is reused).
 *
 * Inputs:
 *   doc  — the document.
 *   text — the text.
 *
 * Output:
 *   none.
 */
static void
append_text(OnDocument *doc, const gchar *text)
{
    OnDocument *lines = on_document_from_text(text);
    guint at = on_document_n_blocks(doc) - 1;
    OnBlock *last = on_document_block(doc, at);
    if (!(last->kind == ON_BLOCK_PARA && last->text->text->len == 0)) {
        on_document_insert_block(doc, ++at, on_block_new_text(ON_BLOCK_PARA));
    }
    for (guint i = 0; i < on_document_n_blocks(lines); i++) {
        const OnText *t = on_document_block(lines, i)->text;
        OnPos pos = { at, -1, 0 };
        if (i > 0) {
            on_document_insert_block(doc, ++at,
                                     on_block_new_text(ON_BLOCK_PARA));
            pos.block = at;
        }
        on_document_insert_text(doc, pos, t->text->str, t->text->len, 0);
    }
    on_document_free(lines);
}

/*
 * run_ops — the `ops` mode.
 *
 * Inputs:
 *   file — input blob.
 *   ops  — operations file.
 *   out  — output blob path.
 *
 * Output:
 *   0 on success, 2 on an I/O or format error.
 */
static int
run_ops(const gchar *file, const gchar *ops, const gchar *out)
{
    gchar *data = NULL, *script = NULL;
    gsize n = 0;
    if (!g_file_get_contents(file, &data, &n, NULL)
        || !g_file_get_contents(ops, &script, NULL, NULL)) {
        fprintf(stderr, "bnbf_harness: cannot read %s or %s\n", file, ops);
        g_free(data);
        return 2;
    }
    OnDocument *doc = on_document_from_bnbf((const guint8 *)data, n, NULL);
    gchar **lines = g_strsplit(script, "\n", -1);
    for (gchar **l = lines; *l != NULL; l++) {
        if (**l == '\0') {
            continue;
        }
        gchar **f = g_strsplit(*l, "\t", -1);
        gboolean ok = FALSE;
        guint nf = g_strv_length(f);
        if (g_strcmp0(f[0], "strike") == 0 && nf == 3) {
            ok = on_document_action_strike(doc, atoi(f[1]), atoi(f[2]) != 0);
        } else if (g_strcmp0(f[0], "due") == 0 && nf == 3) {
            ok = on_document_action_due(doc, atoi(f[1]),
                                        g_ascii_strtoll(f[2], NULL, 10));
        } else if (g_strcmp0(f[0], "text") == 0 && nf == 3) {
            gchar *t = unhex(f[2]);
            ok = on_document_action_text(doc, atoi(f[1]), t);
            g_free(t);
        } else if (g_strcmp0(f[0], "append") == 0 && nf == 2) {
            gchar *t = unhex(f[1]);
            append_text(doc, t);
            g_free(t);
            ok = TRUE;
        } else if (g_strcmp0(f[0], "fromtext") == 0 && nf == 2) {
            gchar *t = unhex(f[1]);
            on_document_free(doc);
            doc = on_document_from_text(t);
            g_free(t);
            ok = TRUE;
        }
        printf("%d\n", ok ? 1 : 0);
        g_strfreev(f);
    }
    g_strfreev(lines);
    int rc = save_doc(doc, out) ? 0 : 2;
    on_document_free(doc);
    g_free(script);
    g_free(data);
    return rc;
}

/*
 * main — dispatch the mode (see the file comment).
 *
 * Inputs:
 *   argc, argv — the command line.
 *
 * Output:
 *   exit status: 0 ok, 2 usage or I/O error.
 */
int
main(int argc, char **argv)
{
    if (argc == 3 && strcmp(argv[1], "gen") == 0) {
        return gen_docs(argv[2]);
    }
    if (argc >= 3 && strcmp(argv[1], "load") == 0) {
        return load_files(argc, argv, 2);
    }
    if (argc == 5 && strcmp(argv[1], "ops") == 0) {
        return run_ops(argv[2], argv[3], argv[4]);
    }
    fprintf(stderr, "usage: bnbf_harness gen DIR | load FILE... | "
                    "ops FILE OPS OUT\n");
    return 2;
}
