/* Host test harness for the ForgeHand launcher DLL's
   platform independent code. It links fh_cleanup.c,
   fh_sha256.c, fh_path.c and fh_os_posix.c with
   FH_HOST_TEST and exercises them against temporary
   folders it creates and removes itself:

     - SHA-256 against the published test vectors.
     - The cleanup record parser against the record
       shapes the Python handler can write and the
       damaged shapes it must refuse.
     - The two absence stages end to end on staged game
       folders.
     - The trigger's handling of the handler's exit
       codes and of a handler that cannot be started.

   A second mode, "parse <file>", parses one cleanup
   record file with the real parser and prints the
   fields it read, one per line, so the Python suite
   can check the record the handler wrote against what
   the C side reads (the cross-language contract test
   in tests/test_native_harness.py).

   This file is test code only. It is never compiled
   into the DLL. */
#define _POSIX_C_SOURCE 200809L
#define _DEFAULT_SOURCE 1
#include <dirent.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "fh_cleanup.h"
#include "fh_sha256.h"

/* ---------- check counting ---------- */

static int g_checks = 0;
static int g_failures = 0;

#define CHECK(cond)                                                     \
    do {                                                                \
        g_checks++;                                                     \
        if (!(cond)) {                                                  \
            g_failures++;                                               \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);      \
        }                                                               \
    } while (0)

static void check_str_eq(const char *what, const char *got,
                         const char *want)
{
    g_checks++;
    if (got == NULL || strcmp(got, want) != 0) {
        g_failures++;
        printf("FAIL: %s: got \"%s\", want \"%s\"\n", what,
               got == NULL ? "(null)" : got, want);
    }
}

/* ---------- log capture ---------- */

static char g_log[65536];
static size_t g_log_len = 0;

static void capture_log(void *ctx, const char *message)
{
    size_t n = strlen(message);
    (void)ctx;
    if (g_log_len + n + 2 > sizeof(g_log)) {
        return;
    }
    memcpy(g_log + g_log_len, message, n);
    g_log_len += n;
    g_log[g_log_len++] = '\n';
    g_log[g_log_len] = '\0';
}

static void log_reset(void)
{
    g_log_len = 0;
    g_log[0] = '\0';
}

static int log_contains(const char *needle)
{
    return strstr(g_log, needle) != NULL;
}

/* ---------- small file helpers ---------- */

static int write_bytes(const char *path, const void *data, size_t len)
{
    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        return 1;
    }
    if (len > 0 && fwrite(data, 1, len, f) != len) {
        fclose(f);
        return 1;
    }
    return fclose(f) == 0 ? 0 : 1;
}

static int write_text(const char *path, const char *text)
{
    return write_bytes(path, text, strlen(text));
}

static int path_exists(const char *path)
{
    struct stat st;
    return stat(path, &st) == 0;
}

/* 1 when the file at path holds exactly the given bytes. */
static int file_bytes_eq(const char *path, const void *data, size_t len)
{
    FILE *f = fopen(path, "rb");
    uint8_t *buf;
    size_t got;
    int ok;
    if (f == NULL) {
        return 0;
    }
    buf = (uint8_t *)malloc(len + 1);
    if (buf == NULL) {
        fclose(f);
        return 0;
    }
    got = fread(buf, 1, len + 1, f);
    fclose(f);
    ok = got == len && (len == 0 || memcmp(buf, data, len) == 0);
    free(buf);
    return ok;
}

/* 1 when the file at path holds exactly the given text. */
static int file_text_contains(const char *path, const char *needle)
{
    char *text = fh_os_read_all(path, 1024u * 1024u, NULL);
    int found;
    if (text == NULL) {
        return 0;
    }
    found = strstr(text, needle) != NULL;
    fh_os_free(text);
    return found;
}

static int mkdir_one(const char *path)
{
    if (mkdir(path, 0777) == 0) {
        return 0;
    }
    return path_exists(path) ? 0 : 1;
}

/* Create a folder and every missing parent above it. */
static int mkdir_p(char *path)
{
    char *p;
    for (p = path + 1; *p != '\0'; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir_one(path) != 0) {
                return 1;
            }
            *p = '/';
        }
    }
    return mkdir_one(path);
}

static void join(char *dst, size_t cap, const char *dir, const char *name)
{
    (void)snprintf(dst, cap, "%s/%s", dir, name);
}

static void remove_tree(const char *path)
{
    struct stat st;
    if (lstat(path, &st) != 0) {
        return;
    }
    if (S_ISDIR(st.st_mode)) {
        DIR *d = opendir(path);
        if (d != NULL) {
            struct dirent *ent;
            while ((ent = readdir(d)) != NULL) {
                char child[1200];
                if (strcmp(ent->d_name, ".") == 0 ||
                    strcmp(ent->d_name, "..") == 0) {
                    continue;
                }
                join(child, sizeof(child), path, ent->d_name);
                remove_tree(child);
            }
            closedir(d);
        }
        (void)rmdir(path);
    } else {
        (void)unlink(path);
    }
}

/* A fresh temporary root folder for one scenario. The
   caller removes it with remove_tree. */
static int make_root(char *out, size_t cap)
{
    char tmpl[] = "/tmp/fh-harness-XXXXXX";
    if (mkdtemp(tmpl) == NULL) {
        return 1;
    }
    (void)snprintf(out, cap, "%s", tmpl);
    return 0;
}

/* SHA-256 of a memory buffer, through the code under
   test. The known vector suite below pins that code
   against the published digests, so the staged scenarios
   may use it to work out the hashes they record. */
static void sha_of(const void *data, size_t len, char out_hex[65])
{
    fh_sha256_ctx ctx;
    fh_sha256_init(&ctx);
    fh_sha256_update(&ctx, (const uint8_t *)data, len);
    fh_sha256_final(&ctx, out_hex);
}

