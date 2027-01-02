/* Path and string helpers on fh_char. Platform independent:
   the only platform fact used is the separator character. */
#include <stdlib.h>
#include <string.h>
#include "fh_os.h"

#ifdef _WIN32
#define FH_SEP ((fh_char)'\\')
#else
#define FH_SEP ((fh_char)'/')
#endif

size_t fh_slen(const fh_char *s)
{
    size_t n = 0;
    while (s[n] != 0) {
        n++;
    }
    return n;
}

int fh_scopy(fh_char *dst, size_t cap, const fh_char *src)
{
    size_t i = 0;
    if (cap == 0) {
        return 1;
    }
    while (src[i] != 0) {
        if (i + 1 >= cap) {
            dst[cap - 1] = 0;
            return 1;
        }
        dst[i] = src[i];
        i++;
    }
    dst[i] = 0;
    return 0;
}

int fh_scat(fh_char *dst, size_t cap, const fh_char *src)
{
    size_t n = fh_slen(dst);
    if (n >= cap) {
        return 1;
    }
    return fh_scopy(dst + n, cap - n, src);
}

static fh_char fh_fold(fh_char c)
{
    if (c >= (fh_char)'A' && c <= (fh_char)'Z') {
        return (fh_char)(c - (fh_char)'A' + (fh_char)'a');
    }
    return c;
}

int fh_seqi(const fh_char *a, const fh_char *b)
{
    size_t i = 0;
    for (;;) {
        fh_char ca = fh_fold(a[i]);
        fh_char cb = fh_fold(b[i]);
        if (ca != cb) {
            return 0;
        }
        if (ca == 0) {
            return 1;
        }
        i++;
    }
}

int fh_path_join(fh_char *dst, size_t cap, const fh_char *dir,
                 const fh_char *name)
{
    size_t n;
    if (fh_scopy(dst, cap, dir) != 0) {
        return 1;
    }
    n = fh_slen(dst);
    if (n > 0 && dst[n - 1] != FH_SEP && dst[n - 1] != (fh_char)'/') {
        fh_char sep[2];
        sep[0] = FH_SEP;
        sep[1] = 0;
        if (fh_scat(dst, cap, sep) != 0) {
            return 1;
        }
    }
    return fh_scat(dst, cap, name);
}

/* Normalize a path copy in place: fold case, and on Windows
   treat both separator spellings as the platform separator.
   Trailing separators are dropped, except a lone root. */
static void fh_norm_path(fh_char *s)
{
    size_t n = fh_slen(s);
    size_t i;
    for (i = 0; i < n; i++) {
        s[i] = fh_fold(s[i]);
#ifdef _WIN32
        if (s[i] == (fh_char)'/') {
            s[i] = FH_SEP;
        }
#endif
    }
    while (n > 1 && s[n - 1] == FH_SEP) {
        s[--n] = 0;
    }
}

/* 1 when any path component is "." or "..". */
static int fh_has_dot_component(const fh_char *s)
{
    size_t i = 0;
    for (;;) {
        size_t start = i;
        size_t len;
        while (s[i] != 0 && s[i] != FH_SEP) {
            i++;
        }
        len = i - start;
        if ((len == 1 && s[start] == (fh_char)'.') ||
            (len == 2 && s[start] == (fh_char)'.' &&
             s[start + 1] == (fh_char)'.')) {
            return 1;
        }
        if (s[i] == 0) {
            return 0;
        }
        i++;
    }
}

int fh_path_is_under(const fh_char *path, const fh_char *dir)
{
    fh_char *np = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    fh_char *nd = (fh_char *)malloc(sizeof(fh_char) * FH_MAX_PATH);
    size_t lp;
    size_t ld;
    int ok = 0;
    if (np == NULL || nd == NULL) {
        free(np);
        free(nd);
        return 0;
    }
    if (fh_scopy(np, FH_MAX_PATH, path) == 0 &&
        fh_scopy(nd, FH_MAX_PATH, dir) == 0) {
        fh_norm_path(np);
        fh_norm_path(nd);
        lp = fh_slen(np);
        ld = fh_slen(nd);
        if (lp > ld && !fh_has_dot_component(np) &&
            memcmp(np, nd, ld * sizeof(fh_char)) == 0 &&
            np[ld] == FH_SEP) {
            ok = 1;
        }
    }
    free(np);
    free(nd);
    return ok;
}

int fh_path_dirname(fh_char *dst, size_t cap, const fh_char *path)
{
    size_t n = fh_slen(path);
    size_t i;
    if (n == 0 || fh_scopy(dst, cap, path) != 0) {
        return 1;
    }
    i = n;
    while (i > 0) {
        i--;
        if (dst[i] == FH_SEP || dst[i] == (fh_char)'/') {
            if (i == 0) {
                dst[1] = 0; /* keep a root separator */
            } else {
                dst[i] = 0;
            }
            return 0;
        }
    }
    return 1;
}
