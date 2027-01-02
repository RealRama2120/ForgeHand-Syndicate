/* ForgeHand launcher proxy for dxgi.dll.

   This DLL is placed in the game folder next to ACS.exe.
   Windows loads it for the game's dxgi import because the
   application folder comes first in the DLL search order
   for that import. Every export forwards to the genuine
   system dxgi.dll, loaded at run time by absolute path
   (the system folder plus the real DLL name). No copy of
   Microsoft's DLL is shipped or renamed.

   DllMain does the minimum: store the module handle and
   this DLL's own path, and turn off thread notifications.
   No file work, no library loads and no process creation
   happen under loader lock. The one time setup runs on
   the first forwarded export call, guarded by
   InitOnceExecuteOnce: load the real dxgi.dll, resolve
   every export, then run the trigger from fh_cleanup.c
   exactly once per process. A failed handler sync ends
   the process before anything is forwarded.

   Why a failed sync ends the process (ExitProcess) rather
   than returning an error from the export: the trigger
   fires on whichever export the game calls first, and
   several of them (the void returns, the D3DKMT set) have
   no error channel at all. Returning an error where one
   exists would therefore sometimes launch the game
   unsynced and sometimes stop it, depending on which call
   happened to come first. Ending the process is the one
   outcome that is the same on every path. The cost is
   visibility: a launcher reads the exit as a crash, so
   the stop path also shows a short message box naming the
   log file, on top of the log lines themselves.

   Why the trigger waits up to 60 minutes for the handler:
   a real sync of a large forge took about 8 minutes in
   the 1.x tests, so a short cap would stop healthy
   launches. A wedged handler is worse than a stopped
   launch only if it hangs forever with no word, so the
   wait is capped at 60 minutes, the timeout is logged,
   and the launch is then stopped. The handler itself is
   never terminated: it may be in the middle of a swap,
   and killing it there can leave the game file in a state
   nothing recorded.

   Why an unknown own path means forward only: if
   GetModuleFileNameW fails or truncates, this DLL does
   not know which folder it sits in, so it cannot locate
   the handler, the data folder or itself with any
   confidence. Running the trigger on a guessed folder
   could sync or clean the wrong game entirely. The real
   dxgi is still loaded and forwarded, so the game runs;
   only the ForgeHand work is skipped, because there is
   no safe folder to do it against.

   The dxgi specific parts are this file (the export list
   and the wrappers) and fh_proxy_config.h (the DLL
   names). The trigger, the record parser and the SHA-256
   live in fh_cleanup.c and fh_sha256.c and know nothing
   about dxgi. */
#include <windows.h>
#include <stdlib.h>
#include <string.h>
#include "fh_cleanup.h"
#include "fh_os.h"
#include "fh_proxy_config.h"

/* ---------- export index ---------- */