/* A growable string buffer for building record texts. */
struct sbuf {
    char *data;
    size_t len;
    size_t cap;
};

static void sb_add(struct sbuf *sb, const char *fmt, ...)
{
    va_list ap;
    int n;
    va_start(ap, fmt);
    n = vsnprintf(NULL, 0, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    if (sb->len + (size_t)n + 1 > sb->cap) {
        size_t ncap = sb->cap == 0 ? 1024 : sb->cap;
        while (sb->len + (size_t)n + 1 > ncap) {
            ncap *= 2;
        }
        sb->data = (char *)realloc(sb->data, ncap);
        sb->cap = ncap;
    }
    va_start(ap, fmt);
    (void)vsnprintf(sb->data + sb->len, sb->cap - sb->len, fmt, ap);
    va_end(ap);
    sb->len += (size_t)n;
}

static void sb_free(struct sbuf *sb)
{
    free(sb->data);
    sb->data = NULL;
    sb->len = 0;
    sb->cap = 0;
}

/* ---------- SHA-256 known vectors ---------- */

static void test_sha256_vectors(void)
{
    char hex[65];
    fh_sha256_ctx ctx;

    /* The empty string. */
    fh_sha256_init(&ctx);
    fh_sha256_update(&ctx, (const uint8_t *)"", 0);
    fh_sha256_final(&ctx, hex);
    check_str_eq("sha256 of the empty string", hex,
                 "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b"
                 "7852b855");

    /* "abc". */
    fh_sha256_init(&ctx);
    fh_sha256_update(&ctx, (const uint8_t *)"abc", 3);
    fh_sha256_final(&ctx, hex);
    check_str_eq("sha256 of abc", hex,
                 "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61"
                 "f20015ad");

    /* The 56 byte FIPS 180-4 example message: the length
       sits exactly on the padding boundary, so the final
       block holds nothing but padding. */
    fh_sha256_init(&ctx);
    fh_sha256_update(
        &ctx,
        (const uint8_t *)"abcdbcdecdefdefgefghfghighijhijkijkljklmklmn"
                         "lmnomnopnopq",
        56);
    fh_sha256_final(&ctx, hex);
    check_str_eq("sha256 of the 56 byte message", hex,
                 "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd"
                 "419db06c1");

    /* 1,000,000 bytes of "a", fed in odd sized chunks so
       the streaming buffer boundaries move on every call. */
    {
        static const size_t chunks[] = {1,     3,     17,    999,
                                        65535, 131071, 262143, 7};
        uint8_t *block = (uint8_t *)malloc(262143u);
        size_t fed = 0;
        size_t ci = 0;
        CHECK(block != NULL);
        if (block != NULL) {
            memset(block, 'a', 262143u);
            fh_sha256_init(&ctx);
            while (fed < 1000000u) {
                size_t n = chunks[ci % (sizeof(chunks) / sizeof(chunks[0]))];
                ci++;
                if (n > 1000000u - fed) {
                    n = 1000000u - fed;
                }
                fh_sha256_update(&ctx, block, n);
                fed += n;
            }
            fh_sha256_final(&ctx, hex);
            check_str_eq("sha256 of a million a bytes", hex,
                         "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200"
                         "e046d39ccc7112cd0");
            free(block);
        }
    }

    /* The whole file hasher over a real file. */
    {
        char root[512];
        char path[700];
        CHECK(make_root(root, sizeof(root)) == 0);
        join(path, sizeof(path), root, "abc.bin");
        CHECK(write_text(path, "abc") == 0);
        CHECK(fh_hash_file(path, hex) == 0);
        check_str_eq("fh_hash_file of a file holding abc", hex,
                     "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb41"
                     "0ff61f20015ad");
        remove_tree(root);
    }
}

/* ---------- the cleanup record parser ---------- */

#define VH64                                                            \
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
#define AH64                                                            \
    "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
/* 64 characters, the last one not a hex digit. */
#define BADH64                                                          \
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdeg"

/* One forge entry in the layout the Python writer
   produces (json.dumps with indent=2). */
static void sb_entry(struct sbuf *sb, const char *game_file,
                     const char *backup, const char *vanilla,
                     const char *applied)
{
    sb_add(sb, "    {\n");
    sb_add(sb, "      \"game_file\": \"%s\",\n", game_file);
    sb_add(sb, "      \"backup\": \"%s\",\n", backup);
    sb_add(sb, "      \"vanilla_sha256\": \"%s\",\n", vanilla);
    sb_add(sb, "      \"applied_sha256\": \"%s\"\n", applied);
    sb_add(sb, "    }");
}

/* A whole record holding the given forges list body. */
static char *record_with(const char *version, const char *forges_body)
{
    struct sbuf sb;
    sb.data = NULL;
    sb.len = 0;
    sb.cap = 0;
    sb_add(&sb, "{\n  \"version\": %s,\n  \"game_dir\": \"/game\",\n",
           version);
    sb_add(&sb, "  \"forges\": [%s]\n}\n", forges_body);
    return sb.data;
}

static fh_record *parse_alloc(const char *text, int *rc)
{
    fh_record *rec = (fh_record *)malloc(sizeof(fh_record));
    if (rec == NULL) {
        *rc = -1;
        return NULL;
    }
    *rc = fh_parse_cleanup_record(text, rec);
    return rec;
}

static void test_parser_valid_two_forges(void)
{
    struct sbuf body;
    char *text;
    fh_record *rec;
    int rc = -1;
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    sb_add(&body, ",\n");
    sb_entry(&body, "/game/DataPC_b.forge",
             "/game/ForgeHandData/backups/b.bak", AH64, VH64);
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    rec = parse_alloc(text, &rc);
    CHECK(rc == 0);
    if (rec != NULL && rc == 0) {
        CHECK(rec->count == 2);
        if (rec->count == 2) {
            check_str_eq("entry 0 game_file", rec->forges[0].game_file,
                         "/game/DataPC_a.forge");
            check_str_eq("entry 0 backup", rec->forges[0].backup,
                         "/game/ForgeHandData/backups/a.bak");
            check_str_eq("entry 0 vanilla", rec->forges[0].vanilla_sha256,
                         VH64);
            check_str_eq("entry 0 applied", rec->forges[0].applied_sha256,
                         AH64);
            check_str_eq("entry 1 game_file", rec->forges[1].game_file,
                         "/game/DataPC_b.forge");
            check_str_eq("entry 1 backup", rec->forges[1].backup,
                         "/game/ForgeHandData/backups/b.bak");
            check_str_eq("entry 1 vanilla", rec->forges[1].vanilla_sha256,
                         AH64);
            check_str_eq("entry 1 applied", rec->forges[1].applied_sha256,
                         VH64);
        }
    }
    free(rec);
    free(text);
}

static void test_parser_compact_and_shuffled(void)
{
    /* Compact spacing and a shuffled field order parse
       the same as the pinned layout: the parser looks
       fields up by name inside each entry object. */
    const char *text =
        "{\"forges\":[{\"applied_sha256\":\"" AH64
        "\",\"vanilla_sha256\":\"" VH64
        "\",\"backup\":\"/game/ForgeHandData/backups/a.bak\","
        "\"game_file\":\"/game/DataPC_a.forge\"}],\"version\":2}";
    fh_record *rec;
    int rc = -1;
    rec = parse_alloc(text, &rc);
    CHECK(rc == 0);
    if (rec != NULL && rc == 0) {
        CHECK(rec->count == 1);
        if (rec->count == 1) {
            check_str_eq("compact entry game_file",
                         rec->forges[0].game_file, "/game/DataPC_a.forge");
            check_str_eq("compact entry applied",
                         rec->forges[0].applied_sha256, AH64);
        }
    }
    free(rec);
}

static void test_parser_empty_applied_is_valid(void)
{
    /* A restored forge is recorded with an empty applied
       hash; that shape must parse. */
    struct sbuf body;
    char *text;
    fh_record *rec;
    int rc = -1;
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, "");
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    rec = parse_alloc(text, &rc);
    CHECK(rc == 0);
    if (rec != NULL && rc == 0) {
        CHECK(rec->count == 1);
        if (rec->count == 1) {
            check_str_eq("empty applied stays empty",
                         rec->forges[0].applied_sha256, "");
        }
    }
    free(rec);
    free(text);
}

