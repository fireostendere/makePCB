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
import math
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

import numpy as np

from .board_gates import JLCPCB_LIMITS, Layout, _fab_value, _pieces, _rules_data
from .board_reader import Board, Pad, read_board
from .pour_fill import refill
from .cleanup import FabSpace, Run, _key, apply, clean_run, drc_space, entries
from .iteration import Box, Plan, Snapshot, emit, output_options, parse_box
from .geom import Point, Shape, distance

DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]  # (dj, di)
KEEP_OFF = 0.8       # mm round the entries of a pad the fan-out found no place for: no other pad's via goes there
MARGIN = 0.005       # over every limit on the grid: a straight move between two cell centres comes at most
                     # 0.002 mm closer to a corner than either end (0.05 mm grid); the cleanup checks exact


@dataclasses.dataclass
class Policy:
    width: float = 0.127
    via_pad: float = 0.45          # JLCPCB's standard price: drill 0.2 mm under a pad of 0.45 mm or more
    via_drill: float = 0.2
    via_cost: float = 4.0          # mm a via is worth: a net changes layer only where it must
    turn_cost: float = 0.5         # mm each 45 degrees of a bend is worth: a route bends only for a reason
    layer_dir: dict[int, str] = dataclasses.field(default_factory=dict)      # layer -> 'h' or 'v', its preferred direction
    off_dir: float = 0.6           # a mm across the layer's direction costs this much more (a diagonal half of it)
    layer_cost: dict[int, float] = dataclasses.field(default_factory=dict)   # layer -> cost per mm (default 1)
    halo: float = 0.0              # mm beyond the fab's gap inside which a mm along other nets' copper costs more:
    halo_cost: float = 1.0         # up to this much more at the gap itself; routes leave the pins of others a way out
    lane: float = 0.0              # mm straight out of every pin of a part of 4 pads or more kept for that pin's own
    lane_cost: float = 4.0         # net: no other net's via there, and a mm of another net's trace costs this much more
    layers: tuple[int, ...] | None = None                                    # None: every copper layer
    min_width: float = 0.0         # a wide net narrows into fine-pitch pins, but never below this (a supply trunk)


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
            obstacle = p.routing_envelope or p.shape
            grown = Shape(obstacle.points, obstacle.radius + (0.0 if p.via else pad_grow), obstacle.filled)
            for L in (everywhere if p.layers is None else [self.li[x] for x in p.layers if x in self.li]):
                self._add(grown, k, L)
            if p.hole > 0:
                kind = "via" if p.via else "pth"
                for L in everywhere:
                    self._add(Shape((p.at,), p.hole / 2 + max(0.0, grow[kind])), k, L)
                self._field(self.holes, Shape((p.at,), p.hole / 2))
            if not p.via:
                self._field(self.pads, obstacle)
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
        """Cells closed to every net but the pairs' own (see PairGuard). `vblocks`: the via cells by the nets a
        via of which is let in there (it cuts no gap in the pair's reference plane: the plane is its own net's)."""
        self.blocked = np.zeros((len(self.layers), self.ny, self.nx), bool)
        self.vblock = np.zeros((self.ny, self.nx), bool)
        self.vblocks: dict[frozenset[str], np.ndarray] = {}
        stack = self.layers
        relaxed = lambda pts: any(all(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in pts)  # noqa: E731
                                  for b in guard.relax)
        for shape, layer, own in pair_copper(board):
            if relaxed(shape.points) or (layer is not None and layer not in self.li):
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
            if own not in self.vblocks:
                self.vblocks[own] = np.zeros((self.ny, self.nx), bool)
            self.vblocks[own][i0:i1 + 1, j0:j1 + 1] |= d < guard.via

    def vblock_for(self, net: str) -> np.ndarray:
        """Via cells closed to this net by the pairs' guard."""
        out = np.zeros((self.ny, self.nx), bool)
        for own, mask in self.vblocks.items():
            if net not in own:
                out |= mask
        return out

    def foreign(self, net: str) -> np.ndarray:
        k = self.ids.get(net, -999999)
        return np.where(self.n1 == k, self.d2, self.d1)