#define FH_X_LIST \
    X(ApplyCompatResolutionQuirking) \
    X(CompatString) \
    X(CompatValue) \
    X(CreateDXGIFactory) \
    X(CreateDXGIFactory1) \
    X(CreateDXGIFactory2) \
    X(D3DKMTCloseAdapter) \
    X(D3DKMTCreateAllocation) \
    X(D3DKMTCreateContext) \
    X(D3DKMTCreateDevice) \
    X(D3DKMTCreateSynchronizationObject) \
    X(D3DKMTDestroyAllocation) \
    X(D3DKMTDestroyContext) \
    X(D3DKMTDestroyDevice) \
    X(D3DKMTDestroySynchronizationObject) \
    X(D3DKMTEscape) \
    X(D3DKMTGetContextSchedulingPriority) \
    X(D3DKMTGetDeviceState) \
    X(D3DKMTGetDisplayModeList) \
    X(D3DKMTGetMultisampleMethodList) \
    X(D3DKMTGetRuntimeData) \
    X(D3DKMTGetSharedPrimaryHandle) \
    X(D3DKMTLock) \
    X(D3DKMTOpenAdapterFromHdc) \
    X(D3DKMTOpenResource) \
    X(D3DKMTPresent) \
    X(D3DKMTQueryAdapterInfo) \
    X(D3DKMTQueryAllocationResidency) \
    X(D3DKMTQueryResourceInfo) \
    X(D3DKMTRender) \
    X(D3DKMTSetAllocationPriority) \
    X(D3DKMTSetContextSchedulingPriority) \
    X(D3DKMTSetDisplayMode) \
    X(D3DKMTSetDisplayPrivateDriverFormat) \
    X(D3DKMTSetGammaRamp) \
    X(D3DKMTSetVidPnSourceOwner) \
    X(D3DKMTSignalSynchronizationObject) \
    X(D3DKMTUnlock) \
    X(D3DKMTWaitForSynchronizationObject) \
    X(D3DKMTWaitForVerticalBlankEvent) \
    X(DXGID3D10CreateDevice) \
    X(DXGID3D10CreateLayeredDevice) \
    X(DXGID3D10ETWRundown) \
    X(DXGID3D10GetLayeredDeviceSize) \
    X(DXGID3D10RegisterLayers) \
    X(DXGIDeclareAdapterRemovalSupport) \
    X(DXGIDeclareAdapterRemovalSupport1) \
    X(DXGIDumpJournal) \
    X(DXGIGetDebugInterface1) \
    X(DXGIReportAdapterConfiguration) \
    X(DXGIRevertToSxS) \
    X(OpenAdapter10) \
    X(OpenAdapter10_2) \
    X(PIXBeginCapture) \
    X(PIXEndCapture) \
    X(PIXGetCaptureState) \
    X(SetAppCompatStringPointer) \
    X(UpdateHMDEmulationStatus)

enum {
#define X(name) FH_IDX_##name,
    FH_X_LIST
#undef X
    FH_IDX_COUNT
};

static const char *const fh_export_names[FH_IDX_COUNT] = {
#define X(name) #name,
    FH_X_LIST
#undef X
};

static void *fh_slots[FH_IDX_COUNT];
static HMODULE fh_self_module;
static fh_char fh_self_path[FH_MAX_PATH];
static INIT_ONCE fh_once = INIT_ONCE_STATIC_INIT;

/* The marker the Python setup looks for in this DLL's
   bytes to tell ForgeHand's DLL from a foreign one
   (DLL_MARKER in firstrun.py). It must stay a referenced
   literal: fh_marker_text below is called during setup,
   so the string is part of the shipped binary, not dead
   data the linker can drop. */
static const char fh_marker[] = "ForgeHand/dxgi-proxy";

/* Deliberately not static, and its result is stored to a
   volatile pointer during setup: a static helper whose
   result is discarded can be optimized away whole, taking
   the marker bytes out of the binary with it. */
static volatile const char *fh_marker_keep;

const char *fh_marker_text(void)
{
    return fh_marker;
}

/* What the one time setup decided, recorded by the
   InitOnce callback and acted on by its wrapper. The
   callback itself never logs the final word and never
   ends the process: ExitProcess inside an InitOnce
   callback can deadlock the other threads blocked in
   InitOnceExecuteOnce, so the stop decision is carried
   out by fh_ensure_init after the callback completes. */
enum fh_init_outcome {
    FH_INIT_PENDING = 0,
    FH_INIT_FORWARD = 1,  /* loaded, trigger said forward */
    FH_INIT_STOP = 2,     /* loaded, trigger said stop */
    FH_INIT_LOAD_FAIL = 3 /* the real dxgi could not load */
};

static volatile long fh_outcome = FH_INIT_PENDING;
static volatile long fh_stop_announced = 0;
static volatile long fh_load_fail_logged = 0;

/* ---------- logging ---------- */

/* Append one line to ForgeHandData\forgehand.log in the
   Python handler's shape: a bracketed UTC stamp, then the
   message. Best effort; a log failure must never crash
   the game process. */
