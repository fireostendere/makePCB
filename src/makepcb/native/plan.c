/* All nets of a board planned at once on a coarse grid (PathFinder: L. McMurchie, C. Ebeling, FPGA 1995): every net takes its
   cheapest way, two nets may stand in each other's room at a price, the price and the memory of such places grow each round, and
   only nets that still stand in another's room are laid again, until none does. plan.py makes the grids and reads the ways. */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct { float f, g; int32_t s; } Node;
typedef struct { Node *a; int64_t n, cap; } Heap;
typedef struct { int32_t *a; int64_t n, cap; } List;
typedef struct { int n; int32_t *di, *dj; } Disc;

static int push(Heap *h, float f, float g, int32_t s) {
    if (h->n == h->cap) {
        int64_t cap = h->cap ? h->cap * 2 : 65536;
        Node *a = realloc(h->a, cap * sizeof(Node));
        if (!a) return 0;
        h->a = a; h->cap = cap;
    }
    int64_t k = h->n++;
    while (k && (f < h->a[(k - 1) >> 1].f || (f == h->a[(k - 1) >> 1].f && s < h->a[(k - 1) >> 1].s))) { h->a[k] = h->a[(k - 1) >> 1]; k = (k - 1) >> 1; }
    h->a[k] = (Node){f, g, s};
    return 1;
}

static Node pop(Heap *h) {
    Node top = h->a[0], x = h->a[--h->n];
    int64_t k = 0, c;
    while ((c = 2 * k + 1) < h->n) {
        if (c + 1 < h->n && (h->a[c + 1].f < h->a[c].f || (h->a[c + 1].f == h->a[c].f && h->a[c + 1].s < h->a[c].s))) ++c;
        if (!(h->a[c].f < x.f || (h->a[c].f == x.f && h->a[c].s < x.s))) break;
        h->a[k] = h->a[c]; k = c;
    }
    h->a[k] = x;
    return top;
}

static int add(List *l, int32_t v) {
    if (l->n == l->cap) {
        int64_t cap = l->cap ? l->cap * 2 : 256;
        int32_t *a = realloc(l->a, cap * sizeof(int32_t));
        if (!a) return 0;
        l->a = a; l->cap = cap;
    }
    l->a[l->n++] = v;
    return 1;
}

static const int DJ[8] = {1, 1, 0, -1, -1, -1, 0, 1}, DI[8] = {0, 1, 1, 1, 0, -1, -1, -1};
#define TENTHS 1200         /* discs are kept by radius in tenths of a cell */
#define BESIDE 0.4         /* what a step at the pair's pitch from the other line costs of a step elsewhere */
#define EVERYWHERE UINT32_MAX
#define THIN (1 << 30)       /* on a cell of a way: the net runs at its neck's width there */
#define CELL(X) ((X) & (THIN - 1))
#define NECK_COST 1.5        /* a step at the neck's width, where the whole width would stand in another's room */

typedef struct {
    int64_t ny, nx, nl, plane, all;
    const double *sizes; int nsizes;             /* half the widths copper comes in: traces, necks, vias */
    const float *d1, *d2; const int32_t *n1; const uint8_t *shut, *meek; const int32_t *only, *tight;
    const double *move; double turn, via, space, res;                /* space: with the margin */
    uint16_t *occ; float *hist; uint32_t *mark, *zone, *tree, *seen, *side, *lane; uint32_t token, zones;
    uint8_t *carry;                              /* for a cell of the tree: the size of the joint it was laid for */
    float *g; int32_t *came; int8_t *heading; uint8_t *narrow;
    Disc disc[TENTHS];
    Heap q;
    double pres; int64_t expanded;
} Plan;

