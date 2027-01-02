/* Trigger logic and absence self-clean for the ForgeHand
   launcher DLL. Platform independent: every file, process
   and time call goes through fh_os.h.

   The cleanup record format is the one the Python handler
   pins in write_cleanup_record: json.dumps with indent=2
   and ensure_ascii=True. The parser below is a small
   structural scanner for that record: it checks the top
   level shape, the record version and the forge entries,
   and it does not depend on field order. No JSON library.

   The two stage guarantee: nothing is deleted and the DLL
   is not renamed unless every recorded forge is proven to
   hold the vanilla bytes at that moment. Stage 1 writes
   the absence mark only when every recorded forge ended
   the stage proven vanilla. Stage 2 re-checks every forge
   at stage 2 time (restoring one that still holds the
   recorded build) and removes state and renames the DLL
   only when every forge is proven vanilla after that
   pass. */
#include <stdlib.h>
#include <string.h>
#include "fh_cleanup.h"
#include "fh_sha256.h"

/* The record version the handler stamps now
   (CLEANUP_RECORD_VERSION in handler.py). A record with
   any other version has a shape this code does not know,
   so it is not trusted. */
#define FH_CLEANUP_RECORD_VERSION 2

/* The trigger lock: a file in the data folder, taken with
   an exclusive create and carrying the taker's epoch
   stamp, the same shape as the Python handler's run lock
   (forgehand.lock). One lock rule on both sides: a lock
   younger than LOCK_STALE_SECONDS in handler.py (1200
   seconds, four of the Python holder's five minute
   heartbeats) counts as held; an older one is stale and
   may be taken over. The C holder has no heartbeat
   thread, so it re-stamps the lock before each per-forge
   operation in the absence path instead, which keeps a
   long stage from ever looking dead to the Python side.
   A stamp more than FH_LOCK_FUTURE_SKEW_SECONDS in the
   future is clamped to now before it is aged, on both
   sides, so a clock accident cannot make a lock fresh
   forever. */
#define FH_LOCK_STALE_SECONDS 1200ull
#define FH_LOCK_FUTURE_SKEW_SECONDS 60ull

/* Stage 2 may not run until the absence mark is at least
   this many seconds old, so two processes started in one
   launch wave cannot run stage 1 and stage 2 back to
   back. */
#define FH_MARK_MIN_AGE_SECONDS 60ul

/* How long the trigger waits for the handler to finish.
   Real syncs of a large forge took about 8 minutes in the
   1.x tests, so the cap is generous: 60 minutes. */
#define FH_HANDLER_TIMEOUT_MS (60ul * 60ul * 1000ul)

/* ---------- logging ---------- */

static int fh_logging_off = 0;

void fh_disable_logging(void)
{
    fh_logging_off = 1;
}

int fh_logging_disabled(void)
{
    return fh_logging_off;
}

static void fh_logf(fh_log_fn log, void *ctx, const char *prefix,
                    const fh_char *path)
{
    char buf[FH_MAX_PATH + 256];
    size_t n = 0;
    size_t i;
    if (log == NULL || fh_logging_off) {
        return;
    }
    for (i = 0; prefix[i] != '\0' && n + 1 < sizeof(buf); i++) {
        buf[n++] = prefix[i];
    }
    if (path != NULL) {
        /* Path into the log as UTF-8. On Windows fh_char is
           UTF-16; ASCII passes through, other BMP code
           points are encoded, and a surrogate pair is
           combined first. On POSIX fh_char is already a
           UTF-8 byte and passes through as is. */
#ifdef _WIN32
        size_t j = 0;
        while (path[j] != 0 && n + 4 < sizeof(buf)) {
            unsigned long cp = (unsigned long)(unsigned short)path[j];
            j++;
            if (cp >= 0xd800ul && cp <= 0xdbfful && path[j] != 0) {
                unsigned long lo = (unsigned long)(unsigned short)path[j];
                if (lo >= 0xdc00ul && lo <= 0xdffful) {
                    cp = 0x10000ul + ((cp - 0xd800ul) << 10) +
                         (lo - 0xdc00ul);
                    j++;
                }
            }
            if (cp < 0x80ul) {
                buf[n++] = (char)cp;
            } else if (cp < 0x800ul) {
                buf[n++] = (char)(0xc0ul | (cp >> 6));
                buf[n++] = (char)(0x80ul | (cp & 0x3ful));
            } else if (cp < 0x10000ul) {
                buf[n++] = (char)(0xe0ul | (cp >> 12));
                buf[n++] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
                buf[n++] = (char)(0x80ul | (cp & 0x3ful));
            } else {
                buf[n++] = (char)(0xf0ul | (cp >> 18));
                buf[n++] = (char)(0x80ul | ((cp >> 12) & 0x3ful));
                buf[n++] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
                buf[n++] = (char)(0x80ul | (cp & 0x3ful));
            }
        }
#else
        for (i = 0; path[i] != 0 && n + 1 < sizeof(buf); i++) {
            buf[n++] = (char)path[i];
        }
#endif
    }
    buf[n] = '\0';
    log(ctx, buf);
}

/* Log a line ending in a decimal number (an OS error code
   or an exit code), for the lines that must name one. */
static void fh_log_code(fh_log_fn log, void *ctx, const char *prefix,
                        unsigned long code)
{
    char digits[24];
    char buf[512];
    size_t n = 0;
    size_t i;
    int d = 0;
    if (log == NULL || fh_logging_off) {
        return;
    }
    if (code == 0) {
        digits[d++] = '0';
    }
    while (code > 0 && d < (int)sizeof(digits)) {
        digits[d++] = (char)('0' + (code % 10ul));
        code /= 10ul;
    }
    for (i = 0; prefix[i] != '\0' && n + 1 < sizeof(buf); i++) {
        buf[n++] = prefix[i];
    }
    while (d > 0 && n + 1 < sizeof(buf)) {
        buf[n++] = digits[--d];
    }
    buf[n] = '\0';
    log(ctx, buf);
}

/* ---------- small helpers ---------- */

static int fh_hex_eq(const char *a, const char *b)
{
    /* Hash compare, case folded: the record holds lower
       case hex, and a hand edited record might not. */
    size_t i;
    for (i = 0; a[i] != '\0' && b[i] != '\0'; i++) {
        char ca = a[i];
        char cb = b[i];
        if (ca >= 'A' && ca <= 'F') {
            ca = (char)(ca - 'A' + 'a');
        }
        if (cb >= 'A' && cb <= 'F') {
            cb = (char)(cb - 'A' + 'a');
        }
        if (ca != cb) {
            return 0;
        }
    }
    return a[i] == b[i];
}

static int fh_is_hex_char(char c)
{
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
           (c >= 'A' && c <= 'F');
}

/* A hash field is valid only as exactly 64 hex characters,
   or, when allow_empty is set, as the empty string. */
static int fh_hash_shape_ok(const char *s, int allow_empty)
{
    size_t i;
    size_t n = strlen(s);
    if (n == 0) {
        return allow_empty;
    }
    if (n != 64) {
        return 0;
    }
    for (i = 0; i < n; i++) {
        if (!fh_is_hex_char(s[i])) {
            return 0;
        }
    }
    return 1;
}

int fh_hash_file(const fh_char *path, char out_hex[65])
{
    fh_file *f = fh_os_open_read(path);
    fh_sha256_ctx ctx;
    /* The read buffer lives on the heap: 64 KiB on the
       stack overflowed small game thread stacks. */
    uint8_t *buf = (uint8_t *)malloc(65536u);
    int rc = 1;
    if (f == NULL || buf == NULL) {
        if (f != NULL) {
            fh_os_close(f);
        }
        free(buf);
        return 1;
    }
    fh_sha256_init(&ctx);
    for (;;) {
        size_t n = fh_os_read(f, buf, 65536u);
        if (n == 0) {
            break;
        }
        fh_sha256_update(&ctx, buf, n);
    }
    if (!fh_os_read_error(f)) {
        fh_sha256_final(&ctx, out_hex);
        rc = 0;
    }
    fh_os_close(f);
    free(buf);
    return rc;
}

/* ---------- the cleanup record parser ---------- */

/* Read one string value starting at pos (just past its
   opening quote), decoding backslash escapes and \uXXXX
   sequences into out as fh_char text. Stores the offset
   just past the closing quote in *next. Returns 0 on
   success. */
