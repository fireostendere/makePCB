/* The clearance index of cleanup.FabSpace: copper, holes, edges and keep-outs in a grid of 1 mm cells, and the two questions asked
   of it tens of thousands of times a board: may this segment lie here, may this via stand here. The answers are the Python's
   (tests/test_native.py): the same order of sums, the same limits. */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { TRACE, VIA, SMD, PTH, NPTH };
#define NEAR 0.5            /* how far from the box asked about anything is looked at */

typedef struct { double box[4], radius; int64_t first, count; int32_t net, kind, filled, layer; } Item;
typedef struct { int32_t *at; int64_t n, room; } Cell;
typedef struct {
    double x0, y0, space, pad_trace, hole_trace[5], edge, hole_hole, via_pad, margin, joint;
    int64_t nx, ny, layers;
    Item *items; int64_t n_items, room_items;
    double *pts; int64_t n_pts, room_pts;
    Cell *cells;                       /* layers * ny * nx, then the holes' ny * nx */
    int64_t *seen, asked;              /* one for each item: the question it was last looked at for */
    double *edges; int64_t n_edges;
    int64_t *keeps, n_keeps, room_keeps;
} Space;

static double point_segment(double px, double py, double ax, double ay, double bx, double by) {
    double dx = bx - ax, dy = by - ay, length2 = dx * dx + dy * dy;
    if (length2 == 0.0) return hypot(px - ax, py - ay);
    double t = ((px - ax) * dx + (py - ay) * dy) / length2;
    t = t < 1.0 ? t : 1.0;
    t = t > 0.0 ? t : 0.0;
    return hypot(px - ax - t * dx, py - ay - t * dy);
}

static double cross(const double *o, const double *a, const double *b) {
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
}

static double segment(const double *a, const double *b, const double *c, const double *d) {
    if (cross(c, d, a) * cross(c, d, b) < 0 && cross(a, b, c) * cross(a, b, d) < 0) return 0.0;
    double r = point_segment(a[0], a[1], c[0], c[1], d[0], d[1]), s = point_segment(b[0], b[1], c[0], c[1], d[0], d[1]);
    if (s < r) r = s;
    s = point_segment(c[0], c[1], a[0], a[1], b[0], b[1]);
    if (s < r) r = s;
    s = point_segment(d[0], d[1], a[0], a[1], b[0], b[1]);
    return s < r ? s : r;
}

static int inside(double px, double py, const double *p, int64_t n) {
    int in = 0;
    for (int64_t i = 0; i < n; i++) {
        const double *a = p + 2 * i, *b = p + 2 * ((i + 1) % n);
        if ((a[1] > py) != (b[1] > py) && px < a[0] + (py - a[1]) * (b[0] - a[0]) / (b[1] - a[1])) in = !in;
    }
    return in;
}

static double gap(const double *p, int64_t n, double r, int fill, const double *q, int64_t m, double s, int full) {
    if ((fill && n > 2 && inside(q[0], q[1], p, n)) || (full && m > 2 && inside(p[0], p[1], q, m))) return 0.0;
    double best = INFINITY;
    int64_t e = n == 1 ? 1 : fill && n > 2 ? n : n - 1, f = m == 1 ? 1 : full && m > 2 ? m : m - 1;
    for (int64_t i = 0; i < e; i++)
        for (int64_t j = 0; j < f; j++) {
            double d = segment(p + 2 * i, p + 2 * ((i + 1) % n), q + 2 * j, q + 2 * ((j + 1) % m));
            if (d < best) best = d;
        }
    best = best - r - s;
    return best > 0.0 ? best : 0.0;
}

static double box_gap(const double *a, const double *b) {
    double dx = fmax(fmax(a[0] - b[2], b[0] - a[2]), 0.0), dy = fmax(fmax(a[1] - b[3], b[1] - a[3]), 0.0);
    return dx == 0.0 ? dy : dy == 0.0 ? dx : hypot(dx, dy);
}

static void box_of(const double *p, int64_t n, double r, double *box) {
    box[0] = box[2] = p[0]; box[1] = box[3] = p[1];
    for (int64_t i = 1; i < n; i++) {
        if (p[2 * i] < box[0]) box[0] = p[2 * i];
        if (p[2 * i] > box[2]) box[2] = p[2 * i];
        if (p[2 * i + 1] < box[1]) box[1] = p[2 * i + 1];
        if (p[2 * i + 1] > box[3]) box[3] = p[2 * i + 1];
    }
    box[0] -= r; box[1] -= r; box[2] += r; box[3] += r;
}