static const Disc *disc_of(Plan *p, double mm) {
    int k = (int)(mm / p->res * 10 + 0.5);
    if (k >= TENTHS) k = TENTHS - 1;
    Disc *d = &p->disc[k];
    if (!d->di) {
        double r = k / 10.0; int m = (int)r;
        d->di = malloc((2 * m + 1) * (2 * m + 1) * sizeof(int32_t)); d->dj = malloc((2 * m + 1) * (2 * m + 1) * sizeof(int32_t));
        if (!d->di || !d->dj) return NULL;
        for (int i = -m; i <= m; ++i) for (int j = -m; j <= m; ++j) if (i * i + j * j <= r * r + 1e-9) { d->di[d->n] = i; d->dj[d->n++] = j; }
    }
    return d;
}

/* half the width the net may have at the cell: `half`, its neck's beside its own pads, or 0: no room */
static inline double room(const Plan *p, int32_t net, int64_t c, double half, double neck, uint32_t zone) {
    if (p->shut[c] & (p->meek[net] ? 3 : 1) || (p->only[c % p->plane] >= 0 && p->only[c % p->plane] != net)) return 0;
    double fd = p->n1[c] == net ? p->d2[c] : p->d1[c];
    if (fd >= half + p->space && p->tight[c] != net) return half;
    if (p->n1[c] == net && p->d1[c] <= 0) return neck;                 /* on its own copper */
    if ((zone == EVERYWHERE || p->zone[c] == zone || p->tight[c] == net) && fd >= neck + p->space) return neck;
    return 0;
}

/* the nets in whose room copper of this size (its number in `sizes`) would stand here, the net's own not counted (own: 1 when it is laid) */
static inline int crowd(const Plan *p, int64_t c, int size, int own) { return p->occ[size * p->all + c] - own; }

/* copper of half this width at the cell: each size of copper is told how near it may come. own: a list for each size */
static int stamp(Plan *p, List *own, const int64_t *cell, const double *half, int64_t n) {
    for (int z = 0; z < p->nsizes; ++z) {
        uint32_t token = ++p->token;
        uint16_t *occ = p->occ + z * p->all;
        for (int64_t q = 0; q < n; ++q) {
            const Disc *d = disc_of(p, half[q] + p->space + p->sizes[z]);
            if (!d) return 0;
            int64_t L = cell[q] / p->plane, i = (cell[q] % p->plane) / p->nx, j = cell[q] % p->nx;
            for (int k = 0; k < d->n; ++k) {
                int64_t a = i + d->di[k], b = j + d->dj[k];
                if (a < 0 || b < 0 || a >= p->ny || b >= p->nx) continue;
                int64_t x = L * p->plane + a * p->nx + b;
                if (p->mark[x] == token) continue;
                p->mark[x] = token;
                ++occ[x];
                if (!add(&own[z], (int32_t)x)) return 0;
            }
        }
    }
    return 1;
}

/* the way from the piece's cells to what of the tree was laid for `least` or more (sink: or to a place for a via, which joins the net's plane): 1 found (its cells in out,
   piece first; a last cell over or under the one before is that via), 0 none, -1 out of memory */