static int fh_read_value(const char *text, size_t pos, fh_char *out,
                         size_t cap, size_t *next)
{
    size_t n = 0;
    for (;;) {
        unsigned char c = (unsigned char)text[pos];
        unsigned long cp;
        if (c == '\0') {
            return 1;
        }
        if (c == '"') {
            if (n + 1 >= cap) {
                return 1;
            }
            out[n] = 0;
            *next = pos + 1;
            return 0;
        }
        if (c == '\\') {
            unsigned char e = (unsigned char)text[pos + 1];
            pos += 2;
            switch (e) {
            case '"': cp = '"'; break;
            case '\\': cp = '\\'; break;
            case '/': cp = '/'; break;
            case 'b': cp = 8; break;
            case 'f': cp = 12; break;
            case 'n': cp = 10; break;
            case 'r': cp = 13; break;
            case 't': cp = 9; break;
            case 'u': {
                unsigned long v = 0;
                int i;
                for (i = 0; i < 4; i++) {
                    unsigned char h = (unsigned char)text[pos + i];
                    v <<= 4;
                    if (h >= '0' && h <= '9') {
                        v |= (unsigned long)(h - '0');
                    } else if (h >= 'a' && h <= 'f') {
                        v |= (unsigned long)(h - 'a' + 10);
                    } else if (h >= 'A' && h <= 'F') {
                        v |= (unsigned long)(h - 'A' + 10);
                    } else {
                        return 1;
                    }
                }
                pos += 4;
                cp = v;
                if (cp >= 0xd800ul && cp <= 0xdbfful &&
                    text[pos] == '\\' && text[pos + 1] == 'u') {
                    unsigned long lo = 0;
                    int ok = 1;
                    for (i = 0; i < 4; i++) {
                        unsigned char h = (unsigned char)text[pos + 2 + i];
                        lo <<= 4;
                        if (h >= '0' && h <= '9') {
                            lo |= (unsigned long)(h - '0');
                        } else if (h >= 'a' && h <= 'f') {
                            lo |= (unsigned long)(h - 'a' + 10);
                        } else if (h >= 'A' && h <= 'F') {
                            lo |= (unsigned long)(h - 'A' + 10);
                        } else {
                            ok = 0;
                        }
                    }
                    if (ok && lo >= 0xdc00ul && lo <= 0xdffful) {
                        cp = 0x10000ul + ((cp - 0xd800ul) << 10) +
                             (lo - 0xdc00ul);
                        pos += 6;
                    }
                }
                break;
            }
            default:
                return 1;
            }
        } else {
            if (c < 0x20u) {
                /* A raw control character is not valid in
                   a JSON string; the skipped string check
                   rejects it, and a read string is held to
                   the same rule. */
                return 1;
            }
            cp = c;
            pos += 1;
        }
        /* Store the code point as fh_char text. */
#ifdef _WIN32
        if (cp < 0x10000ul) {
            if (n + 1 >= cap) {
                return 1;
            }
            out[n++] = (fh_char)cp;
        } else {
            if (n + 2 >= cap) {
                return 1;
            }
            cp -= 0x10000ul;
            out[n++] = (fh_char)(0xd800ul + (cp >> 10));
            out[n++] = (fh_char)(0xdc00ul + (cp & 0x3fful));
        }
#else
        {
            char enc[4];
            int elen;
            int i;
            if (cp < 0x80ul) {
                enc[0] = (char)cp;
                elen = 1;
            } else if (cp < 0x800ul) {
                enc[0] = (char)(0xc0ul | (cp >> 6));
                enc[1] = (char)(0x80ul | (cp & 0x3ful));
                elen = 2;
            } else if (cp < 0x10000ul) {
                enc[0] = (char)(0xe0ul | (cp >> 12));
                enc[1] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
                enc[2] = (char)(0x80ul | (cp & 0x3ful));
                elen = 3;
            } else {
                enc[0] = (char)(0xf0ul | (cp >> 18));
                enc[1] = (char)(0x80ul | ((cp >> 12) & 0x3ful));
                enc[2] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
                enc[3] = (char)(0x80ul | (cp & 0x3ful));
                elen = 4;
            }
            for (i = 0; i < elen; i++) {
                if (n + 1 >= cap) {
                    return 1;
                }
                out[n++] = (fh_char)enc[i];
            }
        }
#endif
    }
}

/* Copy a decoded fh_char string into a plain char buffer.
   Non ASCII fails: the fields copied this way (keys and
   hashes) are ASCII by shape. */
static int fh_value_to_ascii(const fh_char *in, char *out, size_t cap)
{
    size_t i = 0;
    while (in[i] != 0) {
        if ((unsigned long)in[i] > 127ul || i + 1 >= cap) {
            return 1;
        }
        out[i] = (char)in[i];
        i++;
    }
    out[i] = '\0';
    return 0;
}

static void fh_json_ws(const char *text, size_t *pos)
{
    while (text[*pos] == ' ' || text[*pos] == '\t' ||
           text[*pos] == '\n' || text[*pos] == '\r') {
        (*pos)++;
    }
}

/* Decode the JSON string at *pos (which must sit on its
   opening quote) into out. Advances *pos past the closing
   quote. Returns 0 on success. */
static int fh_json_string(const char *text, size_t *pos, fh_char *out,
                          size_t cap)
{
    size_t next = 0;
    if (text[*pos] != '"') {
        return 1;
    }
    if (fh_read_value(text, *pos + 1, out, cap, &next) != 0) {
        return 1;
    }
    *pos = next;
    return 0;
}

/* Validate and skip the JSON string at *pos without
   decoding it. Returns 0 on success. */
static int fh_json_skip_string(const char *text, size_t *pos)
{
    size_t p = *pos;
    if (text[p] != '"') {
        return 1;
    }
    p++;
    for (;;) {
        unsigned char c = (unsigned char)text[p];
        if (c == '\0' || c < 0x20u) {
            return 1;
        }
        if (c == '"') {
            *pos = p + 1;
            return 0;
        }
        if (c == '\\') {
            unsigned char e = (unsigned char)text[p + 1];
            if (e == 'u') {
                int i;
                for (i = 0; i < 4; i++) {
                    if (!fh_is_hex_char(text[p + 2 + i])) {
                        return 1;
                    }
                }
                p += 6;
            } else if (e == '"' || e == '\\' || e == '/' || e == 'b' ||
                       e == 'f' || e == 'n' || e == 'r' || e == 't') {
                p += 2;
            } else {
                return 1;
            }
        } else {
            p++;
        }
    }
}

/* Validate and skip one JSON value at *pos. Used for
   fields this parser does not read, so an unknown field
   with a broken shape still fails the record. */
static int fh_json_skip_value(const char *text, size_t *pos, int depth)
{
    char c;
    if (depth > 32) {
        return 1;
    }
    fh_json_ws(text, pos);
    c = text[*pos];
    if (c == '"') {
        return fh_json_skip_string(text, pos);
    }
    if (c == '{') {
        (*pos)++;
        fh_json_ws(text, pos);
        if (text[*pos] == '}') {
            (*pos)++;
            return 0;
        }
        for (;;) {
            fh_json_ws(text, pos);
            if (fh_json_skip_string(text, pos) != 0) {
                return 1;
            }
            fh_json_ws(text, pos);
            if (text[*pos] != ':') {
                return 1;
            }
            (*pos)++;
            if (fh_json_skip_value(text, pos, depth + 1) != 0) {
                return 1;
            }
            fh_json_ws(text, pos);
            if (text[*pos] == ',') {
                (*pos)++;
                continue;
            }
            if (text[*pos] == '}') {
                (*pos)++;
                return 0;
            }
            return 1;
        }
    }
    if (c == '[') {
        (*pos)++;
        fh_json_ws(text, pos);
        if (text[*pos] == ']') {
            (*pos)++;
            return 0;
        }
        for (;;) {
            if (fh_json_skip_value(text, pos, depth + 1) != 0) {
                return 1;
            }
            fh_json_ws(text, pos);
            if (text[*pos] == ',') {
                (*pos)++;
                continue;
            }
            if (text[*pos] == ']') {
                (*pos)++;
                return 0;
            }
            return 1;
        }
    }
    if (c == 't') {
        if (strncmp(text + *pos, "true", 4) != 0) {
            return 1;
        }
        *pos += 4;
        return 0;
    }
    if (c == 'f') {
        if (strncmp(text + *pos, "false", 5) != 0) {
            return 1;
        }
        *pos += 5;
        return 0;
    }
    if (c == 'n') {
        if (strncmp(text + *pos, "null", 4) != 0) {
            return 1;
        }
        *pos += 4;
        return 0;
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
        size_t p = *pos;
        if (text[p] == '-') {
            p++;
        }
        if (!(text[p] >= '0' && text[p] <= '9')) {
            return 1;
        }
        while ((text[p] >= '0' && text[p] <= '9') || text[p] == '.' ||
               text[p] == 'e' || text[p] == 'E' || text[p] == '+' ||
               text[p] == '-') {
            p++;
        }
        *pos = p;
        return 0;
    }
    return 1;
}

/* Parse one forge entry object at *pos (on its opening
   brace) into e. The four fields may appear in any order;
   all four must be present exactly once, as strings. */
static int fh_json_forge_entry(const char *text, size_t *pos,
                               fh_forge_entry *e)
{
    fh_char tmp[FH_MAX_PATH];
    fh_char keytmp[128];
    char key[128];
    int seen = 0; /* bits: 1 game_file, 2 backup,
                     4 vanilla_sha256, 8 applied_sha256 */
    fh_json_ws(text, pos);
    if (text[*pos] != '{') {
        return 1;
    }
    (*pos)++;
    fh_json_ws(text, pos);
    if (text[*pos] == '}') {
        return 1; /* an empty entry is missing every field */
    }
    for (;;) {
        fh_json_ws(text, pos);
        if (fh_json_string(text, pos, keytmp, 128) != 0 ||
            fh_value_to_ascii(keytmp, key, sizeof(key)) != 0) {
            return 1;
        }
        fh_json_ws(text, pos);
        if (text[*pos] != ':') {
            return 1;
        }
        (*pos)++;
        fh_json_ws(text, pos);
        if (strcmp(key, "game_file") == 0) {
            if ((seen & 1) != 0 ||
                fh_json_string(text, pos, e->game_file,
                               FH_MAX_PATH) != 0) {
                return 1;
            }
            seen |= 1;
        } else if (strcmp(key, "backup") == 0) {
            if ((seen & 2) != 0 ||
                fh_json_string(text, pos, e->backup,
                               FH_MAX_PATH) != 0) {
                return 1;
            }
            seen |= 2;
        } else if (strcmp(key, "vanilla_sha256") == 0) {
            if ((seen & 4) != 0 ||
                fh_json_string(text, pos, tmp, FH_MAX_PATH) != 0 ||
                fh_value_to_ascii(tmp, e->vanilla_sha256, 65) != 0) {
                return 1;
            }
            seen |= 4;
        } else if (strcmp(key, "applied_sha256") == 0) {
            if ((seen & 8) != 0 ||
                fh_json_string(text, pos, tmp, FH_MAX_PATH) != 0 ||
                fh_value_to_ascii(tmp, e->applied_sha256, 65) != 0) {
                return 1;
            }
            seen |= 8;
        } else {
            if (fh_json_skip_value(text, pos, 0) != 0) {
                return 1;
            }
        }
        fh_json_ws(text, pos);
        if (text[*pos] == ',') {
            (*pos)++;
            continue;
        }
        if (text[*pos] == '}') {
            (*pos)++;
            break;
        }
        return 1;
    }
    if (seen != 15 || e->game_file[0] == 0 || e->backup[0] == 0 ||
        !fh_hash_shape_ok(e->vanilla_sha256, 0) ||
        !fh_hash_shape_ok(e->applied_sha256, 1)) {
        return 1;
    }
    return 0;
}