def pair_copper(board: Board) -> list[tuple[Shape, int | None, frozenset[str]]]:
    """Differential pair copper the router guards: (shape, layer or None for a via, the nets whose via may stand
    by it at the fab's gap alone). A via cuts a gap in every plane of another net; next to a pair's trace on an
    outer layer that gap would open its reference plane (PCB-REFPLANE), unless the plane there is the via's own
    net: a ground via beside a pair over the ground plane cuts nothing."""
    from .board_gates import _pair_nets
    from .geom import point_in_polygon, polygon_area
    pairs = _pair_nets(board)
    stack = list(board.layers)

    def plane_net(layer: int, pts: tuple[Point, ...]) -> str | None:
        over = [po for po in board.pours if po.layer == layer and po.poured and po.net
                and all(point_in_polygon(q, po.outline) for q in pts)]
        return min(over, key=lambda po: (po.priority, abs(polygon_area(po.outline)))).net if over else None

    out: list[tuple[Shape, int | None, frozenset[str]]] = []
    for sg in board.segments:
        if sg.net not in pairs:
            continue
        own: frozenset[str] = frozenset()
        if len(stack) > 2 and sg.layer in (stack[0], stack[-1]):
            net = plane_net(stack[1] if sg.layer == stack[0] else stack[-2], (sg.a, sg.b))
            own = frozenset({net}) if net else own
        out.append((sg.shape, sg.layer, own))
    out += [(p.shape, None, frozenset()) for p in board.pads if p.via and p.drilled and p.net in pairs]
    return out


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
    # the length of each move on each layer: longer across the layer's preferred direction
    move = np.array([[(1.41421356 if dj and di else 1.0) * cost_of[k] * (
        1.0 + policy.off_dir * (0.0 if policy.layer_dir.get(L) not in ("h", "v") else
                                0.5 if dj and di else
                                float((di != 0) == (policy.layer_dir[L] == "h"))))
        for dj, di in DIRS] for k, L in enumerate(m.layers)])
    turn_step = policy.turn_cost / m.res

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
            step = move[L, d] + turn_step * t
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
                j0, j1 = max(0, int(math.ceil((x0 - m.x0) / m.res))), min(m.nx - 1, int(math.floor((x1 - m.x0) / m.res)))
                if j1 >= j0:           # a span wholly left of the window gives a negative end: no slice from the row's end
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
          log: Any = None, max_tries: int = 8, guard: PairGuard | None = None,
          patience: int = 120, short_first: bool = False) -> tuple[list[Route], list[str]]:
    """Routes joining the pieces of these nets inside the box, and the nets left in pieces. Nets that cannot all
    fit take each other up in turn; after `patience` rounds without fewer nets waiting, the state with the fewest
    is returned."""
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

    queue = deque(sorted(nets, key=span, reverse=not short_first))
    from .board_gates import _thermal_pads
    thermal = [p for _name, p in _thermal_pads(board, data)]
    it = 0
    best: tuple[int, int, dict[str, list[Route]]] = (len(queue) + 1, 0, {})   # nets waiting, round, routes
    hard: Map | None = None
    guards: dict[tuple[float, float], tuple[np.ndarray, np.ndarray]] = {}
    # the way out of each pin: pins of a fine-pitch row are fanned out together, no via of one in front of the next
    lanes: list[tuple[str, int, tuple[int, int, int, int], np.ndarray]] = []
    if base.lane > 0:
        m0 = Map(board, box, spec)
        owners: dict[str, list[Pad]] = defaultdict(list)
        for p in board.pads:
            if not p.via and p.owner:
                owners[p.owner].append(p)
        for ps in owners.values():
            if len(ps) < 4:
                continue
            cx, cy = sum(p.at[0] for p in ps) / len(ps), sum(p.at[1] for p in ps) / len(ps)
            for p in ps:
                if not p.net or p.layers is None or len(p.layers) != 1 or not (
                        box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]):
                    continue
                bx0, by0, bx1, by1 = p.shape.box
                w, h = bx1 - bx0, by1 - by0
                dx, dy = p.at[0] - cx, p.at[1] - cy
                if abs(w - h) < 0.05:          # a square pad: out is away from the part's middle
                    along_x = abs(dx) >= abs(dy)
                else:                          # a pin: out is along its length
                    along_x = w > h
                ux, uy = ((1.0 if dx >= 0 else -1.0), 0.0) if along_x else (0.0, (1.0 if dy >= 0 else -1.0))
                half, side = (w / 2, h / 2) if along_x else (h / 2, w / 2)
                a0 = (p.at[0] + ux * half, p.at[1] + uy * half)
                a1 = (a0[0] + ux * base.lane, a0[1] + uy * base.lane)
                shape = Shape((a0, a1), min(side, 0.15))
                L = next(iter(p.layers))
                if L not in m0.li:
                    continue
                win = m0._window(shape.box, 0.6)
                if win[0] <= win[1] and win[2] <= win[3]:
                    lanes.append((p.net, m0.li[L], win, m0._dist(shape, *win)))
    while it < rounds:
        if not queue:
            # routes laid later cut the pours earlier nets joined through: poured again, a net that fell apart
            # goes back in the queue
            left = _in_pieces(board, routed, nets, box, base, policies, spec)
            queue.extend(n for n in left if tries[n] < max_tries)
            if not queue:  # nothing changed since the refill above
                return [r for rs in routed.values() for r in rs], sorted(set(left))
            if log is not None:
                log(f"pours cut: {list(queue)} back in")
        if len(queue) < best[0]:
            best = (len(queue), it, {n: list(rs) for n, rs in routed.items()})
        elif it - best[1] > patience:
            # the nets go on taking each other up: the state with the fewest waiting is the result
            routed = defaultdict(list, best[2])
            if log is not None:
                log(f"no better than {best[0]} net(s) waiting since round {best[1]}: that state is kept")
            break
        net = queue.popleft()
        it += 1
        pol = (policies or {}).get(net, base)
        # the board with every route of this run but this net's: the map it routes on
        others = [r for n2, rs in routed.items() if n2 != net for r in rs]
        current = apply(board, [_edit(r, (policies or {}).get(r.net, base)) for r in others]) if others else board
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
        allowed = [m.li[x] for x in (pol.layers or m.layers) if x in m.li and x not in board.plane_layers]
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
                guards[key] = (hard.blocked.copy(), dict(hard.vblocks))
            m.blocked, m.vblocks = guards[key]
            m.vblock = m.vblock_for(net)
            free &= ~m.blocked
        mask = np.zeros_like(free)
        for L in allowed:
            mask[L] = True
        free &= mask
        vneed = pol.via_pad / 2 + m.space + MARGIN
        # a via is drilled through: it must clear the copper of every layer, not only the layers this net may use
        vfree = np.all(fd >= vneed, axis=0) & (m.holes >= pol.via_drill / 2 + m.hole_hole + MARGIN) \
            & (m.pads >= pol.via_pad / 2 + 0.1 + MARGIN)
        if guard is not None:
            vfree &= ~m.vblock
        lane_pen = None
        if lanes:
            lane_pen = np.zeros(free.shape, np.float32)
            for n2, L2, (i0, i1, j0, j1), d in lanes:
                if n2 != net:
                    vfree[i0:i1 + 1, j0:j1 + 1] &= ~(d < pol.via_pad / 2 + m.space)
                    np.maximum(lane_pen[L2, i0:i1 + 1, j0:j1 + 1], base.lane_cost * (d < pol.width / 2 + m.space),
                               out=lane_pen[L2, i0:i1 + 1, j0:j1 + 1])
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
            near = None
            if pol.halo > 0:
                near = (pol.halo_cost * np.clip((need + pol.halo - fd) / pol.halo, 0.0, 1.0)).astype(np.float32)
            if lane_pen is not None:
                near = lane_pen if near is None else near + lane_pen
            penalty = (hist + near if near is not None else hist) if near is not None or hist.any() else None
            vpenalty = None
            occ = None
            if negotiate:        # crossing this run's routes costs, more as the run goes on
                hfd = hard.foreign(net)
                occ = (fd < need) & (hfd >= need) & mask
                pen = present * (1.0 + it / 10.0)
                penalty = (hist + occ * pen + (near if near is not None else 0.0)).astype(np.float32)
                f |= occ
                vocc = np.any(fd < vneed, axis=0) & np.all(hfd >= vneed, axis=0)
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
                for w in sorted({x for x in (pol.width, min(pol.width, 0.2), min(pol.width, base.width))
                                 if x >= pol.min_width}, reverse=True):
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
                    ends = [pad_of[n] for n in g if n in pad_of]
                    stuck.append(("no free entry at " if not start else "no way from ") + (", ".join(
                        f"{p.owner}.{p.number} ({p.at[0]:.2f}, {p.at[1]:.2f})" for p in ends[:3]) or "a trace"))
                    return False, done
                pts, lays, vias = _assemble(m, cells, {**start_pads, **tree_pads})
                r = _clean(space, Route(net, w, pts, lays, vias), pads_of_net)
                done.append(r)
                m.add_route(net, r.points, r.layers, w, pol.via_pad, pol.via_drill, r.vias)  # its drills
                for (a, b), layer in zip(zip(r.points, r.points[1:]), r.layers):
                    space.add(layer, Shape((a, b), w / 2), net, "trace")
                # the tree grows by the route as the cleanup laid it: its grid cells may lie 1 mm from that copper
                for (pa, pb), layer in zip(zip(r.points, r.points[1:]), r.layers):
                    steps = max(1, int(math.dist(pa, pb) / m.res))
                    for k in range(steps + 1):
                        i, j = m.ij(pa[0] + (pb[0] - pa[0]) * k / steps, pa[1] + (pb[1] - pa[1]) * k / steps)
                        if 0 <= i < m.ny and 0 <= j < m.nx:
                            goal[m.li[layer], i, j] = True
                for v in r.vias:
                    i, j = m.ij(*v)
                    if 0 <= i < m.ny and 0 <= j < m.nx:
                        goal[allowed, i, j] = True
                for c in cells:
                    if occ is not None and occ[c]:     # a cell taken from another net: fought over
                        hist[c] += history
            return True, done

        pads_of_net = [p for p in current.pads if p.net == net]
        stuck: list[str] = []
        ok, new_routes = attempt(False)
        if not ok and others:
            ok, new_routes = attempt(True)
        tries[net] += 1
        routed[net] = new_routes if ok else []
        if not ok:
            if log is not None:
                log(f"{it:4d} {net:16s} FAIL: {stuck[-1]}, queue {len(queue)}")
            if tries[net] < max_tries and net not in queue:
                queue.append(net)
            continue
        took: list[str] = []
        # the routes this one crosses go back in the queue
        for n2 in list(routed):
            if n2 == net:
                continue
            hit = next((k for k, r2 in enumerate(routed[n2])
                        if any(_crosses(r, r2, pol.via_pad / 2, m.space) for r in new_routes)), None)
            if hit is not None:
                # the whole net goes back: taking up only the route crossed, or pricing a net by how often it was
                # taken up, both left this board's corner further from done (queue 12 and 22 against 2)
                routed[n2] = []
                took.append(n2)
                if tries[n2] < max_tries and n2 not in queue:
                    queue.append(n2)
        if log is not None:
            log(f"{it:4d} {net:16s} ok {len(new_routes)} route(s)" + (f", across {', '.join(took)}" if took else "")
                + f", queue {len(queue)}")
    left = sorted(set(_in_pieces(board, routed, nets, box, base, policies, spec)))
    return [r for rs in routed.values() for r in rs], left