static void expect_parse_failure(const char *what, const char *text)
{
    fh_record *rec;
    int rc = -1;
    rec = parse_alloc(text, &rc);
    g_checks++;
    if (rc == 0) {
        g_failures++;
        printf("FAIL: %s: the parser accepted a damaged record "
               "(count=%d)\n",
               what, rec == NULL ? -1 : rec->count);
    }
    free(rec);
}

static void test_parser_damaged_shapes(void)
{
    struct sbuf body;
    char *text;

    /* Truncated in the middle of the second entry. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    sb_add(&body, ",\n    {\n      \"game_file\": \"/game/DataPC_b.fo");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("truncated mid entry", text);
    free(text);

    /* Truncated after the first complete entry, with the
       rest of the list and the closing brackets missing. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    {
        struct sbuf whole;
        whole.data = NULL;
        whole.len = 0;
        whole.cap = 0;
        sb_add(&whole, "{\n  \"version\": 2,\n  \"forges\": [%s",
               body.data);
        expect_parse_failure("truncated after one entry", whole.data);
        sb_free(&whole);
    }
    sb_free(&body);

    /* No forges list at all. */
    expect_parse_failure("missing forges list",
                         "{\n  \"version\": 2,\n"
                         "  \"game_dir\": \"/game\"\n}\n");

    /* The forges field of the wrong type. */
    expect_parse_failure("forges as a string",
                         "{\n  \"version\": 2,\n"
                         "  \"forges\": \"none\"\n}\n");
    expect_parse_failure("forges as an object",
                         "{\n  \"version\": 2,\n"
                         "  \"forges\": {}\n}\n");

    /* An entry missing applied_sha256: the settled parser
       requires all four fields per entry, so the whole
       record fails rather than guessing. */
    expect_parse_failure(
        "entry missing applied_sha256",
        "{\n  \"version\": 2,\n  \"forges\": [\n    {\n"
        "      \"game_file\": \"/game/DataPC_a.forge\",\n"
        "      \"backup\": \"/game/ForgeHandData/backups/a.bak\",\n"
        "      \"vanilla_sha256\": \"" VH64 "\"\n    }\n  ]\n}\n");

    /* An entry missing game_file. */
    expect_parse_failure(
        "entry missing game_file",
        "{\n  \"version\": 2,\n  \"forges\": [\n    {\n"
        "      \"backup\": \"/game/ForgeHandData/backups/a.bak\",\n"
        "      \"vanilla_sha256\": \"" VH64 "\",\n"
        "      \"applied_sha256\": \"" AH64 "\"\n    }\n  ]\n}\n");

    /* A garbage applied hash: not empty, not 64 hex. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, "xyz");
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("garbage applied_sha256", text);
    free(text);

    /* An applied hash of the right length but not hex. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, BADH64);
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("non hex applied_sha256", text);
    free(text);

    /* A vanilla hash of the right length but not hex. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", BADH64, AH64);
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("non hex vanilla_sha256", text);
    free(text);

    /* A vanilla hash of the wrong length. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak",
             "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcde",
             AH64);
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("short vanilla_sha256", text);
    free(text);

    /* The wrong record version, and no version at all. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    sb_add(&body, "\n  ");
    text = record_with("1", body.data);
    expect_parse_failure("version 1", text);
    free(text);
    text = record_with("3", body.data);
    expect_parse_failure("version 3", text);
    free(text);
    sb_free(&body);
    expect_parse_failure("no version field",
                         "{\n  \"forges\": []\n}\n");

    /* The version number grammar is strict: a leading
       zero is not the single digit 0, and a value that
       overflows cannot wrap around to the current
       version and pass. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    sb_add(&body, "\n  ");
    text = record_with("02", body.data);
    expect_parse_failure("version with a leading zero", text);
    free(text);
    text = record_with("18446744073709551618", body.data);
    expect_parse_failure("version overflowing to 2", text);
    free(text);
    sb_free(&body);

    /* A raw control character inside a string the parser
       reads fails the record, the same as in a skipped
       string. */
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    sb_entry(&body, "/game/DataPC_a.forge",
             "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    {
        char *bad = (char *)malloc(strlen(text) + 1);
        CHECK(bad != NULL);
        if (bad != NULL) {
            char *hit;
            strcpy(bad, text);
            hit = strstr(bad, "DataPC_a");
            CHECK(hit != NULL);
            if (hit != NULL) {
                hit[7] = '\001';
            }
            expect_parse_failure("raw control character in a "
                                 "read string",
                                 bad);
            free(bad);
        }
    }
    free(text);

    /* Forge fields at the top level only, with no forges
       list: not an entry, and the record must not invent
       one from them. */
    expect_parse_failure("top level forge fields only",
                         "{\n  \"version\": 2,\n"
                         "  \"game_file\": \"/game/DataPC_a.forge\",\n"
                         "  \"backup\": \"/game/ForgeHandData/backups/"
                         "a.bak\",\n"
                         "  \"vanilla_sha256\": \"" VH64 "\",\n"
                         "  \"applied_sha256\": \"" AH64 "\"\n}\n");
}