static int way(Plan *p, int32_t net, int sink, const uint8_t *vshut, const int32_t *from, int64_t nfrom, const float *samples, int64_t nsamples, int half_, int neck_,
               int via_, int least, uint32_t tree, uint32_t zone, uint32_t side, uint32_t lane, const int64_t *box, List *out) {
    const double half = p->sizes[half_], neck = p->sizes[neck_], via_half = p->sizes[via_];
    const int64_t ny = p->ny, nx = p->nx, th = (ny >> 4) + 1, tw = (nx >> 4) + 1;
    float **tiles = calloc(th * tw, sizeof(float *));
    uint32_t seen = ++p->token;
    int result = 0;
    const float ahead = sink ? 0.0f : side ? 0.7f : 1.0f;       /* beside its mate a line of a pair pays less than a step's length */
    if (!tiles) return -1;
    p->q.n = 0;
#define AHEAD(I, J, OUT) do { \
        float **slot = &tiles[((I) >> 4) * tw + ((J) >> 4)]; \
        if (!*slot) { \
            if (!(*slot = malloc(256 * sizeof(float)))) { result = -1; goto end; } \
            for (int a = 0; a < 16; ++a) for (int b = 0; b < 16; ++b) { \
                float ci = (float)(((I) & ~(int64_t)15) + a), cj = (float)(((J) & ~(int64_t)15) + b), best = INFINITY; \
                for (int64_t k = 0; k < nsamples; ++k) { \
                    float di = fabsf(samples[2 * k] - ci), dj = fabsf(samples[2 * k + 1] - cj); \
                    float d = di > dj ? di + 0.41421f * dj : dj + 0.41421f * di; \
                    if (d < best) best = d; } \
                (*slot)[a * 16 + b] = sink ? 0 : best * ahead; } } \
        OUT = (*slot)[((I) & 15) * 16 + ((J) & 15)]; } while (0)
    for (int64_t k = 0; k < nfrom; ++k) {
        int64_t c = from[k], i = (c % p->plane) / nx, j = c % nx;
        float e;
        AHEAD(i, j, e);
        p->g[c] = 0; p->came[c] = -1; p->heading[c] = 8; p->seen[c] = seen; p->narrow[c] = 1;
        if (!push(&p->q, e, 0, (int32_t)c)) { result = -1; goto end; }
    }
    while (p->q.n) {
        Node top = pop(&p->q);
        int64_t s = top.s, all = p->nl * p->plane;
        if (top.g > p->g[s] + 1e-4f) continue;
        if (s == all || (p->tree[s] == tree && p->carry[s] >= least)) {
            int64_t m = out->n;
            if (s == all) {
                s = p->came[all];
                if (!add(out, (int32_t)((s + p->plane) % all))) { result = -1; goto end; }
            }
            for (int64_t c = s; c >= 0; c = p->came[c]) if (!add(out, (int32_t)c | (p->narrow[c] ? THIN : 0))) { result = -1; goto end; }
            for (int64_t a = m, b = out->n - 1; a < b; ++a, --b) { int32_t t = out->a[a]; out->a[a] = out->a[b]; out->a[b] = t; }
            result = 1;
            goto end;
        }
        ++p->expanded;
        int64_t L = s / p->plane, i = (s % p->plane) / nx, j = s % nx;
        int d0 = p->heading[s];
        for (int d = 0; d < 8; ++d) {
            int t = 0;
            if (d0 != 8) { int a = (d - d0) & 7, b = (d0 - d) & 7; t = a < b ? a : b; }
            if (t > 2) continue;
            int64_t ii = i + DI[d], jj = j + DJ[d];
            if (ii < box[0] || ii > box[1] || jj < box[2] || jj > box[3]) continue;
            int64_t c = L * p->plane + ii * nx + jj;
            if (lane && p->lane[c] != lane) continue;
            double w = room(p, net, c, half, neck, zone);
            if (w <= 0) { if (p->tree[c] != tree) continue; w = neck; }
            double step = p->move[L * 8 + d];
            double price = 1.0 + p->hist[c] + p->pres * crowd(p, c, w > neck ? half_ : neck_, 0);
            if (w > neck && (zone == EVERYWHERE || p->zone[c] == zone) && price > NECK_COST) {
                double less = NECK_COST * (1.0 + p->hist[c] + p->pres * crowd(p, c, neck_, 0));
                if (less < price) { price = less; w = neck; }
            }
            if (side && p->side[c] == side) step *= BESIDE;
            float ng = top.g + (float)(step * price + p->turn * t), e;
            if (p->seen[c] != seen || ng < p->g[c] - 1e-4f) {
                p->seen[c] = seen; p->g[c] = ng; p->came[c] = (int32_t)s; p->heading[c] = (int8_t)d; p->narrow[c] = w <= neck;
                AHEAD(ii, jj, e);
                if (!push(&p->q, ng + e, ng, (int32_t)c)) { result = -1; goto end; }
            }
        }
        int64_t flat = i * nx + j;
        if (p->nl > 1 && !vshut[flat]) {
            int most = 0, clear = 1;
            float past = 0;
            for (int64_t l = 0; l < p->nl && clear; ++l) {
                int64_t c = l * p->plane + flat;
                double fd = p->n1[c] == net ? p->d2[c] : p->d1[c];
                if (fd < via_half + p->space || (p->meek[net] && p->shut[c] & 2) || (p->only[flat] >= 0 && p->only[flat] != net)) clear = 0;
                else { int n = crowd(p, c, via_, 0); if (n > most) most = n; past += p->hist[c]; }
            }
            if (clear && sink) {
                int64_t c = p->nl * p->plane;
                float ng = top.g + (float)(p->via + (p->pres * most + past) * 8.0);
                if (p->seen[c] != seen || ng < p->g[c] - 1e-4f) {
                    p->seen[c] = seen; p->g[c] = ng; p->came[c] = (int32_t)s;
                    if (!push(&p->q, ng, ng, (int32_t)c)) { result = -1; goto end; }
                }
            }
            else if (clear) for (int64_t l = 0; l < p->nl; ++l) {
                int64_t c = l * p->plane + flat;
                if (l == L || p->shut[c] & 1 || (lane && p->lane[c] != lane)) continue;
                float ng = top.g + (float)(p->via + (p->pres * most + past) * 8.0), e;
                if (p->seen[c] != seen || ng < p->g[c] - 1e-4f) {
                    p->seen[c] = seen; p->g[c] = ng; p->came[c] = (int32_t)s; p->heading[c] = 8; p->narrow[c] = 0;
                    AHEAD(i, j, e);
                    if (!push(&p->q, ng + e, ng, (int32_t)c)) { result = -1; goto end; }
                }
            }
        }
    }