static void fh_dll_log(void *ctx, const char *message)
{
    /* The paths block lives on the heap: ten full paths of
       wide characters are far over a safe stack frame. */
    fh_paths *paths = (fh_paths *)malloc(sizeof(fh_paths));
    char stamp[32];
    char line[FH_MAX_PATH + 512];
    size_t n = 0;
    size_t i;
    (void)ctx;
    if (fh_logging_disabled()) {
        /* Stage 2 removed the data folder. This sink would
           recreate it just to hold a new log, undoing the
           removal, so it stays silent. */
        free(paths);
        return;
    }
    if (paths == NULL || fh_self_path[0] == 0 ||
        fh_paths_from_dll(fh_self_path, paths) != 0) {
        free(paths);
        return;
    }
    fh_os_mkdir(paths->data_dir);
    fh_os_utc_stamp(stamp, sizeof(stamp));
    line[n++] = '[';
    for (i = 0; stamp[i] != '\0' && n + 1 < sizeof(line); i++) {
        line[n++] = stamp[i];
    }
    if (n + 2 < sizeof(line)) {
        line[n++] = ']';
        line[n++] = ' ';
    }
    for (i = 0; message[i] != '\0' && n + 1 < sizeof(line); i++) {
        line[n++] = message[i];
    }
    line[n++] = '\n';
    (void)fh_os_append_file(paths->log_path, line, n);
    free(paths);
}

/* ---------- one time setup ---------- */

static BOOL CALLBACK fh_init_once(PINIT_ONCE once, PVOID param,
                                  PVOID *context)
{
    wchar_t sysdir[MAX_PATH];
    wchar_t real_path[MAX_PATH];
    UINT len;
    HMODULE real_module;
    int i;
    (void)once;
    (void)param;
    (void)context;
    fh_marker_keep = fh_marker_text();
    len = GetSystemDirectoryW(sysdir, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) {
        fh_outcome = FH_INIT_LOAD_FAIL;
        return FALSE; /* a later call may retry */
    }
    if (fh_scopy(real_path, MAX_PATH, sysdir) != 0 ||
        fh_scat(real_path, MAX_PATH, L"\\") != 0 ||
        fh_scat(real_path, MAX_PATH, FH_REAL_DLL_NAME) != 0) {
        fh_outcome = FH_INIT_LOAD_FAIL;
        return FALSE;
    }
    real_module = LoadLibraryW(real_path);
    if (real_module == NULL) {
        fh_outcome = FH_INIT_LOAD_FAIL;
        return FALSE;
    }
    for (i = 0; i < FH_IDX_COUNT; i++) {
        fh_slots[i] = (void *)GetProcAddress(real_module,
                                             fh_export_names[i]);
    }
    /* The trigger runs here, on the first forwarded call,
       not under loader lock: this DLL finished loading
       before any export could be called. Its decision is
       recorded, not acted on: the wrapper below owns the
       final log line and any ExitProcess. */
    fh_outcome = FH_INIT_FORWARD;
    if (fh_self_path[0] != 0) {
        fh_paths *paths = (fh_paths *)malloc(sizeof(fh_paths));
        if (paths != NULL) {
            if (fh_paths_from_dll(fh_self_path, paths) == 0 &&
                fh_run_trigger(paths, fh_dll_log, NULL) ==
                    FH_TRIGGER_STOP) {
                fh_outcome = FH_INIT_STOP;
            }
            free(paths);
        }
    }
    /* An empty own path reaches here with the outcome left
       at forward: forward only, per the header comment. */
    return TRUE;
}

/* Show the stop message box on the export thread, outside
   loader lock, naming the log file so the user can find
   the reason. Best effort and short. */