def fanout(board: Board, box: tuple[float, float, float, float], nets: list[str], *, rules: Path | None = None,
           policy: Policy | None = None, policies: dict[str, Policy] | None = None,
           guard: PairGuard | None = None, reach: float = 2.0) -> list[Route]:
    """Ground and supply pads into their planes before any signal is routed: for every SMD pad of these nets in the
    window with no trace on it yet, a straight stub into a pad of its net on its layer that holds vias (a thermal
    pad), or else a via on a line the pad is entered by, or a short 45 degree leg off it, inside the net's poured
    copper on an inner layer (another outer layer when it has none), and the stub to it. The via keeps the fab's
    gaps on every layer, the solder mask web to every pad and the guard round differential pairs; the stub keeps the
    gaps on its layer. The pad with the fewest places left takes its best one first, and a pad with a choice keeps
    KEEP_OFF from the entries of the pads that have no place at all (the router needs the room there). Pads with no
    place are left to the router."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    space = FabSpace(board, spec if isinstance(spec, dict) else {})
    filled = refill(board)
    pours: dict[str, list] = defaultdict(list)
    for pour in filled.pours:
        if pour.net in nets and pour.fill is not None and pour.poured:
            pours[pour.net].append(pour)
    lands = [p for p in board.pads if not p.via]
    drilled = [p for p in board.pads if p.via and p.drilled]
    guarded = pair_copper(board) if guard is not None else []
    relaxed = lambda pts: guard is not None and any(  # noqa: E731
        all(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in pts) for b in guard.relax)
    guarded = [g for g in guarded if not relaxed(g[0].points)]
    web = 0.1
    inside = lambda q: box[0] <= q[0] <= box[2] and box[1] <= q[1] <= box[3]  # noqa: E731
    stack = list(board.layers)
    inner = set(stack[1:-1])
    # every pad gets its own way into a plane: the pour of its own layer that reaches it now is cut by the
    # signals routed after (a run left ground in 35 pieces); an inner plane first, the far outer layer else
    Place = tuple[tuple[int, float], list[Point], Shape | None, list[Shape]]   # rank, points, via, stub
    places: dict[int, list[Place]] = {}
    none: list[Pad] = []
    for k, pad in enumerate(board.pads):
        if pad.via or pad.net not in nets or pad.layers is None or not inside(pad.at) or not pours[pad.net]:
            continue
        layer = next(iter(pad.layers))
        if layer in board.plane_layers:
            continue
        if any(s.net == pad.net and s.layer == layer and distance(Shape((s.a, s.b)), pad.shape) <= 0.0
               for s in board.segments):
            continue                   # it has a trace: its way out is laid already
        planes = [po for po in pours[pad.net] if po.layer != layer and po.layer in inner] or \
            [po for po in pours[pad.net] if po.layer != layer]
        pol = (policies or {}).get(pad.net, policy or Policy())
        w, r = pol.width, pol.via_pad / 2
        near_lands = [q for q in lands if q is not pad and abs(q.at[0] - pad.at[0]) < reach + 6
                      and abs(q.at[1] - pad.at[1]) < reach + 6]
        found: list[Place] = []

        def via_ok(v: Point) -> bool:
            if not any(po.fill.island_at(v) is not None for po in planes):
                return False
            via = Shape((v,), r)
            if any(distance(via, q.shape) < web for q in near_lands if q.shape.box[0] - 1 < v[0] < q.shape.box[2] + 1
                   and q.shape.box[1] - 1 < v[1] < q.shape.box[3] + 1):
                return False           # the solder mask web to every pad (PCB-VIAINPAD), a thermal pad's too
            if any(pad.net not in own and distance(via, c) < guard.via for c, _l, own in guarded  # type: ignore[union-attr]
                   if c.box[0] - 1 < v[0] < c.box[2] + 1 and c.box[1] - 1 < v[1] < c.box[3] + 1):
                return False
            if not all(space.segment_ok(via, L, pad.net) for L in board.layers):
                return False
            return not any(math.dist(h[0], v) - h[1] - pol.via_drill / 2 < 0.2 for h in space.holes
                           if abs(h[0][0] - v[0]) < 1 and abs(h[0][1] - v[1]) < 1)   # hole to hole, its own net's too

        for e, _d in entries(pad, w):
            ux, uy = e[0] - pad.at[0], e[1] - pad.at[1]
            n = math.hypot(ux, uy)
            ux, uy = ux / n, uy / n
            t = n
            joined = False
            while t <= n + reach:
                a = (round(pad.at[0] + ux * t, 4), round(pad.at[1] + uy * t, 4))
                t += 0.05
                if not space.segment_ok(Shape((pad.at, a), w / 2), layer, pad.net):
                    break              # the stub is blocked here: farther along this line it stays blocked
                # straight into a pad of the net that its own vias take to the plane
                home = next((q for q in near_lands if q.net == pad.net and q.on(layer) and q.owner == pad.owner
                             and distance(Shape((a,)), q.shape) <= 0.0
                             and distance(Shape(((a[0] - ux * 0.1, a[1] - uy * 0.1),)), q.shape) <= 0.0
                             and all(distance(Shape((a,), w / 2), c.shape) > 0.0 for c in drilled
                                     if abs(c.at[0] - a[0]) < 1 and abs(c.at[1] - a[1]) < 1)
                             and any(v.net == q.net and distance(Shape((v.at,)), q.shape) <= 0.0 for v in drilled)), None)
                if home is not None and not joined:
                    found.append(((-1, t), [pad.at, a], None, [Shape((pad.at, a), w / 2)]))
                    joined = True
                if t - 0.05 < n + r + web:
                    continue
                for lat in (0.0, 0.1, -0.1, 0.2, -0.2, 0.3, -0.3):
                    v = a if not lat else (round(a[0] + ux * abs(lat) - uy * lat, 4), round(a[1] + uy * abs(lat) + ux * lat, 4))
                    if not via_ok(v):
                        continue
                    stub = [Shape((pad.at, a), w / 2)] + ([Shape((a, v), w / 2)] if lat else [])
                    if lat and not space.segment_ok(stub[1], layer, pad.net):
                        continue
                    found.append(((1 if lat else 0, t + abs(lat)), [pad.at, a] + ([v] if lat else []), Shape((v,), r), stub))
        if found:
            places[k] = sorted(found, key=lambda f: f[0])
        else:
            none.append(pad)
    # a pad with no place is the router's: the others keep off its entries when they can
    keep_off = [e for p in none for e, _d in entries(p, (policies or {}).get(p.net, policy or Policy()).width)]
    for k in list(places):
        places[k] = [f for f in places[k] if f[2] is None or all(math.dist(f[1][-1], e) >= KEEP_OFF for e in keep_off)]
        if not places[k]:              # its only places are another pad's only room: the router settles the two
            del places[k]
    routes: list[Route] = []
    while places:
        k = min(places, key=lambda q: len(places[q]))
        pad = board.pads[k]
        _rank, pts, via, stub = places.pop(k)[0]
        layer = next(iter(pad.layers))  # type: ignore[arg-type]
        pol = (policies or {}).get(pad.net, policy or Policy())
        routes.append(Route(pad.net, pol.width, pts, [layer] * (len(pts) - 1),  # type: ignore[arg-type]
                            vias=[pts[-1]] if via is not None else []))
        for k2 in list(places):        # the places this tap takes from the pads still waiting
            p2 = board.pads[k2]
            l2 = next(iter(p2.layers))  # type: ignore[arg-type]
            gap = space.space if p2.net != pad.net else 0.0

            def fits(c: Place) -> bool:
                if via is not None and c[2] is not None and \
                        math.dist(c[1][-1], pts[-1]) < via.radius + c[2].radius + space.space:
                    return False       # the drills' gap too
                if via is not None and any(distance(sh, via) < gap for sh in c[3]):
                    return False
                if c[2] is not None and any(distance(c[2], sh) < gap for sh in stub):
                    return False
                return l2 != layer or all(distance(x, y) >= gap for x in c[3] for y in stub)
            places[k2] = [c for c in places[k2] if fits(c)]
            if not places[k2]:
                del places[k2]
    return routes


def escapes(board: Board, ref: str, *, rules: Path | None = None, policy: Policy | None = None,
            guard: PairGuard | None = None, near: float = 1.5, far: float = 2.0, open_mm2: float = 10.0) -> bool:
    """Whether the part where it stands leaves a way out for each of its pads and of the pads of other parts within
    `near` of it that have no trace yet: from a pad's entry over free cells of its layer to a place a via fits, to
    other copper of its net, or into `open_mm2` of free board (a long dead end between two traces is no way out;
    the window searched reaches `near` + `far` round the part). A placement asks this before it takes a place: a pad shut in between copper that never
    moves (differential pairs, kept copper) cannot be routed."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    spec = spec if isinstance(spec, dict) else {}
    pol = policy or Policy()
    mine = [p for p in board.pads if p.owner == ref and not p.via]
    if not mine:
        return True
    x0, y0 = min(p.shape.box[0] for p in mine), min(p.shape.box[1] for p in mine)
    x1, y1 = max(p.shape.box[2] for p in mine), max(p.shape.box[3] for p in mine)
    count = Counter(p.net for p in board.pads if p.net and not p.via)
    todo = [p for p in board.pads if not p.via and p.net and count[p.net] > 1 and p.layers is not None
            and (p.owner == ref or (x0 - near <= p.at[0] <= x1 + near and y0 - near <= p.at[1] <= y1 + near))
            and not any(s.net == p.net and s.layer in p.layers and distance(Shape((s.a, s.b)), p.shape) <= 0.0
                        for s in board.segments)]
    if not todo:
        return True
    box = (x0 - near - far - 0.5, y0 - near - far - 0.5, x1 + near + far + 0.5, y1 + near + far + 0.5)
    m = Map(board, box, spec)
    if guard is not None:
        m.guard(board, PairGuard(guard.edge + pol.width / 2, guard.under + pol.width / 2,
                                 guard.via + pol.via_pad / 2, guard.relax), m.space)
    pour_nets = {po.net for po in board.pours if po.poured}
    for p in todo:
        if p.net in pour_nets:
            continue                   # a plane's pad: the fan-out's
        fd = m.foreign(p.net)
        free = fd >= pol.width / 2 + m.space + MARGIN
        vfree = np.all(fd >= pol.via_pad / 2 + m.space + MARGIN, axis=0) \
            & (m.holes >= pol.via_drill / 2 + m.hole_hole + MARGIN) & (m.pads >= pol.via_pad / 2 + 0.1 + MARGIN)
        if guard is not None:
            free &= ~m.blocked
            vfree &= ~m.vblock_for(p.net)
        L = m.li[next(iter(p.layers))]
        seen = np.zeros((m.ny, m.nx), bool)
        own = m._dist(p.shape, 0, m.ny - 1, 0, m.nx - 1) <= pol.width     # the pad itself is no way out
        todo_cells = deque()
        for e, _d in entries(p, pol.width):
            i, j = m.ij(*e)
            if 0 <= i < m.ny and 0 <= j < m.nx and free[L, i, j] and not seen[i, j]:
                seen[i, j] = True
                todo_cells.append((i, j))
        out = False
        room = int(open_mm2 / (m.res * m.res))
        while todo_cells and not out:
            i, j = todo_cells.popleft()
            room -= 1
            if vfree[i, j] or room <= 0 or (
                    not own[i, j] and m.n1[L, i, j] == m.ids.get(p.net, -9) and m.d1[L, i, j] <= pol.width / 2):
                out = True
                break
            for dj, di in DIRS:
                ii, jj = i + di, j + dj
                if 0 <= ii < m.ny and 0 <= jj < m.nx and free[L, ii, jj] and not seen[ii, jj]:
                    seen[ii, jj] = True
                    todo_cells.append((ii, jj))
        if not out:
            return False
    return True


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
    own_pads: dict[str, list[Pad]] = defaultdict(list)
    for q in board.pads:
        if not q.via and q.net and inside(q.at):
            own_pads[q.net].append(q)
    for p in board.pads:
        if not (p.via and p.net and p.net not in skip and inside(p.at)) \
                or (round(p.at[0], 3), round(p.at[1], 3)) in frozen_vias:
            continue
        if p.trace is None and any(distance(Shape((p.at,)), q.shape) <= 0.0 for q in own_pads.get(p.net, ())):
            continue                   # a via of no trace in a pad of its net: a thermal pad's, the part's land pattern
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