static void test_parser_forge_cap(void)
{
    /* FH_MAX_FORGES is 1024: a record with that many
       entries parses, and one claiming more is damaged
       and fails whole. */
    struct sbuf body;
    char *text;
    fh_record *rec;
    int rc = -1;
    int i;
    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    for (i = 0; i < 1024; i++) {
        if (i > 0) {
            sb_add(&body, ",\n");
        }
        sb_entry(&body, "/game/DataPC_a.forge",
                 "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    }
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    rec = parse_alloc(text, &rc);
    CHECK(rc == 0);
    if (rec != NULL && rc == 0) {
        CHECK(rec->count == 1024);
    }
    free(rec);
    free(text);

    body.data = NULL;
    body.len = 0;
    body.cap = 0;
    sb_add(&body, "\n");
    for (i = 0; i < 1025; i++) {
        if (i > 0) {
            sb_add(&body, ",\n");
        }
        sb_entry(&body, "/game/DataPC_a.forge",
                 "/game/ForgeHandData/backups/a.bak", VH64, AH64);
    }
    sb_add(&body, "\n  ");
    text = record_with("2", body.data);
    sb_free(&body);
    expect_parse_failure("1025 forges over the cap", text);
    free(text);
}

/* ---------- staged game folders for the absence stages ---------- */

#define FORGE1_LEN 2048u
#define FORGE2_LEN 1500u

struct stage {
    char root[512];
    char game[600];
    fh_paths paths;
    int nforges;
    char forge1[700];
    char backup1[760];
    char forge2[700];
    char backup2[760];
    uint8_t vanilla1[FORGE1_LEN];
    uint8_t applied1[FORGE1_LEN];
    uint8_t unknown1[FORGE1_LEN];
    uint8_t vanilla2[FORGE2_LEN];
    uint8_t applied2[FORGE2_LEN];
    char vanilla1_hex[65];
    char applied1_hex[65];
    char vanilla2_hex[65];
    char applied2_hex[65];
};

/* Stage a game folder: a stand-in dxgi.dll, a
   ForgeHandData folder with verified backups, and the
   byte patterns the scenarios swap around. The game
   files themselves are written by each scenario. */
static void stage_begin(struct stage *st, int nforges)
{
    size_t i;
    char dll[700];
    char backups_dir[700];
    memset(st, 0, sizeof(*st));
    st->nforges = nforges;
    CHECK(make_root(st->root, sizeof(st->root)) == 0);
    join(st->game, sizeof(st->game), st->root, "game");
    CHECK(mkdir_p(st->game) == 0);
    join(dll, sizeof(dll), st->game, "dxgi.dll");
    CHECK(write_text(dll, "stand-in dll bytes") == 0);
    CHECK(fh_paths_from_dll(dll, &st->paths) == 0);
    CHECK(mkdir_p(st->paths.data_dir) == 0);
    join(backups_dir, sizeof(backups_dir), st->paths.data_dir, "backups");
    CHECK(mkdir_p(backups_dir) == 0);
    join(st->forge1, sizeof(st->forge1), st->game, "DataPC_a.forge");
    join(st->backup1, sizeof(st->backup1), backups_dir, "DataPC_a.forge.bak");
    join(st->forge2, sizeof(st->forge2), st->game, "DataPC_b.forge");
    join(st->backup2, sizeof(st->backup2), backups_dir, "DataPC_b.forge.bak");
    for (i = 0; i < FORGE1_LEN; i++) {
        st->vanilla1[i] = (uint8_t)(i * 31u + 7u);
        st->applied1[i] = (uint8_t)(i * 17u + 101u);
        st->unknown1[i] = (uint8_t)(i * 5u + 55u);
    }
    for (i = 0; i < FORGE2_LEN; i++) {
        st->vanilla2[i] = (uint8_t)(i * 13u + 3u);
        st->applied2[i] = (uint8_t)(i * 41u + 77u);
    }
    sha_of(st->vanilla1, FORGE1_LEN, st->vanilla1_hex);
    sha_of(st->applied1, FORGE1_LEN, st->applied1_hex);
    sha_of(st->vanilla2, FORGE2_LEN, st->vanilla2_hex);
    sha_of(st->applied2, FORGE2_LEN, st->applied2_hex);
    CHECK(strcmp(st->vanilla1_hex, st->applied1_hex) != 0);
    CHECK(strcmp(st->vanilla2_hex, st->applied2_hex) != 0);
    CHECK(write_bytes(st->backup1, st->vanilla1, FORGE1_LEN) == 0);
    if (nforges > 1) {
        CHECK(write_bytes(st->backup2, st->vanilla2, FORGE2_LEN) == 0);
    }
}

/* Write the cleanup record for the staged folder, in the
   shape the Python handler writes. applied1_override, when
   not NULL, replaces forge 1's recorded applied hash. */
static void stage_write_record(struct stage *st,
                               const char *applied1_override)
{
    struct sbuf sb;
    sb.data = NULL;
    sb.len = 0;
    sb.cap = 0;
    sb_add(&sb, "{\n  \"version\": 2,\n");
    sb_add(&sb, "  \"game_dir\": \"%s\",\n", st->game);
    sb_add(&sb, "  \"data_dir\": \"%s\",\n", st->paths.data_dir);
    sb_add(&sb, "  \"forges\": [\n");
    sb_entry(&sb, st->forge1, st->backup1, st->vanilla1_hex,
             applied1_override != NULL ? applied1_override
                                       : st->applied1_hex);
    if (st->nforges > 1) {
        sb_add(&sb, ",\n");
        sb_entry(&sb, st->forge2, st->backup2, st->vanilla2_hex,
                 st->applied2_hex);
    }
    sb_add(&sb, "\n  ]\n}\n");
    CHECK(write_text(st->paths.record_path, sb.data) == 0);
    sb_free(&sb);
}

static void stage_write_fresh_mark(struct stage *st)
{
    char stamp[32];
    char mark[128];
    fh_os_utc_stamp(stamp, sizeof(stamp));
    (void)snprintf(mark, sizeof(mark),
                   "%s\nThe ForgeHand program was missing at the "
                   "last launch.\n",
                   stamp);
    CHECK(write_text(st->paths.mark_path, mark) == 0);
}

static void stage_write_aged_mark(struct stage *st)
{
    CHECK(write_text(st->paths.mark_path,
                     "2020-01-01 00:00:00 UTC\nThe ForgeHand program "
                     "was missing at the last launch.\n") == 0);
}

static void stage_end(struct stage *st)
{
    remove_tree(st->root);
}

static void test_stage1_restores_applied_forges(void)
{
    struct stage st;
    stage_begin(&st, 2);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    CHECK(write_bytes(st.forge2, st.applied2, FORGE2_LEN) == 0);
    stage_write_record(&st, NULL);
    log_reset();
    fh_absence_stage1(&st.paths, capture_log, NULL);
    /* Both forges put back to the vanilla bytes. */
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(file_bytes_eq(st.forge2, st.vanilla2, FORGE2_LEN));
    /* The absence is marked, and nothing was removed. */
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.backup2));
    stage_end(&st);
}

