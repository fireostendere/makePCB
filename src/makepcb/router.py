"""Route the pieces of nets on the board model, for any CAD makePCB reads.

A grid search (0/45/90 degree moves, no turn sharper than 90 degrees, vias between layers) over distance fields of
the copper already on the board: a cell is free for a trace of a net when every other net's copper is half the
trace's width plus the fab's gap away; holes and pads are grown by what their own limits ask beyond that gap
(JLCPCB: 0.2 mm from a via's or unplated hole to a trace, 0.28 from a pin's, 0.1 from a pad), the board edge by its
own. A via goes only where its drill keeps the fab's hole-to-hole gap and its pad the mask web to every pad of any
net: never in a pad. A route leaves a pad square to one of its edges (cleanup.entries) and every finished route is
laid again by cleanup.clean_run: 0/45/90 runs, few bends, centres of pads and vias.

Nets are routed one after another; one that finds no way may cross routes laid in this run at a price that grows
each time a cell is fought over (PathFinder negotiation), and the routes it crosses go back in the queue. Copper on
the board before the run is never moved.

The result is makepcb.edits.v1 edits with "op": "add" (net, width, via size, points, the layer of each segment;
a via where two segments' layers differ), which cleanup.apply also makes on the model.

    python -m makepcb.router <board> --out edits.json --box x0,y0,x1,y1 [--nets A,B] [--rules <json>]
"""

from __future__ import annotations

import argparse
import dataclasses
import heapq
import json
import math
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

import numpy as np

from .board_gates import JLCPCB_LIMITS, Layout, _fab_value, _pieces, _rules_data, run_board_gates
from .board_reader import Board, Pad, read_board
from .pour_fill import refill
from .cleanup import SCHEMA, WORKMANSHIP, FabSpace, Run, _counts, _key, apply, clean_run, drc_space, entries
from .geom import Shape, distance

DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]  # (dj, di)
MARGIN = 0.005       # over every limit on the grid: a straight move between two cell centres comes at most
                     # 0.002 mm closer to a corner than either end (0.05 mm grid); the cleanup checks exact


@dataclasses.dataclass
class Policy:
    width: float = 0.127
    via_pad: float = 0.45          # JLCPCB's standard price: drill 0.2 mm under a pad of 0.45 mm or more
    via_drill: float = 0.2
    via_cost: float = 1.2          # mm a via is worth
    turn_cost: float = 0.25
    layer_cost: dict[int, float] = dataclasses.field(default_factory=dict)   # layer -> cost per mm (default 1)
    layers: tuple[int, ...] | None = None                                    # None: every copper layer


@dataclasses.dataclass
class PairGuard:
    """Room kept round differential pairs, which the router never moves: other nets' traces keep `edge` from a
    pair's copper on its layer, stay `under` from it on the plane layer next to it (its return path, PCB-REFPLANE),
    and their vias keep `via` from pair copper on any layer. Inside a `relax` box (where the lanes run into their
    connector) only the fab's gap holds, so the connector's other pins can get out."""
    edge: float = 0.15
    under: float = 0.25
    via: float = 0.25          # past the pour's clearance (0.2 mm): its gap in the plane stays out from under the pair
    relax: tuple[tuple[float, float, float, float], ...] = ()


def _seg_dist(px: np.ndarray, py: np.ndarray, a: tuple[float, float], b: tuple[float, float]) -> np.ndarray:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return np.hypot(px - a[0], py - a[1])
    t = np.clip(((px - a[0]) * dx + (py - a[1]) * dy) / l2, 0, 1)
    return np.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _inside(px: np.ndarray, py: np.ndarray, poly: tuple) -> np.ndarray:
    inside = np.zeros(px.shape, bool)
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        cond = (y0 > py) != (y1 > py)
        with np.errstate(divide="ignore", invalid="ignore"):
            xc = x0 + (py - y0) * (x1 - x0) / (y1 - y0)
        inside ^= cond & (px < xc)
    return inside


