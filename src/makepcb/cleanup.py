"""Clean routed copper, for any CAD makePCB reads: a run of trace is laid again as the cheapest chain of 0, 45 and
90 degree segments through its own old points, few bends, no turn sharper than 90 degrees. A run that ends on a pad
enters it square to an edge and ends at its centre; one that ends in a via's ring off its centre ends at the centre,
its last bend outside the ring (PCB-ANGLES, PCB-JOGS, PCB-PADENTRY, PCB-VIAJOINT). A 90 degree corner left inside a run
is cut by a 45 degree piece where one fits (`chamfer`; PCB-ANGLES fails a 90 degree corner). Every new segment keeps the fab's
limits to other nets' copper, pads, holes and the board edge (PCB-FABLIMITS); a run with nothing better keeps its old
geometry.

A run is a chain of one net's segments on one layer whose inner points no other copper of the net meets: it ends where
the chain branches, at a via, at a pad, or where the trace ends. Runs left alone: differential pairs (their geometry is
matched), runs other copper of the net touches between their points, and runs with a segment of a frozen board (the
copper someone else laid, which a tool may not move).

The result is a list of edits, CAD-neutral: per run its net, layer, width, old points and new points
(SCHEMA). A CAD adapter applies them to its own file; `apply` applies them to the board model, so the gates judge
the cleaned board before any CAD sees it.

    python -m makepcb.cleanup <board> --out edits.json [--frozen <board>] [--box x0,y0,x1,y1] [--rules <json>]
"""

from __future__ import annotations

import argparse
import dataclasses
import heapq
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import native
from .board_gates import JLCPCB_LIMITS, NOISE_MM, VIA_JOINT_MM, _fab_value, _pair_nets, _rules_data, switching
from easyeda_conv.board_reader import Board, Pad, Segment, Turn, read_board
from easyeda_conv.geom import Grid, Point, Shape, box_gap, box_union, distance, nearest_point, point_segment_distance
from .iteration import Box, Plan, SCHEMA as SCHEMA, Snapshot, emit, output_options, parse_box
from .mains import mark, of

BEND = 0.4           # mm of length one bend is worth avoiding
BEND90 = 3.0         # a right-angle bend costs this much more than a 45 degree one: PCB-ANGLES fails a corner
OUT = (0.0, 0.2, 0.4, 0.8)   # mm past a pad's entry point a trace may run straight on before its first bend
HAIR = 0.1           # mm: a segment shorter than this between two bends is a jog, priced as a right angle
SLIDE = 0.5          # mm an end that joins a trace of its net may slide along that trace
OLD = 5.0            # an old segment off the 0/45/90 directions, kept only when nothing else fits
REACH = 14           # a new connection skips at most this many old points
MARGIN = 0.003       # over each limit: CAD files round coordinates to 0.1 um or coarser
DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
CUTS = (0.5, 0.4, 0.3, 0.25, 0.2, 0.15, 0.1)   # mm a 90 degree corner is cut back along each piece: the largest that fits
KEEP = 0.05          # mm each piece keeps past a cut, in its own direction (a pad's square entry stays square)


def _key(p: Point) -> tuple[float, float]:
    return round(p[0], 4), round(p[1], 4)


def direction(a: Point, b: Point) -> int | None:
    """Index into DIRS of the direction a->b when it is 0, 45 or 90 degrees, else None."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return None
    for k, (ux, uy) in enumerate(DIRS):
        n = math.hypot(ux, uy)
        if abs(dx / length - ux / n) < 1e-4 and abs(dy / length - uy / n) < 1e-4:
            return k
    return None


def turn(d0: int | None, d1: int | None) -> int:
    """The bend between two directions in 45 degree steps: 0 straight on, 2 a right angle, 4 back."""
    if d0 is None or d1 is None:
        return 0
    t = abs(d0 - d1) % 8
    return min(t, 8 - t)


def links(a: Point, b: Point) -> list[list[Point]]:
    """The 0/45/90 ways from a to b: straight when it is one already, else two segments either way round."""
    if direction(a, b) is not None:
        return [[a, b]]
    dx, dy = b[0] - a[0], b[1] - a[1]
    sx, sy = math.copysign(1, dx), math.copysign(1, dy)
    d = min(abs(dx), abs(dy))
    if abs(dx) > abs(dy):
        bends = [(b[0] - sx * d, a[1]), (a[0] + sx * d, b[1])]
    else:
        bends = [(a[0], b[1] - sy * d), (b[0], a[1] + sy * d)]
    return [[a, (round(x, 4), round(y, 4)), b] for x, y in bends]


def entries(pad: Pad, width: float) -> list[tuple[Point, int]]:
    """(outside point E, direction of E -> centre) for each way a trace of this width enters the pad square to an
    edge: a polygon's edges at least the trace wide, an oval's round ends and sides, a round pad's eight radii."""
    shape, c = pad.shape, pad.at
    pts = list(shape.points)
    found: list[tuple[Point, int]] = []

    def add(ux: float, uy: float, reach: float) -> None:
        # not rounded: the centre is not either, and a rounded entry would leave the 0/45/90 directions
        e = (c[0] + ux * reach, c[1] + uy * reach)
        d = direction(e, c)
        if d is None:
            # a pad turned off the 0/45/90 directions is still entered square to its edge, along its own axis:
            # the stub runs with the pad, the direction given is the nearest of the eight (the bend at E is judged
            # against it, one step at most: see clean_run)
            d = round(math.atan2(-uy, -ux) / (math.pi / 4)) % 8
        found.append((e, d))

    if shape.filled and len(pts) > 2:
        # the pad's own rectangle (a rounded one's ends count whole, as PCB-PADENTRY counts them): its four sides
        ca, sa = math.cos(pad.angle), math.sin(pad.angle)
        local = [((x - c[0]) * ca + (y - c[1]) * sa, -(x - c[0]) * sa + (y - c[1]) * ca) for x, y in pts]
        x0, x1 = min(p[0] for p in local), max(p[0] for p in local)
        y0, y1 = min(p[1] for p in local), max(p[1] for p in local)
        r = shape.radius
        for (ux, uy), out, side in (((ca, sa), x1, y1 - y0), ((-ca, -sa), -x0, y1 - y0),
                                    ((-sa, ca), y1, x1 - x0), ((sa, -ca), -y0, x1 - x0)):
            if side + 2 * r >= width - 1e-6:   # no wider than the edge it enters (PCB-PADENTRY)
                add(ux, uy, out + r + width / 2 + 0.03)
    elif len(pts) == 2:
        ax, ay = pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]
        half = math.hypot(ax, ay) / 2
        ux, uy = ax / (2 * half), ay / (2 * half)
        for (vx, vy), along in (((ux, uy), half), ((-ux, -uy), half), ((-uy, ux), 0.0), ((uy, -ux), 0.0)):
            add(vx, vy, along + shape.radius + width / 2 + 0.03)
    else:
        for dx, dy in DIRS:
            n = math.hypot(dx, dy)
            add(dx / n, dy / n, shape.radius + width / 2 + 0.03)
    return found


