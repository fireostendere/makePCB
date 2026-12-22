/* router.astar and router._reachable in C: the same states, costs and tie-breaks as the Python there, so the same path to the cell.
   The heap pops the least (f, g, layer, i, j), as heapq does with those tuples; doubles in the same order of operations; build
   without fused multiply-add or fast-math (see __init__.py). */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct { double f, g; int32_t s; } Node;
typedef struct { Node *a; int64_t n, cap; } Heap;

static int before(const Node *a, const Node *b) {
    if (a->f != b->f) return a->f < b->f;
    if (a->g != b->g) return a->g < b->g;
    return a->s < b->s;
}

static int push(Heap *h, double f, double g, int32_t s) {
    if (h->n == h->cap) {
        int64_t cap = h->cap ? h->cap * 2 : 4096;
        Node *a = realloc(h->a, cap * sizeof(Node));
        if (!a) return 0;
        h->a = a; h->cap = cap;
    }
    Node x = {f, g, s};
    int64_t k = h->n++;
    while (k && before(&x, &h->a[(k - 1) >> 1])) { h->a[k] = h->a[(k - 1) >> 1]; k = (k - 1) >> 1; }
    h->a[k] = x;
    return 1;
}

static Node pop(Heap *h) {
    Node top = h->a[0], x = h->a[--h->n];
    int64_t k = 0, c;
    while ((c = 2 * k + 1) < h->n) {
        if (c + 1 < h->n && before(&h->a[c + 1], &h->a[c])) ++c;
        if (!before(&h->a[c], &x)) break;
        h->a[k] = h->a[c]; k = c;
    }
    h->a[k] = x;
    return top;
}

/* the direction noted for a cell (rows of cell, direction sorted by cell), -1: none */
static int noted(const int64_t *rows, int64_t n, int64_t cell) {
    int64_t lo = 0, hi = n;
    while (lo < hi) { int64_t mid = (lo + hi) / 2; if (rows[2 * mid] < cell) lo = mid + 1; else hi = mid; }
    return lo < n && rows[2 * lo] == cell ? (int)rows[2 * lo + 1] : -1;
}

static const int DJ[8] = {1, 1, 0, -1, -1, -1, 0, 1}, DI[8] = {0, 1, 1, 1, 0, -1, -1, -1};

void makepcb_free(void *p) { free(p); }

/* 0: found (*path: *length cells as layer, i, j, start first; makepcb_free it), 1: no path, 2: over budget, 3: past the deadline,
   4: out of memory. Cells are numbered over the whole grid (layer * ny + i) * nx + j; the states over the window. */