class Map:
    """Per layer and cell: the distance to the nearest copper (d1), its net (n1), and to the nearest copper of
    another net than that one (d2); per cell, the distance to the nearest hole edge and to the nearest pad."""

    def __init__(self, board: Board, box: tuple[float, float, float, float], spec: dict[str, Any], res: float = 0.05,
                 reach: float = 1.0) -> None:
        self.board, self.res, self.reach = board, res, reach
        self.x0, self.y0, self.x1, self.y1 = box
        self.nx = int(round((self.x1 - self.x0) / res)) + 1
        self.ny = int(round((self.y1 - self.y0) / res)) + 1
        self.layers = sorted(board.layers) or sorted({s.layer for s in board.segments})
        self.li = {layer: k for k, layer in enumerate(self.layers)}
        n = len(self.layers)
        self.d1 = np.full((n, self.ny, self.nx), np.inf, np.float32)
        self.d2 = np.full((n, self.ny, self.nx), np.inf, np.float32)
        self.n1 = np.full((n, self.ny, self.nx), -1, np.int32)
        self.holes = np.full((self.ny, self.nx), np.inf, np.float32)
        self.pads = np.full((self.ny, self.nx), np.inf, np.float32)
        self.ids: dict[str, int] = {}
        self._anon = -10
        multi = len(self.layers) > 2
        value = lambda key, default: _fab_value(spec, key, multi) or default  # noqa: E731
        self.space = max(value("space_mm", 0.1), drc_space(board))
        self.hole_hole = value("via_hole_to_hole_mm", 0.2)
        grow = {"via": value("via_hole_to_trace_mm", self.space) - self.space,
                "pth": value("pth_hole_to_trace_mm", self.space) - self.space,
                "npth": value("npth_hole_to_trace_mm", self.space) - self.space}
        pad_grow = max(0.0, value("pad_to_trace_mm", self.space) - self.space)
        everywhere = list(range(n))
        for p in board.pads:
            if p.via and not p.drilled:
                continue
            k = self.nid(p.net)
            grown = Shape(p.shape.points, p.shape.radius + (0.0 if p.via else pad_grow), p.shape.filled)
            for L in (everywhere if p.layers is None else [self.li[x] for x in p.layers if x in self.li]):
                self._add(grown, k, L)
            if p.hole > 0:
                kind = "via" if p.via else "pth"
                for L in everywhere:
                    self._add(Shape((p.at,), p.hole / 2 + max(0.0, grow[kind])), k, L)
                self._field(self.holes, Shape((p.at,), p.hole / 2))
            if not p.via:
                self._field(self.pads, p.shape)
        plated = {(round(p.at[0], 3), round(p.at[1], 3)) for p in board.pads if p.hole > 0}
        for at, dia, _owner in board.holes:
            if (round(at[0], 3), round(at[1], 3)) in plated:
                continue
            for L in everywhere:
                self._add(Shape((at,), dia / 2 + max(0.0, grow["npth"])), self.nid(None), L)
            self._field(self.holes, Shape((at,), dia / 2))
        edge = max(0.0, value("copper_to_edge_mm", 0.2) - self.space)
        ol = list(board.outline)
        for a, b in zip(ol, ol[1:] + ol[:1]):
            for L in everywhere:
                self._add(Shape((a, b), edge), self.nid(None), L)
        for s in board.segments:
            if s.layer in self.li:
                self._add(s.shape, self.nid(s.net), self.li[s.layer])

    def nid(self, net: str | None) -> int:
        if net is None:
            self._anon -= 1
            return self._anon
        return self.ids.setdefault(net, len(self.ids))

    def ij(self, x: float, y: float) -> tuple[int, int]:
        return int(round((y - self.y0) / self.res)), int(round((x - self.x0) / self.res))

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return round(self.x0 + j * self.res, 4), round(self.y0 + i * self.res, 4)

    def _window(self, box: tuple[float, float, float, float], r: float) -> tuple[int, int, int, int]:
        j0 = max(0, int(math.floor((box[0] - r - self.x0) / self.res)))
        j1 = min(self.nx - 1, int(math.ceil((box[2] + r - self.x0) / self.res)))
        i0 = max(0, int(math.floor((box[1] - r - self.y0) / self.res)))
        i1 = min(self.ny - 1, int(math.ceil((box[3] + r - self.y0) / self.res)))
        return i0, i1, j0, j1

    def _dist(self, shape: Shape, i0: int, i1: int, j0: int, j1: int) -> np.ndarray:
        jj, ii = np.meshgrid(np.arange(j0, j1 + 1), np.arange(i0, i1 + 1))
        px, py = self.x0 + jj * self.res, self.y0 + ii * self.res
        pts = shape.points
        if len(pts) == 1:
            d = np.hypot(px - pts[0][0], py - pts[0][1])
        else:
            d = np.min([_seg_dist(px, py, a, b) for a, b in shape.edges()], axis=0)
            if shape.filled and len(pts) > 2:
                d = np.where(_inside(px, py, pts), 0.0, d)
        return np.maximum(d - shape.radius, 0.0).astype(np.float32)

    def _field(self, field: np.ndarray, shape: Shape) -> None:
        i0, i1, j0, j1 = self._window(shape.box, self.reach)
        if i0 <= i1 and j0 <= j1:
            view = field[i0:i1 + 1, j0:j1 + 1]
            np.minimum(view, self._dist(shape, i0, i1, j0, j1), out=view)

    def _add(self, shape: Shape, k: int, L: int) -> None:
        i0, i1, j0, j1 = self._window(shape.box, self.reach)
        if i0 > i1 or j0 > j1:
            return
        d = self._dist(shape, i0, i1, j0, j1)
        D1, D2, N1 = (a[L, i0:i1 + 1, j0:j1 + 1] for a in (self.d1, self.d2, self.n1))
        same = N1 == k
        np.minimum(D1, np.where(same, d, np.inf), out=D1)
        closer = (~same) & (d < D1)
        D2[closer] = D1[closer]
        D1[closer] = d[closer]
        N1[closer] = k
        rest = (~same) & (~closer)
        np.minimum(D2, np.where(rest, d, np.inf), out=D2)

    def add_route(self, net: str, points: list[tuple[float, float]], layers: list[int], width: float,
                  via_pad: float, via_drill: float, vias: list[tuple[float, float]]) -> None:
        k = self.nid(net)
        for (a, b), layer in zip(zip(points, points[1:]), layers):
            self._add(Shape((a, b), width / 2), k, self.li[layer])
        for p in vias:
            for L in range(len(self.layers)):
                self._add(Shape((p,), via_pad / 2), k, L)
            self._field(self.holes, Shape((p,), via_drill / 2))

    def guard(self, board: Board, guard: PairGuard, space: float) -> None:
        """Cells closed to every net but the pairs' own (see PairGuard)."""
        from .board_gates import _pair_nets
        pairs = _pair_nets(board)
        self.blocked = np.zeros((len(self.layers), self.ny, self.nx), bool)
        self.vblock = np.zeros((self.ny, self.nx), bool)
        stack = self.layers
        relaxed = lambda pts: any(all(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in pts)  # noqa: E731
                                  for b in guard.relax)
        items = [(s.shape, s.layer) for s in board.segments if s.net in pairs and s.layer in self.li] + \
            [(p.shape, None) for p in board.pads if p.via and p.drilled and p.net in pairs]
        for shape, layer in items:
            if relaxed(shape.points):
                continue
            i0, i1, j0, j1 = self._window(shape.box, 1.0)
            if i0 > i1 or j0 > j1:
                continue
            d = self._dist(shape, i0, i1, j0, j1)
            if layer is not None:      # the trace's own layer, and the plane next to it toward the inside
                L = self.li[layer]
                self.blocked[L, i0:i1 + 1, j0:j1 + 1] |= d < guard.edge
                k = stack.index(layer)
                if k in (0, len(stack) - 1) and len(stack) > 2:
                    plane = self.li[stack[1] if k == 0 else stack[-2]]
                    self.blocked[plane, i0:i1 + 1, j0:j1 + 1] |= d < guard.under
            self.vblock[i0:i1 + 1, j0:j1 + 1] |= d < guard.via

    def foreign(self, net: str) -> np.ndarray:
        k = self.ids.get(net, -999999)
        return np.where(self.n1 == k, self.d2, self.d1)