def drc_space(board: Board) -> float:
    """The widest copper-to-copper gap the board's own DRC asks between nets (a new trace keeps it too)."""
    return max((v for values in board.clearances.values() for k, v in values.items()
                if not k.startswith("Same") and ("Trace" in k or "Via" in k) and not k.endswith("Board")),
               default=0.0)


GONE = Shape(((1e6, 1e6),))


INK_MM = 0.1          # a via's land keeps this far from the board's silk text: ink on a hole does not print


def board_ink(board: Board) -> list[Shape]:
    """The lines and texts drawn on the board's own silk (a legend, a note), not those of its parts, which are moved after the routing."""
    return [s for layer, s, label in board.strokes if "Silk" in layer and label.split()[0] not in board.footprints] + \
        [t.shape for t in board.texts if "Silk" in t.layer and t.owner not in board.footprints]


class FabSpace:
    """Other nets' copper, pads and holes and the board edge, against which a new segment keeps the fab's limits."""

    def __init__(self, board: Board, spec: dict[str, Any],
                 window: tuple[float, float, float, float] | None = None) -> None:
        multi = len(board.layers) > 2
        value = lambda key, default: _fab_value(spec, key, multi) or default  # noqa: E731
        self.space = max(value("space_mm", 0.1), drc_space(board))
        self.pad_trace = max(value("pad_to_trace_mm", self.space), self.space)
        self.hole_trace = {"via": value("via_hole_to_trace_mm", self.space),
                           "pth": value("pth_hole_to_trace_mm", self.space),
                           "npth": value("npth_hole_to_trace_mm", self.space)}
        self.edge = value("copper_to_edge_mm", 0.2)
        self.hole_hole = value("via_hole_to_hole_mm", 0.2)
        self.via_pad = value("via_to_pad_mm", 0.1)
        self.items: dict[int, list[tuple[Shape, str | None, str]]] = defaultdict(list)
        self.fast: Any = None          # the index in C, once the board is in the lists
        self.loud: set[str] = set()
        self.mains = of(board)
        # with a mains side: its copper (True) and all other nets' (False), (layer, shape, net)
        self.sides: dict[bool, tuple[list, Grid]] = {k: ([], Grid(max(self.mains.gap, 1.0))) for k in (True, False)} if self.mains else {}
        self.sided: dict[tuple[int, int], tuple[bool, int]] = {}
        self.grid: dict[int, Grid] = defaultdict(lambda: Grid(1.0))
        layers = self.layers = list(board.layers) or sorted({s.layer for s in board.segments})
        # copper and holes only near the window, when one is given (a route never leaves it)
        near = (lambda b: True) if window is None else (  # noqa: E731
            lambda b, far=max(1.0, self.mains.gap if self.mains else 0.0): b[2] >= window[0] - far and b[0] <= window[2] + far and b[3] >= window[1] - far and b[1] <= window[3] + far)
        for p in board.pads:
            obstacle = p.routing_envelope or p.shape
            if (p.via and not p.drilled) or not near(obstacle.box):
                continue
            kind = "via" if p.via else "pth" if p.hole > 0 else "smd"
            for layer in (layers if p.layers is None else p.layers):
                self.add(layer, obstacle, p.net, kind)
        for s in board.segments:
            if near(s.shape.box):
                self.add(s.layer, s.shape, s.net, "trace")
        self.holes: list[tuple[Point, float, str, str | None]] = [
            (p.at, p.hole / 2, "via" if p.via else "pth", p.net) for p in board.pads
            if p.hole > 0 and (p.drilled or not p.via) and near(p.shape.box)]
        plated = [h[0] for h in self.holes]
        self.holes += [(at, d / 2, "npth", None) for at, d, _owner in board.holes
                       if not any(math.dist(at, q) < 1e-3 for q in plated)]
        self.hole_grid = Grid(1.0)
        for at, r, _k, _n in self.holes:
            self.hole_grid.add((at[0] - r, at[1] - r, at[0] + r, at[1] + r))
        self.edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
        node = switching(board)
        # signals keep NOISE_MM off a converter's switching copper (PCB-NOISE), off what is laid of it since too
        self.loud, self.meek, self.noisy = set(node.nets), node.meek, [(on, shape) for on, shape in node.copper if near(shape.box)]
        self.keepouts = [(on, area) for on, area in board.keepouts if near(area.box)]   # no copper of any net inside
        self.ink = [s for s in board_ink(board) if near(s.box)]       # no via under the board's own silk
        self.ink_grid = Grid(1.0)
        for s in self.ink:
            self.ink_grid.add(s.box)
        # the same in C, which answers when it is there; the lists above are what the Python asks
        around = Shape(board.outline).box if len(board.outline) > 2 else box_union([s.box for row in self.items.values() for s, *_ in row] or [(0, 0, 1, 1)])
        self.at = {layer: k for k, layer in enumerate(layers)}
        self.fast = native.space(len(layers), around, (self.space, self.pad_trace, self.hole_trace["via"], self.hole_trace["pth"], self.hole_trace["npth"],
                                                       self.edge, self.hole_hole, self.via_pad, MARGIN, VIA_JOINT_MM), self.edges) \
            if set(self.items) <= set(self.at) else None
        self.numbers: dict[tuple[int, int], int] = {}      # (layer, item) and (-1, hole) -> the C's number for it
        if self.fast is not None:
            for layer, row in self.items.items():
                for k, (shape, net, kind) in enumerate(row):
                    self.numbers[layer, k] = self.fast.add(self.at[layer], shape.points, shape.radius, shape.filled, net, kind)
            for k, (at, r, kind, net) in enumerate(self.holes):
                self.numbers[-1, k] = self.fast.add(len(layers), (at,), r, False, net, kind)
            for on, area in self.keepouts:
                for layer in [None] if on is None else [x for x in on if x in self.at]:
                    self.fast.add(-1 if layer is None else -2 - self.at[layer], area.points, area.radius, area.filled, None, "trace")

    def add(self, layer: int, shape: Shape, net: str | None, kind: str) -> None:
        self.items[layer].append((shape, net, kind))
        if net in self.loud:
            self.noisy.append((layer, shape))
        self.grid[layer].add(shape.box)
        if self.mains is not None and net is not None:
            rows, grid = self.sides[hot := net in self.mains.nets]
            self.sided[layer, len(self.items[layer]) - 1] = hot, len(rows)
            rows.append((layer, shape, net))
            grid.add(shape.box)
        if self.fast is not None:
            self.numbers[layer, len(self.items[layer]) - 1] = self.fast.add(self.at[layer], shape.points, shape.radius, shape.filled, net, kind)

    def add_via(self, at: Point, drill: float, net: str) -> None:
        """A via laid since: its drill, for the hole-to-hole gap of the vias that follow."""
        self.holes.append((at, drill / 2, "via", net))
        self.hole_grid.add((at[0] - drill / 2, at[1] - drill / 2, at[0] + drill / 2, at[1] + drill / 2))
        if self.fast is not None:
            self.numbers[-1, len(self.holes) - 1] = self.fast.add(len(self.layers), (at,), drill / 2, False, net, "via")

    def drop(self, layer: int, k: int) -> None:
        """Item k of the layer is gone (it stays in the list, out of everything's reach); layer -1: hole k."""
        if layer < 0:
            self.holes[k] = (GONE.points[0], 0.0, "via", None)
        else:
            self.noisy = [found for found in self.noisy if found[1] is not self.items[layer][k][0]]
            self.items[layer][k] = (GONE, None, "trace")
            if (layer, k) in self.sided:
                hot, j = self.sided.pop((layer, k))
                self.sides[hot][0][j] = (layer, GONE, None)
        if self.fast is not None:
            self.fast.drop(self.numbers.pop((layer, k)))

    def via_ok(self, at: Point, pad: float, drill: float, net: str) -> bool:
        """A via of the net may stand here: its pad keeps the gaps a trace keeps on every layer, its drill the
        hole-to-hole gap, and the pad the solder mask web (0.1 mm) to every pad of any net; it stands off the board's silk text."""
        if self.ink and any(distance(Shape((at,), pad / 2), self.ink[j]) < INK_MM for j in self.ink_grid.near((at[0], at[1], at[0], at[1]), pad / 2 + INK_MM)):
            return False
        spot = Shape((at,), pad / 2)
        if self._noise(spot, None, net) or self._crowds(spot, None, net):
            return False
        if self.fast is not None:
            return self.fast.via_ok(at, pad, drill, net)
        if not all(self.segment_ok(spot, layer, net) for layer in self.layers):
            return False
        for j in self.hole_grid.near(spot.box, 0.5):
            q, r, _kind, _n = self.holes[j]
            if math.dist(at, q) - r - drill / 2 < self.hole_hole + MARGIN:
                return False
        for layer in self.layers:
            for j in self.grid[layer].near(spot.box, 0.5):
                shape, _n, kind = self.items[layer][j]
                if kind in ("smd", "pth") and distance(spot, shape) < self.via_pad + MARGIN:
                    return False
        return True

    def _noise(self, seg: Shape, layer: int | None, net: str) -> bool:
        return bool(self.noisy) and net in self.meek and any((on is None or layer is None or on == layer) and distance(seg, shape) < NOISE_MM + MARGIN
                                                             for on, shape in self.noisy)

    def _crowds(self, seg: Shape, layer: int | None, net: str) -> bool:
        """Nearer to copper of the mains side, or from it to the rest, than the rules file lets it (PCB-MAINS)."""
        rule = self.mains
        if rule is None:
            return False
        for hot in (True, False) if net in rule.nets else (True,):
            rows, grid = self.sides[hot]
            for j in grid.near(seg.box, rule.gap + MARGIN):
                on, shape, other = rows[j]
                asked = rule.asks(net, other) if other is not None else None
                if asked is None or not (asked[1] or layer is None or on == layer):
                    continue
                if (far := distance(seg, shape)) < asked[0] + MARGIN and far < rule.need(net, asked[1], nearest_point(seg, shape), MARGIN):
                    return True
        return False

    def segment_ok(self, seg: Shape, layer: int, net: str) -> bool:
        if self._noise(seg, layer, net) or self._crowds(seg, layer, net):
            return False
        if self.fast is not None and layer in self.at:
            return self.fast.segment_ok(seg.points, seg.radius, seg.filled, self.at[layer], net)
        items, a, b, reach = self.items[layer], seg.points[0], seg.points[-1], seg.radius + max(self.space, self.pad_trace) + 2 * MARGIN
        plain = len(seg.points) <= 2
        for j in self.grid[layer].near(seg.box, 0.5):
            shape, n, kind = items[j]
            x0, y0, x1, y1 = shape.box
            if plain and point_segment_distance(((x0 + x1) / 2, (y0 + y1) / 2), a, b) > reach + math.hypot(x1 - x0, y1 - y0) / 2:
                continue               # the circle round its box is out of reach: the most of them, at a tenth of the work
            if n == net:
                if kind == "via" and len(seg.points) == 2:
                    # A shortcut may be clear of other nets yet turn *inside* its own
                    # via ring. Keep bends outside and crossings on the centre line.
                    centre = shape.points[0]
                    if any(VIA_JOINT_MM < math.dist(p, centre) <= shape.radius for p in seg.points):
                        return False
                    if VIA_JOINT_MM < point_segment_distance(centre, *seg.points) <= seg.radius:
                        return False
                continue
            need = self.pad_trace if kind in ("smd", "pth") else self.space
            if distance(seg, shape) < need + MARGIN:
                return False
        for j in self.hole_grid.near(seg.box, 0.5):
            at, r, kind, n = self.holes[j]
            if n is not None and n == net:
                continue
            if distance(seg, Shape((at,), r)) < self.hole_trace[kind] + MARGIN:
                return False
        if any((on is None or layer in on) and box_gap(seg.box, area.box) < MARGIN and distance(seg, area) < MARGIN
               for on, area in self.keepouts):
            return False
        x0, y0, x1, y1 = seg.box
        return all(distance(seg, Shape((a, b))) >= self.edge + MARGIN for a, b in self.edges
                   if not (max(a[0], b[0]) < x0 - 1 or min(a[0], b[0]) > x1 + 1
                           or max(a[1], b[1]) < y0 - 1 or min(a[1], b[1]) > y1 + 1))