/* Parse the "forges" list at *pos (on its opening bracket)
   into out. */
static int fh_json_forges(const char *text, size_t *pos, fh_record *out)
{
    fh_json_ws(text, pos);
    if (text[*pos] != '[') {
        return 1;
    }
    (*pos)++;
    fh_json_ws(text, pos);
    if (text[*pos] == ']') {
        (*pos)++;
        return 0;
    }
    for (;;) {
        if (out->count >= FH_MAX_FORGES) {
            return 1;
        }
        if (fh_json_forge_entry(text, pos,
                                &out->forges[out->count]) != 0) {
            return 1;
        }
        out->count++;
        fh_json_ws(text, pos);
        if (text[*pos] == ',') {
            (*pos)++;
            continue;
        }
        if (text[*pos] == ']') {
            (*pos)++;
            return 0;
        }
        return 1;
    }
}

int fh_parse_cleanup_record(const char *text, fh_record *out)
{
    fh_char keytmp[128];
    char key[128];
    size_t pos = 0;
    int seen_version = 0;
    int seen_forges = 0;
    out->count = 0;
    fh_json_ws(text, &pos);
    if (text[pos] != '{') {
        return 1;
    }
    pos++;
    fh_json_ws(text, &pos);
    if (text[pos] == '}') {
        return 1; /* no version and no forges: not a record */
    }
    for (;;) {
        fh_json_ws(text, &pos);
        if (fh_json_string(text, &pos, keytmp, 128) != 0 ||
            fh_value_to_ascii(keytmp, key, sizeof(key)) != 0) {
            return 1;
        }
        fh_json_ws(text, &pos);
        if (text[pos] != ':') {
            return 1;
        }
        pos++;
        fh_json_ws(text, &pos);
        if (strcmp(key, "version") == 0) {
            unsigned long long value = 0;
            int digits = 0;
            if (seen_version) {
                return 1;
            }
            if (text[pos] == '-') {
                return 1;
            }
            /* Strict number grammar for the one field that
               guards the record's shape: decimal digits
               only, no leading zeros except the single
               digit 0, and overflow is a parse failure, so
               a value like 2^64 + 2 cannot wrap around to
               the current version and pass. */
            if (text[pos] == '0' && text[pos + 1] >= '0' &&
                text[pos + 1] <= '9') {
                return 1;
            }
            while (text[pos] >= '0' && text[pos] <= '9') {
                unsigned long long digit =
                    (unsigned long long)(text[pos] - '0');
                if (value >
                    (18446744073709551615ull - digit) / 10ull) {
                    return 1;
                }
                value = value * 10ull + digit;
                digits++;
                pos++;
            }
            if (digits == 0 || text[pos] == '.' || text[pos] == 'e' ||
                text[pos] == 'E' ||
                value != (unsigned long long)FH_CLEANUP_RECORD_VERSION) {
                return 1;
            }
            seen_version = 1;
        } else if (strcmp(key, "forges") == 0) {
            if (seen_forges ||
                fh_json_forges(text, &pos, out) != 0) {
                return 1;
            }
            seen_forges = 1;
        } else {
            if (fh_json_skip_value(text, &pos, 0) != 0) {
                return 1;
            }
        }
        fh_json_ws(text, &pos);
        if (text[pos] == ',') {
            pos++;
            continue;
        }
        if (text[pos] == '}') {
            pos++;
            break;
        }
        return 1;
    }
    fh_json_ws(text, &pos);
    if (text[pos] != '\0' || !seen_version || !seen_forges) {
        return 1;
    }
    return 0;
}

/* ---------- paths ---------- */

int fh_paths_from_dll(const fh_char *dll_path, fh_paths *out)
{
    fh_char forgehand_dir[FH_MAX_PATH];
    if (fh_path_dirname(out->game_dir, FH_MAX_PATH, dll_path) != 0) {
        return 1;
    }
    if (fh_scopy(out->dll_path, FH_MAX_PATH, dll_path) != 0) {
        return 1;
    }
    if (fh_scopy(out->disabled_dll_path, FH_MAX_PATH, dll_path) != 0 ||
        fh_scat(out->disabled_dll_path, FH_MAX_PATH,
                FH_T(".forgehand-disabled")) != 0) {
        return 1;
    }
    if (fh_path_join(forgehand_dir, FH_MAX_PATH, out->game_dir,
                     FH_T("forgehand")) != 0 ||
        fh_path_join(out->handler_exe, FH_MAX_PATH, forgehand_dir,
                     FH_T("forgehand.exe")) != 0) {
        return 1;
    }
    if (fh_path_join(out->data_dir, FH_MAX_PATH, out->game_dir,
                     FH_T("ForgeHandData")) != 0) {
        return 1;
    }
    if (fh_path_join(out->log_path, FH_MAX_PATH, out->data_dir,
                     FH_T("forgehand.log")) != 0 ||
        fh_path_join(out->record_path, FH_MAX_PATH, out->data_dir,
                     FH_T("cleanup.json")) != 0 ||
        fh_path_join(out->mark_path, FH_MAX_PATH, out->data_dir,
                     FH_T("cleanup-absent.txt")) != 0 ||
        fh_path_join(out->lock_path, FH_MAX_PATH, out->data_dir,
                     FH_T("forgehand.lock")) != 0 ||
        fh_path_join(out->note_path, FH_MAX_PATH, out->game_dir,
                     FH_T("ForgeHand-removal.txt")) != 0) {
        return 1;
    }
    return 0;
}

/* Load and validate the cleanup record. Path confinement
   is part of validation: every game_file must resolve
   under the game folder and every backup under the data
   folder, checked before any hash or copy touches them.
   A record failing any check is unusable as a whole.
   Returns 0 on success. */
static int fh_load_record(const fh_paths *paths, fh_record *rec)
{
    char *text = fh_os_read_all(paths->record_path, 4u * 1024u * 1024u,
                                NULL);
    int rc;
    int i;
    if (text == NULL) {
        return 1;
    }
    rc = fh_parse_cleanup_record(text, rec);
    fh_os_free(text);
    if (rc != 0) {
        return 1;
    }
    for (i = 0; i < rec->count; i++) {
        if (!fh_path_is_under(rec->forges[i].game_file,
                              paths->game_dir) ||
            !fh_path_is_under(rec->forges[i].backup,
                              paths->data_dir)) {
            return 1;
        }
    }
    return 0;
}

/* ---------- the trigger lock ---------- */

/* Lock stamps are microseconds since the epoch, written
   as seconds with a decimal fraction and six digits after
   the point, the same shape the Python handler writes
   with f"{time.time()}". Both sides parse both the
   integer and the fractional shape. The fraction gives
   the release check its precision: two stamps minted in
   the same second still differ, so one holder's release
   cannot delete another holder's lock taken in that
   second. */
static void fh_stamp_to_text(unsigned long long us, char *out,
                             size_t cap)
{
    char digits[24];
    unsigned long long secs = us / 1000000ull;
    unsigned long long frac = us % 1000000ull;
    int d = 0;
    size_t n = 0;
    int i;
    if (secs == 0) {
        digits[d++] = '0';
    }
    while (secs > 0 && d < (int)sizeof(digits)) {
        digits[d++] = (char)('0' + (secs % 10ull));
        secs /= 10ull;
    }
    while (d > 0 && n + 1 < cap) {
        out[n++] = digits[--d];
    }
    if (n + 1 < cap) {
        out[n++] = '.';
    }
    {
        char fdigits[6];
        for (i = 5; i >= 0; i--) {
            fdigits[i] = (char)('0' + (int)(frac % 10ull));
            frac /= 10ull;
        }
        for (i = 0; i < 6 && n + 1 < cap; i++) {
            out[n++] = fdigits[i];
        }
    }
    if (n + 1 < cap) {
        out[n++] = '\n';
    }
    out[n] = '\0';
}

/* Parse stamp text (integer seconds, or seconds with a
   decimal fraction) into microseconds since the epoch.
   Returns 0 on success. */
static int fh_stamp_parse(const char *text,
                          unsigned long long *out)
{
    unsigned long long secs = 0;
    unsigned long long frac = 0;
    int digits = 0;
    int fdigits = 0;
    size_t i = 0;
    while (text[i] >= '0' && text[i] <= '9') {
        unsigned long long digit =
            (unsigned long long)(text[i] - '0');
        if (secs > (18446744073709551615ull - digit) / 10ull) {
            return 1;
        }
        secs = secs * 10ull + digit;
        digits++;
        i++;
    }
    if (digits == 0) {
        return 1;
    }
    if (text[i] == '.') {
        i++;
        while (text[i] >= '0' && text[i] <= '9') {
            if (fdigits < 6) {
                frac = frac * 10ull +
                       (unsigned long long)(text[i] - '0');
                fdigits++;
            }
            i++;
        }
        while (fdigits < 6) {
            frac *= 10ull;
            fdigits++;
        }
    }
    if (secs > 18446744073709551615ull / 1000000ull) {
        return 1;
    }
    *out = secs * 1000000ull + frac;
    return 0;
}

/* Read the stamp a lock file carries, in microseconds.
   The stamp is the epoch text the taker wrote; when it
   cannot be read, the file's write time stands in, the
   same fallback the Python handler's run lock uses.
   Returns 0 on success. */
static int fh_lock_stamp(const fh_paths *paths,
                         unsigned long long *out)
{
    char *text = fh_os_read_all(paths->lock_path, 64u, NULL);
    if (text != NULL) {
        int rc = fh_stamp_parse(text, out);
        fh_os_free(text);
        if (rc == 0) {
            return 0;
        }
    }
    {
        unsigned long mtime = 0;
        if (fh_os_file_mtime_epoch(paths->lock_path, &mtime) != 0) {
            return 1;
        }
        *out = (unsigned long long)mtime * 1000000ull;
        return 0;
    }
}

/* Age a stamp against now: a stamp more than the skew
   allowance in the future is clamped to now first, so it
   ages from now instead of staying fresh forever. The
   Python run lock applies the same clamp. */