/* cells of a box, those beyond the grid counted to its rim: what is asked about is widened the same way, so nothing is missed */
static void span(const Space *s, const double *box, double reach, int64_t *w) {
    double v[4] = {box[0] - reach - s->x0, box[2] + reach - s->x0, box[1] - reach - s->y0, box[3] + reach - s->y0};
    for (int k = 0; k < 4; k++) {
        double top = (double)((k < 2 ? s->nx : s->ny) - 1), f = floor(v[k]);
        w[k] = (int64_t)(f < 0 ? 0 : f > top ? top : f);
    }
}

Space *makepcb_space_new(int64_t layers, double x0, double y0, double x1, double y1, const double *limits, const double *edges, int64_t n_edges) {
    Space *s = calloc(1, sizeof *s);
    if (!s) return NULL;
    s->x0 = x0; s->y0 = y0; s->layers = layers;
    s->nx = (int64_t)ceil(x1 - x0) + 1; s->ny = (int64_t)ceil(y1 - y0) + 1;
    s->space = limits[0]; s->pad_trace = limits[1];
    s->hole_trace[VIA] = limits[2]; s->hole_trace[PTH] = limits[3]; s->hole_trace[NPTH] = limits[4];
    s->edge = limits[5]; s->hole_hole = limits[6]; s->via_pad = limits[7]; s->margin = limits[8]; s->joint = limits[9];
    s->cells = calloc((size_t)((layers + 1) * s->nx * s->ny), sizeof *s->cells);
    s->edges = malloc(sizeof(double) * 4 * (size_t)(n_edges ? n_edges : 1));
    if (!s->cells || !s->edges) { free(s->cells); free(s->edges); free(s); return NULL; }
    if (n_edges) memcpy(s->edges, edges, sizeof(double) * 4 * (size_t)n_edges);
    s->n_edges = n_edges;
    return s;
}

void makepcb_space_free(Space *s) {
    if (!s) return;
    for (int64_t k = 0; k < (s->layers + 1) * s->nx * s->ny; k++) free(s->cells[k].at);
    free(s->cells); free(s->items); free(s->pts); free(s->seen); free(s->edges); free(s->keeps); free(s);
}

static int grow(void **p, int64_t *room, int64_t need, size_t size) {
    if (need <= *room) return 1;
    int64_t n = *room ? *room * 2 : 256;
    while (n < need) n *= 2;
    void *q = realloc(*p, size * (size_t)n);
    if (!q) return 0;
    *p = q; *room = n;
    return 1;
}

/* layer: an index, `layers` for a hole, -1 or -2 - index for a keep-out on all layers or on one. The item's number, or -1. */
int64_t makepcb_space_add(Space *s, int64_t layer, const double *p, int64_t n, double radius, int32_t filled, int32_t net, int32_t kind) {
    int64_t room = s->room_items;
    if (!grow((void **)&s->items, &s->room_items, s->n_items + 1, sizeof *s->items)
        || !grow((void **)&s->pts, &s->room_pts, s->n_pts + 2 * n, sizeof *s->pts)) return -1;
    if (s->room_items != room) {
        int64_t *t = realloc(s->seen, sizeof *t * (size_t)s->room_items);
        if (!t) return -1;
        memset(t + room, 0, sizeof *t * (size_t)(s->room_items - room));
        s->seen = t;
    }
    Item *it = &s->items[s->n_items];
    *it = (Item){.radius = radius, .first = s->n_pts, .count = n, .net = net, .kind = kind, .filled = filled, .layer = (int32_t)layer};
    memcpy(s->pts + s->n_pts, p, sizeof(double) * 2 * (size_t)n);
    s->n_pts += 2 * n;
    box_of(p, n, radius, it->box);
    if (layer < 0) {
        if (!grow((void **)&s->keeps, &s->room_keeps, s->n_keeps + 1, sizeof *s->keeps)) return -1;
        s->keeps[s->n_keeps++] = s->n_items;
        return s->n_items++;
    }
    int64_t w[4];
    span(s, it->box, 0.0, w);
    for (int64_t i = w[2]; i <= w[3]; i++)
        for (int64_t j = w[0]; j <= w[1]; j++) {
            Cell *c = &s->cells[(layer * s->ny + i) * s->nx + j];
            if (!grow((void **)&c->at, &c->room, c->n + 1, sizeof *c->at)) return -1;
            c->at[c->n++] = (int32_t)s->n_items;
        }
    return s->n_items++;
}

void makepcb_space_drop(Space *s, int64_t k) {
    Item *it = &s->items[k];
    int64_t w[4];
    span(s, it->box, 0.0, w);
    for (int64_t i = w[2]; i <= w[3]; i++)
        for (int64_t j = w[0]; j <= w[1]; j++) {
            Cell *c = &s->cells[(it->layer * s->ny + i) * s->nx + j];
            for (int64_t q = 0; q < c->n; q++)
                if (c->at[q] == k) { c->at[q] = c->at[--c->n]; break; }
        }
}

