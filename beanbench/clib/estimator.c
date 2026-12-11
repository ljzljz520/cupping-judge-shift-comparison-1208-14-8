/*
 * Bean bench estimator kernel.
 *
 * Reads a packed binary ticket file and produces a layered paired-comparison
 * estimate (overall -> shift -> judge), removing duplicate tickets first.
 *
 * Binary record (little endian, 28 bytes), layout shared with Python:
 *   uint32 ticket_id
 *   int32  judge_id
 *   uint8  shift        (0 = morning, 1 = evening)
 *   uint8  bean         (0 = bean A in first cup, 1 = bean B)
 *   uint8  pad[2]
 *   double score_first  @ offset 12 (GCC packs doubles to 4-byte alignment)
 *   double score_second @ offset 20
 *
 * Oriented difference d = score(bean A) - score(bean B):
 *   bean 0: d = score_first - score_second
 *   bean 1: d = score_second - score_first
 * Averaging both seating arrangements cancels any first-cup seat bias.
 */
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define PACKED __attribute__((packed))
typedef struct PACKED {
    uint32_t ticket_id;
    int32_t judge_id;
    uint8_t shift;        /* 0 = morning, 1 = evening */
    uint8_t bean;         /* 0 = bean A in first cup, 1 = bean B */
    uint8_t pad[2];       /* reserved padding, matching Python layout */
    double score_first;   /* first cup score */
    double score_second;  /* second cup score */
} ticket_t;

#if __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(ticket_t) == 28, "ticket record must be 28 bytes");
#endif

#define N_SHIFTS 2

typedef struct {
    long n;
    double sum_d, sum_d2;
    double sum_r, sum_r2; /* raw first-minus-second, for seat bias */
} acc_t;

typedef struct {
    const ticket_t *tickets;
    size_t lo, hi;
    /* phase 1: per-chunk open-addressing hash of ticket ids */
    uint32_t *id_table;
    size_t table_cap;
    /* phase 1 output: per-record flag, 1 = first occurrence inside chunk */
    uint8_t *chunk_first;
    long unique_in_chunk;
} worker_t;

static void acc_add(acc_t *a, double d, double r) {
    a->n += 1;
    a->sum_d += d;
    a->sum_d2 += d * d;
    a->sum_r += r;
    a->sum_r2 += r * r;
}

/* Returns 1 if this id is already present in the worker's chunk hash. */
static int hash_seen(worker_t *w, uint32_t id) {
    size_t cap = w->table_cap;
    size_t slot = (size_t)(id * 2654435761u) & (cap - 1);
    while (w->id_table[slot] != UINT32_MAX) {
        if (w->id_table[slot] == id) return 1;
        slot = (slot + 1) & (cap - 1);
    }
    w->id_table[slot] = id;
    return 0;
}

/* Phase 1: dedup within each chunk, marking each record's local firstness. */
static void *dedup_worker(void *arg) {
    worker_t *w = (worker_t *)arg;
    for (size_t i = w->lo; i < w->hi; i++) {
        const ticket_t *t = &w->tickets[i];
        if (!hash_seen(w, t->ticket_id)) {
            w->chunk_first[i] = 1;
            w->unique_in_chunk++;
        }
    }
    return NULL;
}

/* Phase 2: workers already joined, so a sequential global pass over only the
 * chunk-first records decides the global first occurrence and accumulates
 * straight from zero. No float subtraction means duped and clean data produce
 * bit-identical sums. Chunks are ordered, so the earliest copy always wins. */