int makepcb_astar(const uint8_t *open, const uint8_t *vopen, const uint8_t *goal, const float *pen, const double *vpen,
                  int64_t ny, int64_t nx, int64_t layers, const int64_t *win, const double *move, double turn_step, double entry_step,
                  double via_step, double lean, double r2, const int64_t *starts, int64_t nstarts, const double *samples, int64_t nsamples,
                  const int64_t *start_dir, int64_t nsd, const int64_t *goal_dir, int64_t ngd, const int64_t *allowed, int64_t nallowed,
                  int64_t via_gap, int64_t budget, double deadline, int32_t **path, int64_t *length, int64_t *expanded) {
    const int64_t i0 = win[0], i1 = win[1], j0 = win[2], j1 = win[3], h = i1 - i0 + 1, w = j1 - j0 + 1, plane = h * w, states = plane * layers;
    const int64_t t0 = i0 >> 4, u0 = j0 >> 4, th = (i1 >> 4) - t0 + 1, tw = (j1 >> 4) - u0 + 1;
    /* came: 0 not reached, 1 a start, else 2 + the state it was reached from */
    double *g = calloc(states, sizeof(double)); int32_t *came = calloc(states, sizeof(int32_t)); int8_t *heading = calloc(states, 1);
    double **tiles = calloc(th * tw, sizeof(double *));
    Heap q = {0};
    int64_t n = 0;
    int result = 1;
    *path = NULL; *length = 0;
    if (!g || !came || !heading || !tiles || states > INT32_MAX - 2) { result = 4; goto end; }

#define H(I, J, OUT) do { \
        double **slot = &tiles[(((I) >> 4) - t0) * tw + (((J) >> 4) - u0)]; \
        if (!*slot) { \
            if (!(*slot = malloc(256 * sizeof(double)))) { result = 4; goto end; } \
            for (int a = 0; a < 16; ++a) for (int b = 0; b < 16; ++b) { \
                double ci = (double)(((I) & ~(int64_t)15) + a), cj = (double)(((J) & ~(int64_t)15) + b), best = INFINITY; \
                for (int64_t k = 0; k < nsamples; ++k) { \
                    double di = fabs(samples[2 * k] - ci), dj = fabs(samples[2 * k + 1] - cj); \
                    double hi_ = di > dj ? di : dj, lo_ = di > dj ? dj : di, d = lean * (hi_ + r2 * lo_); \
                    if (d < best) best = d; } \
                (*slot)[a * 16 + b] = best; } } \
        OUT = (*slot)[((I) & 15) * 16 + ((J) & 15)]; } while (0)

    for (int64_t k = 0; k < nstarts; ++k) {
        int64_t L = starts[3 * k], i = starts[3 * k + 1], j = starts[3 * k + 2], s = (L * h + i - i0) * w + j - j0;
        double e;
        g[s] = 0.0; came[s] = 1; heading[s] = 8;
        H(i, j, e);
        if (!push(&q, e, 0.0, (int32_t)s)) { result = 4; goto end; }
    }
    while (q.n) {
        Node top = pop(&q);
        int64_t s = top.s;
        double gs = top.g;
        if (gs > g[s] + 1e-9) continue;
        int64_t L = s / plane, i = (s % plane) / w + i0, j = s % w + j0;
        int d0 = heading[s];
        if (goal[(L * ny + i) * nx + j] && came[s] != 1) {
            int64_t m = 0, c = s;
            for (;;) { ++m; if (came[c] == 1) break; c = came[c] - 2; }
            int32_t *out = malloc(3 * m * sizeof(int32_t));
            if (!out) { result = 4; goto end; }
            c = s;
            for (int64_t k = m - 1; k >= 0; --k) {
                out[3 * k] = (int32_t)(c / plane); out[3 * k + 1] = (int32_t)((c % plane) / w + i0); out[3 * k + 2] = (int32_t)(c % w + j0);
                if (k) c = came[c] - 2;
            }
            *path = out; *length = m; result = 0;
            goto end;
        }
        ++n;
        if (deadline >= 0 && !(n & 4095)) {
            struct timespec t;
            clock_gettime(CLOCK_MONOTONIC, &t);
            if ((double)t.tv_sec + 1e-9 * (double)t.tv_nsec > deadline) { result = 3; goto end; }
        }
        if (n > budget) { result = 2; goto end; }
        int out_of = d0 == 8 ? noted(start_dir, nsd, (L * ny + i) * nx + j) : -1;
        for (int d = 0; d < 8; ++d) {
            int t = 0;
            if (d0 != 8) { int a = (d - d0) & 7, b = (d0 - d) & 7; t = a < b ? a : b; }
            if (t > 2) continue;
            int64_t ii = i + DI[d], jj = j + DJ[d];
            if (ii < i0 || ii > i1 || jj < j0 || jj > j1) continue;
            int64_t c = (L * ny + ii) * nx + jj;
            if (!open[c] && !goal[c]) continue;
            double step = move[L * 8 + d] + turn_step * t;
            if (pen) step += (double)pen[c];
            if (out_of >= 0) {
                int a = (d - out_of - 4) & 7, b = (out_of + 4 - d) & 7, te = a < b ? a : b;
                if (te > 2) continue;
                step += entry_step * (te == 2);
            }
            if (goal[c]) {
                int into = noted(goal_dir, ngd, c);
                if (into >= 0) {
                    int a = (d - into) & 7, b = (into - d) & 7, te = a < b ? a : b;
                    if (te > 2) continue;
                    step += entry_step * (te == 2);
                }
            }
            double ng = gs + step, e;
            int64_t x = (L * h + ii - i0) * w + jj - j0;
            if (!came[x] || ng < g[x] - 1e-9) {
                g[x] = ng; came[x] = (int32_t)(s + 2); heading[x] = (int8_t)d;
                H(ii, jj, e);
                if (!push(&q, ng + e, ng, (int32_t)x)) { result = 4; goto end; }
            }
        }
        if (vopen[i * nx + j]) {
            int64_t c = s;
            int behind = 0;
            for (int64_t k = 0; k < via_gap && came[c] != 1; ++k) { c = came[c] - 2; if (c / plane != L) { behind = 1; break; } }
            if (behind) continue;
            for (int64_t k = 0; k < nallowed; ++k) {
                int64_t L2 = allowed[k];
                if (L2 == L || !open[(L2 * ny + i) * nx + j]) continue;
                double ng = gs + via_step + (vpen ? vpen[i * nx + j] : 0.0), e;
                int64_t x = (L2 * h + i - i0) * w + j - j0;
                if (!came[x] || ng < g[x] - 1e-9) {
                    g[x] = ng; came[x] = (int32_t)(s + 2); heading[x] = 8;
                    H(i, j, e);
                    if (!push(&q, ng + e, ng, (int32_t)x)) { result = 4; goto end; }
                }
            }
        }
    }
end:
    *expanded = n;
    if (tiles) for (int64_t k = 0; k < th * tw; ++k) free(tiles[k]);
    free(tiles); free(g); free(came); free(heading); free(q.a);
    return result;
}