static void test_stage1_flipped_applied_hash_writes_no_mark(void)
{
    struct stage st;
    char flipped[65];
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    /* One hex digit of the recorded applied hash flipped:
       still a well shaped hash, but the forge now matches
       neither recorded hash, so it must be skipped. */
    (void)snprintf(flipped, sizeof(flipped), "%s", st.applied1_hex);
    flipped[0] = flipped[0] == '0' ? '1' : '0';
    stage_write_record(&st, flipped);
    log_reset();
    fh_absence_stage1(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.applied1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.backup1));
    stage_end(&st);
}

static void test_stage2_fresh_mark_refuses(void)
{
    struct stage st;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.vanilla1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_fresh_mark(&st);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    /* A mark under 60 seconds old: stage 2 does not run. */
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    CHECK(!path_exists(st.paths.note_path));
    stage_end(&st);
}

static void test_stage2_aged_mark_completes_and_keeps_payload(void)
{
    struct stage st;
    char mods_dir[700];
    char payload[760];
    char journal[760];
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.vanilla1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    join(mods_dir, sizeof(mods_dir), st.paths.data_dir, "Mods");
    CHECK(mkdir_p(mods_dir) == 0);
    join(payload, sizeof(payload), mods_dir, "payload.bin");
    CHECK(write_text(payload, "the user's own mod payload") == 0);
    /* The journal under the name the handler derives for
       this forge (journal-<stem>.json): stage 2's accounted
       deletion removes the journals the record accounts
       for, under exactly those names. */
    join(journal, sizeof(journal), st.paths.data_dir,
         "journal-datapc_a.forge.json");
    CHECK(write_text(journal, "{}") == 0);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    /* State removed, note written, DLL renamed. */
    CHECK(!path_exists(st.paths.record_path));
    CHECK(!path_exists(st.backup1));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(!path_exists(journal));
    CHECK(path_exists(st.paths.note_path));
    CHECK(file_text_contains(st.paths.note_path,
                             "ForgeHand removed itself"));
    CHECK(file_text_contains(st.paths.note_path,
                             "Your mod files were kept"));
    CHECK(!path_exists(st.paths.dll_path));
    CHECK(path_exists(st.paths.disabled_dll_path));
    /* The payload under Mods survives, byte for byte. */
    CHECK(file_bytes_eq(payload, "the user's own mod payload",
                        strlen("the user's own mod payload")));
    CHECK(path_exists(st.paths.data_dir));
    stage_end(&st);
}

static void test_stage2_neither_hash_keeps_everything(void)
{
    struct stage st;
    stage_begin(&st, 1);
    /* The forge holds bytes matching neither hash (the
       game was updated, say). */
    CHECK(write_bytes(st.forge1, st.unknown1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.unknown1, FORGE1_LEN));
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    CHECK(file_text_contains(st.paths.note_path, "not complete"));
    stage_end(&st);
}

