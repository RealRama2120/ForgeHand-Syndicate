/* The platform surface for the ForgeHand launcher DLL.
   Everything above this header is platform independent C.
   Two implementations exist:
     fh_os_win.c    Win32, compiled into the DLL.
     fh_os_posix.c  POSIX stdio and process calls, compiled
                    only into the host test harness
                    (FH_HOST_TEST builds).
   Path strings are fh_char: wchar_t on Windows, char on
   POSIX hosts. FH_T("...") makes a literal of that type.
   Functions return 0 on success and nonzero on failure,
   except where the comment says otherwise. */
#ifndef FH_OS_H
#define FH_OS_H

#include <stddef.h>

#ifdef _WIN32
#include <wchar.h>
typedef wchar_t fh_char;
#define FH_T(x) L##x
#else
typedef char fh_char;
#define FH_T(x) x
#endif

#define FH_MAX_PATH 1024
/* The most forge entries a cleanup record may hold. The
   Python writer rebuilds the list from every journal in
   the data folder with no smaller limit of its own, so
   this cap sits far above any real forge count; a record
   claiming more entries than this is damaged and fails
   whole. The parsed record lives on the heap at this
   size, never on a stack. */
#define FH_MAX_FORGES 1024

size_t fh_slen(const fh_char *s);
int fh_scopy(fh_char *dst, size_t cap, const fh_char *src);
int fh_scat(fh_char *dst, size_t cap, const fh_char *src);
int fh_seqi(const fh_char *a, const fh_char *b); /* case folded compare, 1 if equal */
/* Join dir and name with the platform separator. */
int fh_path_join(fh_char *dst, size_t cap, const fh_char *dir,
                 const fh_char *name);
/* 1 when path resolves strictly under dir: the compare is
   case folded and separator normalized, the match must end
   on a separator boundary (a sibling folder sharing a name
   prefix does not pass), and any dot or dot-dot component
   in path fails the check. */
int fh_path_is_under(const fh_char *path, const fh_char *dir);
/* Split a full path into its folder part (no trailing
   separator). Returns 0 on success. */
int fh_path_dirname(fh_char *dst, size_t cap, const fh_char *path);

/* 1 if the path exists (file or folder), else 0. */
int fh_os_exists(const fh_char *path);
int fh_os_is_dir(const fh_char *path);
/* Create one folder level. 0 if it exists afterwards. */
int fh_os_mkdir(const fh_char *path);
int fh_os_rmdir(const fh_char *path);
int fh_os_delete_file(const fh_char *path);
/* Plain rename: fails when the target already exists. */
int fh_os_rename_file(const fh_char *from, const fh_char *to);
/* Atomic replace: the target, if any, is replaced by the
   source in one rename (MoveFileExW with
   MOVEFILE_REPLACE_EXISTING on Windows, rename on POSIX). */
int fh_os_replace_file(const fh_char *from, const fh_char *to);
/* Copy a file, flushing the copy's buffers to disk before
   it is closed, so a later rename is not backed only by
   cached bytes. */
int fh_os_copy_file(const fh_char *from, const fh_char *to);
/* Create a file only when it does not already exist, and
   write data into it. Returns 0 when created, 1 when the
   file already existed, 2 on any other failure. Used for
   the trigger lock file. */
int fh_os_create_exclusive(const fh_char *path, const char *data,
                           size_t len);
/* 1 when the path is a reparse point (a symlink on POSIX,
   a reparse point on Windows), else 0. */
int fh_os_is_reparse(const fh_char *path);
/* The file's last write time as seconds since the Unix
   epoch. Returns 0 on success. */
int fh_os_file_mtime_epoch(const fh_char *path, unsigned long *out);
/* The current time as seconds since the Unix epoch. */
unsigned long fh_os_now_epoch(void);
/* The current time as microseconds since the Unix epoch.
   The lock stamp carries a fractional part (the Python
   handler stamps its run lock with a float of time.time()),
   so the C side needs the same resolution to write stamps
   both sides can parse and compare exactly. */
unsigned long long fh_os_now_epoch_us(void);
void fh_os_sleep_ms(unsigned int ms);

/* Streaming read, for hashing and for the cleanup record. */
typedef struct fh_file fh_file;
fh_file *fh_os_open_read(const fh_char *path);
size_t fh_os_read(fh_file *f, void *buf, size_t cap); /* 0 at end or on error */
int fh_os_read_error(fh_file *f);                     /* 1 if the last read failed */
void fh_os_close(fh_file *f);

/* Whole file writes. fh_os_write_file replaces the file.
   fh_os_append_file adds to it, creating it if needed. Text
   is plain bytes (UTF-8) on both platforms. */
int fh_os_write_file(const fh_char *path, const char *data, size_t len);
int fh_os_append_file(const fh_char *path, const char *data, size_t len);

/* Read a whole small file into a malloc'd buffer (caller
   frees with fh_os_free). Used for the cleanup record.
   Returns NULL on failure or if the file is over cap. */
char *fh_os_read_all(const fh_char *path, size_t cap, size_t *out_len);
void fh_os_free(void *p);

/* Directory listing: calls cb once per entry (name only, no
   path). is_reparse is 1 for a reparse point or symlink,
   which is never reported as a plain folder to walk into.
   Return nonzero from cb to stop early. */
typedef int (*fh_list_cb)(void *ctx, const fh_char *name, int is_dir,
                          int is_reparse);
int fh_os_list_dir(const fh_char *path, fh_list_cb cb, void *ctx);

/* Run a program and wait for it to exit, up to timeout_ms.
   The arguments are exe, arg1, arg2, arg3 (any of arg1..arg3
   may be NULL) and the working folder. Returns 0 and stores
   the exit code when the program finished in time, 1 when
   the program could not be started (the OS error is stored
   in os_error when it is not NULL), and 2 on timeout. On
   timeout the program is left running: it is never killed,
   because the handler may be in the middle of a swap. */
int fh_os_run_sync(const fh_char *exe, const fh_char *arg1,
                   const fh_char *arg2, const fh_char *arg3,
                   const fh_char *cwd, unsigned long *exit_code,
                   unsigned long timeout_ms, int *timed_out,
                   unsigned long *os_error);

/* The current UTC time as "YYYY-MM-DD HH:MM:SS UTC", the
   shape the Python handler writes at the start of a log
   line. out needs room for 24 chars plus a NUL. */
void fh_os_utc_stamp(char *out, size_t cap);

#endif
