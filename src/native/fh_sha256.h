/* SHA-256, implemented from the FIPS 180-4 specification.
   Platform independent. Streaming: feed any number of bytes
   with fh_sha256_update, finish with fh_sha256_final, which
   writes 64 lower case hex digits plus a NUL into out_hex. */
#ifndef FH_SHA256_H
#define FH_SHA256_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint32_t state[8];
    uint64_t total_len;
    uint8_t block[64];
    size_t block_len;
} fh_sha256_ctx;

void fh_sha256_init(fh_sha256_ctx *ctx);
void fh_sha256_update(fh_sha256_ctx *ctx, const uint8_t *data, size_t len);
void fh_sha256_final(fh_sha256_ctx *ctx, char out_hex[65]);

#endif
