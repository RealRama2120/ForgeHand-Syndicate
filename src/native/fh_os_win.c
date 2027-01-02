/* Win32 implementation of the fh_os_* surface.
   Compiled into the DLL only. */
#ifndef _WIN32
#error "fh_os_win.c is for Windows builds only"
#endif
#include <windows.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "fh_os.h"

struct fh_file {
    HANDLE handle;
    int error;
};

int fh_os_exists(const fh_char *path)
{
    DWORD attrs = GetFileAttributesW(path);
    return attrs != INVALID_FILE_ATTRIBUTES;
}

int fh_os_is_dir(const fh_char *path)
{
    DWORD attrs = GetFileAttributesW(path);
    return attrs != INVALID_FILE_ATTRIBUTES &&
           (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0;
}

int fh_os_mkdir(const fh_char *path)
{
    if (CreateDirectoryW(path, NULL)) {
        return 0;
    }
    return GetLastError() == ERROR_ALREADY_EXISTS ? 0 : 1;
}

int fh_os_rmdir(const fh_char *path)
{
    return RemoveDirectoryW(path) ? 0 : 1;
}

int fh_os_delete_file(const fh_char *path)
{
    DWORD attrs;
    if (DeleteFileW(path)) {
        return 0;
    }
    /* A read only file cannot be deleted on Windows. Clear
       the flag and try once more, the same rule the Python
       handler follows for files it owns. */
    attrs = GetFileAttributesW(path);
    if (attrs != INVALID_FILE_ATTRIBUTES &&
        (attrs & FILE_ATTRIBUTE_READONLY) != 0) {
        SetFileAttributesW(path, attrs & ~FILE_ATTRIBUTE_READONLY);
        return DeleteFileW(path) ? 0 : 1;
    }
    return 1;
}

int fh_os_rename_file(const fh_char *from, const fh_char *to)
{
    return MoveFileW(from, to) ? 0 : 1;
}

int fh_os_replace_file(const fh_char *from, const fh_char *to)
{
    return MoveFileExW(from, to, MOVEFILE_REPLACE_EXISTING) ? 0 : 1;
}

int fh_os_copy_file(const fh_char *from, const fh_char *to)
{
    /* A manual copy, not CopyFileW, so the copy's buffers
       can be flushed to disk before the handle closes: a
       rename that follows must not be backed only by
       cached bytes. */
    HANDLE in = CreateFileW(from, GENERIC_READ, FILE_SHARE_READ, NULL,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    HANDLE out;
    uint8_t *buf;
    int bad = 0;
    if (in == INVALID_HANDLE_VALUE) {
        return 1;
    }
    out = CreateFileW(to, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS,
                      FILE_ATTRIBUTE_NORMAL, NULL);
    if (out == INVALID_HANDLE_VALUE) {
        CloseHandle(in);
        return 1;
    }
    buf = (uint8_t *)malloc(65536u);
    if (buf == NULL) {
        CloseHandle(in);
        CloseHandle(out);
        return 1;
    }
    for (;;) {
        DWORD got = 0;
        DWORD off = 0;
        if (!ReadFile(in, buf, 65536u, &got, NULL)) {
            bad = 1;
            break;
        }
        if (got == 0) {
            break;
        }
        while (off < got) {
            DWORD wrote = 0;
            if (!WriteFile(out, buf + off, got - off, &wrote, NULL) ||
                wrote == 0) {
                bad = 1;
                break;
            }
            off += wrote;
        }
        if (bad) {
            break;
        }
    }
    if (!bad && !FlushFileBuffers(out)) {
        bad = 1;
    }
    free(buf);
    CloseHandle(in);
    if (CloseHandle(out) == 0) {
        bad = 1;
    }
    return bad;
}

int fh_os_create_exclusive(const fh_char *path, const char *data,
                           size_t len)
{
    HANDLE h = CreateFileW(path, GENERIC_WRITE, FILE_SHARE_READ, NULL,
                           CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    size_t off = 0;
    if (h == INVALID_HANDLE_VALUE) {
        return GetLastError() == ERROR_FILE_EXISTS ? 1 : 2;
    }
    while (off < len) {
        DWORD wrote = 0;
        DWORD chunk = (DWORD)((len - off) > 0x40000000u
                                  ? 0x40000000u
                                  : (len - off));
        if (!WriteFile(h, data + off, chunk, &wrote, NULL) || wrote == 0) {
            CloseHandle(h);
            DeleteFileW(path);
            return 2;
        }
        off += (size_t)wrote;
    }
    (void)FlushFileBuffers(h);
    CloseHandle(h);
    return 0;
}

int fh_os_is_reparse(const fh_char *path)
{
    DWORD attrs = GetFileAttributesW(path);
    return attrs != INVALID_FILE_ATTRIBUTES &&
           (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
}

static unsigned long fh_filetime_epoch(uint64_t ft)
{
    const uint64_t epoch_gap = 116444736000000000ull;
    if (ft < epoch_gap) {
        return 0;
    }
    return (unsigned long)((ft - epoch_gap) / 10000000ull);
}

int fh_os_file_mtime_epoch(const fh_char *path, unsigned long *out)
{
    WIN32_FILE_ATTRIBUTE_DATA data;
    uint64_t ft;
    if (!GetFileAttributesExW(path, GetFileExInfoStandard, &data)) {
        return 1;
    }
    ft = ((uint64_t)data.ftLastWriteTime.dwHighDateTime << 32) |
         (uint64_t)data.ftLastWriteTime.dwLowDateTime;
    *out = fh_filetime_epoch(ft);
    return 0;
}

unsigned long fh_os_now_epoch(void)
{
    FILETIME ft;
    uint64_t v;
    GetSystemTimeAsFileTime(&ft);
    v = ((uint64_t)ft.dwHighDateTime << 32) | (uint64_t)ft.dwLowDateTime;
    return fh_filetime_epoch(v);
}

unsigned long long fh_os_now_epoch_us(void)
{
    const uint64_t epoch_gap = 116444736000000000ull;
    FILETIME ft;
    uint64_t v;
    GetSystemTimeAsFileTime(&ft);
    v = ((uint64_t)ft.dwHighDateTime << 32) | (uint64_t)ft.dwLowDateTime;
    if (v < epoch_gap) {
        return 0;
    }
    /* FILETIME counts 100 nanosecond units; one
       microsecond is ten of them. */
    return (unsigned long long)((v - epoch_gap) / 10ull);
}

void fh_os_sleep_ms(unsigned int ms)
{
    Sleep((DWORD)ms);
}

fh_file *fh_os_open_read(const fh_char *path)
{
    HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    fh_file *f;
    if (h == INVALID_HANDLE_VALUE) {
        return NULL;
    }
    f = (fh_file *)malloc(sizeof(fh_file));
    if (f == NULL) {
        CloseHandle(h);
        return NULL;
    }
    f->handle = h;
    f->error = 0;
    return f;
}

size_t fh_os_read(fh_file *f, void *buf, size_t cap)
{
    DWORD got = 0;
    if (cap > 0x40000000u) {
        cap = 0x40000000u;
    }
    if (!ReadFile(f->handle, buf, (DWORD)cap, &got, NULL)) {
        f->error = 1;
        return 0;
    }
    return (size_t)got;
}

int fh_os_read_error(fh_file *f)
{
    return f->error;
}

void fh_os_close(fh_file *f)
{
    if (f != NULL) {
        CloseHandle(f->handle);
        free(f);
    }
}

static int fh_write_bytes(const fh_char *path, const char *data,
                          size_t len, int append)
{
    HANDLE h = CreateFileW(path, append ? FILE_APPEND_DATA : GENERIC_WRITE,
                           FILE_SHARE_READ, NULL,
                           append ? OPEN_ALWAYS : CREATE_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, NULL);
    size_t off = 0;
    if (h == INVALID_HANDLE_VALUE) {
        return 1;
    }
    while (off < len) {
        DWORD wrote = 0;
        DWORD chunk = (DWORD)((len - off) > 0x40000000u
                                  ? 0x40000000u
                                  : (len - off));
        if (!WriteFile(h, data + off, chunk, &wrote, NULL) || wrote == 0) {
            CloseHandle(h);
            return 1;
        }
        off += (size_t)wrote;
    }
    CloseHandle(h);
    return 0;
}

int fh_os_write_file(const fh_char *path, const char *data, size_t len)
{
    return fh_write_bytes(path, data, len, 0);
}

int fh_os_append_file(const fh_char *path, const char *data, size_t len)
{
    return fh_write_bytes(path, data, len, 1);
}

char *fh_os_read_all(const fh_char *path, size_t cap, size_t *out_len)
{
    fh_file *f = fh_os_open_read(path);
    char *buf;
    size_t len = 0;
    if (f == NULL) {
        return NULL;
    }
    buf = (char *)malloc(cap + 1);
    if (buf == NULL) {
        fh_os_close(f);
        return NULL;
    }
    for (;;) {
        size_t n;
        if (len == cap) {
            /* One more read tells a file that ends exactly at
               the cap apart from one that runs past it. */
            char probe;
            n = fh_os_read(f, &probe, 1);
            if (n != 0 || fh_os_read_error(f)) {
                free(buf);
                fh_os_close(f);
                return NULL;
            }
            break;
        }
        n = fh_os_read(f, buf + len, cap - len);
        if (n == 0) {
            if (fh_os_read_error(f)) {
                free(buf);
                fh_os_close(f);
                return NULL;
            }
            break;
        }
        len += n;
    }
    fh_os_close(f);
    buf[len] = '\0';
    if (out_len != NULL) {
        *out_len = len;
    }
    return buf;
}

void fh_os_free(void *p)
{
    free(p);
}

int fh_os_list_dir(const fh_char *path, fh_list_cb cb, void *ctx)
{
    fh_char pattern[FH_MAX_PATH];
    WIN32_FIND_DATAW fd;
    HANDLE h;
    if (fh_path_join(pattern, FH_MAX_PATH, path, FH_T("*")) != 0) {
        return 1;
    }
    h = FindFirstFileW(pattern, &fd);
    if (h == INVALID_HANDLE_VALUE) {
        return 1;
    }
    for (;;) {
        int is_dir = (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
        int is_reparse =
            (fd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
        int stop = 0;
        if (is_reparse) {
            is_dir = 0; /* never walked into as a folder */
        }
        if (!(fd.cFileName[0] == L'.' &&
              (fd.cFileName[1] == 0 ||
               (fd.cFileName[1] == L'.' && fd.cFileName[2] == 0)))) {
            stop = cb(ctx, fd.cFileName, is_dir, is_reparse);
        }
        if (stop) {
            break;
        }
        if (!FindNextFileW(h, &fd)) {
            break;
        }
    }
    FindClose(h);
    return 0;
}

/* Append s to buf as a quoted argument: wrap in double
   quotes, doubling backslashes before a quote or at the
   end, the standard Windows command line quoting rule. */
static int fh_quote_arg(fh_char *buf, size_t cap, size_t *pos,
                        const fh_char *s)
{
    size_t i;
    size_t bs = 0;
    if (*pos + 1 >= cap) {
        return 1;
    }
    buf[(*pos)++] = (fh_char)'"';
    for (i = 0; s[i] != 0; i++) {
        if (s[i] == (fh_char)'\\') {
            bs++;
            continue;
        }
        if (s[i] == (fh_char)'"') {
            size_t k;
            for (k = 0; k < bs * 2 + 1; k++) {
                if (*pos + 1 >= cap) {
                    return 1;
                }
                buf[(*pos)++] = (fh_char)'\\';
            }
            bs = 0;
            if (*pos + 1 >= cap) {
                return 1;
            }
            buf[(*pos)++] = (fh_char)'"';
            continue;
        }
        while (bs > 0) {
            if (*pos + 1 >= cap) {
                return 1;
            }
            buf[(*pos)++] = (fh_char)'\\';
            bs--;
        }
        if (*pos + 1 >= cap) {
            return 1;
        }
        buf[(*pos)++] = s[i];
    }
    while (bs > 0) {
        if (*pos + 2 >= cap) {
            return 1;
        }
        buf[(*pos)++] = (fh_char)'\\';
        buf[(*pos)++] = (fh_char)'\\';
        bs--;
    }
    if (*pos + 1 >= cap) {
        return 1;
    }
    buf[(*pos)++] = (fh_char)'"';
    buf[*pos] = 0;
    return 0;
}

int fh_os_run_sync(const fh_char *exe, const fh_char *arg1,
                   const fh_char *arg2, const fh_char *arg3,
                   const fh_char *cwd, unsigned long *exit_code,
                   unsigned long timeout_ms, int *timed_out,
                   unsigned long *os_error)
{
    /* The command line buffer lives on the heap: three full
       paths of wide characters are far over a safe stack
       frame for a game thread. */
    const size_t cmd_cap = (size_t)FH_MAX_PATH * 3u;
    fh_char *cmd = (fh_char *)malloc(cmd_cap * sizeof(fh_char));
    size_t pos = 0;
    const fh_char *args[3];
    int i;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    DWORD code = 0;
    DWORD wait_rc;
    if (timed_out != NULL) {
        *timed_out = 0;
    }
    if (os_error != NULL) {
        *os_error = 0;
    }
    if (cmd == NULL) {
        return 1;
    }
    args[0] = arg1;
    args[1] = arg2;
    args[2] = arg3;
    cmd[0] = 0;
    if (fh_quote_arg(cmd, cmd_cap, &pos, exe) != 0) {
        free(cmd);
        return 1;
    }
    for (i = 0; i < 3; i++) {
        if (args[i] == NULL) {
            continue;
        }
        if (pos + 1 >= cmd_cap) {
            free(cmd);
            return 1;
        }
        cmd[pos++] = (fh_char)' ';
        cmd[pos] = 0;
        if (fh_quote_arg(cmd, cmd_cap, &pos, args[i]) != 0) {
            free(cmd);
            return 1;
        }
    }
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    if (!CreateProcessW(exe, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW,
                        NULL, cwd, &si, &pi)) {
        if (os_error != NULL) {
            *os_error = (unsigned long)GetLastError();
        }
        free(cmd);
        return 1;
    }
    free(cmd);
    wait_rc = WaitForSingleObject(pi.hProcess, (DWORD)timeout_ms);
    if (wait_rc == WAIT_TIMEOUT) {
        /* Timed out. The process is left running on purpose
           (see fh_os.h): closing the handles does not stop
           it, and nothing here terminates it. */
        if (timed_out != NULL) {
            *timed_out = 1;
        }
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        return 2;
    }
    if (wait_rc != WAIT_OBJECT_0) {
        if (os_error != NULL) {
            *os_error = (unsigned long)GetLastError();
        }
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        return 1;
    }
    if (!GetExitCodeProcess(pi.hProcess, &code)) {
        code = 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    if (exit_code != NULL) {
        *exit_code = (unsigned long)code;
    }
    return 0;
}

void fh_os_utc_stamp(char *out, size_t cap)
{
    SYSTEMTIME st;
    char tmp[32];
    GetSystemTime(&st);
    /* Built by hand so no C runtime format call is needed. */
    tmp[0] = (char)('0' + (st.wYear / 1000) % 10);
    tmp[1] = (char)('0' + (st.wYear / 100) % 10);
    tmp[2] = (char)('0' + (st.wYear / 10) % 10);
    tmp[3] = (char)('0' + st.wYear % 10);
    tmp[4] = '-';
    tmp[5] = (char)('0' + (st.wMonth / 10) % 10);
    tmp[6] = (char)('0' + st.wMonth % 10);
    tmp[7] = '-';
    tmp[8] = (char)('0' + (st.wDay / 10) % 10);
    tmp[9] = (char)('0' + st.wDay % 10);
    tmp[10] = ' ';
    tmp[11] = (char)('0' + (st.wHour / 10) % 10);
    tmp[12] = (char)('0' + st.wHour % 10);
    tmp[13] = ':';
    tmp[14] = (char)('0' + (st.wMinute / 10) % 10);
    tmp[15] = (char)('0' + st.wMinute % 10);
    tmp[16] = ':';
    tmp[17] = (char)('0' + (st.wSecond / 10) % 10);
    tmp[18] = (char)('0' + st.wSecond % 10);
    tmp[19] = ' ';
    tmp[20] = 'U';
    tmp[21] = 'T';
    tmp[22] = 'C';
    tmp[23] = '\0';
    if (cap > 0) {
        size_t i = 0;
        while (tmp[i] != '\0' && i + 1 < cap) {
            out[i] = tmp[i];
            i++;
        }
        out[i] = '\0';
    }
}