/* the next item of the layer near the box, each once; w and at are the walk's own */
typedef struct { int64_t w[4], i, j, q; } Walk;
static void walk(const Space *s, const double *box, Walk *v) { span(s, box, NEAR, v->w); v->i = v->w[2]; v->j = v->w[0]; v->q = 0; }
static const Item *next(Space *s, int64_t layer, const double *box, Walk *v) {
    for (; v->i <= v->w[3]; v->i++, v->j = v->w[0])
        for (; v->j <= v->w[1]; v->j++, v->q = 0) {
            const Cell *c = &s->cells[(layer * s->ny + v->i) * s->nx + v->j];
            while (v->q < c->n) {
                int32_t k = c->at[v->q++];
                if (s->seen[k] == s->asked) continue;
                s->seen[k] = s->asked;
                if (box_gap(box, s->items[k].box) <= NEAR) return &s->items[k];
            }
        }
    return NULL;
}

static int segment_ok(Space *s, int64_t layer, const double *p, int64_t n, double radius, int32_t filled, int32_t net) {
    double box[4], m = s->margin;
    box_of(p, n, radius, box);
    const Item *it;
    Walk v;
    s->asked++;
    for (walk(s, box, &v); (it = next(s, layer, box, &v));) {
        const double *q = s->pts + it->first;
        if (it->net == net) {
            if (it->kind == VIA && n == 2) {      /* a bend inside the net's own via, or a crossing off its middle */
                for (int k = 0; k < 2; k++) {
                    double d = hypot(p[2 * k] - q[0], p[2 * k + 1] - q[1]);
                    if (s->joint < d && d <= it->radius) return 0;
                }
                double d = point_segment(q[0], q[1], p[0], p[1], p[2], p[3]);
                if (s->joint < d && d <= radius) return 0;
            }
            continue;
        }
        double need = (it->kind == SMD || it->kind == PTH ? s->pad_trace : s->space) + m;
        if (box_gap(box, it->box) >= need) continue;
        if (gap(p, n, radius, filled, q, it->count, it->radius, it->filled) < need) return 0;
    }
    s->asked++;
    for (walk(s, box, &v); (it = next(s, s->layers, box, &v));) {
        if (it->net >= 0 && it->net == net) continue;
        if (gap(p, n, radius, filled, s->pts + it->first, 1, it->radius, 0) < s->hole_trace[it->kind] + m) return 0;
    }
    for (int64_t k = 0; k < s->n_keeps; k++) {
        it = &s->items[s->keeps[k]];
        if (it->layer != -1 && it->layer != -2 - layer) continue;
        if (box_gap(box, it->box) < m && gap(p, n, radius, filled, s->pts + it->first, it->count, it->radius, it->filled) < m) return 0;
    }
    for (int64_t k = 0; k < s->n_edges; k++) {
        const double *e = s->edges + 4 * k;
        if (fmax(e[0], e[2]) < box[0] - 1 || fmin(e[0], e[2]) > box[2] + 1 || fmax(e[1], e[3]) < box[1] - 1 || fmin(e[1], e[3]) > box[3] + 1) continue;
        if (!(gap(p, n, radius, filled, e, 2, 0.0, 0) >= s->edge + m)) return 0;
    }
    return 1;
}

int makepcb_space_segment(Space *s, int64_t layer, const double *p, int64_t n, double radius, int32_t filled, int32_t net) {
    return segment_ok(s, layer, p, n, radius, filled, net);
}

/* the usual question: two points */
int makepcb_space_line(Space *s, int64_t layer, double ax, double ay, double bx, double by, double radius, int32_t net) {
    double p[4] = {ax, ay, bx, by};
    return segment_ok(s, layer, p, 2, radius, 0, net);
}

int makepcb_space_via(Space *s, double x, double y, double pad, double drill, int32_t net) {
    double p[2] = {x, y}, box[4];
    box_of(p, 1, pad / 2, box);
    for (int64_t k = 0; k < s->layers; k++)
        if (!segment_ok(s, k, p, 1, pad / 2, 0, net)) return 0;
    const Item *it;
    Walk v;
    s->asked++;
    for (walk(s, box, &v); (it = next(s, s->layers, box, &v));)
        if (hypot(x - s->pts[it->first], y - s->pts[it->first + 1]) - it->radius - drill / 2 < s->hole_hole + s->margin) return 0;
    for (int64_t k = 0; k < s->layers; k++) {
        s->asked++;
        for (walk(s, box, &v); (it = next(s, k, box, &v));)
            if ((it->kind == SMD || it->kind == PTH) && gap(p, 1, pad / 2, 0, s->pts + it->first, it->count, it->radius, it->filled) < s->via_pad + s->margin) return 0;
    }
    return 1;
}