static unsigned long long fh_stamp_clamped(
    unsigned long long stamp, unsigned long long now)
{
    if (stamp > now &&
        stamp - now > FH_LOCK_FUTURE_SKEW_SECONDS * 1000000ull) {
        return now;
    }
    return stamp;
}

/* 1 when a lock file exists and counts as fresh: its
   stamp (clamped) and its write time are not both older
   than the stale window. fh_lock_stamp already falls
   back to the write time when the stamp cannot be read,
   so a lock is stale only when the stamp it yields and
   the write time behind it are both old. */
static int fh_lock_is_fresh(const fh_paths *paths)
{
    unsigned long long stamp;
    unsigned long long now;
    if (!fh_os_exists(paths->lock_path)) {
        return 0;
    }
    if (fh_lock_stamp(paths, &stamp) != 0) {
        return 1; /* no stamp and no write time: treat as held */
    }
    now = fh_os_now_epoch_us();
    stamp = fh_stamp_clamped(stamp, now);
    if (stamp >= now) {
        return 1;
    }
    return (now - stamp) <
           FH_LOCK_STALE_SECONDS * 1000000ull;
}

/* The lock this process holds on the absence path, kept
   so the stages can re-stamp it as they work. Zero when
   this process holds no lock. */
static unsigned long long fh_held_lock_stamp = 0;

/* The C holder's heartbeat: re-stamp a lock this process
   holds before the next piece of work, so a stage that
   runs longer than the stale window is never mistaken
   for a dead run. The stamp is replaced only when the
   file still carries this process's own stamp; a lock
   taken over in the meantime is left alone. */
static void fh_lock_heartbeat(const fh_paths *paths)
{
    unsigned long long current;
    unsigned long long now;
    char content[40];
    if (fh_held_lock_stamp == 0) {
        return;
    }
    if (fh_lock_stamp(paths, &current) != 0 ||
        current != fh_held_lock_stamp) {
        return;
    }
    now = fh_os_now_epoch_us();
    if (now == fh_held_lock_stamp) {
        now++;
    }
    fh_stamp_to_text(now, content, sizeof(content));
    if (fh_os_write_file(paths->lock_path, content,
                         strlen(content)) == 0) {
        fh_held_lock_stamp = now;
    }
}

/* Take the trigger lock. Returns 0 when taken (the stamp
   is stored in *mine), 1 when a fresh lock is held by
   another process, 2 on any other failure. A stale lock
   is removed and the exclusive create retried, so two
   processes taking over at once still produce one winner. */
static int fh_lock_acquire(const fh_paths *paths,
                           unsigned long long *mine)
{
    int attempt;
    for (attempt = 0; attempt < 4; attempt++) {
        unsigned long long now = fh_os_now_epoch_us();
        char content[40];
        int rc;
        fh_stamp_to_text(now, content, sizeof(content));
        rc = fh_os_create_exclusive(paths->lock_path, content,
                                    strlen(content));
        if (rc == 0) {
            *mine = now;
            fh_held_lock_stamp = now;
            return 0;
        }
        if (rc == 2) {
            return 2;
        }
        if (fh_lock_is_fresh(paths)) {
            return 1;
        }
        fh_os_delete_file(paths->lock_path); /* stale: take over */
    }
    return 1;
}

/* Release the trigger lock, and only when the file still
   carries this process's own stamp, so a lock that was
   taken over in the meantime is never removed from under
   its new holder. */
static void fh_lock_release(const fh_paths *paths,
                            unsigned long long mine)
{
    unsigned long long stamp;
    /* The heartbeat may have re-stamped the lock since it
       was taken; the stamp to compare against is the
       latest one this process wrote, not the first. */
    unsigned long long own =
        fh_held_lock_stamp != 0 ? fh_held_lock_stamp : mine;
    fh_held_lock_stamp = 0;
    if (fh_lock_stamp(paths, &stamp) == 0 && stamp == own) {
        fh_os_delete_file(paths->lock_path);
    }
}

/* ---------- the absence mark ---------- */

/* Days from civil date, Howard Hinnant's algorithm, for
   turning the mark's written UTC stamp back into an epoch
   second count. */
static long fh_days_from_civil(long y, long m, long d)
{
    long era;
    long yoe;
    long doy;
    long doe;
    y -= (m <= 2) ? 1 : 0;
    era = (y >= 0 ? y : y - 399) / 400;
    yoe = y - era * 400;
    doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + doe - 719468;
}

/* Parse a "YYYY-MM-DD HH:MM:SS" stamp at the start of the
   mark file into an epoch second count. Returns 0 on
   success. */
static int fh_mark_stamp_epoch(const char *text, unsigned long *out)
{
    static const int base_at[6] = {0, 5, 8, 11, 14, 17};
    long v[6];
    int g;
    if (text[4] != '-' || text[7] != '-' || text[10] != ' ' ||
        text[13] != ':' || text[16] != ':') {
        return 1;
    }
    for (g = 0; g < 6; g++) {
        int ndigits = (g == 0) ? 4 : 2;
        int k;
        long value = 0;
        for (k = 0; k < ndigits; k++) {
            char c = text[base_at[g] + k];
            if (c < '0' || c > '9') {
                return 1;
            }
            value = value * 10 + (c - '0');
        }
        v[g] = value;
    }
    if (v[1] < 1 || v[1] > 12 || v[2] < 1 || v[2] > 31 ||
        v[3] > 23 || v[4] > 59 || v[5] > 60) {
        return 1;
    }
    {
        long days = fh_days_from_civil(v[0], v[1], v[2]);
        long epoch = days * 86400 + v[3] * 3600 + v[4] * 60 + v[5];
        if (epoch < 0) {
            return 1;
        }
        *out = (unsigned long)epoch;
    }
    return 0;
}

/* The age of the absence mark in seconds. The stamp
   written into the mark is used first; the file's write
   time stands in when the stamp cannot be read (a mark
   written by an older build, for example). Returns 0 on
   success. */
static int fh_mark_age_seconds(const fh_paths *paths,
                               unsigned long *out)
{
    unsigned long stamp = 0;
    unsigned long now = fh_os_now_epoch();
    char *text = fh_os_read_all(paths->mark_path, 256u, NULL);
    int have = 0;
    if (text != NULL) {
        have = fh_mark_stamp_epoch(text, &stamp) == 0;
        fh_os_free(text);
    }
    if (!have) {
        if (fh_os_file_mtime_epoch(paths->mark_path, &stamp) != 0) {
            return 1;
        }
    }
    *out = (stamp >= now) ? 0ul : (now - stamp);
    return 0;
}

/* ---------- restoring one forge ---------- */

/* Per forge outcomes, shared by both stages and used for
   the removal note's per forge lines. */
#define FH_OUT_ALREADY 0  /* already held the vanilla bytes */
#define FH_OUT_RESTORED 1 /* put back from the backup now */
#define FH_OUT_SKIP_UNKNOWN 2 /* matches neither recorded hash */
#define FH_OUT_SKIP_CHECK 3   /* the file could not be checked */
#define FH_OUT_SKIP_MISSING 4 /* missing, and not put back */
#define FH_OUT_SKIP_BACKUP 5  /* the backup did not check out */
#define FH_OUT_SKIP_COPY 6    /* the swap could not be finished */

/* Put the verified backup bytes at tmp (a temp next to the
   game file), then replace the game file with tmp in one
   rename and check the result. The copy flushes its
   buffers before it is closed (inside fh_os_copy_file),
   so the post swap hash is not read only from cache. On a
   failed replace the verified temp is kept next to the
   game file, where a later run can complete the swap.
   Returns 0 when the game file holds the vanilla bytes
   afterwards. */
static int fh_swap_in_backup(const fh_forge_entry *e,
                             const fh_char *tmp, fh_log_fn log,
                             void *log_ctx, int *detail)
{
    char current[65];
    if (fh_os_exists(tmp)) {
        fh_os_delete_file(tmp);
    }
    if (fh_os_copy_file(e->backup, tmp) != 0) {
        fh_logf(log, log_ctx,
                "launcher dll: the backup for a game file could "
                "not be copied, so that file was left as it is: ",
                e->game_file);
        fh_os_delete_file(tmp);
        *detail = FH_OUT_SKIP_COPY;
        return 1;
    }
    if (fh_hash_file(tmp, current) != 0 ||
        !fh_hex_eq(current, e->vanilla_sha256)) {
        fh_logf(log, log_ctx,
                "launcher dll: the copied backup for a game file "
                "did not check out, so that file was left as it "
                "is: ", e->game_file);
        fh_os_delete_file(tmp);
        *detail = FH_OUT_SKIP_COPY;
        return 1;
    }
    if (fh_os_replace_file(tmp, e->game_file) != 0) {
        fh_logf(log, log_ctx,
                "launcher dll: the restored copy could not be "
                "moved over a game file. The game file was not "
                "replaced, and the verified copy was kept next "
                "to it under the name below so a later launch "
                "can finish the swap: ", tmp);
        *detail = FH_OUT_SKIP_COPY;
        return 1;
    }
    if (fh_hash_file(e->game_file, current) != 0 ||
        !fh_hex_eq(current, e->vanilla_sha256)) {
        fh_logf(log, log_ctx,
                "launcher dll: a restored game file did not "
                "check out after the swap: ", e->game_file);
        *detail = FH_OUT_SKIP_CHECK;
        return 1;
    }
    fh_logf(log, log_ctx,
            "launcher dll: a game file was put back to the "
            "original bytes from its backup: ", e->game_file);
    *detail = FH_OUT_RESTORED;
    return 0;
}

/* Restore one forge. Returns 0 when the game file holds
   the vanilla bytes when the call ends (already there, or
   put back), 1 when the forge was skipped. The outcome
   detail is stored in *detail when it is not NULL. */