/* 1: a goal cell is reached from a start over open cells (8 neighbours) and vias, 0: none, -1: out of memory */
int makepcb_reachable(const uint8_t *open, const uint8_t *goal, const uint8_t *vopen, int64_t ny, int64_t nx, int64_t layers,
                      const int64_t *starts, int64_t nstarts, const int64_t *allowed, int64_t nallowed) {
    const int64_t plane = ny * nx, all = plane * layers;
    uint8_t *left = malloc(all);
    int64_t *work = NULL, n = 0, cap = 0;
    int result = 0;
    if (!left) return -1;
    for (int64_t k = 0; k < all; ++k) left[k] = open[k] | goal[k];
#define ENQUEUE(C) do { \
        if (n == cap) { int64_t more = cap ? cap * 2 : 1024, *a = realloc(work, more * sizeof(int64_t)); \
                        if (!a) { result = -1; goto end; } work = a; cap = more; } \
        work[n++] = (C); } while (0)
    for (int64_t k = 0; k < nstarts; ++k) { int64_t c = (starts[3 * k] * ny + starts[3 * k + 1]) * nx + starts[3 * k + 2]; left[c] = 1; ENQUEUE(c); }
    while (n) {
        int64_t c = work[--n];
        if (!left[c]) continue;
        int64_t L = c / plane, i = (c % plane) / nx, row = c - c % nx, lo = c, hi = c + 1;
        while (lo > row && left[lo - 1]) --lo;
        while (hi < row + nx && left[hi]) ++hi;
        for (int64_t k = lo; k < hi; ++k) { if (goal[k]) { result = 1; goto end; } left[k] = 0; }
        int64_t a = lo > row ? lo - 1 : lo, b = hi < row + nx ? hi + 1 : hi;
        for (int up = -1; up <= 1; up += 2) {
            if (i + up < 0 || i + up >= ny) continue;
            for (int64_t k = a + up * nx; k < b + up * nx; ++k) if (left[k] && (k == a + up * nx || !left[k - 1])) ENQUEUE(k);
        }
        if (vopen) for (int64_t m = 0; m < nallowed; ++m) {
            if (allowed[m] == L) continue;
            int64_t off = (allowed[m] - L) * plane;
            int was = 0;
            for (int64_t k = lo; k < hi; ++k) { int is = left[k + off] && vopen[k - L * plane]; if (is && !was) ENQUEUE(k + off); was = is; }
        }
    }
end:
    free(left); free(work);
    return result;
}

/* Map._add in C (router.py): copper of net k laid on one layer's distance maps, the same sums in the same order. The cells it changes
   are noted in at, was1, was2, whose (as many as the window i0..i1, j0..j1 holds), so that the copper can be taken back. Returns how many. */
int64_t makepcb_lay(float *d1, float *d2, int32_t *n1, int64_t nx, const int64_t *win, double x0, double y0, double res, const double *edges,
                    int64_t nedges, double radius, const double *poly, int64_t npoly, int32_t k, double reach, int32_t *at, float *was1, float *was2, int32_t *whose) {
    int64_t n = 0;
    for (int64_t i = win[0]; i <= win[1]; ++i) {
        double py = y0 + (double)i * res;
        for (int64_t j = win[2]; j <= win[3]; ++j) {
            double px = x0 + (double)j * res, best = INFINITY;
            for (int64_t e = 0; e < nedges; ++e) {
                const double *q = edges + 4 * e;
                double dx = q[2] - q[0], dy = q[3] - q[1], l2 = dx * dx + dy * dy, d;
                if (l2 == 0) d = hypot(px - q[0], py - q[1]);
                else {
                    double t = ((px - q[0]) * dx + (py - q[1]) * dy) / l2;
                    t = t < 0 ? 0 : t > 1 ? 1 : t;
                    double ex = px - q[0] - t * dx, ey = py - q[1] - t * dy;
                    if (fabs(ex) > reach + radius || fabs(ey) > reach + radius) d = INFINITY;
                    else d = hypot(ex, ey);
                }
                if (d < best) best = d;
            }
            if (npoly) {
                int in = 0;
                for (int64_t e = 0; e < npoly; ++e) {
                    const double *a = poly + 2 * e, *b = poly + 2 * ((e + 1) % npoly);
                    if ((a[1] > py) != (b[1] > py) && px < a[0] + (py - a[1]) * (b[0] - a[0]) / (b[1] - a[1])) in = !in;
                }
                if (in) best = 0;
            }
            float d = (float)(best - radius > 0 ? best - radius : 0);
            if (d > reach) continue;
            int64_t c = i * nx + j;
            if (n1[c] == k ? !(d < d1[c]) : !(d < d1[c]) && !(d < d2[c])) continue;
            at[n] = (int32_t)c; was1[n] = d1[c]; was2[n] = d2[c]; whose[n++] = n1[c];
            if (n1[c] == k) d1[c] = d;
            else if (d < d1[c]) { d2[c] = d1[c]; d1[c] = d; n1[c] = k; }
            else d2[c] = d;
        }
    }
    return n;
}