static void fh_show_stop_box(void)
{
    fh_paths *paths = (fh_paths *)malloc(sizeof(fh_paths));
    wchar_t *text;
    const wchar_t *lead =
        L"ForgeHand stopped the game from starting.\n"
        L"The reason is in the log file:\n";
    size_t lead_len;
    size_t path_len = 0;
    size_t k;
    if (paths == NULL) {
        return;
    }
    if (fh_self_path[0] == 0 ||
        fh_paths_from_dll(fh_self_path, paths) != 0) {
        free(paths);
        return;
    }
    lead_len = fh_slen(lead);
    path_len = fh_slen(paths->log_path);
    text = (wchar_t *)malloc((lead_len + path_len + 1) *
                             sizeof(wchar_t));
    if (text == NULL) {
        free(paths);
        return;
    }
    for (k = 0; k < lead_len; k++) {
        text[k] = lead[k];
    }
    for (k = 0; k < path_len; k++) {
        text[lead_len + k] = paths->log_path[k];
    }
    text[lead_len + path_len] = 0;
    MessageBoxW(NULL, text, L"ForgeHand",
                MB_OK | MB_ICONWARNING);
    free(text);
    free(paths);
}

static void fh_ensure_init(void)
{
    BOOL ok = InitOnceExecuteOnce(&fh_once, fh_init_once, NULL, NULL);
    if (!ok || fh_outcome == FH_INIT_LOAD_FAIL) {
        /* The callback returned FALSE, so the once is not
           marked done and a later export call retries the
           load. This call fails on its own (the wrappers
           see empty slots and return their failure value). */
        if (InterlockedExchange(&fh_load_fail_logged, 1) == 0) {
            fh_dll_log(NULL,
                       "launcher dll: the real system dxgi.dll "
                       "could not be loaded, so no graphics "
                       "calls can be forwarded.");
        }
        return;
    }
    if (fh_outcome == FH_INIT_STOP) {
        /* The callback has completed, so no thread is
           blocked inside InitOnceExecuteOnce on this
           decision. The first caller logs and shows the
           message box; every caller ends the process. */
        if (InterlockedExchange(&fh_stop_announced, 1) == 0) {
            fh_dll_log(NULL,
                       "launcher dll: the game was stopped "
                       "before it started. The log lines above "
                       "say why.");
            fh_show_stop_box();
        }
        ExitProcess(1);
    }
}

BOOL WINAPI DllMain(HINSTANCE module, DWORD reason, LPVOID reserved)
{
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        DWORD len;
        fh_self_module = module;
        DisableThreadLibraryCalls(module);
        len = GetModuleFileNameW(module, fh_self_path, FH_MAX_PATH);
        /* A return equal to the buffer size means the path
           was truncated, which is a failure like any other:
           a cut path would derive a wrong game folder. */
        if (len == 0 || len >= (DWORD)FH_MAX_PATH) {
            fh_self_path[0] = 0;
        }
    }
    return TRUE;
}

/* ---------- function pointer shapes ---------- */

typedef HRESULT (WINAPI *fh_fn_factory)(const IID *riid, void **out);
typedef HRESULT (WINAPI *fh_fn_factory2)(UINT flags, const IID *riid,
                                         void **out);
typedef HRESULT (WINAPI *fh_fn_noargs_hr)(void);
typedef HRESULT (WINAPI *fh_fn_bool_hr)(BOOL arg);
typedef BOOL (WINAPI *fh_fn_noargs_bool)(void);
typedef long (WINAPI *fh_fn_kmt)(void *args); /* NTSTATUS shape */
typedef unsigned int (WINAPI *fh_fn_handle_noargs)(void);
typedef HRESULT (WINAPI *fh_fn_d3d10_create)(
    HMODULE module, void *factory, void *adapter, UINT flags,
    const void *feature_levels, UINT feature_level_count, void **out);
typedef HRESULT (WINAPI *fh_fn_layered_create)(void *unknown,
                                               const IID *riid,
                                               void **out);