static int fh_restore_one(const fh_forge_entry *e, fh_log_fn log,
                          void *log_ctx, int *detail)
{
    char current[65];
    char backup_hash[65];
    fh_char tmp[FH_MAX_PATH];
    int local_detail = FH_OUT_SKIP_UNKNOWN;
    if (detail == NULL) {
        detail = &local_detail;
    }
    if (fh_scopy(tmp, FH_MAX_PATH, e->game_file) != 0 ||
        fh_scat(tmp, FH_MAX_PATH, FH_T(".forgehand-new")) != 0) {
        *detail = FH_OUT_SKIP_COPY;
        return 1;
    }
    if (!fh_os_exists(e->game_file)) {
        /* A missing game file is never scored as nothing to
           restore. A verified temp left by an interrupted
           swap is completed first; otherwise the verified
           backup is put back, the same recovery the Python
           handler's _recover performs. */
        if (fh_os_exists(tmp) &&
            fh_hash_file(tmp, current) == 0 &&
            fh_hex_eq(current, e->vanilla_sha256)) {
            if (fh_os_replace_file(tmp, e->game_file) == 0 &&
                fh_hash_file(e->game_file, current) == 0 &&
                fh_hex_eq(current, e->vanilla_sha256)) {
                fh_logf(log, log_ctx,
                        "launcher dll: a game file was missing "
                        "and a verified restored copy was waiting "
                        "next to it, so that copy was put in "
                        "place: ", e->game_file);
                *detail = FH_OUT_RESTORED;
                return 0;
            }
        }
        if (!fh_os_exists(e->backup)) {
            fh_logf(log, log_ctx,
                    "launcher dll: a recorded game file is "
                    "missing and its backup is missing too, so "
                    "it could not be put back: ", e->game_file);
            *detail = FH_OUT_SKIP_MISSING;
            return 1;
        }
        if (fh_hash_file(e->backup, backup_hash) != 0 ||
            !fh_hex_eq(backup_hash, e->vanilla_sha256)) {
            fh_logf(log, log_ctx,
                    "launcher dll: a recorded game file is "
                    "missing and its backup does not match the "
                    "recorded original hash, so it could not be "
                    "put back: ", e->game_file);
            *detail = FH_OUT_SKIP_MISSING;
            return 1;
        }
        return fh_swap_in_backup(e, tmp, log, log_ctx, detail);
    }
    if (fh_hash_file(e->game_file, current) != 0) {
        fh_logf(log, log_ctx,
                "launcher dll: a game file could not be checked, "
                "so it was left as it is: ", e->game_file);
        *detail = FH_OUT_SKIP_CHECK;
        return 1;
    }
    if (fh_hex_eq(current, e->vanilla_sha256)) {
        fh_logf(log, log_ctx,
                "launcher dll: a game file already holds the "
                "original bytes, so it was left as it is: ",
                e->game_file);
        *detail = FH_OUT_ALREADY;
        return 0;
    }
    if (e->applied_sha256[0] == '\0' ||
        !fh_hex_eq(current, e->applied_sha256)) {
        fh_logf(log, log_ctx,
                "launcher dll: a game file matches neither the "
                "original nor the ForgeHand build on record (the "
                "game may have been updated or repaired), so it "
                "was left exactly as it is: ", e->game_file);
        *detail = FH_OUT_SKIP_UNKNOWN;
        return 1;
    }
    if (!fh_os_exists(e->backup)) {
        fh_logf(log, log_ctx,
                "launcher dll: the backup for a game file is "
                "missing, so that file was left as it is: ",
                e->game_file);
        *detail = FH_OUT_SKIP_BACKUP;
        return 1;
    }
    if (fh_hash_file(e->backup, backup_hash) != 0 ||
        !fh_hex_eq(backup_hash, e->vanilla_sha256)) {
        fh_logf(log, log_ctx,
                "launcher dll: the backup for a game file does "
                "not match the recorded original hash, so that "
                "file was left as it is: ", e->game_file);
        *detail = FH_OUT_SKIP_BACKUP;
        return 1;
    }
    return fh_swap_in_backup(e, tmp, log, log_ctx, detail);
}

/* ---------- stage 1: restore, keep everything ---------- */

void fh_absence_stage1(const fh_paths *paths, fh_log_fn log, void *log_ctx)
{
    /* The parsed record lives on the heap: at up to
       FH_MAX_FORGES entries of two full paths it is far too
       large for a game thread stack. */
    fh_record *rec = (fh_record *)malloc(sizeof(fh_record));
    int i;
    int all_vanilla = 1;
    if (rec == NULL) {
        return;
    }
    if (fh_load_record(paths, rec) != 0) {
        fh_logf(log, log_ctx,
                "launcher dll: the ForgeHand program is missing "
                "and the cleanup record could not be used, so no "
                "game files were changed, no absence was marked, "
                "and the backups and records were left in place "
                "for the next launch.", NULL);
        free(rec);
        return;
    }
    for (i = 0; i < rec->count; i++) {
        fh_lock_heartbeat(paths);
        if (fh_restore_one(&rec->forges[i], log, log_ctx, NULL) != 0) {
            all_vanilla = 0;
        }
    }
    free(rec);
    if (!all_vanilla) {
        fh_logf(log, log_ctx,
                "launcher dll: the ForgeHand program is missing, "
                "but at least one game file could not be proven "
                "to hold the original bytes, so no absence was "
                "marked. ForgeHand's own files were kept and "
                "the check will run again on the next launch.",
                NULL);
        return;
    }
    /* Every recorded forge ended the stage proven vanilla:
       only now is this launch counted as an absence. The
       mark carries the UTC stamp of when it was written,
       which stage 2 later checks for a minimum age. */
    {
        char stamp[32];
        char mark[96];
        size_t n = 0;
        size_t k;
        fh_os_utc_stamp(stamp, sizeof(stamp));
        for (k = 0; stamp[k] != '\0' && n + 1 < sizeof(mark); k++) {
            mark[n++] = stamp[k];
        }
        {
            const char *tail =
                "\nThe ForgeHand program was missing at the "
                "last launch.\n";
            for (k = 0; tail[k] != '\0' && n + 1 < sizeof(mark); k++) {
                mark[n++] = tail[k];
            }
        }
        mark[n] = '\0';
        fh_os_mkdir(paths->data_dir);
        if (fh_os_write_file(paths->mark_path, mark, n) != 0) {
            /* The absence counts only when the mark was
               actually written; a failed write is logged as
               a failure and this launch is not marked, so
               no stage progression follows from it. */
            fh_logf(log, log_ctx,
                    "launcher dll: the ForgeHand program is "
                    "missing and every recorded game file was "
                    "proven to hold the original bytes, but "
                    "the absence mark could not be written, so "
                    "this launch was not marked as an absence. "
                    "ForgeHand's own files were kept and the "
                    "check will run again on the next launch.",
                    NULL);
            return;
        }
    }
    fh_logf(log, log_ctx,
            "launcher dll: the ForgeHand program is missing. "
            "Every recorded game file was proven to hold the "
            "original bytes, and this launch was marked as an "
            "absence; ForgeHand's own files were kept.", NULL);
}

/* ---------- folder walking and deletion ---------- */

/* A heap grown list of one folder's entries, so neither a
   fixed name cap nor a large per level stack frame limits
   the walk. */
struct fh_names {
    fh_char **items;
    int *is_dir;
    int *is_reparse;
    size_t count;
    size_t cap;
};

static void fh_names_free(struct fh_names *list)
{
    size_t i;
    for (i = 0; i < list->count; i++) {
        free(list->items[i]);
    }
    free(list->items);
    free(list->is_dir);
    free(list->is_reparse);
    list->items = NULL;
    list->is_dir = NULL;
    list->is_reparse = NULL;
    list->count = 0;
    list->cap = 0;
}

static int fh_names_cb(void *vctx, const fh_char *name, int is_dir,
                       int is_reparse)
{
    struct fh_names *list = (struct fh_names *)vctx;
    fh_char *copy;
    size_t len;
    if (list->count == list->cap) {
        size_t ncap = list->cap == 0 ? 32 : list->cap * 2;
        fh_char **nitems = (fh_char **)realloc(
            list->items, ncap * sizeof(fh_char *));
        int *ndir;
        int *nrep;
        if (nitems == NULL) {
            return 1;
        }
        list->items = nitems;
        ndir = (int *)realloc(list->is_dir, ncap * sizeof(int));
        if (ndir == NULL) {
            return 1;
        }
        list->is_dir = ndir;
        nrep = (int *)realloc(list->is_reparse, ncap * sizeof(int));
        if (nrep == NULL) {
            return 1;
        }
        list->is_reparse = nrep;
        list->cap = ncap;
    }
    len = fh_slen(name);
    copy = (fh_char *)malloc((len + 1) * sizeof(fh_char));
    if (copy == NULL) {
        return 1;
    }
    memcpy(copy, name, (len + 1) * sizeof(fh_char));
    list->items[list->count] = copy;
    list->is_dir[list->count] = is_dir;
    list->is_reparse[list->count] = is_reparse;
    list->count++;
    return 0;
}

/* 1 when the folder holds at least one payload file at
   any depth. Reparse points are never walked into; a
   reparse point itself counts as a kept entry. */
static int fh_dir_has_payload(const fh_char *dir, int depth)
{
    struct fh_names list;
    size_t i;
    int found = 0;
    list.items = NULL;
    list.is_dir = NULL;
    list.is_reparse = NULL;
    list.count = 0;
    list.cap = 0;
    if (depth > 32 || fh_os_list_dir(dir, fh_names_cb, &list) != 0) {
        fh_names_free(&list);
        return 0;
    }
    for (i = 0; i < list.count && !found; i++) {
        fh_char *full = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
        if (full == NULL) {
            continue;
        }
        if (fh_path_join(full, FH_MAX_PATH, dir, list.items[i]) == 0) {
            if (list.is_reparse[i] || !list.is_dir[i]) {
                found = 1;
            } else if (fh_dir_has_payload(full, depth + 1)) {
                found = 1;
            }
        }
        free(full);
    }
    fh_names_free(&list);
    return found;
}

static int fh_mods_has_payload(const fh_paths *paths)
{
    fh_char mods[FH_MAX_PATH];
    if (fh_path_join(mods, FH_MAX_PATH, paths->data_dir,
                     FH_T("Mods")) != 0 ||
        !fh_os_is_dir(mods)) {
        return 0;
    }
    return fh_dir_has_payload(mods, 0);
}