def plan_route(board: Board, box: Box, *, nets: list[str] | None = None,
               rules: Path | None = None, width: float | None = None) -> tuple[Plan, list[str], list[str]]:
    """Return the edit plan, requested nets and nets left in pieces in the window."""
    if width is None:
        spec = _rules_data(rules).get("fab", JLCPCB_LIMITS)
        fab_min = _fab_value(spec, "trace_mm", len(board.layers) > 2) if isinstance(spec, dict) else None
        # This policy has one width across all signal layers. Never default below
        # their MinTrace, even when the board asks for more than the fab.
        minimum = max((limits.get("MinTrace", 0.0) for layer, limits in board.sizes.items()
                       if layer not in board.plane_layers), default=0.0)
        width = max(Policy().width, minimum, fab_min or 0.0)
    if not math.isfinite(width) or width <= 0:
        raise ValueError("trace width must be positive and finite")
    before = Snapshot(board, rules)
    if nets is None:
        nets = sorted({f.objects[0] for f in before.connectivity.findings if f.where == "board" and f.objects})
    if not nets:
        return Plan(before, before, []), [], []
    policy = Policy(width=width)
    routes, left = route(board, nets, box, rules=rules, policy=policy)
    edits = [_edit(r, policy, board) for r in routes]
    after = Snapshot(apply(board, edits), rules) if edits else before
    return Plan(before, after, edits), nets, left


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb.router", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path)
    output_options(parser)
    parser.add_argument("--box", required=True, type=parse_box, help="x0,y0,x1,y1: the routing window")
    parser.add_argument("--nets", help="comma-separated nets to route; default every net in pieces in the window")
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--width", type=float, help="trace width in mm (default respects board and fab minima)")
    args = parser.parse_args(argv)
    try:
        board = read_board(args.board)
        nets = args.nets.split(",") if args.nets else None
        plan, requested, left = plan_route(board, args.box, nets=nets, rules=args.rules, width=args.width)
        emit(plan, args, f"{len(plan.edits)} routes for {len(requested)} nets; left in pieces: {left}")
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