static void test_stage2_restores_a_forge_holding_the_build(void)
{
    struct stage st;
    stage_begin(&st, 1);
    /* Stage 1 never restored this forge (it was skipped or
       the file changed between launches): it still holds
       the recorded build at stage 2 time. */
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.record_path));
    CHECK(!path_exists(st.paths.data_dir));
    CHECK(!path_exists(st.paths.dll_path));
    CHECK(path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    stage_end(&st);
}

static void test_stage1_damaged_backup_is_not_swapped_in(void)
{
    struct stage st;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    /* The backup on disk no longer matches the recorded
       vanilla hash: the restore copy is hash checked
       before any swap, so the forge keeps the recorded
       build and no absence is marked. */
    CHECK(write_bytes(st.backup1, st.unknown1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    log_reset();
    fh_absence_stage1(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.applied1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    stage_end(&st);
}

static void test_stage1_missing_game_file_restored_from_backup(void)
{
    struct stage st;
    stage_begin(&st, 1);
    /* No game file at all: a missing file is restored from
       the verified backup, never scored as restored. */
    stage_write_record(&st, NULL);
    log_reset();
    fh_absence_stage1(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(path_exists(st.paths.mark_path));
    stage_end(&st);
}

static void test_stage1_record_pointing_outside_is_refused(void)
{
    struct stage st;
    char outside[600];
    struct sbuf sb;
    stage_begin(&st, 1);
    join(outside, sizeof(outside), st.root, "outside.forge");
    CHECK(write_bytes(outside, st.applied1, FORGE1_LEN) == 0);
    /* A record whose game_file points outside the game
       folder: unusable as a whole, nothing is touched. */
    sb.data = NULL;
    sb.len = 0;
    sb.cap = 0;
    sb_add(&sb, "{\n  \"version\": 2,\n  \"forges\": [\n");
    sb_entry(&sb, outside, st.backup1, st.vanilla1_hex, st.applied1_hex);
    sb_add(&sb, "\n  ]\n}\n");
    CHECK(write_text(st.paths.record_path, sb.data) == 0);
    sb_free(&sb);
    log_reset();
    fh_absence_stage1(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(outside, st.applied1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.backup1));
    stage_end(&st);
}

static void test_trigger_runs_both_stages_in_order(void)
{
    struct stage st;
    int rc;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    /* First launch with the handler missing: stage 1. */
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.dll_path));
    /* Second launch seconds later: the mark is too fresh
       for stage 2, so nothing more happens. */
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    /* Once the mark is old enough, the next launch runs
       stage 2 and finishes the removal. */
    stage_write_aged_mark(&st);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);
    CHECK(!path_exists(st.paths.record_path));
    CHECK(!path_exists(st.paths.dll_path));
    CHECK(path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    stage_end(&st);
}

/* ---------- the trigger with a handler present ---------- */

static void write_handler(struct stage *st, const char *body, int mode)
{
    char dir[700];
    join(dir, sizeof(dir), st->game, "forgehand");
    CHECK(mkdir_p(dir) == 0);
    CHECK(write_text(st->paths.handler_exe, body) == 0);
    CHECK(chmod(st->paths.handler_exe, (mode_t)mode) == 0);
}

static void test_trigger_handler_exit_codes(void)
{
    struct stage st;
    int rc;
    stage_begin(&st, 1);

    write_handler(&st, "#!/bin/sh\nexit 0\n", 0755);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);

    write_handler(&st, "#!/bin/sh\nexit 3\n", 0755);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);

    write_handler(&st, "#!/bin/sh\nexit 1\n", 0755);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_STOP);
    stage_end(&st);
}

static void test_trigger_unstartable_handler_is_not_missing(void)
{
    struct stage st;
    int rc;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    /* The handler file exists but cannot be executed: a
       present but broken handler, not a missing one. The
       launch stops, the absence stages do not run, and the
       applied forge is left exactly as it is. */
    write_handler(&st, "this is not a program\n", 0644);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_STOP);
    CHECK(log_contains("present but could not be started"));
    CHECK(file_bytes_eq(st.forge1, st.applied1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    stage_end(&st);
}

/* ---------- the trigger lock, the handler timeout, and
   the remaining stage 2 scenarios ---------- */

/* Write a lock file for the staged folder carrying a
   stamp age_seconds old (negative for a future stamp),
   in the fractional shape both lock readers parse. */
static void stage_write_lock(struct stage *st, long age_seconds)
{
    unsigned long long now = fh_os_now_epoch_us();
    unsigned long long stamp;
    char text[64];
    if (age_seconds >= 0) {
        stamp = now - (unsigned long long)age_seconds * 1000000ull;
    } else {
        stamp = now + (unsigned long long)(-age_seconds) *
                          1000000ull;
    }
    (void)snprintf(text, sizeof(text), "%llu.%06llu\n",
                   stamp / 1000000ull, stamp % 1000000ull);
    CHECK(write_text(st->paths.lock_path, text) == 0);
}

static void test_lock_fresh_blocks_the_trigger(void)
{
    struct stage st;
    int rc;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    /* A fresh lock (a live run, or another cleanup
       process, holds it): the trigger forwards, no stage
       runs, and nothing advances. */
    stage_write_lock(&st, 0);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);
    CHECK(file_bytes_eq(st.forge1, st.applied1, FORGE1_LEN));
    CHECK(!path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.backup1));
    /* The other holder's lock is left exactly as it was. */
    CHECK(path_exists(st.paths.lock_path));
    stage_end(&st);
}

static void test_lock_stale_is_taken_over(void)
{
    struct stage st;
    int rc;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.applied1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    /* A lock older than the shared 1200 second stale
       window: its run is gone, so the trigger takes the
       lock over and stage 1 proceeds. */
    stage_write_lock(&st, 1300);
    log_reset();
    rc = fh_run_trigger(&st.paths, capture_log, NULL);
    CHECK(rc == FH_TRIGGER_FORWARD);
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.record_path));
    /* The taken over lock was released at the end. */
    CHECK(!path_exists(st.paths.lock_path));
    stage_end(&st);
}