@dataclasses.dataclass
class Run:
    net: str
    layer: int
    width: float
    points: list[Point]
    trace: int
    start_free: bool   # no other copper of the net shares this end: a trace end
    end_free: bool
    start_on: tuple[Point, Point] | None = None   # the segment of the net's own copper this end joins: the end
    end_on: tuple[Point, Point] | None = None     # may slide along it to where a straight run meets it


def runs(board: Board) -> tuple[list[Run], set[tuple[str, int, tuple[float, float]]]]:
    """The board's runs, and the points (net, layer, point) where a run may not be cut: branchings and vias."""
    ends: dict[tuple[str, int, tuple[float, float]], list[int]] = defaultdict(list)
    # every segment end of a net on any layer, zero-length ones too (a layer change some CADs draw as one): an end
    # is a trace's free end only when nothing else of its net ends there
    anywhere: dict[tuple[str, tuple[float, float]], int] = defaultdict(int)
    for k, s in enumerate(board.segments):
        anywhere[(s.net, _key(s.a))] += 1
        anywhere[(s.net, _key(s.b))] += 1
        if s.arc or s.layer in board.plane_layers or math.dist(s.a, s.b) < 1e-6:
            continue
        ends[(s.net, s.layer, _key(s.a))].append(k)
        ends[(s.net, s.layer, _key(s.b))].append(k)
    # Even an undrilled ViaStyle on a same-layer segment is a CAD edit boundary.
    vias = {(p.net, _key(p.at)) for p in board.pads if p.via}
    # a run stays inside one trace: where two traces meet, each is the CAD's own object
    stop = {node for node, segs in ends.items() if len(segs) != 2 or (node[0], node[2]) in vias
            or board.segments[segs[0]].trace != board.segments[segs[1]].trace
            or board.segments[segs[0]].width != board.segments[segs[1]].width}   # a run has one width
    for p in board.pads:            # a run stops at the centre of a pad it passes
        if not p.via and p.net:
            for layer in (sorted({s.layer for s in board.segments}) if p.layers is None else p.layers):
                if (p.net, layer, _key(p.at)) in ends:
                    stop.add((p.net, layer, _key(p.at)))
    seen: set[int] = set()
    out = []
    for start, segs in ends.items():
        if start not in stop:
            continue
        for k0 in segs:
            if k0 in seen:
                continue
            s = board.segments[k0]
            pts = [start[2]]
            k, node = k0, start
            while True:
                seen.add(k)
                seg = board.segments[k]
                nxt = _key(seg.b) if _key(seg.a) == node[2] else _key(seg.a)
                pts.append(nxt)
                node = (seg.net, seg.layer, nxt)
                if node in stop:
                    break
                k = next(j for j in ends[node] if j != k)
                if k in seen or board.segments[k].width != s.width:
                    k = -1
                    break
            if k == -1:
                continue
            out.append(Run(s.net, s.layer, s.width, pts, s.trace,
                           anywhere[(s.net, start[2])] == 1, anywhere[(s.net, node[2])] == 1))
    return out, stop