typedef void (WINAPI *fh_fn_noargs_void)(void);
typedef size_t (WINAPI *fh_fn_layered_size)(const void *layers,
                                            UINT count);
typedef HRESULT (WINAPI *fh_fn_layers)(const void *layers, UINT count);
typedef HRESULT (WINAPI *fh_fn_ptr_hr)(void *arg);
typedef HRESULT (WINAPI *fh_fn_pix_begin)(DWORD flags, const void *params);
typedef HRESULT (WINAPI *fh_fn_pix_end)(BOOL discard);
typedef DWORD (WINAPI *fh_fn_noargs_dword)(void);
typedef const char *(WINAPI *fh_fn_compat_string)(const char *name);
typedef BOOL (WINAPI *fh_fn_compat_value)(const char *name,
                                          unsigned long long *value);
typedef void (WINAPI *fh_fn_set_string_ptr)(const char **ptr);
typedef BOOL (WINAPI *fh_fn_bool_bool)(BOOL arg);

#define FH_REAL(idx, type) ((type)fh_slots[idx])
#define FH_E_FAIL ((HRESULT)0x80004005L)
#define FH_STATUS_FAIL ((long)0xC0000001L)

/* ---------- the trigger relevant exports ---------- */

HRESULT WINAPI CreateDXGIFactory(const IID *riid, void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_CreateDXGIFactory, fh_fn_factory) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_CreateDXGIFactory, fh_fn_factory)(riid, out);
}

HRESULT WINAPI CreateDXGIFactory1(const IID *riid, void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_CreateDXGIFactory1, fh_fn_factory) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_CreateDXGIFactory1, fh_fn_factory)(riid, out);
}

HRESULT WINAPI CreateDXGIFactory2(UINT flags, const IID *riid, void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_CreateDXGIFactory2, fh_fn_factory2) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_CreateDXGIFactory2, fh_fn_factory2)(flags, riid,
                                                              out);
}

HRESULT WINAPI DXGIGetDebugInterface1(UINT flags, const IID *riid,
                                      void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIGetDebugInterface1, fh_fn_factory2) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGIGetDebugInterface1, fh_fn_factory2)(flags,
                                                                  riid,
                                                                  out);
}

HRESULT WINAPI DXGIDeclareAdapterRemovalSupport(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIDeclareAdapterRemovalSupport,
                fh_fn_noargs_hr) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGIDeclareAdapterRemovalSupport,
                   fh_fn_noargs_hr)();
}

HRESULT WINAPI DXGIDeclareAdapterRemovalSupport1(BOOL support)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIDeclareAdapterRemovalSupport1,
                fh_fn_bool_hr) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGIDeclareAdapterRemovalSupport1,
                   fh_fn_bool_hr)(support);
}

/* ---------- the rest of the dxgi family ---------- */

HRESULT WINAPI DXGIReportAdapterConfiguration(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIReportAdapterConfiguration,
                fh_fn_noargs_bool) == NULL) {
        return FALSE;
    }
    return FH_REAL(FH_IDX_DXGIReportAdapterConfiguration,
                   fh_fn_noargs_bool)();
}

void WINAPI DXGIRevertToSxS(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIRevertToSxS, fh_fn_noargs_void) != NULL) {
        FH_REAL(FH_IDX_DXGIRevertToSxS, fh_fn_noargs_void)();
    }
}

HRESULT WINAPI DXGIDumpJournal(void *callback)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGIDumpJournal, fh_fn_ptr_hr) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGIDumpJournal, fh_fn_ptr_hr)(callback);
}

/* ---------- the DXGID3D10 set ---------- */

HRESULT WINAPI DXGID3D10CreateDevice(HMODULE module, void *factory,
                                     void *adapter, UINT flags,
                                     const void *feature_levels,
                                     UINT feature_level_count, void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGID3D10CreateDevice,
                fh_fn_d3d10_create) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGID3D10CreateDevice, fh_fn_d3d10_create)(
        module, factory, adapter, flags, feature_levels,
        feature_level_count, out);
}