end:
    for (int64_t k = 0; k < th * tw; ++k) free(tiles[k]);
    free(tiles);
    return result;
#undef AHEAD
}

static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (double)t.tv_sec + 1e-9 * (double)t.tv_nsec; }

/* is this joint in another net's room? Its places there are remembered (hist grows by `remember`) */
static int hits(Plan *p, int net, const List *way, int half, int neck, int via, float remember) {
    int hit = 0;
    for (int64_t x = 0; x < way->n; ++x) {
        int64_t c = CELL(way->a[x]);
        int turned = x && c / p->plane != CELL(way->a[x - 1]) / p->plane;
        if (!turned && way->a[x] & THIN && p->n1[c] == net && p->d1[c] <= 0) continue;      /* in its own pad: that stands where it stands */
        int w = turned ? via : way->a[x] & THIN ? neck : half;
        int n = crowd(p, c, w, 1);
        if (turned) for (int64_t l = 0; l < p->nl; ++l) { int m = crowd(p, l * p->plane + c % p->plane, w, 1); if (m > n) n = m; }
        if (!n) continue;
        hit = 1;
        if (remember <= 0) return 1;
        int64_t L = c / p->plane, i = (c % p->plane) / p->nx, j = c % p->nx;
        for (int64_t a = i - 1; a <= i + 1; ++a) for (int64_t b = j - 1; b <= j + 1; ++b)
            if (a >= 0 && b >= 0 && a < p->ny && b < p->nx) p->hist[L * p->plane + a * p->nx + b] += remember;
    }
    return hit;
}