def _terminal(p: Point, free: bool, run: Run, pads: list[Pad]) -> Pad | None:
    """The pad, or the via off whose centre the run ends, that this free end should end at the centre of."""
    if not free:
        return None
    for q in pads:
        if not q.on(run.layer) or distance(Shape((p,), 0.0), q.shape) > 0.0:
            continue
        if q.via and math.dist(p, q.at) < 1e-3:
            return None
        if not q.via or q.drilled:
            return q
    return None


def _meets(nodes: list[Point], on: tuple[Point, Point], end: Point, limit: float = SLIDE) -> list[Point]:
    """Points of the segment `on`, within `limit` of `end`, where a 0/45/90 ray from one of the nodes meets it."""
    (ax, ay), (bx, by) = on
    ex, ey = bx - ax, by - ay
    found: dict[tuple[float, float], Point] = {}
    for px, py in nodes:
        for ux, uy in DIRS:
            den = ux * ey - uy * ex
            if abs(den) < 1e-9:
                continue
            r = ((ax - px) * ey - (ay - py) * ex) / den          # along the ray, in the direction's own units
            t = ((ax - px) * uy - (ay - py) * ux) / den          # along the segment, 0..1
            if r <= 1e-6 or not 0.0 <= t <= 1.0:
                continue
            q = (ax + t * ex, ay + t * ey)
            if 1e-6 < math.dist(q, end) <= limit:
                found.setdefault(_key(q), q)
    return list(found.values())


