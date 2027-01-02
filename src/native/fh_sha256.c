/* SHA-256 from FIPS 180-4: padding in section 5.1.1, message
   schedule and compression in section 6.2, round constants in
   section 4.2.2, initial hash value in section 5.3.3. */
#include "fh_sha256.h"

static const uint32_t FH_K[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u,
    0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
    0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u,
    0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
    0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
    0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
    0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u,
    0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
    0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u,
    0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
    0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u,
    0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
    0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u,
    0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
    0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
    0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u
};

#define FH_ROTR(x, n) (((x) >> (n)) | ((x) << (32u - (n))))

static void fh_sha256_block(fh_sha256_ctx *ctx, const uint8_t *p)
{
    uint32_t w[64];
    uint32_t a, b, c, d, e, f, g, h;
    int i;
    for (i = 0; i < 16; i++) {
        w[i] = ((uint32_t)p[i * 4] << 24) | ((uint32_t)p[i * 4 + 1] << 16) |
               ((uint32_t)p[i * 4 + 2] << 8) | (uint32_t)p[i * 4 + 3];
    }
    for (i = 16; i < 64; i++) {
        uint32_t s0 = FH_ROTR(w[i - 15], 7) ^ FH_ROTR(w[i - 15], 18) ^
                      (w[i - 15] >> 3);
        uint32_t s1 = FH_ROTR(w[i - 2], 17) ^ FH_ROTR(w[i - 2], 19) ^
                      (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    a = ctx->state[0]; b = ctx->state[1]; c = ctx->state[2]; d = ctx->state[3];
    e = ctx->state[4]; f = ctx->state[5]; g = ctx->state[6]; h = ctx->state[7];
    for (i = 0; i < 64; i++) {
        uint32_t big_s1 = FH_ROTR(e, 6) ^ FH_ROTR(e, 11) ^ FH_ROTR(e, 25);
        uint32_t ch = (e & f) ^ (~e & g);
        uint32_t t1 = h + big_s1 + ch + FH_K[i] + w[i];
        uint32_t big_s0 = FH_ROTR(a, 2) ^ FH_ROTR(a, 13) ^ FH_ROTR(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = big_s0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c;
    ctx->state[3] += d; ctx->state[4] += e; ctx->state[5] += f;
    ctx->state[6] += g; ctx->state[7] += h;
}

void fh_sha256_init(fh_sha256_ctx *ctx)
{
    /* First 32 bits of the fractional parts of the square
       roots of the first eight primes (FIPS 180-4, 5.3.3). */
    ctx->state[0] = 0x6a09e667u; ctx->state[1] = 0xbb67ae85u;
    ctx->state[2] = 0x3c6ef372u; ctx->state[3] = 0xa54ff53au;
    ctx->state[4] = 0x510e527fu; ctx->state[5] = 0x9b05688cu;
    ctx->state[6] = 0x1f83d9abu; ctx->state[7] = 0x5be0cd19u;
    ctx->total_len = 0;
    ctx->block_len = 0;
}

void fh_sha256_update(fh_sha256_ctx *ctx, const uint8_t *data, size_t len)
{
    ctx->total_len += (uint64_t)len;
    while (len > 0) {
        size_t room = 64 - ctx->block_len;
        size_t take = len < room ? len : room;
        size_t i;
        for (i = 0; i < take; i++) {
            ctx->block[ctx->block_len + i] = data[i];
        }
        ctx->block_len += take;
        data += take;
        len -= take;
        if (ctx->block_len == 64) {
            fh_sha256_block(ctx, ctx->block);
            ctx->block_len = 0;
        }
    }
}

void fh_sha256_final(fh_sha256_ctx *ctx, char out_hex[65])
{
    static const char hexd[] = "0123456789abcdef";
    uint64_t bit_len = ctx->total_len * 8u;
    uint8_t pad = 0x80u;
    uint8_t zero = 0u;
    uint8_t lenbuf[8];
    int i;
    fh_sha256_update(ctx, &pad, 1);
    while (ctx->block_len != 56) {
        fh_sha256_update(ctx, &zero, 1);
    }
    for (i = 0; i < 8; i++) {
        lenbuf[i] = (uint8_t)(bit_len >> (56 - i * 8));
    }
    /* Feed the length through the block buffer by hand: going
       through update again would add it to total_len. */
    for (i = 0; i < 8; i++) {
        ctx->block[56 + i] = lenbuf[i];
    }
    fh_sha256_block(ctx, ctx->block);
    for (i = 0; i < 8; i++) {
        uint32_t v = ctx->state[i];
        out_hex[i * 8 + 0] = hexd[(v >> 28) & 0xfu];
        out_hex[i * 8 + 1] = hexd[(v >> 24) & 0xfu];
        out_hex[i * 8 + 2] = hexd[(v >> 20) & 0xfu];
        out_hex[i * 8 + 3] = hexd[(v >> 16) & 0xfu];
        out_hex[i * 8 + 4] = hexd[(v >> 12) & 0xfu];
        out_hex[i * 8 + 5] = hexd[(v >> 8) & 0xfu];
        out_hex[i * 8 + 6] = hexd[(v >> 4) & 0xfu];
        out_hex[i * 8 + 7] = hexd[v & 0xfu];
    }
    out_hex[64] = '\0';
}