static void test_handler_timeout_is_reported_and_left_running(void)
{
    struct stage st;
    char flag[700];
    unsigned long code = 0;
    unsigned long os_error = 0;
    int timed_out = 0;
    int rc;
    int waited;
    stage_begin(&st, 1);
    join(flag, sizeof(flag), st.root, "handler-finished");
    {
        struct sbuf sb;
        sb.data = NULL;
        sb.len = 0;
        sb.cap = 0;
        sb_add(&sb, "#!/bin/sh\nsleep 2\ntouch '%s'\n", flag);
        write_handler(&st, sb.data, 0755);
        sb_free(&sb);
    }
    /* The run path with a 300 ms cap on a handler that
       sleeps 2 seconds: the timeout is reported, and the
       handler is left running, so it finishes on its own
       afterwards. */
    rc = fh_os_run_sync(st.paths.handler_exe, FH_T("--game"),
                        st.game, FH_T("sync"), st.game, &code,
                        300ul, &timed_out, &os_error);
    CHECK(rc == 2);
    CHECK(timed_out == 1);
    CHECK(!path_exists(flag));
    for (waited = 0; waited < 50 && !path_exists(flag); waited++) {
        fh_os_sleep_ms(100u);
    }
    CHECK(path_exists(flag));
    stage_end(&st);
}

static void test_stage2_mixed_forges_keep_everything(void)
{
    struct stage st;
    uint8_t unknown2[FORGE2_LEN];
    stage_begin(&st, 2);
    /* Forge 1 is proven vanilla; forge 2 holds bytes
       matching neither of its recorded hashes. A stage 2
       that completed on the strength of forge 1 alone
       would delete forge 2's backup, so everything is
       kept. */
    memcpy(unknown2, st.applied2, FORGE2_LEN);
    unknown2[0] = (uint8_t)(unknown2[0] ^ 0xffu);
    CHECK(write_bytes(st.forge1, st.vanilla1, FORGE1_LEN) == 0);
    CHECK(write_bytes(st.forge2, unknown2, FORGE2_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(file_bytes_eq(st.forge1, st.vanilla1, FORGE1_LEN));
    CHECK(file_bytes_eq(st.forge2, unknown2, FORGE2_LEN));
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.backup2));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    CHECK(file_text_contains(st.paths.note_path, "not complete"));
    stage_end(&st);
}

static void test_stage2_unaccounted_file_blocks_removal(void)
{
    struct stage st;
    char stray[700];
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.vanilla1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    /* A file in the data folder that the record and the
       known state names do not account for: nothing is
       deleted, the DLL is not renamed, and the note names
       the file. */
    join(stray, sizeof(stray), st.paths.data_dir, "stray.bin");
    CHECK(write_text(stray, "not ForgeHand state") == 0);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(path_exists(stray));
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    CHECK(file_text_contains(st.paths.note_path, "not complete"));
    CHECK(file_text_contains(st.paths.note_path, "stray.bin"));
    stage_end(&st);

    /* The emptied forge list case: the record lists no
       forges, but an unlisted backup sits in the data
       folder. It blocks completion instead of being swept
       away. */
    stage_begin(&st, 1);
    {
        char *text = record_with("2", "");
        CHECK(write_text(st.paths.record_path, text) == 0);
        free(text);
    }
    stage_write_aged_mark(&st);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(path_exists(st.backup1));
    CHECK(path_exists(st.paths.record_path));
    CHECK(path_exists(st.paths.mark_path));
    CHECK(path_exists(st.paths.dll_path));
    CHECK(!path_exists(st.paths.disabled_dll_path));
    CHECK(path_exists(st.paths.note_path));
    CHECK(file_text_contains(st.paths.note_path, "not complete"));
    CHECK(file_text_contains(st.paths.note_path,
                             "DataPC_a.forge.bak"));
    stage_end(&st);
}

static void test_stage2_two_hundred_files_delete_completely(void)
{
    /* One folder holding 200 accounted files (the backups
       of 200 listed forges, with their journals at the
       data root): stage 2's tree delete removes all of
       them, with no per folder cap dropping any. */
    char root[512];
    char game[600];
    char dll[700];
    fh_paths paths;
    char backups_dir[700];
    struct sbuf sb;
    int i;
    CHECK(make_root(root, sizeof(root)) == 0);
    join(game, sizeof(game), root, "game");
    CHECK(mkdir_p(game) == 0);
    join(dll, sizeof(dll), game, "dxgi.dll");
    CHECK(write_text(dll, "stand-in dll bytes") == 0);
    CHECK(fh_paths_from_dll(dll, &paths) == 0);
    CHECK(mkdir_p(paths.data_dir) == 0);
    join(backups_dir, sizeof(backups_dir), paths.data_dir,
         "backup");
    CHECK(mkdir_p(backups_dir) == 0);
    sb.data = NULL;
    sb.len = 0;
    sb.cap = 0;
    sb_add(&sb, "{\n  \"version\": 2,\n  \"forges\": [\n");
    for (i = 0; i < 200; i++) {
        char rel[64];
        char forge[700];
        char backup[760];
        char journal[760];
        uint8_t bytes[64];
        char hex[65];
        int k;
        (void)snprintf(rel, sizeof(rel), "f%03d.forge", i);
        for (k = 0; k < 64; k++) {
            bytes[k] = (uint8_t)(i * 7 + k);
        }
        sha_of(bytes, sizeof(bytes), hex);
        join(forge, sizeof(forge), game, rel);
        CHECK(write_bytes(forge, bytes, sizeof(bytes)) == 0);
        join(backup, sizeof(backup), backups_dir, rel);
        {
            /* the handler's backup name: <stem>.vanilla */
            char name[96];
            (void)snprintf(name, sizeof(name), "%s.vanilla",
                           rel);
            join(backup, sizeof(backup), backups_dir, name);
        }
        CHECK(write_bytes(backup, bytes, sizeof(bytes)) == 0);
        {
            char name[96];
            (void)snprintf(name, sizeof(name),
                           "journal-%s.json", rel);
            join(journal, sizeof(journal), paths.data_dir,
                 name);
        }
        CHECK(write_text(journal, "{}") == 0);
        if (i > 0) {
            sb_add(&sb, ",\n");
        }
        sb_entry(&sb, forge, backup, hex, "");
    }
    sb_add(&sb, "\n  ]\n}\n");
    CHECK(write_text(paths.record_path, sb.data) == 0);
    sb_free(&sb);
    CHECK(write_text(paths.mark_path,
                     "2020-01-01 00:00:00 UTC\nThe ForgeHand "
                     "program was missing at the last "
                     "launch.\n") == 0);
    log_reset();
    fh_absence_stage2(&paths, capture_log, NULL);
    CHECK(!path_exists(paths.record_path));
    CHECK(!path_exists(paths.mark_path));
    CHECK(!path_exists(paths.data_dir));
    CHECK(!path_exists(dll));
    CHECK(path_exists(paths.disabled_dll_path));
    CHECK(path_exists(paths.note_path));
    CHECK(file_text_contains(paths.note_path,
                             "ForgeHand removed itself"));
    remove_tree(root);
}