HRESULT WINAPI DXGID3D10CreateLayeredDevice(void *unknown,
                                            const IID *riid, void **out)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGID3D10CreateLayeredDevice,
                fh_fn_layered_create) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGID3D10CreateLayeredDevice,
                   fh_fn_layered_create)(unknown, riid, out);
}

void WINAPI DXGID3D10ETWRundown(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGID3D10ETWRundown, fh_fn_noargs_void) != NULL) {
        FH_REAL(FH_IDX_DXGID3D10ETWRundown, fh_fn_noargs_void)();
    }
}

size_t WINAPI DXGID3D10GetLayeredDeviceSize(const void *layers, UINT count)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGID3D10GetLayeredDeviceSize,
                fh_fn_layered_size) == NULL) {
        return 0;
    }
    return FH_REAL(FH_IDX_DXGID3D10GetLayeredDeviceSize,
                   fh_fn_layered_size)(layers, count);
}

HRESULT WINAPI DXGID3D10RegisterLayers(const void *layers, UINT count)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_DXGID3D10RegisterLayers, fh_fn_layers) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_DXGID3D10RegisterLayers, fh_fn_layers)(layers,
                                                                count);
}

/* ---------- the adapter entry points ---------- */

HRESULT WINAPI OpenAdapter10(void *args)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_OpenAdapter10, fh_fn_ptr_hr) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_OpenAdapter10, fh_fn_ptr_hr)(args);
}

HRESULT WINAPI OpenAdapter10_2(void *args)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_OpenAdapter10_2, fh_fn_ptr_hr) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_OpenAdapter10_2, fh_fn_ptr_hr)(args);
}

/* ---------- the PIX capture set ---------- */

HRESULT WINAPI PIXBeginCapture(DWORD flags, const void *params)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_PIXBeginCapture, fh_fn_pix_begin) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_PIXBeginCapture, fh_fn_pix_begin)(flags, params);
}

HRESULT WINAPI PIXEndCapture(BOOL discard)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_PIXEndCapture, fh_fn_pix_end) == NULL) {
        return FH_E_FAIL;
    }
    return FH_REAL(FH_IDX_PIXEndCapture, fh_fn_pix_end)(discard);
}

DWORD WINAPI PIXGetCaptureState(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_PIXGetCaptureState, fh_fn_noargs_dword) == NULL) {
        return 0;
    }
    return FH_REAL(FH_IDX_PIXGetCaptureState, fh_fn_noargs_dword)();
}

/* ---------- the app compatibility set ---------- */

void WINAPI ApplyCompatResolutionQuirking(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_ApplyCompatResolutionQuirking,
                fh_fn_noargs_void) != NULL) {
        FH_REAL(FH_IDX_ApplyCompatResolutionQuirking,
                fh_fn_noargs_void)();
    }
}

const char *WINAPI CompatString(const char *name)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_CompatString, fh_fn_compat_string) == NULL) {
        return NULL;
    }
    return FH_REAL(FH_IDX_CompatString, fh_fn_compat_string)(name);
}

BOOL WINAPI CompatValue(const char *name, unsigned long long *value)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_CompatValue, fh_fn_compat_value) == NULL) {
        return FALSE;
    }
    return FH_REAL(FH_IDX_CompatValue, fh_fn_compat_value)(name, value);
}

void WINAPI SetAppCompatStringPointer(const char **ptr)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_SetAppCompatStringPointer,
                fh_fn_set_string_ptr) != NULL) {
        FH_REAL(FH_IDX_SetAppCompatStringPointer,
                fh_fn_set_string_ptr)(ptr);
    }
}

BOOL WINAPI UpdateHMDEmulationStatus(BOOL enabled)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_UpdateHMDEmulationStatus, fh_fn_bool_bool) == NULL) {
        return FALSE;
    }
    return FH_REAL(FH_IDX_UpdateHMDEmulationStatus,
                   fh_fn_bool_bool)(enabled);
}