def clean_run(space: FabSpace, run: Run, pads: list[Pad]) -> list[Point] | None:
    """The run's new points, first and last included, or None to keep it as it is."""
    w, layer, pts = run.width, run.layer, run.points
    ts, tz = _terminal(pts[0], run.start_free, run, pads), _terminal(pts[-1], run.end_free, run, pads)

    def outs(pad: Pad, others: list[Point]) -> list[tuple[Point, int]]:
        """The pad's entry points, and points straight on past each while the way there is clear: the steps of
        OUT, and where a 0/45/90 ray from one of the run's nearest points meets that way. A trace that has no
        room to bend 45 degrees at the entry itself bends further out, not at a right angle, and a run that
        comes along a line a hair off the entry point meets the stub where it is, with no jog."""
        found = []
        for e, d in entries(pad, w):
            found.append((e, d))
            if direction(e, pad.at) is None:       # a turned pad's stub ends at its edge
                continue
            n = math.dist(e, pad.at)
            ux, uy = (e[0] - pad.at[0]) / n, (e[1] - pad.at[1]) / n
            far = e
            for k in OUT[1:]:
                q = (e[0] + ux * k, e[1] + uy * k)
                if not space.segment_ok(Shape((e, q), w / 2), layer, run.net):
                    break
                found.append((q, d))
                far = q
            if far is not e:
                found += [(q, d) for q in _meets(others, (e, far), e, OUT[-1])]
        return found

    if ts is not None and tz is not None and not ts.via and not tz.via:
        # two pads that face each other, their middles all but on one line (0.05 mm): one straight trace from the
        # first pad's middle into the second, square through the facing edges; no room and no need for more
        into = {d for _e, d in entries(tz, w)}
        for e, d in entries(ts, w):
            if (d + 4) % 8 not in into or direction(ts.at, e) is None:
                continue
            n = math.dist(e, ts.at)
            ux, uy = (e[0] - ts.at[0]) / n, (e[1] - ts.at[1]) / n
            along = (tz.at[0] - ts.at[0]) * ux + (tz.at[1] - ts.at[1]) * uy
            x = (ts.at[0] + ux * along, ts.at[1] + uy * along)
            if along > n and math.dist(x, tz.at) <= 0.05 and distance(Shape((x,), 0.0), tz.shape) <= 0.0 \
                    and space.segment_ok(Shape((ts.at, x), w / 2), layer, run.net):
                return [ts.at, x]
    inner_pts = pts[1:-1]
    starts = [([pts[0]], pts[0], None)] if ts is None else \
        [([ts.at, e], e, (d + 4) % 8) for e, d in outs(ts, inner_pts[:3] or [pts[-1]])]
    stops = [([pts[-1]], pts[-1], None)] if tz is None else \
        [([e, tz.at], e, d) for e, d in outs(tz, inner_pts[-3:] or [pts[0]])]
    if not starts or not stops:
        return None
    def joint(q: Point) -> bool:
        """A place for a joint on a trace: off the net's pads and vias, which a trace goes into by their entries."""
        return all(distance(Shape((q,), w / 2), pad.shape) > 0.0 for pad in pads
                   if pad.on(layer) and (pad.drilled or not pad.via))

    if tz is None and run.end_on is not None:
        stops += [([q], q, None) for q in _meets([e for _p, e, _d in starts] + pts[1:-1], run.end_on, pts[-1])
                  if joint(q)]
    if ts is None and run.start_on is not None:
        starts += [([q], q, None) for q in _meets([e for _p, e, _d in stops[:1 if tz is None else None]] + pts[1:-1],
                                                  run.start_on, pts[0]) if joint(q)]
    # the stub of a turned pad lies up to 22.5 degrees off the direction given for it: the bend at its end is
    # 45 degrees at most by that direction, so the real corner stays under a right angle
    tight_s = [ts is not None and direction(ts.at, e) is None for _p, e, _d in starts]
    tight_z = [tz is not None and direction(e, tz.at) is None for _p, e, _d in stops]
    ends_shapes = [q.shape for q in (ts, tz) if q is not None]
    cache: dict[tuple[Point, Point], bool] = {}

    def clear(a: Point, c: Point) -> bool:
        if (a, c) not in cache:
            ok = space.segment_ok(Shape((a, c), w / 2), layer, run.net)
            # the centre line keeps off the pads it ends on: it goes in only by the entry
            cache[(a, c)] = ok and all(distance(Shape((a, c)), s) > 1e-4 for s in ends_shapes)
        return cache[(a, c)]

    # where a 0/45/90 ray from an entry point meets one of the run's nearest segments, a point is added on that
    # segment: the trace runs on the pad's own line to there, with no jog from that line onto the grid's
    inner: list[Point] = []
    rank: list[float] = []
    n_seg = len(pts) - 1
    near_s = set(range(1 if ts is not None else 0, min(5, n_seg)))
    near_z = set(range(max(0, n_seg - 5), n_seg - (1 if tz is not None else 0)))
    from_s = [e for _p, e, _d in starts if ts is not None][:8]
    from_z = [e for _p, e, _d in stops if tz is not None][:8]
    for j in range(n_seg):
        a, b = pts[j], pts[j + 1]
        rays = (from_s if j in near_s else []) + (from_z if j in near_z else [])
        if rays and math.dist(a, b) > 1e-6:
            on = sorted((q for q in _meets(rays, (a, b), a, math.inf) if math.dist(q, b) > 1e-4),
                        key=lambda q: math.dist(q, a))
            inner += on[:6]
            rank += [j + 0.5] * len(on[:6])      # between the run's own points: REACH counts those
        if j + 1 < n_seg:
            inner.append(b)
            rank.append(j + 1.0)
    last = n_seg
    nodes = [("s", k) for k in range(len(starts))] + [("i", k) for k in range(len(inner))] + \
        [("z", k) for k in range(len(stops))]

    def pos(n: tuple[str, int]) -> Point:
        kind, k = n
        return starts[k][1] if kind == "s" else inner[k] if kind == "i" else stops[k][1]

    def order(n: tuple[str, int]) -> float:
        kind, k = n
        return 0 if kind == "s" else rank[k] if kind == "i" else last

    best: dict[Any, tuple[float, Any, list[Point]]] = {}
    heap: list[tuple[float, int, Any]] = []
    for k, (prefix, _e, d) in enumerate(starts):
        state = (("s", k), d)
        best[state] = (0.0, None, prefix)
        heap.append((0.0, k, state))
    heapq.heapify(heap)
    seq, done = len(heap), None
    while heap:
        cost, _, state = heapq.heappop(heap)
        if cost > best[state][0] + 1e-9:
            continue
        node, d_in = state
        if node[0] == "z":
            done = state
            break
        a = pos(node)
        for nxt in nodes:
            gap = order(nxt) - order(node)
            if gap <= 0 or gap > REACH + 1:
                continue
            c = pos(nxt)
            ways = links(a, c)
            if gap == 1 and (node[0] != "s" or ts is None) and (nxt[0] != "z" or tz is None):
                ways = ways + [[a, c]]          # the old segment itself, as a last resort
            for way in ways:
                dirs = [direction(p, q) for p, q in zip(way, way[1:])]
                straight = all(x is not None for x in dirs)
                bends = [turn(d_in, dirs[0])] + [turn(x, y) for x, y in zip(dirs, dirs[1:])]
                if nxt[0] == "z":
                    bends.append(turn(dirs[-1], stops[nxt[1]][2]))
                if straight and any(t > 2 for t in bends):
                    continue                      # no acute angle
                if (node[0] == "s" and tight_s[node[1]] and bends[0] > 1) or \
                        (nxt[0] == "z" and tight_z[nxt[1]] and bends[-1] > 1):
                    continue
                if not all(clear(p, q) for p, q in zip(way, way[1:])):
                    continue
                # a bend with a segment of a hair's length beside it reads as one corner of both turns together
                hair = len(way) > 2 and min(math.dist(p, q) for p, q in zip(way, way[1:])) < HAIR
                ncost = cost + sum(math.dist(p, q) for p, q in zip(way, way[1:])) + \
                    sum(BEND + (BEND90 if t == 2 else 0.0) for t in bends if t) + (0.0 if straight else OLD) + \
                    (BEND90 if hair else 0.0)
                nstate = (nxt, dirs[-1] if straight else None)
                if ncost < best.get(nstate, (math.inf,))[0] - 1e-9:
                    best[nstate] = (ncost, state, way)
                    seq += 1
                    heapq.heappush(heap, (ncost, seq, nstate))
    if done is None:
        return None
    chain = []
    state = done
    while state is not None:
        _c, prev, way = best[state]
        chain.append(way)
        state = prev
    out: list[Point] = []
    for way in reversed(chain):
        for p in way:
            if not out or math.dist(out[-1], p) > 1e-6:
                out.append(p)
    out += stops[done[0][1]][0][1:]
    simple = [out[0]]
    for p in out[1:]:
        if len(simple) >= 2 and direction(simple[-2], simple[-1]) is not None \
                and direction(simple[-2], simple[-1]) == direction(simple[-1], p):
            simple[-1] = p
        else:
            simple.append(p)
    if len(simple) == len(pts) and all(math.dist(p, q) < 1e-4 for p, q in zip(simple, pts)):
        return None
    return simple