/* Delete one folder tree, counting every failure into
   *failures so the caller can report what could not be
   removed. When keep_mods_here is set and this is the data
   folder itself, the Mods subfolder is kept. Reparse
   points are removed as entries but never recursed
   through, so a link inside the tree cannot pull the
   deletion outside it. */
static void fh_delete_tree(const fh_char *dir, int keep_mods_here,
                           int *failures)
{
    struct fh_names list;
    size_t i;
    list.items = NULL;
    list.is_dir = NULL;
    list.is_reparse = NULL;
    list.count = 0;
    list.cap = 0;
    if (fh_os_list_dir(dir, fh_names_cb, &list) != 0) {
        (*failures)++;
        fh_names_free(&list);
        return;
    }
    for (i = 0; i < list.count; i++) {
        fh_char *full;
        if (keep_mods_here && fh_seqi(list.items[i], FH_T("Mods"))) {
            continue;
        }
        full = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
        if (full == NULL) {
            (*failures)++;
            continue;
        }
        if (fh_path_join(full, FH_MAX_PATH, dir, list.items[i]) != 0) {
            (*failures)++;
            free(full);
            continue;
        }
        if (list.is_reparse[i]) {
            if (fh_os_delete_file(full) != 0) {
                (*failures)++;
            }
        } else if (list.is_dir[i]) {
            fh_delete_tree(full, 0, failures);
            if (fh_os_rmdir(full) != 0) {
                (*failures)++;
            }
        } else {
            if (fh_os_delete_file(full) != 0) {
                (*failures)++;
            }
        }
        free(full);
    }
    fh_names_free(&list);
}

/* ---------- the removal note ---------- */

static void fh_note_add(char *note, size_t cap, const char *text)
{
    size_t n = strlen(note);
    size_t i = 0;
    while (text[i] != '\0' && n + 1 < cap) {
        note[n++] = text[i++];
    }
    note[n] = '\0';
}

static void fh_note_add_path(char *note, size_t cap, const fh_char *path)
{
#ifdef _WIN32
    /* The note is a plain text file; paths go in as UTF-8,
       the same encoding as the log helper. */
    size_t n = strlen(note);
    size_t j = 0;
    while (path[j] != 0 && n + 4 < cap) {
        unsigned long cp = (unsigned long)(unsigned short)path[j];
        j++;
        if (cp >= 0xd800ul && cp <= 0xdbfful && path[j] != 0) {
            unsigned long lo = (unsigned long)(unsigned short)path[j];
            if (lo >= 0xdc00ul && lo <= 0xdffful) {
                cp = 0x10000ul + ((cp - 0xd800ul) << 10) + (lo - 0xdc00ul);
                j++;
            }
        }
        if (cp < 0x80ul) {
            note[n++] = (char)cp;
        } else if (cp < 0x800ul) {
            note[n++] = (char)(0xc0ul | (cp >> 6));
            note[n++] = (char)(0x80ul | (cp & 0x3ful));
        } else if (cp < 0x10000ul) {
            note[n++] = (char)(0xe0ul | (cp >> 12));
            note[n++] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
            note[n++] = (char)(0x80ul | (cp & 0x3ful));
        } else {
            note[n++] = (char)(0xf0ul | (cp >> 18));
            note[n++] = (char)(0x80ul | ((cp >> 12) & 0x3ful));
            note[n++] = (char)(0x80ul | ((cp >> 6) & 0x3ful));
            note[n++] = (char)(0x80ul | (cp & 0x3ful));
        }
    }
    note[n] = '\0';
#else
    fh_note_add(note, cap, path);
#endif
}

static void fh_note_forge_line(char *note, size_t cap, int detail,
                               const fh_forge_entry *e)
{
    const char *lead;
    switch (detail) {
    case FH_OUT_RESTORED:
        lead = "Put back to the original bytes from its backup "
               "during this removal: ";
        break;
    case FH_OUT_ALREADY:
        lead = "Already held the original bytes, so it was left "
               "as it is: ";
        break;
    case FH_OUT_SKIP_UNKNOWN:
        lead = "Skipped: a game file matches neither the original "
               "nor the ForgeHand build on record (the game may "
               "have been updated or repaired), so it was left "
               "exactly as it is: ";
        break;
    case FH_OUT_SKIP_MISSING:
        lead = "Skipped: a game file was missing and could not be "
               "put back from its backup: ";
        break;
    case FH_OUT_SKIP_BACKUP:
        lead = "Skipped: the backup for a game file does not match "
               "the recorded original hash, so the file was left "
               "as it is: ";
        break;
    case FH_OUT_SKIP_COPY:
        lead = "Skipped: a game file could not be put back because "
               "the swap could not be finished: ";
        break;
    default:
        lead = "Skipped: a game file could not be checked, so it "
               "was left as it is: ";
        break;
    }
    fh_note_add(note, cap, lead);
    fh_note_add_path(note, cap, e->game_file);
    fh_note_add(note, cap, "\n");
}

/* ---------- stage 2: removal note, state delete, rename ---------- */

/* The note is written incrementally: the header first,
   one line per forge as its outcome is decided, and the
   state lines last. Every write's return is checked into
   *ok; once a write has failed, later writes are skipped
   and the caller logs the failure instead of claiming a
   note exists. There is no fixed size buffer, so a long
   forge list cannot truncate the note. */
static void fh_note_chunk(const fh_paths *paths, int append,
                          const char *text, int *ok)
{
    if (!*ok || text == NULL) {
        return;
    }
    if (append) {
        if (fh_os_append_file(paths->note_path, text,
                              strlen(text)) != 0) {
            *ok = 0;
        }
    } else {
        if (fh_os_write_file(paths->note_path, text,
                             strlen(text)) != 0) {
            *ok = 0;
        }
    }
}

static void fh_note_chunk_path(const fh_paths *paths,
                               const fh_char *path, int *ok)
{
    char *buf;
    if (!*ok) {
        return;
    }
    buf = (char *)malloc(4u * FH_MAX_PATH + 8u);
    if (buf == NULL) {
        *ok = 0;
        return;
    }
    buf[0] = '\0';
    fh_note_add_path(buf, 4u * FH_MAX_PATH + 8u, path);
    fh_note_chunk(paths, 1, buf, ok);
    free(buf);
}

static void fh_note_forge_line_write(const fh_paths *paths,
                                     int detail,
                                     const fh_forge_entry *e,
                                     int *ok)
{
    char *line;
    if (!*ok) {
        return;
    }
    line = (char *)malloc(4u * FH_MAX_PATH + 1024u);
    if (line == NULL) {
        *ok = 0;
        return;
    }
    line[0] = '\0';
    fh_note_forge_line(line, 4u * FH_MAX_PATH + 1024u, detail, e);
    fh_note_chunk(paths, 1, line, ok);
    free(line);
}

/* A heap grown list of full file paths, for the stage 2
   accounting walk. */
struct fh_file_list {
    fh_char **items;
    size_t count;
    size_t cap;
};

static void fh_file_list_free(struct fh_file_list *list)
{
    size_t i;
    for (i = 0; i < list->count; i++) {
        free(list->items[i]);
    }
    free(list->items);
    list->items = NULL;
    list->count = 0;
    list->cap = 0;
}

static int fh_file_list_add(struct fh_file_list *list,
                            const fh_char *path)
{
    fh_char *copy;
    size_t len;
    if (list->count == list->cap) {
        size_t ncap = list->cap == 0 ? 32 : list->cap * 2;
        fh_char **nitems = (fh_char **)realloc(
            list->items, ncap * sizeof(fh_char *));
        if (nitems == NULL) {
            return 1;
        }
        list->items = nitems;
        list->cap = ncap;
    }
    len = fh_slen(path);
    copy = (fh_char *)malloc((len + 1) * sizeof(fh_char));
    if (copy == NULL) {
        return 1;
    }
    memcpy(copy, path, (len + 1) * sizeof(fh_char));
    list->items[list->count] = copy;
    list->count++;
    return 0;
}

struct fh_collect_ctx {
    const fh_char *dir;
    int skip_mods_here;
    struct fh_file_list *list;
    int failed;
};

static void fh_collect_files(const fh_char *dir,
                             int skip_mods_here, int depth,
                             struct fh_file_list *list,
                             int *failed);

static int fh_collect_cb(void *vctx, const fh_char *name,
                         int is_dir, int is_reparse)
{
    struct fh_collect_ctx *ctx = (struct fh_collect_ctx *)vctx;
    fh_char *full;
    if (ctx->skip_mods_here && fh_seqi(name, FH_T("Mods"))) {
        /* Everything under Mods is the user's own payload:
           accounted for as a whole and never listed. */
        return 0;
    }
    full = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    if (full == NULL) {
        ctx->failed = 1;
        return 1;
    }
    if (fh_path_join(full, FH_MAX_PATH, ctx->dir, name) != 0) {
        ctx->failed = 1;
        free(full);
        return 1;
    }
    if (is_dir && !is_reparse) {
        fh_collect_files(full, 0, 0, ctx->list, &ctx->failed);
    } else if (fh_file_list_add(ctx->list, full) != 0) {
        ctx->failed = 1;
    }
    free(full);
    return ctx->failed ? 1 : 0;
}

static void fh_collect_files(const fh_char *dir,
                             int skip_mods_here, int depth,
                             struct fh_file_list *list,
                             int *failed)
{
    struct fh_collect_ctx ctx;
    (void)depth;
    ctx.dir = dir;
    ctx.skip_mods_here = skip_mods_here;
    ctx.list = list;
    ctx.failed = 0;
    if (fh_os_list_dir(dir, fh_collect_cb, &ctx) != 0) {
        *failed = 1;
    }
    if (ctx.failed) {
        *failed = 1;
    }
}