/* ---------- the D3DKMT set ----------
   Every function in this family takes one pointer to its
   parameter structure and returns an NTSTATUS, per the
   per function pages on Microsoft Learn (the local mingw
   toolchain ships no d3dkmthk.h). The one exception is
   D3DKMTGetSharedPrimaryHandle, which takes no argument
   and returns a handle. */

#define FH_KMT_WRAPPER(Name)                                              \
    long WINAPI Name(void *args)                                          \
    {                                                                     \
        fh_ensure_init();                                                 \
        if (FH_REAL(FH_IDX_##Name, fh_fn_kmt) == NULL) {                  \
            return FH_STATUS_FAIL;                                        \
        }                                                                 \
        return FH_REAL(FH_IDX_##Name, fh_fn_kmt)(args);                   \
    }

FH_KMT_WRAPPER(D3DKMTCloseAdapter)
FH_KMT_WRAPPER(D3DKMTCreateAllocation)
FH_KMT_WRAPPER(D3DKMTCreateContext)
FH_KMT_WRAPPER(D3DKMTCreateDevice)
FH_KMT_WRAPPER(D3DKMTCreateSynchronizationObject)
FH_KMT_WRAPPER(D3DKMTDestroyAllocation)
FH_KMT_WRAPPER(D3DKMTDestroyContext)
FH_KMT_WRAPPER(D3DKMTDestroyDevice)
FH_KMT_WRAPPER(D3DKMTDestroySynchronizationObject)
FH_KMT_WRAPPER(D3DKMTEscape)
FH_KMT_WRAPPER(D3DKMTGetContextSchedulingPriority)
FH_KMT_WRAPPER(D3DKMTGetDeviceState)
FH_KMT_WRAPPER(D3DKMTGetDisplayModeList)
FH_KMT_WRAPPER(D3DKMTGetMultisampleMethodList)
FH_KMT_WRAPPER(D3DKMTGetRuntimeData)
FH_KMT_WRAPPER(D3DKMTLock)
FH_KMT_WRAPPER(D3DKMTOpenAdapterFromHdc)
FH_KMT_WRAPPER(D3DKMTOpenResource)
FH_KMT_WRAPPER(D3DKMTPresent)
FH_KMT_WRAPPER(D3DKMTQueryAdapterInfo)
FH_KMT_WRAPPER(D3DKMTQueryAllocationResidency)
FH_KMT_WRAPPER(D3DKMTQueryResourceInfo)
FH_KMT_WRAPPER(D3DKMTRender)
FH_KMT_WRAPPER(D3DKMTSetAllocationPriority)
FH_KMT_WRAPPER(D3DKMTSetContextSchedulingPriority)
FH_KMT_WRAPPER(D3DKMTSetDisplayMode)
FH_KMT_WRAPPER(D3DKMTSetDisplayPrivateDriverFormat)
FH_KMT_WRAPPER(D3DKMTSetGammaRamp)
FH_KMT_WRAPPER(D3DKMTSetVidPnSourceOwner)
FH_KMT_WRAPPER(D3DKMTSignalSynchronizationObject)
FH_KMT_WRAPPER(D3DKMTUnlock)
FH_KMT_WRAPPER(D3DKMTWaitForSynchronizationObject)
FH_KMT_WRAPPER(D3DKMTWaitForVerticalBlankEvent)

unsigned int WINAPI D3DKMTGetSharedPrimaryHandle(void)
{
    fh_ensure_init();
    if (FH_REAL(FH_IDX_D3DKMTGetSharedPrimaryHandle,
                fh_fn_handle_noargs) == NULL) {
        return 0;
    }
    return FH_REAL(FH_IDX_D3DKMTGetSharedPrimaryHandle,
                   fh_fn_handle_noargs)();
}