def chamfer(space: FabSpace, run: Run, pads: list[Pad], points: list[Point]) -> list[Point]:
    """The points with each inner 90 degree corner C, between pieces along u and v, cut to C - k*u -> C + k*v with the
    largest k of CUTS that leaves each piece KEEP, keeps the fab's limits and puts neither bend on a pad or via of the
    net (a bend in a pad crosses its edge at 45 degrees, PCB-PADENTRY). With no room: a piece shorter than a cut (a kink)
    goes, the piece before it running on to meet the piece after it at 45 degrees; a piece that ends the run in a via of
    the net goes into it at 45 degrees from the bend set back by its length (PCB-VIAJOINT); else the corner stays.
    Both ways along the run, so a kink on either side of its corner goes."""
    half = run.width / 2
    free = lambda q: all(distance(Shape((q,), half), p.shape) > 0.01 for p in pads if p.on(run.layer))  # noqa: E731
    clear = lambda *qs: all(space.segment_ok(Shape((a, b), half), run.layer, run.net)  # noqa: E731
                            for a, b in zip(qs, qs[1:]))
    vias = [p.at for p in pads if p.via]
    unit = lambda a, b: ((b[0] - a[0]) / math.dist(a, b), (b[1] - a[1]) / math.dist(a, b))  # noqa: E731
    along = lambda p, q, u: (q[0] - p[0]) * u[0] + (q[1] - p[1]) * u[1]  # noqa: E731

    def one_way(points: list[Point]) -> list[Point]:
        out = [points[0]]
        for i, (c, b) in enumerate(zip(points[1:-1], points[2:])):
            a = out[-1]
            lin, lout = math.dist(a, c), math.dist(c, b)
            if lin < 1e-6 or lout < 1e-6 or abs(along((0, 0), unit(a, c), unit(c, b))) > 0.01:
                out.append(c)        # not a right angle
                continue
            u, v = unit(a, c), unit(c, b)
            for k in CUTS:
                q1 = (round(c[0] - k * u[0], 4), round(c[1] - k * u[1], 4))
                q2 = (round(c[0] + k * v[0], 4), round(c[1] + k * v[1], 4))
                if k <= min(lin, lout) - KEEP and clear(q1, q2) and free(q1) and free(q2):
                    out += [q1, q2]
                    break
            else:
                if lin < CUTS[-1] + KEEP and len(out) > 1:
                    p0 = out[-2]
                    w = unit(p0, a)
                    den = w[0] * v[1] - w[1] * v[0]
                    if abs(den) > 1e-9 and along((0, 0), w, v) > math.cos(math.radians(46)):
                        s = ((b[0] - a[0]) * v[1] - (b[1] - a[1]) * v[0]) / den
                        x = (round(a[0] + s * w[0], 4), round(a[1] + s * w[1], 4))
                        if along(p0, x, w) > KEEP and along(x, b, v) > KEEP and clear(p0, x, b) and free(x):
                            out[-1] = x    # the kink's piece and its corner go
                            continue
                for end, way, rest, last in ((b, u, lin, i == len(points) - 3), (a, (-v[0], -v[1]), lout, i == 0)):
                    d = math.dist(c, end)
                    q = (round(c[0] - d * way[0], 4), round(c[1] - d * way[1], 4))
                    if (last and d <= rest - KEEP and any(math.dist(end, w) < 1e-3 for w in vias)
                            and clear(q, end) and free(q)):
                        c = q
                        break
                out.append(c)
        return out + points[-1:]

    return one_way(one_way(points)[::-1])[::-1]