static void global_accumulate(worker_t *workers, int threads,
                              acc_t *shift, acc_t *judge,
                              long *unique_out, long *dup_out) {
    worker_t *w0 = &workers[0];
    size_t n = w0[threads - 1].hi;
    size_t cap = (size_t)1;
    while (cap < n * 2) cap <<= 1;
    uint32_t *global = malloc(cap * sizeof(uint32_t));
    if (!global) { perror("malloc"); exit(2); }
    memset(global, 0xFF, cap * sizeof(uint32_t));

    long unique = 0, duplicates = 0;
    for (int k = 0; k < threads; k++) {
        worker_t *w = &workers[k];
        for (size_t i = w->lo; i < w->hi; i++) {
            if (!w->chunk_first[i]) {
                duplicates++;
                continue;
            }
            const ticket_t *t = &w->tickets[i];
            uint32_t id = t->ticket_id;
            size_t slot = (size_t)(id * 2654435761u) & (cap - 1);
            int already = 0;
            while (global[slot] != UINT32_MAX) {
                if (global[slot] == id) { already = 1; break; }
                slot = (slot + 1) & (cap - 1);
            }
            if (already) {
                duplicates++;
                continue;
            }
            global[slot] = id;
            unique++;
            double r = t->score_first - t->score_second;
            double d = (t->bean == 0) ? r : -r;
            acc_add(&shift[t->shift], d, r);
            acc_add(&judge[t->judge_id], d, r);
        }
    }
    free(global);
    *unique_out = unique;
    *dup_out = duplicates;
}

static double mean_of(const acc_t *a) { return a->n ? a->sum_d / a->n : 0.0; }

static double se_of(const acc_t *a) {
    if (a->n < 2) return 0.0;
    double m = a->sum_d / a->n;
    double var = (a->sum_d2 - a->n * m * m) / (a->n - 1);
    if (var < 0.0) var = 0.0;
    return sqrt(var) / sqrt((double)a->n);
}

static double seat_bias_of(const acc_t *a) {
    return a->n ? a->sum_r / a->n : 0.0;
}

static int32_t max_judge_id(const ticket_t *t, size_t n) {
    int32_t m = -1;
    for (size_t i = 0; i < n; i++)
        if (t[i].judge_id > m) m = t[i].judge_id;
    return m;
}