/* Copper comes in `nsizes` sizes, `sizes` half the width of each; neck, via_half and half give a size's number.
   shut: 1 for a cell no net may take, 2 for one the nets marked in `meek` (by net id) may not: a trace or a via's ring.
   Nets k: pieces first[k] .. first[k+1]-1, the first one the tree; a piece q: cells piece[q] .. piece[q+1]-1 of `cells` (layer * ny * nx +
   i * nx + j), half[q] the size of its joint, which may narrow to neck[q] within neck_mm[q] of those
   cells of the net that take no trace as wide: take[x] is half the widest one for a cell; neck_mm[q] 0: anywhere. vshut: for each kind of
   via the places it has no room at (ny * nx each), drill[k] the net's kind. sink[k]: the net has a plane: a piece may also end on a via of
   its own. mate[k]: the other line of the net's pair, or -1; the two are drawn to lie `pitch` apart. lanes, lane_end (or NULL): per net the
   cells of a way found on a coarser grid: it is looked for within lane_mm of them first, wider each round. again: every so many rounds all
   nets are laid again (0: never). Out: ways: per piece its cells (THIN set where it runs at the neck's width), ends at way_end[q]; rooms:
   per net the cells copper of size `kept` would stand in its room at, ends at room_end[k]; state[k]: 0 laid clear of all, 1 still in
   another's room, 2 a piece has no way. Returns the rounds made, -1 when out of memory. */