def _segment_keys(board: Board) -> set[tuple[int, tuple[float, float], tuple[float, float]]]:
    return {(s.layer, *sorted((_key(s.a), _key(s.b)))) for s in board.segments}


def clean(board: Board, *, frozen: Board | None = None, box: tuple[float, float, float, float] | None = None,
          rules: Path | None = None) -> list[dict[str, Any]]:
    """The edits that clean the board's runs (SCHEMA's "edits")."""
    return plan_cleanup(board, frozen=frozen, box=box, rules=rules).edits


def plan_cleanup(board: Board, *, frozen: Board | None = None, box: Box | None = None,
                 rules: Path | None = None, rounds: int = 6, prune_nets: list[str] | None = None) -> Plan:
    """Propose trace replacements and roll back regressions before exposing the plan."""
    if prune_nets is not None:
        from .prune import plan_prune
        return plan_prune(board, prune_nets, frozen=frozen, box=box, rules=rules)
    board = mark(board, rules)
    before = Snapshot(board, rules)
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    space = FabSpace(board, spec if isinstance(spec, dict) else {})
    bare = FabSpace(board, spec if isinstance(spec, dict) else {})   # the copper as it is, and the corners cut
    keep = _segment_keys(frozen) if frozen is not None else set()
    pairs = _pair_nets(board)
    pads: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.net:
            pads[p.net].append(p)
    found, _stop = runs(board)
    # points of the net another run or a via meets between a run's points: that run keeps its shape
    touch: dict[tuple[str, int], list[Point]] = defaultdict(list)
    for r in found:
        touch[(r.net, r.layer)] += [r.points[0], r.points[-1]]
    for p in board.pads:
        if p.via and p.drilled and p.net:
            for layer in {s.layer for s in board.segments}:
                touch[(p.net, layer)].append(p.at)
    edits, cuts, relaid = [], [], set()
    for r in found:
        if r.net in pairs or len(r.points) < 2:
            continue
        if box is not None and not all(box[0] <= x <= box[2] and box[1] <= y <= box[3] for x, y in r.points):
            continue
        if any((r.layer, *sorted((_key(a), _key(b)))) in keep for a, b in zip(r.points, r.points[1:])):
            continue
        on = lambda q, pts: any(distance(Shape((q,)), Shape((a, b), r.width / 2)) <= 0.0  # noqa: E731
                                for a, b in zip(pts, pts[1:]))
        ends = (r.points[0], r.points[-1])
        touched = [q for q in touch[(r.net, r.layer)] if min(math.dist(q, e) for e in ends) > 1e-3 and on(q, r.points)]
        keeps = lambda pts: all(on(q, pts) for q in touched)  # noqa: E731
        edit = lambda new: {"net": r.net, "layer": board.layer_name(r.layer), "width": r.width,  # noqa: E731
                            "old": [list(p) for p in r.points], "new": [list(p) for p in new]}
        # copper of the net met between the run's points: the run keeps its shape, its corners cut where that
        # copper still meets the new piece
        laid = None if touched else clean_run(space, r, pads[r.net])
        cut = chamfer(bare, r, pads[r.net], r.points)
        if cut != r.points and keeps(cut):
            cuts.append(edit(cut))
            if laid is not None:
                relaid.add((r.net, board.layer_name(r.layer), str(cuts[-1]["old"])))
            for a, b in zip(cut, cut[1:]):
                bare.add(r.layer, Shape((a, b), r.width / 2), r.net, "trace")
        new = chamfer(space, r, pads[r.net], laid or r.points)
        if new == r.points or not keeps(new):
            continue
        for a, b in zip(new, new[1:]):
            space.add(r.layer, Shape((a, b), r.width / 2), r.net, "trace")
        edits.append(edit(new))
    # Reusing the preview makes the objective strictly decreasing: never offer
    # a second pass that merely trades one drawing defect for another.
    plan = _verify(before, edits, rounds)
    if plan.edits and plan.after.score >= before.score:
        plan = Plan(before, before, [])
    # the 90 degree corners of the runs left as they were still get cut (all of them when no run is laid again)
    key = lambda e: (e["net"], e["layer"], str(e["old"]))  # noqa: E731
    taken = {key(e) for e in plan.edits}
    rest = [c for c in cuts if key(c) not in taken and (not plan.edits or key(c) in relaid)]
    if rest:
        more = _verify(before, plan.edits + rest, rounds)
        if more.edits and more.after.score < plan.after.score:
            plan = more
    return plan


def verified(board: Board, edits: list[dict[str, Any]], rules: Path | None, rounds: int = 6) -> list[dict[str, Any]]:
    """Return only trace replacements verified against the original copper."""
    return _verify(Snapshot(board, rules), edits, rounds).edits


