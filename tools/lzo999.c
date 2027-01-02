/* Batch LZO1X-999 compressor.
 * Input framing (stdin): repeated { u32le raw_size, raw bytes }.
 * Output framing (stdout): repeated { u32le out_size, bytes }.
 * A zero raw_size ends the input.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

typedef unsigned int lzo_uint32;
typedef unsigned long lzo_uint;
extern int lzo1x_999_compress(const unsigned char *, lzo_uint, unsigned char *, lzo_uint *, void *);
extern int lzo1x_decompress(const unsigned char *, lzo_uint, unsigned char *, lzo_uint *, void *);

/* Work memory the 999 compressor needs: the value the library
 * header lzo1x.h gives for LZO1X_999_MEM_COMPRESS. */
#define LZO1X_999_MEM_COMPRESS ((lzo_uint32)(14 * 16384L * sizeof(unsigned char *)))

/* Largest frame this helper will compress. ForgeHand writes the
 * stream itself and its frames are single forge blocks, far
 * under this bound; a header claiming more is a corrupt or
 * hostile stream, so it is refused before anything is allocated
 * for it. */
#define MAX_RAW_SIZE (512u * 1024u * 1024u)

/* Read exactly n bytes. Returns 1 on success, 0 when the stream
 * ended before the first byte, and -1 when it ended part way
 * through, so a cut off read is never taken for a clean end. */
static int read_all(unsigned char *buf, size_t n) {
    size_t got = 0;
    while (got < n) {
        size_t r = fread(buf + got, 1, n - got, stdin);
        if (r == 0) return got == 0 ? 0 : -1;
        got += r;
    }
    return 1;
}
static int write_all(const unsigned char *buf, size_t n) {
    return fwrite(buf, 1, n, stdout) == n;
}

int main(void) {
#ifdef _WIN32
    /* Windows text mode would translate bytes and treat
     * 0x1A as end of file; the stream is binary. */
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    void *wrk = malloc(LZO1X_999_MEM_COMPRESS);
    if (!wrk) return 2;
    unsigned char sizebuf[4];
    for (;;) {
        int head = read_all(sizebuf, 4);
        if (head == 0) break;
        if (head < 0) { fprintf(stderr, "truncated size header\n"); free(wrk); return 5; }
        unsigned int raw_size = sizebuf[0] | (sizebuf[1] << 8) | (sizebuf[2] << 16) | ((unsigned int)sizebuf[3] << 24);
        if (raw_size == 0) break;
        if (raw_size > MAX_RAW_SIZE) { fprintf(stderr, "frame size %u over the limit\n", raw_size); free(wrk); return 9; }
        unsigned char *in = malloc(raw_size);
        if (!in) { free(wrk); return 6; }
        if (read_all(in, raw_size) != 1) { free(in); free(wrk); return 3; }
        size_t out_cap = (size_t)raw_size + (size_t)raw_size / 16 + 64 + 3;
        unsigned char *out = malloc(out_cap);
        if (!out) { free(in); free(wrk); return 7; }
        lzo_uint out_len = (lzo_uint)out_cap;
        int rc = lzo1x_999_compress(in, raw_size, out, &out_len, wrk);
        if (rc != 0) { fprintf(stderr, "compress rc=%d\n", rc); free(in); free(out); free(wrk); return 4; }
        unsigned char ob[4];
        ob[0] = out_len & 0xff; ob[1] = (out_len >> 8) & 0xff; ob[2] = (out_len >> 16) & 0xff; ob[3] = (out_len >> 24) & 0xff;
        if (!write_all(ob, 4) || !write_all(out, (size_t)out_len) || fflush(stdout) != 0) {
            free(in); free(out); free(wrk);
            return 8;
        }
        free(in); free(out);
    }
    if (fflush(stdout) != 0) { free(wrk); return 8; }
    free(wrk);
    return 0;
}