int64_t makepcb_plan(int64_t ny, int64_t nx, int64_t nl, const float *d1, const float *d2, const int32_t *n1, const uint8_t *shut, const uint8_t *meek,
                     const int32_t *only, const int32_t *tight, const uint8_t *vshut, const double *move, double turn, double via, double space, const double *sizes, int64_t nsizes, double res,
                     int64_t nets, const int32_t *id, const int32_t *via_half, const int64_t *first,
                     const int64_t *piece, const int32_t *cells, const double *take, const int32_t *half, const int32_t *neck, const double *neck_mm, const int32_t *mate, const int32_t *sink, const int32_t *drill, double pitch, const int64_t *lane_end, const int32_t *lanes, double lane_mm, int64_t rounds, double seconds, double around, double pres, double grow, double most,
                     double remember, int64_t again, int64_t kept, int32_t **ways, int64_t *way_end, int32_t **rooms, int64_t *room_end, int32_t *state,
                     int32_t *trail, int64_t *expanded) {
    const int64_t plane = ny * nx, all = plane * nl;
    Plan p = {.ny = ny, .nx = nx, .nl = nl, .plane = plane, .d1 = d1, .d2 = d2, .n1 = n1, .shut = shut, .meek = meek, .only = only, .tight = tight, .move = move,
              .turn = turn, .via = via, .space = space, .res = res, .all = all, .sizes = sizes, .nsizes = (int)nsizes, .pres = pres};
    int64_t done = -1, pieces = first[nets];
    List *path = calloc(pieces, sizeof(List)), *own = calloc(nets * nsizes, sizeof(List)), spots = {0};
    double *widths = NULL; int64_t *places = NULL;
    float *samples = malloc(2 * 256 * sizeof(float));
    double begun = now();
    p.occ = calloc(all * nsizes, sizeof(uint16_t)); p.hist = calloc(all, sizeof(float)); p.mark = calloc(all, 4); p.zone = calloc(all, 4); p.tree = calloc(all, 4); p.carry = calloc(all, 1); p.seen = calloc(all + 1, 4); p.side = calloc(all, 4);
    p.g = malloc((all + 1) * sizeof(float)); p.came = malloc((all + 1) * 4); p.heading = malloc(all); p.narrow = calloc(all, 1);
    if (lanes) p.lane = calloc(all, 4);
    *ways = *rooms = NULL;
    if (!path || !own || !p.occ || !samples || !p.hist || !p.mark || !p.zone || !p.tree || !p.carry || !p.seen || !p.side || !p.g || !p.came || !p.heading || !p.narrow || (lanes && !p.lane) || all >= THIN) goto end;
    int64_t r = 0;
    for (; r < rounds; ++r) {
        int64_t laid = 0, bad = 0;
        for (int64_t k = 0; k < nets; ++k) {
            if (r) {                               /* still in another's room? its places are remembered, and it goes again */
                int hit = 0;
                for (int64_t q = first[k] + 1; q < first[k + 1]; ++q) hit |= hits(&p, id[k], &path[q], half[q], neck[q], via_half[k], (float)remember);
                if (!hit) {
                    if (state[k] == 1) state[k] = 0;
                    if (!again || r % again) continue;          /* now and then the clear ones too: they may be what the others need moved */
                }
            }
            ++laid;
            for (int64_t z = 0; z < nsizes; ++z) {
                List *o = &own[k * nsizes + z];
                for (int64_t x = 0; x < o->n; ++x) --p.occ[z * all + o->a[x]];
                o->n = 0;
            }
            state[k] = r ? 1 : 0;          /* clear or not: seen in the next round */
            uint32_t tree = ++p.token, zone = 0;
            for (int64_t x = piece[first[k]]; x < piece[first[k] + 1]; ++x) { p.tree[cells[x]] = tree; p.carry[cells[x]] = 255; }
            int weakest = 255;
            uint32_t lane = 0;
            int64_t begin = lanes && k ? lane_end[k - 1] : 0;
            if (lanes && lane_end[k] > begin) {
                const Disc *d = disc_of(&p, lane_mm * (1.0 + (double)r / 8.0));
                if (!d) goto end;
                lane = tree;
                for (int64_t x = begin; x < lane_end[k]; ++x) {
                    int64_t L = lanes[x] / plane, i = (lanes[x] % plane) / nx, j = lanes[x] % nx;
                    for (int e = 0; e < d->n; ++e) {
                        int64_t a = i + d->di[e], b = j + d->dj[e];
                        if (a >= 0 && b >= 0 && a < ny && b < nx) p.lane[L * plane + a * nx + b] = lane;
                    }
                }
                for (int64_t q = first[k]; q < first[k + 1]; ++q) for (int64_t x = piece[q]; x < piece[q + 1]; ++x) p.lane[cells[x]] = lane;
            }
            uint32_t side = 0;                         /* the cells beside the other line of the pair, once that is laid */
            if (mate[k] >= 0 && own[mate[k] * nsizes].n) {
                side = tree;
                int64_t o = mate[k], m = (int64_t)(pitch / res) + 1;
                for (int64_t q = first[o] + 1; q < first[o + 1]; ++q) for (int64_t x = 0; x < path[q].n; ++x) {
                    int64_t c = CELL(path[q].a[x]), L = c / plane, i = (c % plane) / nx, j = c % nx;
                    for (int64_t a = -m; a <= m; ++a) for (int64_t b = -m; b <= m; ++b) {
                        double d = sqrt((double)(a * a + b * b)) - pitch / res;
                        if (d >= -0.3 && d <= 1.05 && i + a >= 0 && i + a < ny && j + b >= 0 && j + b < nx) p.side[L * plane + (i + a) * nx + j + b] = side;
                    }
                }
            }
            for (int64_t q = first[k] + 1; q < first[k + 1]; ++q) {
                path[q].n = 0;
                int joined = 0;
                for (int64_t x = piece[q]; x < piece[q + 1]; ++x) if (p.tree[cells[x]] == tree) joined = 1;
                if (!joined) {
                    if (neck_mm[q] <= 0) zone = EVERYWHERE;
                    else if (!zone || half[q] != half[q - 1] || neck_mm[q] != neck_mm[q - 1]) {      /* where this joint may narrow: round the pads that take no wider */
                        const Disc *near = disc_of(&p, neck_mm[q]);
                        if (!near) goto end;
                        zone = ++p.zones;
                        for (int64_t x = piece[first[k]]; x < piece[first[k + 1]]; ++x) if (take[x] < sizes[half[q]] - 1e-6) {
                            int64_t c = cells[x], L = c / plane, i = (c % plane) / nx, j = c % nx;
                            for (int d = 0; d < near->n; ++d) {
                                int64_t a = i + near->di[d], b = j + near->dj[d];
                                if (a >= 0 && b >= 0 && a < ny && b < nx) p.zone[L * plane + a * nx + b] = zone;
                            }
                        }
                    }
                    int64_t many = 0, ns = 0;          /* the tree: the pieces and ways before this one */
                    for (int64_t o = first[k]; o < q; ++o) many += piece[o + 1] - piece[o] + path[o].n;
                    int64_t every = many / 256 + 1, at = 0;
                    for (int64_t o = first[k]; o < q; ++o) {
                        for (int64_t x = piece[o]; x < piece[o + 1]; ++x) if (at++ % every == 0) { samples[2 * ns] = (float)((cells[x] % plane) / nx); samples[2 * ns++ + 1] = (float)(cells[x] % nx); }
                        for (int64_t x = 0; x < path[o].n; ++x) if (at++ % every == 0) { samples[2 * ns] = (float)((CELL(path[o].a[x]) % plane) / nx); samples[2 * ns++ + 1] = (float)(CELL(path[o].a[x]) % nx); }
                    }
                    /* looked for round the piece and the nearest of the tree first: a price on all sides floods the whole board */
                    int64_t box[4] = {ny, -1, nx, -1}, pi = 0, pj = 0, ti = 0, tj = 0; double least = INFINITY;
                    for (int64_t x = piece[q]; x < piece[q + 1]; ++x) {
                        int64_t i = (cells[x] % plane) / nx, j = cells[x] % nx;
                        if (i < box[0]) box[0] = i;
                        if (i > box[1]) box[1] = i;
                        if (j < box[2]) box[2] = j;
                        if (j > box[3]) box[3] = j;
                        if (x == piece[q]) { ti = pi = i; tj = pj = j; }
                    }
                    for (int64_t x = 0; x < ns; ++x) { double d = fabs(samples[2 * x] - pi) + fabs(samples[2 * x + 1] - pj); if (d < least) { least = d; ti = (int64_t)samples[2 * x]; tj = (int64_t)samples[2 * x + 1]; } }
                    int64_t more = (int64_t)(around / res);
                    if (ti < box[0]) box[0] = ti;
                    if (ti > box[1]) box[1] = ti;
                    if (tj < box[2]) box[2] = tj;
                    if (tj > box[3]) box[3] = tj;
                    box[0] = box[0] > more ? box[0] - more : 0; box[2] = box[2] > more ? box[2] - more : 0;
                    box[1] = box[1] + more < ny ? box[1] + more : ny - 1; box[3] = box[3] + more < nx ? box[3] + more : nx - 1;
                    int found = 0;
                    /* copper laid for less current is no place for this joint to end, while there is a way elsewhere */
                    for (int least = weakest < half[q] ? half[q] : 0; !found; least = 0) {
                        int64_t near_[4] = {box[0], box[1], box[2], box[3]};
                        if (lane) found = way(&p, id[k], sink[k], vshut + drill[k] * plane, cells + piece[q], piece[q + 1] - piece[q], samples, ns, half[q], neck[q], via_half[k], least, tree, zone, side, lane,
                                              (int64_t[4]){0, ny - 1, 0, nx - 1}, &path[q]);
                        for (int pass = 0; pass < 2 && !found; ++pass) {
                            found = way(&p, id[k], sink[k], vshut + drill[k] * plane, cells + piece[q], piece[q + 1] - piece[q], samples, ns, half[q], neck[q], via_half[k], least, tree, zone, side, 0, near_, &path[q]);
                            near_[0] = near_[2] = 0; near_[1] = ny - 1; near_[3] = nx - 1;
                        }
                        if (!least) break;
                    }
                    if (found < 0) goto end;
                    if (!found) state[k] = 2;
                    for (int64_t x = 0; x < path[q].n; ++x) {
                        int64_t c = CELL(path[q].a[x]);
                        int w = path[q].a[x] & THIN ? neck[q] : half[q];
                        if (p.tree[c] != tree || p.carry[c] < w) p.carry[c] = (uint8_t)w;
                        p.tree[c] = tree;
                        if (w < weakest) weakest = w;
                    }
                }
                for (int64_t x = piece[q]; x < piece[q + 1]; ++x) {
                    if (p.tree[cells[x]] != tree || p.carry[cells[x]] < half[q]) p.carry[cells[x]] = (uint8_t)half[q];
                    p.tree[cells[x]] = tree;
                }
                if (half[q] < weakest) weakest = half[q];
            }
            int64_t many = 0;
            for (int64_t q = first[k] + 1; q < first[k + 1]; ++q) many += path[q].n * (1 + nl);
            if (many > spots.cap) {
                spots.cap = many * 2;
                free(widths); free(places);
                widths = malloc(spots.cap * sizeof(double)); places = malloc(spots.cap * sizeof(int64_t));
                if (!widths || !places) goto end;
            }
            many = 0;
            for (int64_t q = first[k] + 1; q < first[k + 1]; ++q) for (int64_t x = 0; x < path[q].n; ++x) {
                int64_t c = CELL(path[q].a[x]);
                places[many] = c; widths[many++] = sizes[path[q].a[x] & THIN ? neck[q] : half[q]];
                if (x && c / plane != CELL(path[q].a[x - 1]) / plane)
                    for (int64_t l = 0; l < nl; ++l) { places[many] = l * plane + c % plane; widths[many++] = sizes[via_half[k]]; }
            }
            if (!stamp(&p, &own[k * nsizes], places, widths, many)) goto end;
        }
        for (int64_t k = 0; k < nets; ++k) bad += state[k] == 1;
        if (trail) trail[r] = (int32_t)laid;
        if (r && !laid) { ++r; break; }
        if (r) p.pres *= grow;
        if (p.pres > most) p.pres = most;
        if (now() - begun > seconds && !(again && r % again == 0)) { ++r; break; }
    }
    /* a net laid in the last round was not looked at since */
    for (int64_t k = 0; k < nets; ++k) if (state[k] == 1) {
        int hit = 0;
        for (int64_t q = first[k] + 1; q < first[k + 1] && !hit; ++q) hit = hits(&p, id[k], &path[q], half[q], neck[q], via_half[k], 0.0f);
        state[k] = hit;
    }
    int64_t nw = 0, nr = 0;
    for (int64_t q = 0; q < pieces; ++q) nw += path[q].n;
    for (int64_t k = 0; k < nets; ++k) nr += own[k * nsizes + kept].n;
    *ways = malloc((nw + 1) * 4); *rooms = malloc((nr + 1) * 4);
    if (!*ways || !*rooms) goto end;
    nw = nr = 0;
    for (int64_t q = 0; q < pieces; ++q) { if (path[q].n) memcpy(*ways + nw, path[q].a, path[q].n * 4); way_end[q] = nw += path[q].n; }
    for (int64_t k = 0; k < nets; ++k) { const List *o = &own[k * nsizes + kept]; if (o->n) memcpy(*rooms + nr, o->a, o->n * 4); room_end[k] = nr += o->n; }
    done = r;
end:
    if (done < 0) { free(*ways); free(*rooms); *ways = *rooms = NULL; }
    *expanded = p.expanded;
    if (path) for (int64_t q = 0; q < pieces; ++q) free(path[q].a);
    if (own) for (int64_t k = 0; k < nets * nsizes; ++k) free(own[k].a);
    free(widths); free(places); free(p.occ);
    for (int k = 0; k < TENTHS; ++k) { free(p.disc[k].di); free(p.disc[k].dj); }
    free(path); free(own); free(samples); free(p.hist); free(p.mark); free(p.zone); free(p.tree); free(p.carry); free(p.seen); free(p.side); free(p.lane); free(p.g); free(p.came); free(p.heading); free(p.narrow); free(p.q.a);
    return done;
}