def _verify(before: Snapshot, edits: list[dict[str, Any]], rounds: int) -> Plan:
    # At most one initial trial plus 'rounds' strictly smaller proposals. An unchecked
    # subset is never returned: restoring one trace can cut a different net's plane.
    for attempt in range(rounds + 1):
        if not edits:
            break
        after = Snapshot(apply(before.board, edits), before.rules)
        new = after.blockers - before.blockers
        if not new:
            return Plan(before, after, edits)
        if attempt == rounds:
            break
        spots = [f.at for _, f in new if f.at is not None]
        kept = [e for e in edits if not any(math.dist(p, q) < 1.5 for p in e["old"] + e["new"] for q in spots)]
        if len(kept) == len(edits):
            objects = {obj for _, f in new for obj in f.objects}
            kept = [e for e in edits if e["net"] not in objects]
            if len(kept) == len(edits):
                break
        edits = kept
    return Plan(before, before, [])


def _hits(segments: list[Segment], net: str, layer: int, points: list) -> list[int]:
    """Indices of the segments through these points, one per pair: a copy lying on one stays."""
    hit: list[int] = []
    for a, b in zip(points, points[1:]):
        want = (layer, *sorted((_key(a), _key(b))))
        k = next((k for k, s in enumerate(segments) if k not in hit and s.net == net
                  and (s.layer, *sorted((_key(s.a), _key(s.b)))) == want), None)
        if k is not None:
            hit.append(k)
    return sorted(hit)


def apply(board: Board, edits: list[dict[str, Any]]) -> Board:
    """The board with the edits made: each run's new segments where its old ones were, in the trace's own order
    and direction (the gates read a trace's ends off its first and last segment)."""
    by_name = {board.layer_name(layer): layer for layer in {s.layer for s in board.segments} | set(board.layers)}
    segments = list(board.segments)
    pads = list(board.pads)
    turns = list(board.turns)
    trace_id = max((s.trace for s in segments), default=-1) + 1
    holes = list(board.holes)
    for edit in edits:
        if edit.get("op") == "move":    # a part turned about a point and shifted: its pads and holes
            from .placement import _moved_pad, _turn
            ref, deg, dx, dy = edit["ref"], edit.get("rotate", 0.0), edit["dx"], edit["dy"]
            about = tuple(edit["about"])
            pads = [_moved_pad(p, about, deg, dx, dy) if p.owner == ref and not p.via else p for p in pads]
            holes = [(_turn(at, about, deg, dx, dy), d, o) if o == ref else (at, d, o) for at, d, o in holes]
            continue
        if edit.get("op") == "add":     # a new trace: segments, and a via where two segments' layers differ
            pts = [tuple(p) for p in edit["points"]]
            lays = [by_name[x] if isinstance(x, str) else x for x in edit["layers"]]
            segments += [Segment(edit["net"], layer, edit["width"], a, b, trace_id)
                         for (a, b), layer in zip(zip(pts, pts[1:]), lays)]
            spots = [tuple(p) for p in edit["vias"]] if "vias" in edit else \
                [pts[k + 1] for k in range(len(lays) - 1) if lays[k] != lays[k + 1]]
            for at in spots:
                pads.append(Pad("via", "", edit["net"], None, Shape((at,), edit["via"]["pad"] / 2), at,
                                hole=edit["via"]["drill"], via=True, drilled=True, trace=trace_id))
                turns.append(Turn(edit["net"], at, trace_id, True))
            trace_id += 1
            continue
        if edit.get("op") == "remove":   # a run's segments and the vias named, nothing laid in their place
            if edit.get("points"):
                layer = by_name[edit["layer"]]
                pts = [tuple(p) for p in edit["points"]]
                hit = set(_hits(segments, edit["net"], layer, pts))
                if len(hit) != len(pts) - 1:
                    raise ValueError(f"remove of {edit['net']} on {edit['layer']}: its segments are not on the board")
                segments = [s for k, s in enumerate(segments) if k not in hit]
            for v in edit.get("vias", []):
                gone = [k for k, p in enumerate(pads) if p.via and p.net == edit["net"] and math.dist(p.at, tuple(v)) < 1e-3]
                if not gone:
                    raise ValueError(f"remove of {edit['net']}: no via at {v}")
                pads = [p for k, p in enumerate(pads) if k not in gone]
                turns = [t for t in turns if not (t.net == edit["net"] and math.dist(t.at, tuple(v)) < 1e-3)]
            continue
        layer = by_name[edit["layer"]]
        old = [tuple(p) for p in edit["old"]]
        hit = _hits(segments, edit["net"], layer, old)
        if len(hit) != len(old) - 1:
            raise ValueError(f"edit of {edit['net']} on {edit['layer']}: its old segments are not on the board")
        first = segments[hit[0]]
        new = [tuple(p) for p in edit["new"]]
        if _key(first.a) != _key(old[0]):
            new.reverse()             # the trace runs the other way round: its first segment starts at the run's end
        added = [Segment(edit["net"], layer, edit["width"], a, b, first.trace) for a, b in zip(new, new[1:])]
        keep = [s for k, s in enumerate(segments) if k not in set(hit)]
        at = hit[0] - sum(1 for k in hit if k < hit[0])
        segments = keep[:at] + added + keep[at:]
    stats = dict(board.stats)
    stats["vias"] = stats.get("vias", 0) + len(pads) - len(board.pads)
    return dataclasses.replace(board, segments=segments, pads=pads, turns=turns, stats=stats, holes=holes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb.cleanup", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path)
    output_options(parser)
    parser.add_argument("--frozen", type=Path, help="a board whose copper is not to be moved")
    parser.add_argument("--box", type=parse_box, help="x0,y0,x1,y1: only runs wholly inside")
    parser.add_argument("--rules", type=Path, help="rules file; its 'fab' names the fab's limits")
    parser.add_argument("--prune-nets", help="only remove isolated vias and simple stubs on named ordinary "
                        "signal nets (comma-separated); do not reshape other traces")
    args = parser.parse_args(argv)
    try:
        board = read_board(args.board)
        frozen = read_board(args.frozen) if args.frozen else None
        prune = args.prune_nets.split(",") if args.prune_nets is not None else None
        plan = plan_cleanup(board, frozen=frozen, box=args.box, rules=args.rules, prune_nets=prune)
        action = "removals proposed" if prune is not None else "runs laid again"
        emit(plan, args, f"{len(plan.edits)} {action}")
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