def astar(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
          policy: Policy, allowed: list[int], penalty: np.ndarray | None = None,
          vpenalty: np.ndarray | None = None, budget: int = 4_000_000) -> list[tuple[int, int, int]] | None:
    """Cells (layer index, i, j) from a start to a goal cell: 0/45/90 moves, turns of at most 90 degrees, vias."""
    gi = np.argwhere(goal)
    if len(gi) == 0:
        return None
    sample = gi[:: max(1, len(gi) // 64)][:, 1:].astype(float)
    r2 = math.sqrt(2) - 1
    cost_of = np.array([policy.layer_cost.get(L, 1.0) for L in m.layers])

    hcache: dict[tuple[int, int], float] = {}

    def h(i: int, j: int) -> float:
        v = hcache.get((i, j))
        if v is None:
            d = np.abs(sample - (i, j))
            v = hcache[(i, j)] = float(np.min(d.max(axis=1) + r2 * d.min(axis=1)))
        return v

    # a cell is one state per layer: it keeps the direction of the best way found to it, and the turn rules
    # judge the next move against that way (nine times fewer states than one per incoming direction)
    g: dict[tuple[int, int, int], float] = {}
    came: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
    heading: dict[tuple[int, int, int], int] = {}
    q: list[tuple[float, float, tuple[int, int, int]]] = []
    for L, i, j in starts:
        s = (L, i, j)
        g[s], came[s], heading[s] = 0.0, None, 8
        heapq.heappush(q, (h(i, j), 0.0, s))
    via_step = policy.via_cost / m.res
    n = 0
    while q:
        _f, gs, s = heapq.heappop(q)
        if gs > g.get(s, math.inf) + 1e-9:
            continue
        L, i, j = s
        d0 = heading[s]
        if goal[L, i, j] and came[s] is not None:
            out = []
            while s is not None:
                out.append(s)
                s = came[s]
            return out[::-1]
        n += 1
        if n > budget:
            return None
        for d, (dj, di) in enumerate(DIRS):
            t = 0 if d0 == 8 else min((d - d0) % 8, (d0 - d) % 8)
            if t > 2:
                continue
            ii, jj = i + di, j + dj
            if not (0 <= ii < m.ny and 0 <= jj < m.nx) or not (free[L, ii, jj] or goal[L, ii, jj]):
                continue
            step = (1.41421356 if dj and di else 1.0) * cost_of[L] + policy.turn_cost * t
            if penalty is not None:
                step += penalty[L, ii, jj]
            nxt = (L, ii, jj)
            ng = gs + step
            if ng < g.get(nxt, math.inf) - 1e-9:
                g[nxt], came[nxt], heading[nxt] = ng, s, d
                heapq.heappush(q, (ng + h(ii, jj), ng, nxt))
        if vfree[i, j] and not _via_behind(came, s, 8):
            for L2 in allowed:
                if L2 == L or not free[L2, i, j]:
                    continue
                nxt = (L2, i, j)
                ng = gs + via_step + (vpenalty[i, j] if vpenalty is not None else 0.0)
                if ng < g.get(nxt, math.inf) - 1e-9:
                    g[nxt], came[nxt], heading[nxt] = ng, s, 8
                    heapq.heappush(q, (ng + h(i, j), ng, nxt))
    return None


def _via_behind(came: dict, s: tuple[int, int, int], n: int) -> bool:
    """A layer change within the last n cells: two vias that close would crowd their drills."""
    L = s[0]
    for _ in range(n):
        s = came.get(s)
        if s is None:
            return False
        if s[0] != L:
            return True
    return False


@dataclasses.dataclass
class Route:
    net: str
    width: float
    points: list[tuple[float, float]]
    layers: list[int]          # the layer of each segment
    vias: list[tuple[float, float]] = dataclasses.field(default_factory=list)  # every via, a tap at an end too


def _terminal_cells(m: Map, board: Board, nodes: list[int], pad_of: dict[int, Pad], width: float,
                    allowed: list[int], free: np.ndarray | None = None
                    ) -> tuple[list[tuple[int, int, int]], dict[tuple[int, int, int], Pad]]:
    """Cells a route may start or end on for a piece of a net: outside its pads where a trace enters them square
    (remembering the pad), on its traces, at its vias."""
    cells: list[tuple[int, int, int]] = []
    pad_at: dict[tuple[int, int, int], Pad] = {}
    for node in nodes:
        if node in pad_of:
            p = pad_of[node]
            for layer in (m.layers if p.layers is None else sorted(p.layers)):
                if layer not in allowed:
                    continue
                if p.via:
                    i, j = m.ij(*p.at)
                    if 0 <= i < m.ny and 0 <= j < m.nx:
                        cells.append((m.li[layer], i, j))
                    continue
                for e, _d in entries(p, width):
                    i, j = m.ij(*e)
                    if 0 <= i < m.ny and 0 <= j < m.nx and (free is None or free[m.li[layer], i, j]):
                        c = (m.li[layer], i, j)
                        cells.append(c)
                        pad_at[c] = p
        else:
            seg = board.segments[node - len(board.pads)]
            if seg.layer not in allowed:
                continue
            steps = max(1, int(math.dist(seg.a, seg.b) / m.res))
            for k in range(steps + 1):
                t = k / steps
                i, j = m.ij(seg.a[0] + t * (seg.b[0] - seg.a[0]), seg.a[1] + t * (seg.b[1] - seg.a[1]))
                if 0 <= i < m.ny and 0 <= j < m.nx:
                    cells.append((m.li[seg.layer], i, j))
    return cells, pad_at


def _pour_goal(m: Map, filled: Board, net: str, tree: list, goal: np.ndarray, free: np.ndarray) -> None:
    """Cells of the poured islands of the net that the tree's copper reaches: a piece may end there, on a via."""
    for pour in filled.pours:
        if pour.net != net or pour.fill is None or pour.layer not in m.li:
            continue
        L = m.li[pour.layer]
        mine = set()
        for item in tree:
            layers = getattr(item, "layers", None)
            if hasattr(item, "layer") and item.layer != pour.layer:
                continue
            if layers is not None and pour.layer not in layers:
                continue
            mine |= pour.fill.islands_of(item.shape, 0.001)
        f = pour.fill
        for row, spans in f.rows.items():
            y = f.top - row * f.pitch
            i = int(round((y - m.y0) / m.res))
            if not 0 <= i < m.ny:
                continue
            for x0, x1, island in spans:
                if island not in mine:
                    continue
                j0, j1 = max(0, int(math.ceil((x0 - m.x0) / m.res))), min(m.nx - 1, int((x1 - m.x0) / m.res))
                goal[L, i, j0:j1 + 1] |= free[L, i, j0:j1 + 1]


def _assemble(m: Map, cells: list[tuple[int, int, int]], pad_at: dict) -> tuple[list, list[int], list]:
    """Grid cells to points and the layer of each segment (a via where it changes), with the centres of the pads
    the route leaves and reaches at its ends."""
    pts = [m.xy(*cells[0][1:])]
    lays: list[int] = []
    vias: list[tuple[float, float]] = []
    for (l0, i0, j0), (l1, i1, j1) in zip(cells, cells[1:]):
        if (i0, j0) != (i1, j1):
            pts.append(m.xy(i1, j1))
            lays.append(m.layers[l1])
        elif l0 != l1:
            vias.append(m.xy(i1, j1))
    # one point per bend, not per cell: the cleanup works over the points it is given
    keep_pts, keep_lays = [pts[0]], []
    via_set = {v for v in vias}
    for k in range(1, len(pts)):
        if k < len(pts) - 1 and lays[k - 1] == lays[k] and pts[k] not in via_set:
            d0 = (pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1])
            d1 = (pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
            if abs(d0[0] * d1[1] - d0[1] * d1[0]) < 1e-9 and d0[0] * d1[0] + d0[1] * d1[1] > 0:
                continue                   # straight on: this cell is no bend
        keep_pts.append(pts[k])
        keep_lays.append(lays[k - 1])
    pts, lays = keep_pts, keep_lays
    first, last = pad_at.get(cells[0]), pad_at.get(cells[-1])
    if first is not None:
        pts.insert(0, first.at)
        lays.insert(0, m.layers[cells[0][0]])
    if last is not None:
        pts.append(last.at)
        lays.append(m.layers[cells[-1][0]])
    return pts, lays, vias


def _clean(space: FabSpace, route: Route, pads: list[Pad]) -> Route:
    """Each one-layer stretch of the route laid again by cleanup.clean_run."""
    out_pts: list[tuple[float, float]] = [route.points[0]]
    out_lay: list[int] = []
    k = 0
    n = len(route.layers)
    while k < n:
        z = k
        while z + 1 < n and route.layers[z + 1] == route.layers[k]:
            z += 1
        stretch = route.points[k:z + 2]
        run = Run(route.net, route.layers[k], route.width, stretch, -1, k == 0, z == n - 1)
        new = clean_run(space, run, pads) if len(stretch) > 2 or k == 0 or z == n - 1 else None
        new = new or stretch
        out_pts[-1] = new[0]
        out_pts += new[1:]
        out_lay += [route.layers[k]] * (len(new) - 1)
        k = z + 1
    return Route(route.net, route.width, out_pts, out_lay, route.vias)


def route(board: Board, nets: list[str], box: tuple[float, float, float, float], *, rules: Path | None = None,
          policy: Policy | None = None, policies: dict[str, Policy] | None = None, rounds: int = 60,
          present: float = 30.0, history: float = 15.0, budget: int = 400_000,
          log: Any = None, max_tries: int = 8, guard: PairGuard | None = None) -> tuple[list[Route], list[str]]:
    """Routes joining the pieces of these nets inside the box, and the nets left in pieces."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    spec = spec if isinstance(spec, dict) else {}
    base = policy or Policy()
    routed: dict[str, list[Route]] = defaultdict(list)
    hist = None
    tries: Counter[str] = Counter()

    def span(net: str) -> float:
        """How far the net's pads in the window lie apart: the long ones go first, while there is room."""
        at = [p.at for p in board.pads if p.net == net and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]]
        return (max(x for x, _ in at) - min(x for x, _ in at) + max(y for _, y in at) - min(y for _, y in at)) if at else 0.0

    queue = deque(sorted(nets, key=span, reverse=True))
    from .board_gates import _thermal_pads
    thermal = [p for _name, p in _thermal_pads(board, data)]
    it = 0
    hard: Map | None = None
    guards: dict[tuple[float, float], tuple[np.ndarray, np.ndarray]] = {}
    while it < rounds:
        if not queue:
            # routes laid later cut the pours earlier nets joined through: poured again, a net that fell apart
            # goes back in the queue
            queue.extend(n for n in _in_pieces(board, routed, nets, box, base, policies, spec) if tries[n] < max_tries)
            if not queue:
                break
            if log is not None:
                log(f"pours cut: {list(queue)} back in")
        net = queue.popleft()
        it += 1
        pol = (policies or {}).get(net, base)
        # the board with every route of this run but this net's: the map it routes on
        others = [r for n2, rs in routed.items() if n2 != net for r in rs]
        current = apply(board, [_edit(r, pol) for r in others]) if others else board
        m = Map(current, box, spec)
        if hist is None:
            hist = np.zeros((len(m.layers), m.ny, m.nx), np.float32)
        if hard is None:               # the board before this run: it never changes
            hard = Map(board, box, spec)
        filled = refill(current, {net})   # only this net's pours: its pieces and plane goals need no other
        layout = Layout(filled)
        pieces = _pieces(layout, True)
        nodes_of: dict[int, list[int]] = defaultdict(list)
        pad_of = {}
        for node, piece in enumerate(pieces[:len(current.pads)]):
            p = current.pads[node]
            if p.net == net and (p.drilled or not p.via):     # a via mark the CAD does not drill is no copper
                nodes_of[piece].append(node)
                pad_of[node] = p
        for k, s in enumerate(current.segments):
            if s.net == net:
                nodes_of[pieces[len(current.pads) + k]].append(len(current.pads) + k)
        allowed = [m.li[x] for x in (pol.layers or m.layers) if x in m.li]
        names_all = [m.layers[L] for L in allowed]
        # a piece with no copper in the window is not this run's to join; the largest of the others is the tree
        groups = [g for g in nodes_of.values() if _terminal_cells(m, current, g, pad_of, pol.width, names_all)[0]]
        groups.sort(key=len, reverse=True)
        if len(groups) < 2:
            continue
        need = pol.width / 2 + m.space + MARGIN
        fd = m.foreign(net)
        free = fd >= need
        if guard is not None:          # widths ride on the guard: the cell is a trace's centre; the pairs never move
            key = (pol.width, pol.via_pad)
            if key not in guards:
                hard.guard(board, PairGuard(guard.edge + pol.width / 2, guard.under + pol.width / 2,
                                            guard.via + pol.via_pad / 2, guard.relax), hard.space)
                guards[key] = (hard.blocked.copy(), hard.vblock.copy())
            m.blocked, m.vblock = guards[key]
            free &= ~m.blocked
        mask = np.zeros_like(free)
        for L in allowed:
            mask[L] = True
        free &= mask
        vneed = pol.via_pad / 2 + m.space + MARGIN
        vfree = np.all(fd[allowed] >= vneed, axis=0) & (m.holes >= pol.via_drill / 2 + m.hole_hole + MARGIN) \
            & (m.pads >= pol.via_pad / 2 + 0.1 + MARGIN)
        if guard is not None:
            vfree &= ~m.vblock
        if thermal:                    # under a thermal pad every layer is its net's (PCB-THERMAL)
            for t in thermal:
                if t.net != net:
                    i0, i1, j0, j1 = m._window(t.shape.box, pol.width / 2 + m.space + 0.05)
                    if i0 <= i1 and j0 <= j1:
                        d = m._dist(t.shape, i0, i1, j0, j1)
                        under = d < pol.width / 2 + m.space
                        free[:, i0:i1 + 1, j0:j1 + 1] &= ~under
                        vfree[i0:i1 + 1, j0:j1 + 1] &= ~(d < pol.via_pad / 2 + m.space)
        def _free_for(w: float, negotiate: bool) -> np.ndarray:
            """Cells free for a narrower trace of the net (the via rules stay those of the net's via)."""
            n_w = w / 2 + m.space + MARGIN
            fw = (fd >= n_w) & mask
            if guard is not None:
                fw &= ~m.blocked
            if negotiate:
                fw |= (fd < n_w) & (hard.foreign(net) >= n_w) & mask
            return fw

        def attempt(negotiate: bool) -> tuple[bool, list[Route]]:
            """Join the pieces: around this run's other routes, or (negotiate) across them at a price."""
            f, vf = free.copy(), vfree.copy()
            # cells nets fought over cost every net more, so they spread out (PathFinder's history)
            penalty = hist if hist.any() else None
            vpenalty = None
            occ = None
            if negotiate:        # crossing this run's routes costs, more as the run goes on
                hfd = hard.foreign(net)
                occ = (fd < need) & (hfd >= need) & mask
                pen = present * (1.0 + it / 10.0)
                penalty = (hist + occ * pen).astype(np.float32)
                f |= occ
                vocc = np.any(fd[allowed] < vneed, axis=0) & np.all(hfd[allowed] >= vneed, axis=0)
                vpenalty = vocc * pen
                vf |= vocc & (m.pads >= pol.via_pad / 2 + 0.1 + MARGIN)
            names = [m.layers[L] for L in allowed]
            tree, tree_pads = _terminal_cells(m, current, groups[0], pad_of, pol.width, names, f)
            goal = np.zeros_like(f)
            for c in tree:
                goal[c] = True
            _pour_goal(m, filled, net, [current.pads[n] if n < len(current.pads)
                                        else current.segments[n - len(current.pads)] for n in groups[0]], goal, f)
            space = FabSpace(current, spec, box)
            done: list[Route] = []
            for g in groups[1:]:
                cells = None
                # a wide net narrows where it must: into the pins of a fine-pitch connector or part
                for w in sorted({pol.width, min(pol.width, 0.2), min(pol.width, base.width)}, reverse=True):
                    fw = f if w == pol.width else _free_for(w, negotiate)
                    start, start_pads = _terminal_cells(m, current, g, pad_of, w, names, fw)
                    if not start:
                        continue
                    gw = goal
                    if w != pol.width:     # the tree's pads may only take the narrower trace too
                        more, more_pads = _terminal_cells(m, current, groups[0], pad_of, w, names, fw)
                        gw = goal.copy()
                        for c in more:
                            gw[c] = True
                        tree_pads.update(more_pads)
                    cells = astar(m, fw, vf, start, gw, pol, allowed, penalty, vpenalty,
                                  budget * 5 if negotiate else budget)
                    if cells is not None:
                        break
                if cells is None:      # no way in, or none through: a failure, not a skip
                    return False, done
                pts, lays, vias = _assemble(m, cells, {**start_pads, **tree_pads})
                r = _clean(space, Route(net, w, pts, lays, vias), pads_of_net)
                done.append(r)
                m.add_route(net, r.points, r.layers, w, pol.via_pad, pol.via_drill, r.vias)  # its drills
                for (a, b), layer in zip(zip(r.points, r.points[1:]), r.layers):
                    space.add(layer, Shape((a, b), w / 2), net, "trace")
                for c in cells:
                    goal[c] = True
                    if occ is not None and occ[c]:     # a cell taken from another net: fought over
                        hist[c] += history
            return True, done

        pads_of_net = [p for p in current.pads if p.net == net]
        ok, new_routes = attempt(False)
        if not ok and others:
            ok, new_routes = attempt(True)
        tries[net] += 1
        routed[net] = new_routes if ok else routed.get(net, [])
        if log is not None:
            log(f"{it:4d} {net:16s} {'ok' if ok else 'FAIL'} {len(new_routes)} route(s), queue {len(queue)}")
        if not ok:
            if tries[net] < max_tries:
                queue.append(net)
            continue
        # the routes this one crosses go back in the queue
        for n2 in list(routed):
            if n2 == net:
                continue
            if any(_crosses(r, r2, pol.via_pad / 2, m.space) for r in new_routes for r2 in routed[n2]):
                routed[n2] = []
                if tries[n2] < max_tries:
                    queue.append(n2)
    left = sorted(set(queue) | set(_in_pieces(board, routed, nets, box, base, policies, spec)))
    return [r for rs in routed.values() for r in rs], left


def fanout(board: Board, box: tuple[float, float, float, float], nets: list[str], *, rules: Path | None = None,
           policy: Policy | None = None, policies: dict[str, Policy] | None = None,
           guard: PairGuard | None = None, reach: float = 2.0) -> list[Route]:
    """Ground and supply pads into their planes before any signal is routed: for every SMD pad of these nets in the
    window, a via as close as it fits on the line the pad is entered by, inside the net's poured copper on an
    inner layer (another outer layer when it has none), and a straight stub to it. The via keeps the fab's gaps on every
    layer, the solder mask web to every pad and the guard round differential pairs; the stub keeps the gaps on its
    layer. Pads with no such place are left to the router."""
    from .board_gates import _pair_nets
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    space = FabSpace(board, spec if isinstance(spec, dict) else {})
    filled = refill(board)
    pours: dict[str, list] = defaultdict(list)
    for pour in filled.pours:
        if pour.net in nets and pour.fill is not None and pour.poured:
            pours[pour.net].append(pour)
    soldered = [p.shape for p in board.pads if not p.via and p.paste]
    pairs = _pair_nets(board)
    pair_copper = [s.shape for s in board.segments if s.net in pairs] + \
        [p.shape for p in board.pads if p.via and p.drilled and p.net in pairs]
    web = 0.1
    inside = lambda q: box[0] <= q[0] <= box[2] and box[1] <= q[1] <= box[3]  # noqa: E731
    routes: list[Route] = []
    placed: list[tuple[float, float]] = []
    for pad in board.pads:
        if pad.via or pad.net not in nets or pad.layers is None or not inside(pad.at) or not pours[pad.net]:
            continue
        layer = next(iter(pad.layers))
        # every pad gets its own way into a plane: the pour of its own layer that reaches it now is cut by the
        # signals routed after (a run left ground in 35 pieces); an inner plane first, the far outer layer else
        stack = list(board.layers)
        inner = set(stack[1:-1])
        planes = [po for po in pours[pad.net] if po.layer != layer and po.layer in inner] or \
            [po for po in pours[pad.net] if po.layer != layer]
        pol = (policies or {}).get(pad.net, policy or Policy())
        w, r = pol.width, pol.via_pad / 2
        best = None
        for e, d in entries(pad, w):
            ux, uy = e[0] - pad.at[0], e[1] - pad.at[1]
            n = math.hypot(ux, uy)
            ux, uy = ux / n, uy / n
            t = n + r + web
            while t <= n + reach and best is None:
                v = (round(pad.at[0] + ux * t, 4), round(pad.at[1] + uy * t, 4))
                t += 0.025
                if not any(po.fill.island_at(v) is not None for po in planes):
                    continue
                via = Shape((v,), r)
                if any(distance(via, sp) < web for sp in soldered if abs(sp.box[0] - v[0]) < 2 and abs(sp.box[1] - v[1]) < 2):
                    continue
                if guard is not None and any(distance(via, c) < guard.via for c in pair_copper
                                             if abs(c.box[0] - v[0]) < 3 and abs(c.box[1] - v[1]) < 3):
                    continue
                if any(math.dist(v, q) < 2 * r + space.space for q in placed):
                    continue
                if not all(space.segment_ok(via, L, pad.net) for L in board.layers):
                    continue
                if any(math.dist(h[0], v) - h[1] - pol.via_drill / 2 < 0.2 for h in space.holes
                       if abs(h[0][0] - v[0]) < 1 and abs(h[0][1] - v[1]) < 1):
                    continue           # hole to hole: every hole, its own net's too
                stub = Shape((pad.at, v), w / 2)
                if not space.segment_ok(stub, layer, pad.net):
                    continue
                best = v
        if best is None:
            continue
        placed.append(best)
        space.add(layer, Shape((pad.at, best), w / 2), pad.net, "trace")
        for L in board.layers:
            space.add(L, Shape((best,), r), pad.net, "via")
        routes.append(Route(pad.net, w, [pad.at, best], [layer], vias=[best]))
    return routes


def rip(board: Board, box: tuple[float, float, float, float], *, frozen: Board | None = None,
        keep: set[str] = frozenset(), escapes: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Remove edits for the routing wholly inside the box: every run but those of differential pairs, of the nets
    kept and of the frozen board, and the vias only those runs reached. `escapes`: parts whose runs out of their
    pads stay (a fine-pitch connector's way out between its pairs, solved once)."""
    from .board_gates import _pair_nets
    from .cleanup import _segment_keys, runs
    inside = lambda p: box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]  # noqa: E731
    frozen_segs = _segment_keys(frozen) if frozen is not None else set()
    frozen_vias = {(round(p.at[0], 3), round(p.at[1], 3)) for p in frozen.pads if p.via} if frozen else set()
    skip = _pair_nets(board) | set(keep)
    found, _stop = runs(board)
    held = [p for p in board.pads if p.owner in escapes and not p.via]
    edits, gone = [], set()
    for r in found:
        if r.net in skip or not all(inside(p) for p in r.points):
            continue
        if held and any(p.net == r.net and distance(Shape((e,)), p.shape) <= 1e-3
                        for p in held for e in (r.points[0], r.points[-1])):
            continue
        keys = [(r.layer, *sorted((_key(a), _key(b)))) for a, b in zip(r.points, r.points[1:])]
        if any(k in frozen_segs for k in keys):
            continue
        gone |= set(keys)
        edits.append({"op": "remove", "net": r.net, "layer": board.layer_name(r.layer),
                      "points": [list(p) for p in r.points]})
    # a zero-length segment (a layer change some CADs draw as one) holds no via: it goes with the via
    left = [s for s in board.segments if (s.layer, *sorted((_key(s.a), _key(s.b)))) not in gone
            and math.dist(s.a, s.b) > 1e-6]
    vias: dict[str, list] = defaultdict(list)
    for p in board.pads:
        if not (p.via and p.net and p.net not in skip and inside(p.at)) \
                or (round(p.at[0], 3), round(p.at[1], 3)) in frozen_vias:
            continue
        if not any(s.net == p.net and distance(Shape((s.a, s.b)), p.shape) <= 0.0 for s in left):
            vias[p.net].append(list(p.at))
            for s in board.segments:
                if s.net == p.net and math.dist(s.a, s.b) <= 1e-6 and math.dist(s.a, p.at) < 1e-3:
                    edits.append({"op": "remove", "net": s.net, "layer": board.layer_name(s.layer),
                                  "points": [list(s.a), list(s.b)]})
    # a few vias an edit: a CAD may cap how much one write changes (DipTrace MCP: 500 objects; 60 vias were 555)
    edits += [{"op": "remove", "net": net, "vias": spots[k:k + 8]} for net, spots in vias.items()
              for k in range(0, len(spots), 8)]
    return edits


def _in_pieces(board: Board, routed: dict[str, list[Route]], nets: list[str], box: tuple[float, float, float, float],
               base: Policy, policies: dict[str, Policy] | None, spec: dict[str, Any]) -> list[str]:
    """Nets that are still in pieces inside the window with every route of the run laid and the pours poured."""
    pols = policies or {}
    current = apply(board, [_edit(r, pols.get(r.net, base)) for rs in routed.values() for r in rs])
    m = Map(current, box, spec)
    pieces = _pieces(Layout(refill(current, set(nets))), True)
    found = []
    for net in nets:
        nodes_of: dict[int, list[int]] = defaultdict(list)
        pad_of = {}
        for node, p in enumerate(current.pads):
            if p.net == net and (p.drilled or not p.via):
                nodes_of[pieces[node]].append(node)
                pad_of[node] = p
        for k, s in enumerate(current.segments):
            if s.net == net:
                nodes_of[pieces[len(current.pads) + k]].append(len(current.pads) + k)
        width = pols.get(net, base).width
        inside = [g for g in nodes_of.values() if _terminal_cells(m, current, g, pad_of, width, m.layers)[0]]
        if len(inside) > 1:
            found.append(net)
    return found


def _crosses(a: Route, b: Route, via_r: float, space: float) -> bool:
    """Copper of the two routes closer than the gap: their segments on a layer, and their vias on every layer."""
    def copper(r: Route) -> list[tuple[Shape, int | None]]:
        return [(Shape((p, q), r.width / 2), layer) for (p, q), layer in zip(zip(r.points, r.points[1:]), r.layers)] \
            + [(Shape((v,), via_r), None) for v in r.vias]
    theirs = copper(b)
    for sa, la in copper(a):
        for sb, lb in theirs:
            if (la is None or lb is None or la == lb) and distance(sa, sb) < space:
                return True
    return False


def _edit(r: Route, pol: Policy, board: Board | None = None) -> dict[str, Any]:
    """The route as an edit; layers by name when the board is given (for a CAD), by number for the model."""
    # no segment a CAD rounds to nothing (its files keep 0.1 um): such a point joins the one before it, keeping the
    # later place (a pad's centre); the vias are listed, so a repeated point at a layer change goes too
    pts, lays = [r.points[0]], []
    for p, layer in zip(r.points[1:], r.layers):
        if math.dist(p, pts[-1]) < 1e-3:
            pts[-1] = p
            continue
        pts.append(p)
        lays.append(layer)
    layers = [board.layer_name(x) for x in lays] if board is not None else lays
    return {"op": "add", "net": r.net, "width": r.width, "via": {"pad": pol.via_pad, "drill": pol.via_drill},
            "points": [list(p) for p in pts], "layers": layers, "vias": [list(p) for p in r.vias]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb.router", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--box", required=True, help="x0,y0,x1,y1: the routing window")
    parser.add_argument("--nets", help="comma-separated nets to route; default every net in pieces in the window")
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--width", type=float, default=0.127)
    args = parser.parse_args(argv)
    board = read_board(args.board)
    box = tuple(map(float, args.box.split(",")))
    nets = args.nets.split(",") if args.nets else sorted({f.objects[0] for g in run_board_gates(board, refill=True)
                                                          if g.id == "PCB-UNROUTED" for f in g.findings
                                                          if f.objects})
    routes, left = route(board, nets, box, rules=args.rules, policy=Policy(width=args.width))  # type: ignore[arg-type]
    pol = Policy(width=args.width)
    edits = [_edit(r, pol, board) for r in routes]
    args.out.write_text(json.dumps({"schema": SCHEMA, "board": str(args.board), "edits": edits}, indent=1))
    after = apply(board, edits)
    before_c = _counts(run_board_gates(board, rules=args.rules, refill=True))
    after_c = _counts(run_board_gates(after, rules=args.rules, refill=True))
    print(f"{len(routes)} routes for {len(nets)} nets; left in pieces: {left} -> {args.out}")
    for gate in WORKMANSHIP:
        if gate in before_c:
            print(f"  {gate:15s} {before_c[gate][0]:6s} {before_c[gate][1]:4d} -> {after_c[gate][0]:6s} {after_c[gate][1]:4d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