/* The journal file name the handler uses for one forge,
   derived from the record entry the way handler.py names
   it: the forge's identity (its path relative to the game
   folder, case folded, with separators turned into "__")
   is the file name part, the default forge keeps the
   plain journal name (JOURNAL_NAME in handler.py), and
   every other forge gets "journal-<stem>.json". The
   default forge's stem is the one handler.py's
   DEFAULT_FORGE produces. Returns 0 on success. */
static int fh_journal_path_for(const fh_paths *paths,
                               const fh_forge_entry *e,
                               fh_char *out, size_t cap)
{
    static const char default_stem[] =
        "dlc_14__datapc_14_dlc.forge";
    /* The stem and name buffers live on the heap: at
       FH_MAX_PATH fh_chars each, two of them overflow the
       frame limit on a game thread stack. */
    fh_char *stem = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    fh_char *name = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    size_t glen = fh_slen(paths->game_dir);
    size_t n = 0;
    size_t i;
    const fh_char *rel;
    int rc = 1;
    if (stem == NULL || name == NULL) {
        free(stem);
        free(name);
        return 1;
    }
    if (fh_slen(e->game_file) <= glen) {
        free(stem);
        free(name);
        return 1;
    }
    /* The prefix compare is case folded for ASCII, which
       is all the game folder side of a forge path can
       differ in here; fh_load_record has already proven
       the file is under the game folder. */
    for (i = 0; i < glen; i++) {
        fh_char a = e->game_file[i];
        fh_char b = paths->game_dir[i];
        if (a >= (fh_char)'A' && a <= (fh_char)'Z') {
            a = (fh_char)(a - 'A' + 'a');
        }
        if (b >= (fh_char)'A' && b <= (fh_char)'Z') {
            b = (fh_char)(b - 'A' + 'a');
        }
        if (a != b) {
            free(stem);
            free(name);
            return 1;
        }
    }
    rel = e->game_file + glen;
    while (rel[0] == (fh_char)'/' || rel[0] == (fh_char)'\\') {
        rel++;
    }
    if (rel[0] == 0) {
        free(stem);
        free(name);
        return 1;
    }
    for (i = 0; rel[i] != 0; i++) {
        fh_char c = rel[i];
        if (c == (fh_char)'/' || c == (fh_char)'\\') {
            if (n + 2 >= FH_MAX_PATH) {
                free(stem);
                free(name);
                return 1;
            }
            stem[n++] = (fh_char)'_';
            stem[n++] = (fh_char)'_';
        } else {
            if (c >= (fh_char)'A' && c <= (fh_char)'Z') {
                c = (fh_char)(c - 'A' + 'a');
            }
            if (n + 1 >= FH_MAX_PATH) {
                free(stem);
                free(name);
                return 1;
            }
            stem[n++] = c;
        }
    }
    stem[n] = 0;
    {
        int is_default = 1;
        size_t dlen = strlen(default_stem);
        if (fh_slen(stem) != dlen) {
            is_default = 0;
        } else {
            for (i = 0; i < dlen; i++) {
                if (stem[i] != (fh_char)default_stem[i]) {
                    is_default = 0;
                    break;
                }
            }
        }
        if (is_default) {
            rc = fh_path_join(out, cap, paths->data_dir,
                              FH_T("journal.json"));
            free(stem);
            free(name);
            return rc;
        }
    }
    if (fh_scopy(name, FH_MAX_PATH, FH_T("journal-")) != 0 ||
        fh_scat(name, FH_MAX_PATH, stem) != 0 ||
        fh_scat(name, FH_MAX_PATH, FH_T(".json")) != 0) {
        free(stem);
        free(name);
        return 1;
    }
    rc = fh_path_join(out, cap, paths->data_dir, name);
    free(stem);
    free(name);
    return rc;
}

/* 1 when a file in the data folder is one stage 2 can
   account for from the record and the known state names:
   the cleanup record, the absence mark, the lock file,
   the log file, a listed forge's backup, a listed forge's
   journal, or anything under Mods (kept, never deleted).
   Anything else makes the removal not complete. */
