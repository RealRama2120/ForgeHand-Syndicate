/* The launcher trigger and the absence self-clean, in
   platform independent C. The Win32 and POSIX surfaces sit
   behind fh_os.h; the record parser, the SHA-256 use and
   the stage decisions here are shared by the DLL and by
   the host test harness. */
#ifndef FH_CLEANUP_H
#define FH_CLEANUP_H

#include "fh_os.h"

/* Log sink. The DLL passes a function that appends a line
   to ForgeHandData\forgehand.log in the Python handler's
   shape; the test harness can pass its own. Messages are
   plain bytes (UTF-8) with no trailing newline. */
typedef void (*fh_log_fn)(void *ctx, const char *message);

/* Once stage 2 has removed the data folder, logging must
   stay off for the rest of the process: the DLL's log sink
   creates the data folder again before appending, which
   would undo the removal. fh_cleanup.c checks this flag in
   its own log helper, and the DLL's sink checks it before
   touching the disk. */
void fh_disable_logging(void);
int fh_logging_disabled(void);

typedef struct {
    fh_char game_file[FH_MAX_PATH];
    fh_char backup[FH_MAX_PATH];
    char vanilla_sha256[65];
    char applied_sha256[65]; /* may be empty */
} fh_forge_entry;

typedef struct {
    fh_forge_entry forges[FH_MAX_FORGES];
    int count;
} fh_record;

/* Parse the cleanup record the Python handler writes
   (json.dumps with indent=2 and ensure_ascii=True). The
   parser checks the record's shape: a top level object
   holding a "version" number equal to the record version
   the handler stamps now (2) and a "forges" list of entry
   objects. Field order inside an entry does not matter,
   and compact or otherwise valid JSON spacing parses the
   same as the pinned layout. Hash fields are checked:
   vanilla_sha256 must be exactly 64 hex characters and
   applied_sha256 must be empty or exactly 64 hex
   characters. Any shape problem, truncation, unknown
   version or bad hash fails the whole record: the caller
   treats a failed record as unusable and keeps everything.
   Returns 0 and fills out on success. */
int fh_parse_cleanup_record(const char *text, fh_record *out);

typedef struct {
    fh_char game_dir[FH_MAX_PATH];
    fh_char data_dir[FH_MAX_PATH];
    fh_char handler_exe[FH_MAX_PATH];
    fh_char log_path[FH_MAX_PATH];
    fh_char record_path[FH_MAX_PATH];
    fh_char mark_path[FH_MAX_PATH];
    fh_char lock_path[FH_MAX_PATH];
    fh_char note_path[FH_MAX_PATH];
    fh_char dll_path[FH_MAX_PATH];
    fh_char disabled_dll_path[FH_MAX_PATH];
} fh_paths;

/* Work out every path from the DLL's own full path.
   Returns 0 on success. */
int fh_paths_from_dll(const fh_char *dll_path, fh_paths *out);

/* Streaming SHA-256 of a whole file. Returns 0 and writes
   64 hex digits plus a NUL on success. */
int fh_hash_file(const fh_char *path, char out_hex[65]);

#define FH_TRIGGER_FORWARD 0 /* keep going and forward the call */
#define FH_TRIGGER_STOP 1    /* stop the process before forwarding */

/* The one time trigger. Handler present: run it and wait;
   a failed run returns FH_TRIGGER_STOP, except that exit
   code 3 (another run holds the handler's lock) forwards.
   Handler missing: run the absence stage that applies
   (stage 1 restore, or stage 2 removal when the absence
   mark is already there and old enough) and return
   FH_TRIGGER_FORWARD. */
int fh_run_trigger(const fh_paths *paths, fh_log_fn log, void *log_ctx);

/* The two absence stages, separate so the test harness can
   drive them one at a time. */
void fh_absence_stage1(const fh_paths *paths, fh_log_fn log, void *log_ctx);
void fh_absence_stage2(const fh_paths *paths, fh_log_fn log, void *log_ctx);

#endif
