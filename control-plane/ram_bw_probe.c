/* Measured RAM bandwidth probe for the model-fit spill gate.
 *
 * No bundled tool exposes memory bus width or channel topology, and DIMM spec
 * sheets say nothing about achieved bandwidth (JEDEC vs XMP, population
 * order). So we measure: a stream copy over a working set far larger than
 * LLC, a few threads in parallel, timed with CLOCK_MONOTONIC. The reported
 * number is *achieved* GB/s (bytes moved / wall time), which is what the
 * conservative spill-speed gate consumes.
 *
 * Usage: lemonseed-ram-bw [working_set_mib] [threads]
 * Output: ram_bw_gbs=<float>
 */
#define _GNU_SOURCE
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define DEFAULT_WORKING_SET_MIB 512
#define MAX_THREADS 8
#define WARMUP_PASSES 1
#define TIMED_PASSES 4

static char *g_src, *g_dst;
static size_t g_region;
static pthread_barrier_t g_barrier;
static double g_start;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void *copy_region(void *argp) {
    size_t idx = (size_t)(uintptr_t)argp;
    char *src = g_src + idx * g_region;
    char *dst = g_dst + idx * g_region;

    /* Touch the pages so no CoW/first-touch faults land in the timed region. */
    for (int pass = 0; pass < WARMUP_PASSES; ++pass)
        memcpy(dst, src, g_region);

    /* Everyone finishes warmup before g_start is stamped; nobody starts the
     * timed loop until the stamp exists. */
    pthread_barrier_wait(&g_barrier);
    if (idx == 0) g_start = now_s();
    pthread_barrier_wait(&g_barrier);

    for (int pass = 0; pass < TIMED_PASSES; ++pass)
        memcpy(dst, src, g_region);
    return NULL;
}

int main(int argc, char **argv) {
    size_t working_set_mib = DEFAULT_WORKING_SET_MIB;
    int threads = MAX_THREADS > 2 ? 2 : 1;
    if (argc > 1) working_set_mib = (size_t)atol(argv[1]);
    if (argc > 2) threads = atoi(argv[2]);
    if (working_set_mib < 64) working_set_mib = 64; /* must dwarf LLC to be honest */
    if (threads < 1) threads = 1;
    if (threads > MAX_THREADS) threads = MAX_THREADS;

    size_t total = working_set_mib << 20;
    g_region = total / (size_t)threads;
    total = g_region * (size_t)threads; /* keep the partition exact */
    g_src = malloc(total);
    g_dst = malloc(total);
    if (!g_src || !g_dst) {
        fprintf(stderr, "alloc %zu MiB failed\n", working_set_mib);
        return 1;
    }
    memset(g_src, 0xA5, total);
    memset(g_dst, 0x00, total);

    if (pthread_barrier_init(&g_barrier, NULL, (unsigned)threads) != 0) return 1;

    pthread_t tid[MAX_THREADS];
    for (int t = 1; t < threads; ++t)
        if (pthread_create(&tid[t - 1], NULL, copy_region,
                           (void *)(uintptr_t)t) != 0)
            return 1;
    copy_region((void *)0); /* thread 0 runs inline */
    for (int t = 1; t < threads; ++t)
        pthread_join(tid[t - 1], NULL);

    double elapsed = now_s() - g_start;
    /* One read + one write per byte, warmup excluded. */
    double moved = (double)total * 2.0 * TIMED_PASSES;
    printf("ram_bw_gbs=%.2f\n", moved / elapsed / 1e9);
    free(g_src);
    free(g_dst);
    return 0;
}