static int fh_file_is_accounted(const fh_paths *paths,
                                const fh_record *rec,
                                const fh_char *full)
{
    /* Both buffers live on the heap, for the same frame
       size reason as fh_journal_path_for. */
    fh_char *mods = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    fh_char *journal =
        (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    int i;
    int accounted = 0;
    if (mods == NULL || journal == NULL) {
        free(mods);
        free(journal);
        return 0;
    }
    if (fh_seqi(full, paths->record_path) ||
        fh_seqi(full, paths->mark_path) ||
        fh_seqi(full, paths->lock_path) ||
        fh_seqi(full, paths->log_path)) {
        free(mods);
        free(journal);
        return 1;
    }
    if (fh_path_join(mods, FH_MAX_PATH, paths->data_dir,
                     FH_T("Mods")) == 0 &&
        fh_path_is_under(full, mods)) {
        free(mods);
        free(journal);
        return 1;
    }
    for (i = 0; i < rec->count && !accounted; i++) {
        if (fh_seqi(full, rec->forges[i].backup)) {
            accounted = 1;
        } else if (fh_journal_path_for(paths, &rec->forges[i],
                                       journal, FH_MAX_PATH) == 0 &&
                   fh_seqi(full, journal)) {
            accounted = 1;
        }
    }
    free(mods);
    free(journal);
    return accounted;
}

void fh_absence_stage2(const fh_paths *paths, fh_log_fn log, void *log_ctx)
{
    fh_record *rec = (fh_record *)malloc(sizeof(fh_record));
    int *details = NULL;
    int have_record = 0;
    int all_vanilla = 1;
    int payload_kept = 0;
    int failures = 0;
    int renamed = 0;
    int note_ok = 1;
    int i;
    if (rec == NULL) {
        return;
    }
    /* The mark must be at least FH_MARK_MIN_AGE_SECONDS old
       before stage 2 may run. A mark that cannot be aged is
       treated as too fresh. */
    if (fh_os_exists(paths->mark_path)) {
        unsigned long age = 0;
        if (fh_mark_age_seconds(paths, &age) != 0 ||
            age < FH_MARK_MIN_AGE_SECONDS) {
            fh_logf(log, log_ctx,
                    "launcher dll: the absence mark is not old "
                    "enough for the removal step yet, so nothing "
                    "was removed and the removal will be tried "
                    "again on a later launch.", NULL);
            free(rec);
            return;
        }
    }
    /* Stage 2 acts only on a valid record. Without one there
       is nothing safe to restore or remove: a lone copied
       DLL in a foreign folder does nothing but forward. */
    have_record = fh_load_record(paths, rec) == 0;
    if (!have_record) {
        fh_logf(log, log_ctx,
                "launcher dll: second launch with the ForgeHand "
                "program missing, but the cleanup record could "
                "not be used, so nothing was removed, the "
                "launcher file was not renamed, and everything "
                "was kept for the next launch.", NULL);
        free(rec);
        return;
    }
    details = (int *)malloc(sizeof(int) *
                            (size_t)(rec->count > 0 ? rec->count : 1));
    if (details == NULL) {
        free(rec);
        return;
    }
    /* The note starts now, with its header; each forge's
       line is appended as that forge's outcome is decided,
       and the state lines go last. */
    fh_note_chunk(paths, 0,
                  "ForgeHand removal note.\n"
                  "The ForgeHand program is missing, so the "
                  "launcher file checked the game files the "
                  "cleanup record names.\n",
                  &note_ok);
    /* Re-verify every forge at stage 2 time: a forge still
       holding the recorded build is restored by this pass,
       a forge holding vanilla is fine, and a forge matching
       neither is skipped. */
    for (i = 0; i < rec->count; i++) {
        details[i] = FH_OUT_SKIP_CHECK;
        fh_lock_heartbeat(paths);
        if (fh_restore_one(&rec->forges[i], log, log_ctx,
                           &details[i]) != 0) {
            all_vanilla = 0;
        }
        fh_note_forge_line_write(paths, details[i],
                                 &rec->forges[i], &note_ok);
    }
    if (!all_vanilla) {
        /* The removal is not complete: the record, the
           backups, the mark and the DLL name are all kept,
           and the note says so. */
        fh_note_chunk(paths, 1,
                      "ForgeHand tried to remove itself "
                      "because the program is gone, but the "
                      "removal is not complete.\n"
                      "At least one game file could not be "
                      "proven to hold the original bytes, so "
                      "ForgeHand's own files were kept: the "
                      "cleanup record and the backups are "
                      "still in the ForgeHandData folder, and "
                      "the launcher file is still named "
                      "dxgi.dll in the game folder. The "
                      "removal will be tried again on a later "
                      "launch.\n",
                      &note_ok);
        if (!note_ok) {
            fh_logf(log, log_ctx,
                    "launcher dll: the removal note could not "
                    "be written, so no note was left.", NULL);
        }
        fh_logf(log, log_ctx,
                "launcher dll: second launch with the ForgeHand "
                "program missing, but at least one game file "
                "could not be proven to hold the original "
                "bytes, so the removal is not complete. The "
                "record, the backups, the mark and the launcher "
                "file name were all kept.", NULL);
        free(details);
        free(rec);
        return;
    }
    /* Accounted deletion: before anything is deleted, the
       data folder tree is listed, and every file in it
       must be one the record and the known state names
       account for. A file nobody can account for (an
       unlisted forge's backup or journal, say, which is
       what an emptied forge list would otherwise sweep
       away) makes the removal not complete: nothing is
       deleted, the DLL is not renamed, and the note names
       the unaccounted files. */
    {
        struct fh_file_list files;
        int collect_failed = 0;
        size_t u;
        size_t unaccounted = 0;
        files.items = NULL;
        files.count = 0;
        files.cap = 0;
        fh_collect_files(paths->data_dir, 1, 0, &files,
                         &collect_failed);
        if (collect_failed) {
            fh_note_chunk(paths, 1,
                          "ForgeHand tried to remove itself "
                          "because the program is gone, but the "
                          "removal is not complete.\n"
                          "The ForgeHandData folder could not "
                          "be listed, so nothing was removed "
                          "and the launcher file is still named "
                          "dxgi.dll in the game folder. The "
                          "removal will be tried again on a "
                          "later launch.\n",
                          &note_ok);
            if (!note_ok) {
                fh_logf(log, log_ctx,
                        "launcher dll: the removal note could "
                        "not be written, so no note was left.",
                        NULL);
            }
            fh_logf(log, log_ctx,
                    "launcher dll: second launch with the "
                    "ForgeHand program missing, but the data "
                    "folder could not be listed, so the "
                    "removal is not complete and everything "
                    "was kept.", NULL);
            fh_file_list_free(&files);
            free(details);
            free(rec);
            return;
        }
        for (u = 0; u < files.count; u++) {
            if (!fh_file_is_accounted(paths, rec,
                                      files.items[u])) {
                unaccounted++;
            }
        }
        if (unaccounted > 0) {
            fh_note_chunk(paths, 1,
                          "ForgeHand tried to remove itself "
                          "because the program is gone, but the "
                          "removal is not complete.\n"
                          "The ForgeHandData folder holds "
                          "files the cleanup record does not "
                          "account for, so nothing was removed "
                          "and the launcher file is still named "
                          "dxgi.dll in the game folder. The "
                          "files are:\n",
                          &note_ok);
            for (u = 0; u < files.count; u++) {
                if (!fh_file_is_accounted(paths, rec,
                                          files.items[u])) {
                    fh_note_chunk(paths, 1, "  ", &note_ok);
                    fh_note_chunk_path(paths, files.items[u],
                                       &note_ok);
                    fh_note_chunk(paths, 1, "\n", &note_ok);
                }
            }
            fh_note_chunk(paths, 1,
                          "The removal will be tried again "
                          "on a later launch.\n",
                          &note_ok);
            if (!note_ok) {
                fh_logf(log, log_ctx,
                        "launcher dll: the removal note "
                        "could not be written, so no note "
                        "was left.", NULL);
            }
            fh_logf(log, log_ctx,
                    "launcher dll: second launch with the "
                    "ForgeHand program missing, but the data "
                    "folder holds files the cleanup record "
                    "does not account for, so the removal is "
                    "not complete and everything was kept.",
                    NULL);
            fh_file_list_free(&files);
            free(details);
            free(rec);
            return;
        }
        fh_file_list_free(&files);
    }
    payload_kept = fh_mods_has_payload(paths);
    /* The last ordinary log line goes before the deletion:
       once the state deletion has run, logging stays off
       for the rest of this process so the log sink cannot
       recreate the data folder, even when the folder
       itself stays behind for the Mods payloads. */
    fh_logf(log, log_ctx,
            "launcher dll: second launch with the ForgeHand "
            "program missing. Every recorded game file was "
            "proven to hold the original bytes, so ForgeHand's "
            "own state files are being removed now.", NULL);
    fh_lock_heartbeat(paths);
    fh_delete_tree(paths->data_dir, 1, &failures);
    if (!payload_kept) {
        fh_char mods[FH_MAX_PATH];
        if (fh_path_join(mods, FH_MAX_PATH, paths->data_dir,
                         FH_T("Mods")) == 0 &&
            fh_os_is_dir(mods)) {
            fh_os_rmdir(mods); /* only succeeds when empty */
        }
        /* Succeeds only when nothing is left, which is the
           point: a kept Mods folder keeps the data folder. */
        if (fh_os_rmdir(paths->data_dir) != 0) {
            /* The folder itself could not be removed, so
               the removal is not complete and the DLL keeps
               its name. */
            failures++;
        }
    }
    if (failures == 0) {
        /* An inert leftover under the disabled name is
           deleted first, so the rename is not blocked by an
           earlier partial removal. */
        if (fh_os_exists(paths->disabled_dll_path)) {
            fh_os_delete_file(paths->disabled_dll_path);
        }
        renamed = fh_os_rename_file(paths->dll_path,
                                    paths->disabled_dll_path) == 0;
    }
    /* The state lines go last in the note, after the work
       they describe, and state only what actually
       happened. */
    fh_note_chunk(paths, 1,
                  failures == 0
                      ? "ForgeHand removed itself because the "
                        "program is gone.\n"
                      : "ForgeHand tried to remove itself "
                        "because the program is gone, but the "
                        "removal is not complete.\n",
                  &note_ok);
    if (failures == 0) {
        fh_note_chunk(paths, 1,
                      "ForgeHand's own state files (the "
                      "cleanup record, the journals and the "
                      "backups) were removed from the "
                      "ForgeHandData folder.\n",
                      &note_ok);
    } else {
        fh_note_chunk(paths, 1,
                      "Some of ForgeHand's own state files "
                      "in the ForgeHandData folder could not "
                      "be removed, so part of that folder was "
                      "left in place.\n",
                      &note_ok);
    }
    if (payload_kept) {
        fh_note_chunk(paths, 1,
                      "Your mod files were kept, in the Mods "
                      "folder inside the ForgeHandData "
                      "folder, which was kept for them.\n",
                      &note_ok);
    }
    if (renamed) {
        fh_note_chunk(paths, 1,
                      "The launcher file itself was renamed "
                      "to dxgi.dll.forgehand-disabled in the "
                      "game folder. It does nothing under "
                      "that name, and you can delete it by "
                      "hand.\n",
                      &note_ok);
    } else if (failures != 0) {
        fh_note_chunk(paths, 1,
                      "The launcher file is still named "
                      "dxgi.dll in the game folder, because "
                      "the removal is not complete. It will "
                      "be tried again on a later launch.\n",
                      &note_ok);
    } else {
        fh_note_chunk(paths, 1,
                      "The launcher file could not be "
                      "renamed, so it is still named dxgi.dll "
                      "in the game folder. Rename or delete "
                      "it by hand to finish the removal.\n",
                      &note_ok);
    }
    if (!note_ok) {
        /* Logged before logging is disabled below: the
           removal does not claim a note exists when its
           writes failed. */
        fh_logf(log, log_ctx,
                "launcher dll: the removal note could not be "
                "written in full, so the note on disk may be "
                "missing or incomplete.", NULL);
    }
    /* The state deletion has run, so logging is disabled
       for the rest of the process, whether the data folder
       itself went away or stayed for the Mods payloads. */
    fh_disable_logging();
    free(details);
    free(rec);
}

/* ---------- the trigger ---------- */

int fh_run_trigger(const fh_paths *paths, fh_log_fn log, void *log_ctx)
{
    if (fh_os_exists(paths->handler_exe)) {
        unsigned long code = 0;
        unsigned long os_error = 0;
        int timed_out = 0;
        int rc;
        /* Another process may already be running the
           handler: its run lock (the same forgehand.lock
           this code uses on the absence path) is then held.
           Wait briefly for it to clear, then forward without
           running the handler again and without stopping
           the game. */
        if (fh_lock_is_fresh(paths)) {
            int waited;
            for (waited = 0; waited < 40; waited++) {
                fh_os_sleep_ms(250u);
                if (!fh_lock_is_fresh(paths)) {
                    break;
                }
            }
            fh_logf(log, log_ctx,
                    "launcher dll: another ForgeHand run is in "
                    "progress (or just finished), so the handler "
                    "was not run again and the game was allowed "
                    "to start.", NULL);
            return FH_TRIGGER_FORWARD;
        }
        rc = fh_os_run_sync(paths->handler_exe, FH_T("--game"),
                            paths->game_dir, FH_T("sync"),
                            paths->game_dir, &code,
                            FH_HANDLER_TIMEOUT_MS, &timed_out,
                            &os_error);
        if (rc == 2 || timed_out) {
            /* The handler is left running on purpose: it may
               be in the middle of a swap, and stopping it
               there is worse than stopping this launch. */
            fh_logf(log, log_ctx,
                    "launcher dll: the ForgeHand handler did not "
                    "finish within 60 minutes, so the game was "
                    "stopped before it started. The handler was "
                    "left running; it was not stopped.", NULL);
            return FH_TRIGGER_STOP;
        }
        if (rc != 0) {
            fh_logf(log, log_ctx,
                    "launcher dll: the ForgeHand handler was "
                    "present but could not be started, so the "
                    "game was stopped before it started. No game "
                    "files were changed by the handler.", NULL);
            fh_log_code(log, log_ctx,
                        "launcher dll: the operating system "
                        "error code for the failed handler start "
                        "was ", os_error);
            return FH_TRIGGER_STOP;
        }
        if (code == 0) {
            return FH_TRIGGER_FORWARD;
        }
        if (code == 3) {
            /* The handler's own rule: exit code 3 means its
               run lock is held by a live run, so this launch
               forwards instead of stopping. */
            fh_logf(log, log_ctx,
                    "launcher dll: the ForgeHand handler "
                    "reported that another run is already in "
                    "progress (exit code 3), so the game was "
                    "allowed to start.", NULL);
            return FH_TRIGGER_FORWARD;
        }
        fh_logf(log, log_ctx,
                "launcher dll: the ForgeHand handler reported a "
                "problem while syncing the mods, so the game "
                "was stopped before it started. The handler's "
                "own log lines above say what went wrong.", NULL);
        fh_log_code(log, log_ctx,
                    "launcher dll: the handler exit code was ",
                    code);
        return FH_TRIGGER_STOP;
    }
    /* Absence path: the trigger lock serializes the stages
       across processes. A fresh lock held by another
       process means that process is doing this work, so
       this launch forwards without advancing any stage. */
    {
        unsigned long long mine = 0;
        int lock_rc;
        fh_os_mkdir(paths->data_dir);
        lock_rc = fh_lock_acquire(paths, &mine);
        if (lock_rc != 0) {
            fh_logf(log, log_ctx,
                    "launcher dll: the ForgeHand program is "
                    "missing and another process holds the "
                    "cleanup lock (or it could not be taken), "
                    "so no cleanup stage was run by this "
                    "launch.", NULL);
            return FH_TRIGGER_FORWARD;
        }
        if (fh_os_exists(paths->mark_path)) {
            fh_absence_stage2(paths, log, log_ctx);
        } else {
            fh_absence_stage1(paths, log, log_ctx);
        }
        fh_lock_release(paths, mine);
    }
    return FH_TRIGGER_FORWARD;
}
