/* POSIX implementation of the fh_os_* surface.
   Compiled only into the host test harness (FH_HOST_TEST).
   Never compiled into the DLL. */
#define _POSIX_C_SOURCE 200809L
#ifndef FH_HOST_TEST
#error "fh_os_posix.c is for host test builds only (FH_HOST_TEST)"
#endif
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include "fh_os.h"

struct fh_file {
    FILE *fp;
    int error;
};

int fh_os_exists(const fh_char *path)
{
    struct stat st;
    return stat(path, &st) == 0;
}

int fh_os_is_dir(const fh_char *path)
{
    struct stat st;
    return stat(path, &st) == 0 && S_ISDIR(st.st_mode);
}

int fh_os_mkdir(const fh_char *path)
{
    if (mkdir(path, 0777) == 0) {
        return 0;
    }
    return fh_os_is_dir(path) ? 0 : 1;
}

int fh_os_rmdir(const fh_char *path)
{
    return rmdir(path) == 0 ? 0 : 1;
}

int fh_os_delete_file(const fh_char *path)
{
    return remove(path) == 0 ? 0 : 1;
}

int fh_os_rename_file(const fh_char *from, const fh_char *to)
{
    /* POSIX rename replaces an existing target, so the
       plain rename keeps the Windows shape (fail when the
       target exists) by checking first. */
    struct stat st;
    if (lstat(to, &st) == 0) {
        return 1;
    }
    return rename(from, to) == 0 ? 0 : 1;
}

int fh_os_replace_file(const fh_char *from, const fh_char *to)
{
    return rename(from, to) == 0 ? 0 : 1;
}

int fh_os_copy_file(const fh_char *from, const fh_char *to)
{
    FILE *in = fopen(from, "rb");
    FILE *out;
    char *buf = (char *)malloc(65536u);
    size_t n;
    int bad = 0;
    if (in == NULL || buf == NULL) {
        if (in != NULL) {
            fclose(in);
        }
        free(buf);
        return 1;
    }
    out = fopen(to, "wb");
    if (out == NULL) {
        fclose(in);
        free(buf);
        return 1;
    }
    while ((n = fread(buf, 1, 65536u, in)) > 0) {
        if (fwrite(buf, 1, n, out) != n) {
            bad = 1;
            break;
        }
    }
    if (ferror(in)) {
        bad = 1;
    }
    /* Flush the copy to disk before it closes, matching the
       Windows FlushFileBuffers behaviour, so a following
       rename is not backed only by cached bytes. */
    if (!bad && fflush(out) != 0) {
        bad = 1;
    }
    if (!bad && fsync(fileno(out)) != 0) {
        bad = 1;
    }
    if (fclose(out) != 0) {
        bad = 1;
    }
    fclose(in);
    free(buf);
    return bad;
}

int fh_os_create_exclusive(const fh_char *path, const char *data,
                           size_t len)
{
    int fd = open(path, O_CREAT | O_EXCL | O_WRONLY, 0666);
    size_t off = 0;
    if (fd < 0) {
        return errno == EEXIST ? 1 : 2;
    }
    while (off < len) {
        ssize_t wrote = write(fd, data + off, len - off);
        if (wrote <= 0) {
            close(fd);
            unlink(path);
            return 2;
        }
        off += (size_t)wrote;
    }
    close(fd);
    return 0;
}

int fh_os_is_reparse(const fh_char *path)
{
    struct stat st;
    return lstat(path, &st) == 0 && S_ISLNK(st.st_mode);
}

int fh_os_file_mtime_epoch(const fh_char *path, unsigned long *out)
{
    struct stat st;
    if (stat(path, &st) != 0) {
        return 1;
    }
    *out = (unsigned long)st.st_mtime;
    return 0;
}

unsigned long fh_os_now_epoch(void)
{
    return (unsigned long)time(NULL);
}

unsigned long long fh_os_now_epoch_us(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        return (unsigned long long)time(NULL) * 1000000ull;
    }
    return (unsigned long long)ts.tv_sec * 1000000ull +
           (unsigned long long)(ts.tv_nsec / 1000L);
}

void fh_os_sleep_ms(unsigned int ms)
{
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000u);
    ts.tv_nsec = (long)(ms % 1000u) * 1000000L;
    nanosleep(&ts, NULL);
}

fh_file *fh_os_open_read(const fh_char *path)
{
    FILE *fp = fopen(path, "rb");
    fh_file *f;
    if (fp == NULL) {
        return NULL;
    }
    f = (fh_file *)malloc(sizeof(fh_file));
    if (f == NULL) {
        fclose(fp);
        return NULL;
    }
    f->fp = fp;
    f->error = 0;
    return f;
}

size_t fh_os_read(fh_file *f, void *buf, size_t cap)
{
    size_t n = fread(buf, 1, cap, f->fp);
    if (n == 0 && ferror(f->fp)) {
        f->error = 1;
    }
    return n;
}

int fh_os_read_error(fh_file *f)
{
    return f->error;
}

void fh_os_close(fh_file *f)
{
    if (f != NULL) {
        fclose(f->fp);
        free(f);
    }
}