static void test_stage2_replaces_a_disabled_leftover(void)
{
    struct stage st;
    stage_begin(&st, 1);
    CHECK(write_bytes(st.forge1, st.vanilla1, FORGE1_LEN) == 0);
    stage_write_record(&st, NULL);
    stage_write_aged_mark(&st);
    /* A leftover under the disabled name from an earlier
       partial removal: the stage 2 rename replaces it
       instead of failing on it. */
    CHECK(write_text(st.paths.disabled_dll_path,
                     "an earlier partial removal") == 0);
    log_reset();
    fh_absence_stage2(&st.paths, capture_log, NULL);
    CHECK(!path_exists(st.paths.dll_path));
    CHECK(path_exists(st.paths.disabled_dll_path));
    CHECK(file_bytes_eq(st.paths.disabled_dll_path,
                        "stand-in dll bytes",
                        strlen("stand-in dll bytes")));
    CHECK(!path_exists(st.paths.record_path));
    stage_end(&st);
}

/* ---------- parse and print mode (the contract test) ---------- */

static int parse_mode(const char *path)
{
    char *text = fh_os_read_all(path, 4u * 1024u * 1024u, NULL);
    fh_record *rec;
    long version = -1;
    int rc;
    int i;
    if (text == NULL) {
        printf("parse=failed\n");
        return 1;
    }
    {
        /* The parser validates the version but does not
           hand it back; read it from the text here so the
           Python side can compare it with what it wrote. */
        const char *p = strstr(text, "\"version\"");
        if (p != NULL) {
            const char *colon = strchr(p + 9, ':');
            if (colon != NULL) {
                version = strtol(colon + 1, NULL, 10);
            }
        }
    }
    rec = (fh_record *)malloc(sizeof(fh_record));
    if (rec == NULL) {
        fh_os_free(text);
        printf("parse=failed\n");
        return 1;
    }
    rc = fh_parse_cleanup_record(text, rec);
    fh_os_free(text);
    if (rc != 0) {
        printf("parse=failed\n");
        free(rec);
        return 1;
    }
    printf("parse=ok\n");
    printf("version=%ld\n", version);
    printf("count=%d\n", rec->count);
    for (i = 0; i < rec->count; i++) {
        printf("forge[%d].game_file=%s\n", i, rec->forges[i].game_file);
        printf("forge[%d].backup=%s\n", i, rec->forges[i].backup);
        printf("forge[%d].vanilla_sha256=%s\n", i,
               rec->forges[i].vanilla_sha256);
        printf("forge[%d].applied_sha256=%s\n", i,
               rec->forges[i].applied_sha256);
    }
    free(rec);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc >= 2 && strcmp(argv[1], "parse") == 0) {
        if (argc < 3) {
            fprintf(stderr, "usage: %s parse <record file>\n", argv[0]);
            return 2;
        }
        return parse_mode(argv[2]);
    }
    test_sha256_vectors();
    test_parser_valid_two_forges();
    test_parser_compact_and_shuffled();
    test_parser_empty_applied_is_valid();
    test_parser_damaged_shapes();
    /* The trigger tests run before any stage 2 scenario
       that completes a removal: a completed stage 2 turns
       logging off for the rest of the process (the DLL
       must not recreate the data folder it just removed),
       and the unstartable handler test reads the log. */
    test_trigger_handler_exit_codes();
    test_trigger_unstartable_handler_is_not_missing();
    test_stage1_restores_applied_forges();
    test_stage1_flipped_applied_hash_writes_no_mark();
    test_stage2_fresh_mark_refuses();
    test_stage2_aged_mark_completes_and_keeps_payload();
    test_stage2_neither_hash_keeps_everything();
    test_stage2_restores_a_forge_holding_the_build();
    test_stage1_damaged_backup_is_not_swapped_in();
    test_stage1_missing_game_file_restored_from_backup();
    test_stage1_record_pointing_outside_is_refused();
    test_trigger_runs_both_stages_in_order();
    test_parser_forge_cap();
    test_lock_fresh_blocks_the_trigger();
    test_lock_stale_is_taken_over();
    test_handler_timeout_is_reported_and_left_running();
    test_stage2_mixed_forges_keep_everything();
    test_stage2_unaccounted_file_blocks_removal();
    test_stage2_two_hundred_files_delete_completely();
    test_stage2_replaces_a_disabled_leftover();
    printf("checks=%d failures=%d\n", g_checks, g_failures);
    return g_failures == 0 ? 0 : 1;
}