int main(int argc, char **argv) {
    const char *path = NULL;
    int threads = 2;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--threads") == 0 && i + 1 < argc)
            threads = atoi(argv[++i]);
        else if (argv[i][0] != '-')
            path = argv[i];
    }
    if (!path || threads < 1) {
        fprintf(stderr, "usage: %s <tickets.bin> [--threads k]\n", argv[0]);
        return 2;
    }

    FILE *f = fopen(path, "rb");
    if (!f) { perror(path); return 2; }
    if (fseek(f, 0, SEEK_END) != 0) { perror("fseek"); return 2; }
    long sz = ftell(f);
    if (sz < 0 || sz % (long)sizeof(ticket_t) != 0) {
        fprintf(stderr, "file size %ld is not a multiple of record size %zu\n",
                sz, sizeof(ticket_t));
        return 2;
    }
    rewind(f);
    size_t n = (size_t)sz / sizeof(ticket_t);
    ticket_t *tickets = malloc((size_t)sz);
    if (!tickets) { perror("malloc"); return 2; }
    if (fread(tickets, (size_t)sz, 1, f) != 1) { perror("fread"); return 2; }
    fclose(f);

    struct timespec t0, t1;
    clock_gettime(CLOCK_MONOTONIC, &t0);

    int32_t max_judge = max_judge_id(tickets, n);

    /* Each worker's hash table holds at most its chunk's distinct ids.
     * Power-of-two capacity at 2x load bound keeps probing short. */
    size_t chunk = (n + (size_t)threads - 1) / (size_t)threads;
    size_t table_cap = (size_t)1;
    while (table_cap < chunk * 2) table_cap <<= 1;
    if (table_cap < 16) table_cap = 16;

    worker_t *workers = calloc((size_t)threads, sizeof(worker_t));
    pthread_t *th = calloc((size_t)threads, sizeof(pthread_t));
    uint8_t *chunk_first = calloc(n, 1);
    if (!workers || !th || !chunk_first) { perror("calloc"); return 2; }
    for (int k = 0; k < threads; k++) {
        workers[k].tickets = tickets;
        workers[k].lo = (size_t)k * n / (size_t)threads;
        workers[k].hi = (size_t)(k + 1) * n / (size_t)threads;
        workers[k].table_cap = table_cap;
        workers[k].id_table = malloc(table_cap * sizeof(uint32_t));
        workers[k].chunk_first = chunk_first;
        if (!workers[k].id_table) { perror("malloc"); return 2; }
        memset(workers[k].id_table, 0xFF, table_cap * sizeof(uint32_t));
        if (pthread_create(&th[k], NULL, dedup_worker, &workers[k]) != 0) {
            perror("pthread_create");
            return 2;
        }
    }
    for (int k = 0; k < threads; k++)
        pthread_join(th[k], NULL);

    /* Phase 2: single clean accumulation after global first-occurrence check. */
    acc_t shift[N_SHIFTS] = {0};
    acc_t *judge = calloc((size_t)max_judge + 1, sizeof(acc_t));
    if (!judge) { perror("calloc"); return 2; }
    long duplicates = 0, unique = 0;
    global_accumulate(workers, threads, shift, judge, &unique, &duplicates);
    for (int k = 0; k < threads; k++)
        free(workers[k].id_table);
    free(workers);
    free(th);
    free(chunk_first);

    /* Equal-weighted stratified overall estimate: shifts keep one vote each,
     * so the much larger morning shift cannot swamp the evening shift. */
    double overall_gap = 0.0, overall_var = 0.0;
    for (int s = 0; s < N_SHIFTS; s++) {
        overall_gap += mean_of(&shift[s]);
        double se = se_of(&shift[s]);
        overall_var += se * se;
    }
    overall_gap /= N_SHIFTS;
    double overall_se = sqrt(overall_var) / N_SHIFTS;

    clock_gettime(CLOCK_MONOTONIC, &t1);
    double elapsed = (t1.tv_sec - t0.tv_sec) +
                     (t1.tv_nsec - t0.tv_nsec) / 1e9;

    static const char *shift_names[N_SHIFTS] = {"morning", "evening"};
    printf("{\n");
    printf("  \"n_pairs\": %ld,\n", unique);
    printf("  \"n_duplicates\": %ld,\n", duplicates);
    printf("  \"threads\": %d,\n", threads);
    printf("  \"kernel_seconds\": %.6f,\n", elapsed);
    printf("  \"overall\": {\"gap\": %.6f, \"se\": %.6f, \"n\": %ld},\n",
           overall_gap, overall_se, unique);
    printf("  \"shifts\": [\n");
    for (int s = 0; s < N_SHIFTS; s++) {
        printf("    {\"shift\": \"%s\", \"n\": %ld, \"gap\": %.6f, \"se\": %.6f, "
               "\"seat_bias\": %.6f}%s\n",
               shift_names[s], shift[s].n, mean_of(&shift[s]), se_of(&shift[s]),
               seat_bias_of(&shift[s]), s == N_SHIFTS - 1 ? "" : ",");
    }
    printf("  ],\n");
    printf("  \"judges\": [\n");
    int row_open = 1;
    for (int32_t j = 0; j <= max_judge; j++) {
        if (judge[j].n == 0) continue;
        if (!row_open) printf(",\n");
        row_open = 0;
        /* judge's shift: infer from id convention (id ranges are shift-pinned) */
        printf("    {\"judge_id\": %d, \"n\": %ld, \"gap\": %.6f, \"se\": %.6f, "
               "\"seat_bias\": %.6f}",
               j, judge[j].n, mean_of(&judge[j]), se_of(&judge[j]),
               seat_bias_of(&judge[j]));
    }
    printf("\n  ]\n");
    printf("}\n");

    free(judge);
    free(tickets);
    return 0;
}
