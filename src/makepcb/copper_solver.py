"""DC current and voltage on the copper of one net between two pads, with a stated current.

Screening evidence from a grid model of the board's copper, not a certificate or a measurement.

What conducts: the net's tracks (arcs as board_reader's chords), its pads, the poured copper the
board holds for its pours (pour_fill.refill computes it when the file does not) and its vias. A
part pad is one node (solder and lead join its copper); a via is a plated barrel whose resistance
comes from its drill, the plating thickness and the depth of the copper layers it joins. Each copper
layer is a grid of square cells weighted by the share of the cell the copper covers. Two neighbouring cells conduct only where the copper objects they hold touch in the exact
geometry, so a gap finer than a cell never conducts; whether the source pad reaches the sink pad at
all is decided on the exact geometry first, and a break is the failure "open path", never a number.
Copper thickness, resistivity, its temperature coefficient, the temperature and the current are
inputs without defaults: a missing one leaves the result INCOMPLETE. One uniform temperature, no
self-heating. A return path is the same call on the return net with its own two pads; the loop drop
is the sum of the two.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from easyeda_conv.board_reader import Board
from easyeda_conv.geom import Grid, Point, Shape, distance

SUB = 4  # points per cell side that tell a cell the copper covers whole
MAX_CELLS = 2_000_000  # cells per solve, about 170 bytes each at the peak
TOLERANCE = 1e-11  # the solve stops when no more than this share of the current is unbalanced
MAX_ITERATIONS = 100_000
TOUCH_MM = 1e-9


@dataclass
class Solution:
    status: Literal["SOLVED", "FAIL", "INCOMPLETE"]
    note: str
    evaluated: dict[str, int] = field(default_factory=dict)
    required: dict[str, int] = field(default_factory=dict)
    voltage_drop_v: float | None = None
    resistance_ohm: float | None = None
    # E / rho in the copper, or a barrel's current over its ring; at an inside corner it grows as the
    # cell shrinks (the field there has no finite peak), so it is a lower bound there
    peak_current_density_a_mm2: float | None = None
    peak_at: tuple[int, Point] | None = None  # copper layer, place in mm
    kcl_residual_a: float | None = None  # the largest current a node does not balance


def _components(n: int, a, b):
    """A label per node, the same for nodes the edges a-b join (min-label hooking)."""
    import numpy as np

    lab = np.arange(n)
    while True:
        la, lb = lab[a], lab[b]
        if (la == lb).all():
            return lab
        low = np.minimum(la, lb)
        np.minimum.at(lab, la, low)
        np.minimum.at(lab, lb, low)
        while ((nxt := lab[lab]) != lab).any():
            lab = nxt


def _signed(shape: Shape, xs, ys):
    """Signed distance in mm from each grid point to the shape's copper edge, negative inside."""
    import numpy as np

    x, y = np.meshgrid(xs, ys)
    d = np.full(x.shape, np.inf)
    for (ax, ay), (bx, by) in shape.edges():
        dx, dy = bx - ax, by - ay
        t = np.clip(((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy), 0.0, 1.0) if dx or dy else 0.0
        d = np.minimum(d, np.hypot(x - ax - t * dx, y - ay - t * dy))
    if shape.filled and len(shape.points) > 2:
        pts = shape.points
        odd = np.zeros(x.shape, bool)
        for (xa, ya), (xb, yb) in zip(pts, pts[1:] + pts[:1]):
            if ya != yb:
                odd ^= ((ya > y) != (yb > y)) & (x < xa + (y - ya) * (xb - xa) / (yb - ya))
        d = np.where(odd, -d, d)
    return d - shape.radius


def solve(board: Board, source: str, sink: str, *, current_a: float | None,
          copper_um: dict[int, float], resistivity_ohm_m: float | None, alpha_per_c: float | None,
          reference_c: float | None, temperature_c: float | None, cell_mm: float,
          plating_um: float | None, layer_depth_mm: dict[int, float] | None) -> Solution:
    """`source`, `sink`: pads as "REFDES.NUMBER"; `current_a` enters at the source and leaves at the
    sink. `copper_um`: copper thickness per copper layer; `layer_depth_mm`: each copper layer's depth
    from the top surface, for via barrels. Resistivity is at `reference_c`, the copper is at
    `temperature_c`. Plating and depths may be None when the path holds no via."""
    import numpy as np

    terminals = []
    for name in (source, sink):
        ref, _, number = name.rpartition(".")
        found = [k for k, p in enumerate(board.pads) if p.part and p.owner == ref and p.number == number]
        if len(found) != 1:
            return Solution("INCOMPLETE", f"terminal {name}: {len(found)} pads, expected one")
        terminals.append(found[0])
    net = board.pads[terminals[0]].net
    if not net or board.pads[terminals[1]].net != net:
        return Solution("FAIL", f"open path: {source} and {sink} are not on one net")
    scalars = {"current_a": current_a, "resistivity_ohm_m": resistivity_ohm_m, "alpha_per_c": alpha_per_c,
               "reference_c": reference_c, "temperature_c": temperature_c, "cell_mm": cell_mm}
    missing = [k for k, v in scalars.items() if v is None or not math.isfinite(v)]
    missing += [k for k in ("current_a", "resistivity_ohm_m", "cell_mm") if k not in missing and scalars[k] <= 0]
    if missing:
        return Solution("INCOMPLETE", "missing or invalid: " + ", ".join(missing))
    rho = resistivity_ohm_m * (1.0 + alpha_per_c * (temperature_c - reference_c))
    if rho <= 0:
        return Solution("INCOMPLETE", "resistivity at the temperature is not positive")

    # the net's copper as convex objects on one layer each
    objs: list[tuple[int, Shape]] = []
    pad_objs: dict[int, list[int]] = {}
    for seg in board.segments:
        if seg.net == net and seg.layer in board.layers:
            objs.append((seg.layer, seg.shape))
    for k, pad in enumerate(board.pads):
        if pad.net == net and not (pad.via and not pad.drilled):
            on = [layer for layer in board.layers if pad.on(layer)]
            pad_objs[k] = list(range(len(objs), len(objs) + len(on)))
            objs += [(layer, pad.shape) for layer in on]
    unfilled = []
    for pour in board.pours:
        if pour.net != net or not pour.poured or len(pour.outline) < 3:
            continue
        if (fill := pour.fill) is None:
            unfilled.append(board.layer_name(pour.layer))
            continue
        for row, spans in fill.rows.items():
            y = fill.top - row * fill.pitch
            objs += [(pour.layer, Shape(((x0, y), (x1, y)), fill.half_line)) for x0, x1, _ in spans]
        objs += [(pour.layer, spoke) for spoke, _ in fill.spokes]
        objs += [(pour.layer, Shape((a, b), fill.line_width / 2.0))
                 for line, _ in fill.outlines for a, b in zip(line, line[1:])]
    if unfilled:
        return Solution("INCOMPLETE", f"pour of {net} on {', '.join(unfilled)} has no fill: refill first")

    # exact connectivity: touching objects of a layer, a pad or a via across its layers
    index = Grid(1.0)
    for _, shape in objs:
        index.add(shape.box)
    parent = list(range(len(objs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    touching = []
    for i, (layer, shape) in enumerate(objs):
        for j in index.near(shape.box, TOUCH_MM):
            if j > i and objs[j][0] == layer and distance(shape, objs[j][1]) <= TOUCH_MM:
                touching.append((i, j))
                parent[find(j)] = find(i)
    for ids in pad_objs.values():
        for j in ids[1:]:
            parent[find(j)] = find(ids[0])
    root = find(pad_objs[terminals[0]][0])
    if find(pad_objs[terminals[1]][0]) != root:
        return Solution("FAIL", f"open path: no copper of {net} joins {source} to {sink}")
    comp = [i for i in range(len(objs)) if find(i) == root]
    vias = [k for k in pad_objs if board.pads[k].via and find(pad_objs[k][0]) == root]
    used = [l for l in board.layers if any(objs[i][0] == l for i in comp)]
    required = {"objects": len(comp), "vias": len(vias), "terminals": 2}
    missing = [f"copper_um[{board.layer_name(l)}]" for l in used
               if not (copper_um.get(l, 0.0) > 0 and math.isfinite(copper_um[l]))]
    if vias:
        if plating_um is None or not 0 < plating_um * 1e-3 < min(board.pads[k].hole for k in vias) / 2.0:
            missing.append("plating_um (positive, under the smallest via radius)")
        if layer_depth_mm is None or any(l not in layer_depth_mm for l in used):
            missing.append("layer_depth_mm of every copper layer a via joins")
    if missing:
        return Solution("INCOMPLETE", "missing or invalid: " + ", ".join(missing), required=required)

    # raster: a cell belongs to the object nearest inside it; its copper share runs from 1 to 0 as
    # its centre goes from half a cell inside the copper edge to half a cell outside
    h = cell_mm
    x0 = min(objs[i][1].box[0] for i in comp) - h
    y0 = min(objs[i][1].box[1] for i in comp) - h
    nx = math.ceil((max(objs[i][1].box[2] for i in comp) - x0) / h) + 1
    ny = math.ceil((max(objs[i][1].box[3] for i in comp) - y0) / h) + 1
    nl = len(used)
    if nl * nx * ny > MAX_CELLS:
        return Solution("INCOMPLETE", f"{nl * nx * ny} cells over {MAX_CELLS}: use a larger cell",
                        required=required)
    edge = np.full(nl * ny * nx, np.inf)
    fine = np.zeros((nl, ny * SUB, nx * SUB), bool)  # union of the copper on SUB x SUB points a cell
    owner = np.full(nl * ny * nx, -1, np.int64)
    cells_of: dict[int, np.ndarray] = {}
    core_of: dict[int, np.ndarray] = {}  # the cells whose centre the object covers
    for k in comp:
        layer, shape = objs[k]
        li = used.index(layer)
        i0, i1 = max(0, int((shape.box[0] - x0) / h) - 1), min(nx, int((shape.box[2] - x0) / h) + 2)
        j0, j1 = max(0, int((shape.box[1] - y0) / h) - 1), min(ny, int((shape.box[3] - y0) / h) + 2)
        fine[li, j0 * SUB:j1 * SUB, i0 * SUB:i1 * SUB] |= _signed(
            shape, x0 + (i0 + (np.arange((i1 - i0) * SUB) + 0.5) / SUB) * h,
            y0 + (j0 + (np.arange((j1 - j0) * SUB) + 0.5) / SUB) * h) <= 0.0
        sd = _signed(shape, x0 + (np.arange(i0, i1) + 0.5) * h, y0 + (np.arange(j0, j1) + 0.5) * h)
        jj, ii = np.nonzero(sd < h / 2.0)
        cells, sd = (li * ny + jj + j0) * nx + ii + i0, sd[jj, ii]
        cells_of[k] = cells
        core_of[k] = cells[sd <= 0.0] if (sd <= 0.0).any() else cells[sd.argmin(keepdims=True)] \
            if len(cells) else cells
        nearer = sd < edge[cells]
        edge[cells[nearer]] = sd[nearer]
        owner[cells[nearer]] = k
    cover = np.clip(0.5 - edge / h, 0.0, 1.0)
    # the nearest edge undercounts a cell that objects only share between them, as hatch lines do
    cover[fine.reshape(nl, ny, SUB, nx, SUB).all(axis=(2, 4)).ravel()] = 1.0
    owner[cover <= 0.0] = -1
    del edge, fine
    for cells in (cells_of, core_of):
        cells.update((k, c[owner[c] >= 0]) for k, c in cells.items())

    # neighbours conduct where their owners are one object or touch
    grid = np.arange(nl * ny * nx).reshape(nl, ny, nx)
    ea = np.concatenate([grid[:, :, :-1].ravel(), grid[:, :-1, :].ravel()])
    eb = np.concatenate([grid[:, :, 1:].ravel(), grid[:, 1:, :].ravel()])
    del grid
    oa, ob = owner[ea], owner[eb]
    keep = (oa >= 0) & (ob >= 0)
    ea, eb, oa, ob = ea[keep], eb[keep], oa[keep], ob[keep]
    lo, hi = np.minimum(oa, ob), np.maximum(oa, ob)
    codes = np.array([i * len(objs) + j for i, j in touching], np.int64)
    keep = (lo == hi) | np.isin(lo * len(objs) + hi, codes)
    ea, eb = ea[keep], eb[keep]
    sheet = np.array([copper_um[l] * 1e-6 / rho for l in used])  # siemens per square
    ca, cb = cover[ea], cover[eb]
    g = sheet[ea // (ny * nx)] * 2.0 * ca * cb / (ca + cb)

    # part pads are one node; a via's hole is one node per layer, joined by its barrel
    short_a, short_b, barrels, via_cells = [], [], [], []
    for k in pad_objs:
        if find(pad_objs[k][0]) != root:
            continue
        pad = board.pads[k]
        if not pad.via:
            cells = np.concatenate([core_of[o] for o in pad_objs[k]])
            short_a.append(np.full(len(cells), cells[0]) if len(cells) else cells)
            short_b.append(cells)
            continue
        holes = []
        for o in pad_objs[k]:
            cells = cells_of[o]
            if not len(cells):
                break
            rem = cells % (ny * nx)
            d = np.hypot(x0 + (rem % nx + 0.5) * h - pad.at[0], y0 + (rem // nx + 0.5) * h - pad.at[1])
            hole = cells[d <= pad.hole / 2.0] if (d <= pad.hole / 2.0).any() else cells[[d.argmin()]]
            short_a.append(np.full(len(hole), hole[0]))
            short_b.append(hole)
            holes.append((objs[o][0], hole[0]))
        via_cells += holes[:1]
        ring = math.pi * ((pad.hole / 2.0) ** 2 - (pad.hole / 2.0 - plating_um * 1e-3) ** 2) * 1e-6
        for (la, ca_), (lb, cb_) in zip(holes, holes[1:]):
            dz = abs(layer_depth_mm[lb] - layer_depth_mm[la]) * 1e-3
            if dz <= 0:
                return Solution("INCOMPLETE", "a via joins two layers at one depth", required=required)
            barrels.append((ca_, cb_, ring / (rho * dz), ring, pad.at, la))
    copper = np.nonzero(owner >= 0)[0]
    pos = np.full(nl * ny * nx, -1, np.int64)
    pos[copper] = np.arange(len(copper))
    sa = pos[np.concatenate(short_a)] if short_a else np.zeros(0, np.int64)
    sb = pos[np.concatenate(short_b)] if short_b else np.zeros(0, np.int64)
    node = np.unique(_components(len(copper), sa, sb), return_inverse=True)[1].ravel()
    na, nb = node[pos[ea]], node[pos[eb]]
    lateral = na != nb
    na, nb, g, ea = na[lateral], nb[lateral], g[lateral], ea[lateral]
    ba = np.array([node[pos[b[0]]] for b in barrels], np.int64)
    bb = np.array([node[pos[b[1]]] for b in barrels], np.int64)
    a_all = np.concatenate([na, ba])
    b_all = np.concatenate([nb, bb])
    g_all = np.concatenate([g, [b[2] for b in barrels]])

    # the grid must keep every connection the exact copper has
    n = int(node.max()) + 1
    src, snk = (node[pos[core[0]]] if len(core := core_of[pad_objs[t][0]]) else -1 for t in terminals)
    lab = _components(n, a_all, b_all)
    solved = np.zeros(n, bool) if src < 0 else lab == lab[src]
    evaluated = {
        "objects": sum(bool(solved[node[pos[cells_of[k]]]].any()) for k in comp),
        "vias": sum(bool(solved[node[pos[cell]]]) for _, cell in via_cells),
        "terminals": int(src >= 0 and solved[src]) + int(snk >= 0 and solved[snk]),
        "cells": int(solved[node].sum()),
    }
    if any(evaluated[k] != required[k] for k in required) or src == snk:
        return Solution("INCOMPLETE", "the grid does not resolve all the copper the exact geometry joins:"
                        " use a smaller cell", evaluated, required)

    # conjugate gradients (Jacobi preconditioned) on the nodal equations, the sink held at 0 V
    renum = np.cumsum(solved) - 1
    inside = solved[a_all] & solved[b_all]
    a, b, gs = renum[a_all[inside]], renum[b_all[inside]], g_all[inside]
    m = int(solved.sum())
    s, t = renum[src], renum[snk]

    def laplace(x):
        f = gs * (x[a] - x[b])
        return np.bincount(a, f, m) - np.bincount(b, f, m)

    free = np.ones(m)
    free[t] = 0.0
    diag = np.bincount(a, gs, m) + np.bincount(b, gs, m)
    rhs = np.zeros(m)
    rhs[s] = current_a
    v, r = np.zeros(m), rhs.copy()
    z = r / diag
    p, rz = z.copy(), (r * z).sum()
    for _ in range(MAX_ITERATIONS):
        if np.abs(r).max() <= TOLERANCE * current_a:
            break
        q = free * laplace(p)
        step = rz / (p * q).sum()
        v += step * p
        r -= step * q
        z = r / diag
        rz, rz_old = (r * z).sum(), rz  # not BLAS: its threads stall on a busy machine
        p = z + (rz / rz_old) * p
    else:
        return Solution("INCOMPLETE", f"the solve did not converge in {MAX_ITERATIONS} iterations",
                        evaluated, required)
    balance = laplace(v) - rhs
    balance[t] += current_a  # the sink sends the current out
    lat = inside[:len(na)]
    lat_density = np.abs(v[renum[na[lat]]] - v[renum[nb[lat]]]) / (rho * h * 1e-3)  # J = E / rho
    peak, peak_at = 0.0, None
    if len(lat_density):
        k = int(lat_density.argmax())
        cell = ea[lat][k]
        rem = cell % (ny * nx)
        peak = float(lat_density[k])
        peak_at = (used[cell // (ny * nx)], (float(x0 + (rem % nx + 0.5) * h), float(y0 + (rem // nx + 0.5) * h)))
    for (c1, c2, gb, ring, at, layer) in barrels:
        jb = abs(gb * (v[renum[node[pos[c1]]]] - v[renum[node[pos[c2]]]])) / ring
        if jb > peak:
            peak, peak_at = float(jb), (layer, at)
    drop = float(v[s])
    return Solution("SOLVED", f"{current_a:g} A from {source} to {sink} on {net}", evaluated, required,
                    drop, drop / current_a, peak * 1e-6, peak_at, float(np.abs(balance).max()))