int fh_os_write_file(const fh_char *path, const char *data, size_t len)
{
    FILE *fp = fopen(path, "wb");
    int bad = 0;
    if (fp == NULL) {
        return 1;
    }
    if (len > 0 && fwrite(data, 1, len, fp) != len) {
        bad = 1;
    }
    if (fclose(fp) != 0) {
        bad = 1;
    }
    return bad;
}

int fh_os_append_file(const fh_char *path, const char *data, size_t len)
{
    FILE *fp = fopen(path, "ab");
    int bad = 0;
    if (fp == NULL) {
        return 1;
    }
    if (len > 0 && fwrite(data, 1, len, fp) != len) {
        bad = 1;
    }
    if (fclose(fp) != 0) {
        bad = 1;
    }
    return bad;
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
    DIR *d = opendir(path);
    struct dirent *ent;
    if (d == NULL) {
        return 1;
    }
    while ((ent = readdir(d)) != NULL) {
        fh_char full[FH_MAX_PATH];
        struct stat st;
        int is_dir = 0;
        int is_reparse = 0;
        if (strcmp(ent->d_name, ".") == 0 ||
            strcmp(ent->d_name, "..") == 0) {
            continue;
        }
        if (fh_path_join(full, FH_MAX_PATH, path, ent->d_name) != 0) {
            continue;
        }
        if (lstat(full, &st) == 0) {
            is_reparse = S_ISLNK(st.st_mode) ? 1 : 0;
            is_dir = (!is_reparse && S_ISDIR(st.st_mode)) ? 1 : 0;
        }
        if (cb(ctx, ent->d_name, is_dir, is_reparse)) {
            break;
        }
    }
    closedir(d);
    return 0;
}

int fh_os_run_sync(const fh_char *exe, const fh_char *arg1,
                   const fh_char *arg2, const fh_char *arg3,
                   const fh_char *cwd, unsigned long *exit_code,
                   unsigned long timeout_ms, int *timed_out,
                   unsigned long *os_error)
{
    /* An error pipe tells a failed exec apart from a
       program that ran and exited nonzero, matching what
       CreateProcessW reports directly on Windows: the
       write end is close-on-exec, so a successful exec
       closes it (the parent reads end of file), and a
       failed exec lets the child send its errno first. */
    int errpipe[2];
    pid_t pid;
    int status = 0;
    unsigned long waited = 0;
    if (timed_out != NULL) {
        *timed_out = 0;
    }
    if (os_error != NULL) {
        *os_error = 0;
    }
    if (pipe(errpipe) != 0) {
        if (os_error != NULL) {
            *os_error = (unsigned long)errno;
        }
        return 1;
    }
    {
        int flags = fcntl(errpipe[1], F_GETFD);
        if (flags >= 0) {
            fcntl(errpipe[1], F_SETFD, flags | FD_CLOEXEC);
        }
    }
    pid = fork();
    if (pid < 0) {
        if (os_error != NULL) {
            *os_error = (unsigned long)errno;
        }
        close(errpipe[0]);
        close(errpipe[1]);
        return 1;
    }
    if (pid == 0) {
        const char *argv[5];
        int n = 0;
        int child_err = 0;
        close(errpipe[0]);
        if (cwd != NULL && chdir(cwd) != 0) {
            child_err = errno;
            if (write(errpipe[1], &child_err, sizeof(child_err)) < 0) {
            }
            _exit(127);
        }
        argv[n++] = exe;
        if (arg1 != NULL) {
            argv[n++] = arg1;
        }
        if (arg2 != NULL) {
            argv[n++] = arg2;
        }
        if (arg3 != NULL) {
            argv[n++] = arg3;
        }
        argv[n] = NULL;
        execv(exe, (char *const *)argv);
        child_err = errno;
        if (write(errpipe[1], &child_err, sizeof(child_err)) < 0) {
        }
        _exit(127);
    }
    close(errpipe[1]);
    {
        int child_err = 0;
        ssize_t got = read(errpipe[0], &child_err, sizeof(child_err));
        close(errpipe[0]);
        if (got == (ssize_t)sizeof(child_err)) {
            int st2 = 0;
            (void)waitpid(pid, &st2, 0);
            if (os_error != NULL) {
                *os_error = (unsigned long)child_err;
            }
            return 1;
        }
    }
    for (;;) {
        pid_t done = waitpid(pid, &status, WNOHANG);
        if (done == pid) {
            break;
        }
        if (done < 0) {
            if (os_error != NULL) {
                *os_error = (unsigned long)errno;
            }
            return 1;
        }
        if (waited >= timeout_ms) {
            /* Timed out. The child is left running on
               purpose (see fh_os.h); it is not killed. */
            if (timed_out != NULL) {
                *timed_out = 1;
            }
            return 2;
        }
        fh_os_sleep_ms(10u);
        waited += 10ul;
    }
    if (exit_code != NULL) {
        *exit_code = WIFEXITED(status) ? (unsigned long)WEXITSTATUS(status)
                                       : 1ul;
    }
    return 0;
}

void fh_os_utc_stamp(char *out, size_t cap)
{
    time_t now = time(NULL);
    struct tm tmv;
    if (gmtime_r(&now, &tmv) == NULL) {
        if (cap > 0) {
            out[0] = '\0';
        }
        return;
    }
    (void)strftime(out, cap, "%Y-%m-%d %H:%M:%S UTC", &tmv);
}
