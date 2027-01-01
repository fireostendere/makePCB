"""All nets of a board planned at once, before any is laid (native/plan.c): which way round each net goes, so that every net
still has one. Nets are laid one after another by router.route; the ones laid first do not know what the later ones need (the
supply copper of a USB-C port closed the way out of its data pins, and no order of the nets opened it). Here each net takes its
cheapest way over a coarse grid through the others at a price that grows until none stands in another's room.

The plan is a guide and no copper: route() lays every net by its own rules, and a cell some other net was planned to stand in
costs it `Plan.cost` more. Without a compiler there is no plan and route() goes on as before.
"""

from __future__ import annotations

import dataclasses
import math
from pathlib import Path
from typing import Any

import numpy as np

from . import native
from .board_gates import JLCPCB_LIMITS, Layout, _pieces, _rules_data, _thermal_pads, neck_rise_c
from easyeda_conv.board_reader import Board, Pad
from .cleanup import INK_MM, FabSpace, apply, direction, links
from easyeda_conv.geom import Point, Shape, distance, point_in_polygon
from .mains import mark, of
from .router import MARGIN, Branches, Map, Policy, Route, _clean, _edit, _narrow_side, _off_middle, _pairs, _snap_vias, moves

NECK_WIDTH_MM = 0.2      # what a trace may narrow to beside its own pads
THIN = 1 << 30           # plan.c's mark on a cell of a way
LANE_MM = 0.5            # how far from a coarse plan's way a finer one is looked for first
SLIM = 0.99              # copper is wider than a pin that is narrower than this part of it
STOUT_MM = 0.7           # a pad that lets in this much (a capacitor's) stands alone: the neck to it is as wide as it is
SLACK_MM = 0.015          # a coarse cell lies up to this much off the way a trace will take


@dataclasses.dataclass
class Way:
    """One joint of a net: from a piece of it to what was joined before."""
    width: float
    neck: float
    cells: list[tuple[int, int, int]]            # layer (the board's number), i, j
    thin: list[bool]                             # it runs at the neck's width there


@dataclasses.dataclass
class Plan:
    grid: Map
    layers: list[int]                            # the layers planned on, by the board's numbers
    ways: dict[str, list[Way]]                   # net -> its joints, in the order they were joined
    rooms: dict[str, np.ndarray]                 # net -> the cells no other net should enter (flat: layer index, i, j)
    state: dict[str, int]                        # net -> 0: clear of all, 1: in another's room, 2: a piece with no way
    rounds: list[int]                            # nets laid in each round
    expanded: int
    alias: dict[str, str] = dataclasses.field(default_factory=dict)      # a plane net's pad, named net#part.pad -> the net

    def crowd(self, net: str) -> np.ndarray:
        """Cells of the plan's layers some other net was planned to stand in."""
        n = np.zeros(len(self.layers) * self.grid.ny * self.grid.nx, np.int32)
        for other, cells in self.rooms.items():
            if other != net:
                n[cells] += 1
        return (n > 0).reshape(len(self.layers), self.grid.ny, self.grid.nx)

    def penalty(self, net: str, m: Map, cost: float) -> np.ndarray:
        """`cost` for the cells of the finer map m that some other net was planned to stand in."""
        out = np.zeros((len(m.layers), m.ny, m.nx), np.float32)
        rows, cols = (np.minimum(np.rint(np.arange(n) * m.res / self.grid.res).astype(int), top - 1)
                      for n, top in ((m.ny, self.grid.ny), (m.nx, self.grid.nx)))
        for k, view in zip(self.layers, self.crowd(net)):
            out[m.li[k]] = np.where(view[rows][:, cols], np.float32(cost), np.float32(0))
        return out


def _nearest_first(groups: list[list[tuple[float, float]]]) -> list[int]:
    """The pieces in the order a spanning tree from the first takes them."""
    order, rest = [0], set(range(1, len(groups)))
    gap = {k: math.inf for k in rest}
    last = 0
    while rest:
        for k in rest:
            gap[k] = min(gap[k], min(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a in groups[k] for b in groups[last]))
        last = min(rest, key=lambda k: (gap[k], k))
        order.append(last)
        rest.discard(last)
    return order


def plan(board: Board, nets: list[str], box: tuple[float, float, float, float], *, rules: Path | None = None, policy: Policy | None = None,
         policies: dict[str, Policy] | None = None, feeds: dict[str, Branches] | None = None, res: float = 0.125, rounds: int = 400,
         seconds: float = 60.0, first: tuple[str, ...] = (), planes: tuple[str, ...] = (), after: Plan | None = None, slack: float = SLACK_MM, stout: bool = False, **prices: float) -> Plan | None:
    """The plan of these nets on the board as it is, or None without the native library. `first`: nets laid before the others in
    the first round (they get the straight ways). `planes`: nets that have a plane: each of their surface-mount pads is a net of its own
    here, named net#part.pad (Plan.net gives the net's name), and ends on a via into the plane or on copper that is joined to it. `after`: a plan on a coarser grid, near whose ways these are looked
    for (LANE_MM; wider each round): what fits on the coarse grid but for a hair is brought clear on a fine one. `stout`: at its pads a
    net is as wide as they let it in, not only as wide as it has to be."""
    base, policies, feeds = policy or Policy(), policies or {}, feeds or {}
    board = mark(board, rules)
    if (rule := of(board)) is not None and rule.nets & {*nets, *planes}:
        return None             # shortcut: one wall for all nets here, so the mains side goes without a plan, before the rest
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    m = Map(board, box, spec if isinstance(spec, dict) else {}, res)
    use = [k for k in m.layers if k not in board.plane_layers and (base.layers is None or k in base.layers)]
    if not use:
        return None
    pieces = _pieces(Layout(board), True)
    at = {k: n for n, k in enumerate(use)}
    flat = lambda layer, x, y: (at[layer], *m.ij(x, y))  # noqa: E731
    members: dict[str, dict[int, list[Any]]] = {n: {} for n in (*nets, *planes)}
    for node, p in enumerate(board.pads):
        if p.net in members and (p.drilled or not p.via) and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]:
            members[p.net].setdefault(pieces[node], []).append(p)
    for k, s in enumerate(board.segments):
        if s.net in members and s.layer in at:
            members[s.net].setdefault(pieces[len(board.pads) + k], []).append(s)
    alias: dict[str, str] = {}
    inside: dict[int, list[tuple[int, int, int]]] = {}       # a thermal pad: the cells in it a trace may end on, off its vias
    for net in planes:
        for q in board.pads:
            if q.net == net and not q.via and q.layers is not None and _narrow_side(q) > 1.0:
                stops = [v.at for v in board.pads if v.via and v.net == net and distance(Shape((v.at,)), q.shape) <= 0.0]
                i0, j0 = m.ij(q.shape.box[0], q.shape.box[1])
                i1, j1 = m.ij(q.shape.box[2], q.shape.box[3])
                rim = Shape((*q.shape.points, q.shape.points[0])) if q.shape.filled else None
                inside[id(q)] = [(at[x], i, j) for x in q.layers if x in at for i in range(i0, i1 + 1) for j in range(j0, j1 + 1) for p in (m.xy(i, j),)
                                 if rim is not None and point_in_polygon(p, q.shape.points) and distance(Shape((p,)), rim) >= base.width / 2
                                 and all(math.dist(p, v) > base.via_pad / 2 + base.width / 2 + 0.02 for v in stops)] if stops else []
        # a thermal pad is reached between its vias, not on one: their middles lie off the grid
        held = [q.shape for q in board.pads if q.net == net and inside.get(id(q))]
        drilled = [q for g in members[net].values() if any(getattr(q, "layers", 0) is None for q in g) for q in g
                   if not (getattr(q, "via", False) and any(distance(Shape((q.at,)), pad) <= 0.0 for pad in held))]
        for g in members.pop(net).values():
            if not any(getattr(q, "layers", 0) is None for q in g) and any(hasattr(q, "at") for q in g):
                pin = next(q for q in g if hasattr(q, "at"))
                alias[name := f"{net}#{pin.owner}.{pin.number}"] = net
                here_ = [q for q in drilled if math.dist(q.at if hasattr(q, "at") else q.a, pin.at) < 4.0]
                members[name] = {0: here_, 1: g} if here_ else {1: g}
    names, ids, necks, reach, vias, firsts, piece, cells, take, half = [], [], [], [], [], [0], [0], [], [], []
    joints: dict[str, list[float]] = {}
    span = {n: sum(np.ptp([q.at if hasattr(q, "at") else q.a for g in gs.values() for q in g], axis=0)) if gs else 0.0 for n, gs in members.items()}
    for net in sorted(members, key=lambda n: (n not in first, -span[n], n)):
        real = alias.get(net, net)
        groups = [members[net].get(0, []), members[net][1]] if net in alias else sorted(members[net].values(), key=len, reverse=True)
        if len(groups) < 2:
            continue
        pol = policies.get(real, base)
        spots = [[q.at if hasattr(q, "at") else q.a for q in g] for g in groups]
        carried = feeds[net].order([[(f"{q.owner}.{q.number}", q.at, (q.shape.box[2] - q.shape.box[0]) * (q.shape.box[3] - q.shape.box[1]))
                                     if hasattr(q, "at") else ("", q.a, 0.0) for q in g] for g in groups]) if net in feeds else None
        if net in alias:
            order, widths = [0, 1], [pol.width] * 2
        elif carried is None:
            order, widths = _nearest_first(spots), [pol.width] * len(groups)
        else:
            order = carried[0]
            widths = [min(pol.width, max(feeds[net].width(a) if a > 0 else 0.0, 0.5, base.width)) for a in carried[1]]
        names.append(net)
        ids.append(m.nid(real))
        def takes(q: Any) -> float:
            """The widest trace that comes into this pad: a hair under its width, and what its neighbours leave room for."""
            if not hasattr(q, "at") or q.via:
                return math.inf
            wide = _narrow_side(q) - 0.02
            _, i, j = flat(use[0], *q.at)
            for x in use:
                if q.on(x) and 0 <= i < m.ny and 0 <= j < m.nx:
                    L = m.li[x]
                    wide = min(wide, 2 * (float((m.d2 if m.n1[L, i, j] == m.nid(real) else m.d1)[L, i, j]) - m.space - MARGIN + slack) - 0.01)
            return max(wide, 0.0)

        vias.append(pol.via_pad / 2)
        joints[net] = [widths[k] for k in order]
        amps = [carried[1][k] for k in order] if carried is not None else [0.0] * len(order)
        ways_in = [[takes(q) for q in groups[k]] for k in order]
        slim = min((t for row in ways_in for t in row), default=0.0)       # inf: copper that is no pad lets in all there is
        slim = slim if math.isfinite(slim) else pol.width
        for n, k in enumerate(order):
            # A signal narrows as its finest pin asks, near any of its pads. Where the current is declared, a joint may run anywhere at
            # the width that carries it; one that carries more than its pads let in narrows beside those pads, as far as it stays cool.
            least, far = min(pol.width, NECK_WIDTH_MM), pol.neck or 1.0
            if net not in feeds:
                neck = max(least, slim)
            else:
                ends = min(pol.width, max(ways_in[n], default=math.inf), max((t for row in ways_in[:n] for t in row), default=math.inf))
                neck = max(least, ends if ends <= 0.3 or ends >= STOUT_MM or stout else max(0.3, 0.6 * ends))
                cool = max(least, math.ceil(feeds[net].width(amps[n]) / 0.025 - 1e-6) * 0.025 if amps[n] > 0 else 0.0)
                if cool <= neck and not stout:
                    neck, far = cool, 0.0
                elif amps[n] > 0:
                    far = max(far, min(3.0, math.sqrt(feeds[net].rise / 2 / neck_rise_c(min(amps[n], feeds[net].total), neck, 1.0, feeds[net].copper, 1))))
            neck = min(math.floor(neck / (2 * native.SIZE_MM) + 1e-6) * 2 * native.SIZE_MM, widths[k])      # what is kept free is what is laid
            necks.append(neck / 2)
            reach.append(far)
            for q, wide in zip(groups[k], ways_in[n]):
                if net in feeds and wide < 0.8 * max(ways_in[n]):
                    continue                   # a piece is entered at its widest pads
                before = len(cells)
                if inside.get(id(q)):
                    cells += inside[id(q)]
                elif hasattr(q, "at"):
                    cells += [flat(x, *q.at) for x in (use if q.layers is None or q.via else [x for x in q.layers if x in at])]
                else:
                    steps = max(1, int(math.dist(q.a, q.b) / res))
                    cells += [flat(q.layer, q.a[0] + (q.b[0] - q.a[0]) * t / steps, q.a[1] + (q.b[1] - q.a[1]) * t / steps) for t in range(steps + 1)]
                take += [min(wide, 99.0) / 2 if net in feeds else 0.0] * (len(cells) - before)
            piece.append(len(cells))
            half.append(widths[k] / 2)
        firsts.append(len(half))
    if not names:
        return Plan(m, use, {}, {}, {}, [], 0, {})
    here = [m.li[k] for k in use]
    mates = {a: b for pair in _pairs(board, sorted(set(members) - set(alias))) for a, b in (pair[:2], pair[1::-1])}
    only = np.full((m.ny, m.nx), -1, np.int32)
    for _name, pad in _thermal_pads(board, data):
        i0, i1, j0, j1 = m._window(pad.shape.box, base.width / 2 + m.space)
        only[i0:i1 + 1, j0:j1 + 1][m._dist(pad.shape, i0, i1, j0, j1) < base.width / 2 + m.space] = m.nid(pad.net)
    # copper much wider than one of the net's own pins comes to it by a neck, not over it
    tight = np.full((len(use), m.ny, m.nx), -1, np.int32)
    for q in board.pads:
        wide = policies.get(q.net, base).width if q.net in members and not q.via else 0.0
        if _narrow_side(q) < SLIM * wide:
            i0, i1, j0, j1 = m._window(q.shape.box, wide / 2 + m.res)
            near = m._dist(q.shape, i0, i1, j0, j1) < wide / 2 + m.res
            for x in use:
                if q.on(x):
                    tight[at[x], i0:i1 + 1, j0:j1 + 1][near] = m.nid(q.net)
    sizes = sorted({(policies.get(alias.get(n, n), base).via_pad, policies.get(alias.get(n, n), base).via_drill) for n in names})
    vshut = np.stack([(m.holes < drill / 2 + m.hole_hole + MARGIN) | (m.pads < pad / 2 + m.via_pad_gap + MARGIN) for pad, drill in sizes])
    if m.ink is not None:
        vshut |= np.stack([m.ink < pad / 2 + INK_MM for pad, _ in sizes])
    if m.keep is not None:                  # a via goes through every layer, those not planned on too
        vshut |= np.stack([m.keep.min(axis=0) < pad / 2 + MARGIN for pad, _ in sizes])
    # between two cells a slanted trace passes a corner a little closer than at either
    hair = min(0.004, m.res / 12) if after is not None else 0.0
    # a keep-out as copper of nobody that far off: a wide trace and a via keep out of it by their own width
    d1, d2 = (d[here] - hair if m.keep is None else np.minimum(d[here] - hair, m.keep[here] + m.space).astype(np.float32) for d in (m.d1, m.d2))
    shut = np.zeros((len(use), m.ny, m.nx), bool) if m.keep is None else m.keep[here] < base.width / 2 + MARGIN
    if rule is not None:                    # the gap to the mains side, likewise
        wall = m.barrier(0, 0)[0]
        d1, d2 = (np.minimum(d, wall).astype(np.float32) for d in (d1, d2))
        shut = shut | (wall < base.width / 2 + m.space + MARGIN)
        vshut |= np.stack([wall < pad / 2 + m.space + MARGIN for pad, _ in sizes])
    grid = np.array([(L * m.ny + min(max(i, 0), m.ny - 1)) * m.nx + min(max(j, 0), m.nx - 1) for L, i, j in cells], np.int32)
    meek = np.zeros(max(ids) + 1, np.uint8)            # beside a switching node the cells are shut to the signals that have no pad there
    if m.hush is not None:
        loud = m.hush[here] < base.via_pad / 2 + m.space + MARGIN
        shut = shut | loud.astype(np.uint8) * 2
        for k, net in enumerate(names):
            meek[ids[k]] = net in m.meek and not loud.reshape(-1)[grid[piece[firsts[k]]:piece[firsts[k + 1]]]].any()
    lanes = None
    if after is not None:
        lanes = []
        for name in names:
            rows = [(at[layer], *m.ij(*after.grid.xy(i, j))) for w in after.ways.get(name, []) for layer, i, j in w.cells if layer in at]
            lanes.append(np.array([(L * m.ny + min(max(i, 0), m.ny - 1)) * m.nx + min(max(j, 0), m.nx - 1) for L, i, j in rows], np.int32))
    got = native.plan(d1, d2, m.n1[here], shut, meek, only, tight, vshut, moves(m, base)[here], base.turn_cost / res, base.via_cost / res,
                      m.space + MARGIN - slack, base.width / 2, res, ids, vias, firsts, piece, grid, take, half, necks, reach, [names.index(mates[n]) if mates.get(n) in names else -1 for n in names], [n in alias for n in names],
                      [sizes.index((policies.get(alias.get(n, n), base).via_pad, policies.get(alias.get(n, n), base).via_drill)) for n in names], base.width + m.space + 2 * MARGIN, lanes, LANE_MM,
                      rounds, seconds, **prices)
    if got is None:
        return None
    ways, rooms, state, trail, expanded = got
    size = m.ny * m.nx
    out = {}
    for k, net in enumerate(names):
        out[net] = [Way(w, 2 * necks[q], [(use[c // size], (c % size) // m.nx, c % m.nx) for c in (ways[q] & (THIN - 1)).tolist()], (ways[q] >= THIN).tolist())
                    for q, w in zip(range(firsts[k], firsts[k + 1]), joints[net]) if len(ways[q])]
    return Plan(m, use, out, dict(zip(names, rooms)), dict(zip(names, state)), trail, expanded, alias)


# ---- the plan as copper

SAMPLE_MM = 0.5          # how close the places on a joint lie that are tried when what it ended on has moved
TAP_MM = 0.15            # how far the via of a plane's pad may be moved to stand on the line of its trace
PAIR_MM = 3.0            # two lines of a pair that run beside each other for less are laid each for itself
PAIR_LOOSE_MM = 0.12     # and beside is: no further apart than the gap and this
REACH_MM = 3.0           # how far from them the net's copper is looked for


class _Laid:
    """The nets' copper in a clearance space, a net at a time to take off and lay again."""

    def __init__(self, space: FabSpace) -> None:
        self.space = space
        self.items: dict[str, list[tuple[int, int]]] = {}
        self.holes: dict[str, list[int]] = {}

    def lay(self, name: str, parts: list[Route]) -> None:
        space, items, holes = self.space, self.items.setdefault(name, []), self.holes.setdefault(name, [])
        for r in parts:
            net = r.net
            for a, b, layer in zip(r.points, r.points[1:], r.layers):
                space.add(layer, Shape((a, b) if a != b else (a,), r.width / 2), net, "trace")
                items.append((layer, len(space.items[layer]) - 1))
            for v in r.vias:
                for layer in space.layers:
                    space.add(layer, Shape((v,), r.via_pad / 2), net, "via")
                    items.append((layer, len(space.items[layer]) - 1))
                space.add_via(v, r.via_drill, net)
                holes.append(len(space.holes) - 1)

    def lift(self, net: str) -> None:
        for layer, k in self.items.pop(net, ()):
            self.space.drop(layer, k)
        for k in self.holes.pop(net, ()):
            self.space.drop(-1, k)


def _parts(way: Way, m: Map, net: str, pol: Policy, pads: list[Pad]) -> list[Route]:
    """The way's cells as routes: one for each stretch of one width between two pads of the net."""
    vias = {m.ij(*q.at): q.at for q in pads if q.via}         # a joint that ends on a via ends on its middle
    at = [vias.get((i, j), m.xy(i, j)) if k in (0, len(way.cells) - 1) else m.xy(i, j) for k, (_, i, j) in enumerate(way.cells)]
    on_pad: dict[int, Pad] = {}
    middle: dict[int, Pad] = {}                 # cells on the middle of a pad of the net
    for k, (layer, i, j) in enumerate(way.cells):
        on = next((q for q in pads if not q.via and q.on(layer) and distance(Shape((at[k],)), q.shape) <= 0.0), None)
        if on is not None:
            on_pad[k] = on
            if m.ij(*on.at) == (i, j):
                middle[k] = on
    thin = list(way.thin)
    for k, beside in ((0, 1), (len(thin) - 1, -2)):      # the planner starts and ends at the neck's width: no matter on a pad as wide as the trace
        if len(thin) > 1 and thin[k] and not thin[beside] and k in on_pad and _narrow_side(on_pad[k]) >= way.width:
            thin[k] = False
    runs: list[list[int]] = []                  # stretches of one width; a wide one too short to matter stays thin
    for k in range(len(thin)):
        if runs and thin[runs[-1][-1]] == thin[k]:
            runs[-1].append(k)
        else:
            runs.append([k])
    for r in runs if len(runs) > 1 else []:
        if not thin[r[0]] and len(r) * m.res < 1.0:
            for k in r:
                thin[k] = True
    # a wide stretch goes from its first wide cell to its last
    turns = {k if thin[k - 1] else k - 1 for k in range(1, len(at)) if thin[k] != thin[k - 1]} | {k for k in middle if at[k] != at[k - 1]}
    cuts = [0, *sorted(k for k in turns if 0 < k < len(at) - 1), len(at) - 1]
    out = []
    for a, b in zip(cuts, cuts[1:]):
        width = way.neck if any(thin[a:b + 1]) else way.width
        pts, lays, vias = [at[a]], [], []
        if a in middle and math.dist(middle[a].at, at[a]) > 1e-6:       # in the pad, to its middle: the cells are what is known to be clear
            pts, lays = [middle[a].at, at[a]], [way.cells[a][0]]
        for k in range(a + 1, b + 1):
            layer = way.cells[k][0]
            if at[k] == at[k - 1]:
                vias.append(at[k])
                continue
            p = at[k]
            if len(pts) > 1 and lays[-1] == layer and pts[-1] not in vias and direction(pts[-2], pts[-1]) is not None \
                    and direction(pts[-2], pts[-1]) == direction(pts[-1], p):
                pts[-1] = p
            else:
                pts.append(p)
                lays.append(layer)
        if b in middle and math.dist(middle[b].at, at[b]) > 1e-6:
            pts.append(middle[b].at)
            lays.append(way.cells[b][0])
        if lays or vias:
            out.append(Route(net, width, pts, lays, vias, pol.via_pad, pol.via_drill))
    return out


def _fitted(space: FabSpace, parts: list[Route], net: str, least: float) -> list[Route]:
    """The parts, each that is too wide somewhere as wide there as it may be: the planner does not judge a trace on its own net's pad, where a
    neighbour or a keep-out may stand nearer than the trace is wide."""
    from .fatten import _wider
    out = []
    for r in parts:
        if r.layers and r.width > least and not _sound(space, [r], net):
            thin = dataclasses.replace(r, width=least)
            out += _wider(space, thin, r.width, [], 0.2, (1.0, 0.85, 0.7, 0.55, 0.45, 0.35)) if _sound(space, [thin], net) else [r]
        else:
            out.append(r)
    return out


def _length(parts: list[Route]) -> float:
    return sum(math.dist(a, b) for r in parts for a, b in zip(r.points, r.points[1:]))


def _foot(p: Point, a: Point, b: Point) -> Point:
    """The point of the segment a-b nearest to p."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = dx * dx + dy * dy
    t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n))
    return (a[0] + t * dx, a[1] + t * dy)


def _ends_on(p: Point, layer: int, pads: list[Pad], segs: list[tuple[Point, Point, int]]) -> bool:
    return any(math.dist(p, q.at) < 1e-3 and (q.via or q.on(layer)) for q in pads) or any(
        lay == layer and math.dist(p, _foot(p, a, b)) < 0.02 for a, b, lay in segs)


def _tied(space: FabSpace, parts: list[Route], pads: list[Pad], segs: list[tuple[Point, Point, int]], net: str) -> list[Route] | None:
    """The joint with its end on the net's copper as it lies now: cut short where a clear way of 0, 45 and 90 degrees leaves it for a
    trace, a via or a pad of the net joined before, the whole of it as short as that comes. None when there is none."""
    last = parts[-1]
    if not last.layers:
        return parts if _ends_on(last.points[-1], -1, pads, segs) else None
    if _ends_on(last.points[-1], last.layers[-1], pads, segs):
        return parts
    def onto(r: Route, k: int, p: Point, layer: int, reach: float, most: float) -> tuple[float, Route] | None:
        """The route cut at p on its segment k, and the shortest clear way (under `most`) from there on to the net's copper."""
        found: tuple[float, Route] | None = None
        spots = [_foot(p, c, d) for c, d, lay in segs if lay == layer] + [q.at for q in pads if q.via or q.on(layer)]
        for q in sorted((q for q in spots if math.dist(p, q) <= reach), key=lambda q: math.dist(p, q))[:4]:
            if math.dist(p, q) >= (most if found is None else found[0]):
                break
            for way in ([[p]] if math.dist(p, q) < 1e-6 else links(p, q)):
                cost = sum(math.dist(x, y) for x, y in zip(way, way[1:]))
                if cost < (most if found is None else found[0]) and all(
                        space.segment_ok(Shape((x, y), r.width / 2), layer, net) for x, y in zip(way, way[1:])):
                    pts = r.points[:k + 1] + [x for x in way if math.dist(x, r.points[k]) > 1e-6]
                    found = cost, Route(net, r.width, pts, r.layers[:k] + [layer] * (len(pts) - k - 1),
                                        [v for v in r.vias if v in r.points[:k + 1]], r.via_pad, r.via_drill)
        return found

    # what it ended on has mostly moved by a hair: from the last bend, or the end itself, straight on to it
    near = [x for k in range(max(0, len(last.layers) - 2), len(last.layers)) for p in (last.points[k], last.points[k + 1])
            if (x := onto(last, k, p, last.layers[k], 1.0, math.inf)) is not None]
    if near:
        cut = min(near, key=lambda x: _length([x[1]]))[1]
        return [*parts[:-1], *([cut] if cut.layers else [])]
    best: tuple[float, list[Route]] | None = None
    gone = 0.0
    for n, r in enumerate(parts):
        for k, (a, b, layer) in enumerate(zip(r.points, r.points[1:], r.layers)):
            size = math.dist(a, b)
            steps = max(1, int(size / SAMPLE_MM))
            for s in range(steps + 1):
                so_far = gone + size * s / steps
                if best is not None and so_far >= best[0]:
                    break
                p = (a[0] + (b[0] - a[0]) * s / steps, a[1] + (b[1] - a[1]) * s / steps)
                got = onto(r, k, p, layer, REACH_MM, math.inf if best is None else best[0] - so_far)
                if got is not None:
                    best = so_far + got[0], [*parts[:n], *([got[1]] if got[1].layers else [])]
            gone += size
    return best[1] if best is not None else None


def _sound(space: FabSpace, parts: list[Route], net: str) -> bool:
    return all(space.segment_ok(Shape((a, b), r.width / 2), layer, net) for r in parts for a, b, layer in zip(r.points, r.points[1:], r.layers)) \
        and all(space.via_ok(v, r.via_pad, r.via_drill, net) for r in parts for v in r.vias)


def _tap_on_axis(space: FabSpace, r: Route) -> Route:
    """A plane pad's way to its via, the via moved off the grid onto the line of an earlier run, so that the run ends on its centre with
    no hair of a piece before it (PCB-VIAJOINT). Only for a via into a plane: nothing else hangs on where it stands."""
    if len(r.points) < 3 or len(r.vias) != 1 or len(set(r.layers)) != 1:
        return r
    flip = math.dist(r.vias[0], r.points[0]) < 1e-6
    pts, v = r.points[::-1] if flip else list(r.points), r.vias[0]
    if math.dist(pts[-1], v) > 1e-6:
        return r
    for k in range(len(pts) - 2):
        a, b = pts[k], pts[k + 1]
        n = math.dist(a, b)
        if direction(a, b) is None:
            continue
        along = ((v[0] - a[0]) * (b[0] - a[0]) + (v[1] - a[1]) * (b[1] - a[1])) / n
        x = (round(a[0] + (b[0] - a[0]) / n * along, 4), round(a[1] + (b[1] - a[1]) / n * along, 4))
        if along <= 0 or math.dist(x, v) > TAP_MM:
            continue
        new = [*pts[:k + 1], x]
        moved = dataclasses.replace(r, points=new[::-1] if flip else new, layers=r.layers[:k + 1], vias=[x])
        if _sound(space, [moved], r.net):
            return moved
    return r


def parted(space: float, r: Route, mate: list[tuple[Point, Point, int, float]]) -> float:
    """How long r runs further from the other line of its pair than the two are laid."""
    far = 0.0
    for a, b, layer in zip(r.points, r.points[1:], r.layers):
        n = max(1, round(math.dist(a, b) / 0.2))
        for k in range(n):
            p = (a[0] + (b[0] - a[0]) * (k + 0.5) / n, a[1] + (b[1] - a[1]) * (k + 0.5) / n)
            if not any(lay == layer and math.dist(p, _foot(p, c, d)) <= (r.width + w) / 2 + space + PAIR_LOOSE_MM for c, d, lay, w in mate):
                far += math.dist(a, b) / n
    return far


def _along(space: FabSpace, r: Route, mate: list[tuple[Point, Point, int, float]], pads: list[Pad], segs: list[tuple[Point, Point, int]]) -> Route | None:
    """The way of a line of a pair with the stretch beside the other line left as planned, only its two ends laid straighter: each line
    laid straighter for itself, the two part. None when they run together for less than PAIR_MM."""
    def near(a: Point, b: Point, layer: int) -> bool:
        spots = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for t in (0.1, 0.5, 0.9)]
        return all(any(lay == layer and math.dist(p, _foot(p, c, d)) <= (r.width + w) / 2 + space.space + PAIR_LOOSE_MM for c, d, lay, w in mate) for p in spots)

    side = [k for k, (a, b, layer) in enumerate(zip(r.points, r.points[1:], r.layers)) if near(a, b, layer)]
    if sum(math.dist(r.points[k], r.points[k + 1]) for k in side) < PAIR_MM:
        return None
    first, last = side[0], side[-1] + 1
    pts, lays = list(r.points), list(r.layers)
    for a, b in ((last, len(pts) - 1), (0, first)):              # the far end first: the numbers before it stay
        if b - a < 2:
            continue
        end = Route(r.net, r.width, pts[a:b + 1], lays[a:b], [v for v in r.vias if v in pts[a:b + 1]], r.via_pad, r.via_drill)
        new = _clean(space, end, pads, segs)
        whole = [*pts[:a], *new.points, *pts[b + 1:]]
        turn = [direction(p, q) for p, q in zip(whole, whole[1:])]
        bend = lambda k: 0 < k < len(turn) and (turn[k] is None or turn[k - 1] is None or min((turn[k] - turn[k - 1]) % 8, (turn[k - 1] - turn[k]) % 8) > 1)  # noqa: E731
        if not _sound(space, [new], r.net) or bend(a) or bend(a + len(new.points) - 1):
            continue
        pts, lays = whole, [*lays[:a], *new.layers, *lays[b:]]
    return dataclasses.replace(r, points=pts, layers=lays)


def realize(whole: Plan, board: Board, box: tuple[float, float, float, float], spec: dict[str, Any], base: Policy,
            policies: dict[str, Policy], passes: int = 1) -> dict[str, list[Route]]:
    """The planned ways as traces: every net clear of every other from the start (the plan is), each laid straighter in turn with
    all the others round it (cleanup.clean_run, as route() does with a way it has found), `passes` times over. A net that comes
    out unsound is left out, for route() to lay."""
    space = FabSpace(board, spec, box)
    laid = _Laid(space)
    real = {name: whole.alias.get(name, name) for name in whole.ways}
    pads = {net: [p for p in board.pads if p.net == net and (p.drilled or not p.via)] for net in set(real.values())}
    own = {net: [(s.a, s.b, s.layer) for s in board.segments if s.net == net] for net in set(real.values())}
    # tried: the joints a net is laid with, in order
    joints = {name: [_parts(w, whole.grid, real[name], policies.get(real[name], base), pads[real[name]]) for w in ways]
              for name, ways in whole.ways.items() if whole.state[name] == 0}
    for net, js in joints.items():
        laid.lay(net, [r for j in js for r in j])
    for name in list(joints):
        laid.lift(name)
        joints[name] = [_fitted(space, j, real[name], min(base.width, NECK_WIDTH_MM)) for j in joints[name]]
        laid.lay(name, [r for j in joints[name] for r in j])
    raw = dict(joints)
    beside = {n: [(a, b, layer, r.width) for j in joints[m] for r in j for a, b, layer in zip(r.points, r.points[1:], r.layers)]
              for pair in _pairs(board, sorted(joints)) for n, m in (pair[:2], pair[1::-1])}       # the other line of the net's pair, as planned
    for _ in range(passes):
        for name in list(joints):
            net, pol = real[name], policies.get(real[name], base)
            laid.lift(name)
            mine, segs, out = list(pads[net]), list(own[net]), []
            for joint in joints[name]:
                # what it may end on: the pads it starts from are no place
                tied = _tied(space, joint, [q for q in mine if math.dist(q.at, joint[0].points[0]) > 1e-3], segs, net) if out else joint
                if tied is None:
                    break
                new = []
                for r in tied:
                    if r.layers and name in beside and (held := _along(space, r, beside[name], mine, segs)):
                        r = held
                    elif r.layers:
                        c = _snap_vias(space, _clean(space, r, mine, segs), mine, pol, segs)
                        r = c if _sound(space, [c], net) or not _sound(space, [r], net) else r
                        r = _tap_on_axis(space, r) if name in whole.alias else r
                        r = _off_middle(space, r, mine)
                    new.append(r)
                    segs += [(a, b, layer) for a, b, layer in zip(r.points, r.points[1:], r.layers)]
                    mine += [Pad("via", "", net, None, Shape((v,), r.via_pad / 2), v, hole=r.via_drill, via=True) for v in r.vias]
                out.append(new)
            else:
                if _sound(space, [r for j in out for r in j], net):
                    joints[name] = out
            laid.lay(name, [r for j in joints[name] for r in j])
    # a net the straightening left in pieces is laid as planned, and what is still not sound or not whole is left to the router
    for last in (False, True):
        whole_of = _pieces(Layout(apply(board, [_edit(r, base) for js in joints.values() for j in js for r in j])), True)
        for name in list(joints):
            net = real[name]
            laid.lift(name)
            fine = _sound(space, [r for j in joints[name] for r in j], net)
            if net == name and fine:
                fine = len({whole_of[k] for k, p in enumerate(board.pads) if p.net == net and (p.drilled or not p.via)}) == 1
            if not fine:
                if last or joints[name] is raw[name]:
                    del joints[name]
                    continue
                joints[name] = raw[name]
            laid.lay(name, [r for j in joints[name] for r in j])
    return {name: [r for j in js for r in j] for name, js in joints.items()}


def _on_pads(board: Board, was: Route, new: Route) -> bool:
    """Each end that lay on a pad with its centre still does: copper that only grazes the pad is no joint, and a supply
    that came to its capacitor is not to join the capacitor's way to the pin."""
    return all(distance(Shape((q,)), p.shape) <= 0.0
               for o, q in ((was.points[0], new.points[0]), (was.points[-1], new.points[-1])) for p in board.pads if p.net == was.net and not p.via and distance(Shape((o,)), p.shape) <= 0.0)


def _beside_chains(board: Board, r: Route, others: list[Route]) -> float:
    """How far r's copper lies on that of the ways through the net's capacitors (or, r being one, on the others) outside the net's pads, in mm: a
    supply that meets such a way there reaches the pin past the capacitor."""
    near = [q for q in others if q.layers and (q.chain or r.chain)]
    if not near:
        return 0.0
    x0, y0, x1, y1 = (f(p[k] for p in r.points) for f, k in ((min, 0), (min, 1), (max, 0), (max, 1)))
    pads = [p for p in board.pads if p.net == r.net and not p.via]
    step, long = 0.1, 0.0
    for q in near:
        reach = (r.width + q.width) / 2
        for a, b, layer in zip(q.points, q.points[1:], q.layers):
            if min(a[0], b[0]) > x1 + reach or max(a[0], b[0]) < x0 - reach or min(a[1], b[1]) > y1 + reach or max(a[1], b[1]) < y0 - reach:
                continue
            n = max(1, round(math.dist(a, b) / step))
            for k in range(n + 1):
                spot = Shape(((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n),))
                if any(m == layer and distance(spot, Shape((c, d))) < reach for c, d, m in zip(r.points, r.points[1:], r.layers)) \
                        and all(distance(spot, p.shape) > 0.0 for p in pads if p.on(layer)):
                    long += step
    # nor on a pin at the end of such a way, unless it is r's own end
    ends = [(p, q.layers[k]) for q in near if q.chain for p, k in ((q.points[0], 0), (q.points[-1], -1))]
    for p in pads:
        if any(p.on(layer) and distance(p.shape, Shape((at,))) <= 0.0 for at, layer in ends) and not any(distance(p.shape, Shape((at,))) <= 0.0 for at in (r.points[0], r.points[-1])):
            long += sum(math.dist(a, b) for a, b, layer in zip(r.points, r.points[1:], r.layers) if p.on(layer) and distance(Shape((a, b), r.width / 2), p.shape) <= 0.0)
    return long


def settle(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy) -> list[Route]:
    """Each trace drawn again among all the others as they stand at the end: straighter where a net that was in its way has moved since,
    its vias on its lines, its ends on the lines they keep. A trace that would not be clear stays as it is, and so does a line of a pair
    that would run a longer way apart from the other."""
    from .spare import LINE_MM
    space = FabSpace(board, spec, box)
    laid = _Laid(space)
    out = list(routes)
    for k, r in enumerate(out):
        laid.lay(str(k), [r])
    fixed = [p for p in board.pads if not p.via or p.drilled]
    other = {a: b for pair in _pairs(board, sorted({r.net for r in routes})) for a, b in (pair[:2], pair[1::-1])}

    def pieces(net: str, k: int, r: Route) -> tuple[int, int]:
        """The pieces the net's copper is in with r as its k-th trace, and those its middle lines leave: round ends that graze each other are no joint."""
        alone = dataclasses.replace(board, pads=[p for p in fixed if p.net == net], segments=[s for s in board.segments if s.net == net], turns=[], pours=[])
        mine = [r if j == k else q for j, q in enumerate(out) if q.net == net]
        full, thin = (len(set(_pieces(Layout(apply(alone, [_edit(q, policy) for q in laid])), False))) for laid in (mine, [dataclasses.replace(q, width=LINE_MM) for q in mine]))
        return full, thin

    def let_go(r: Route, new: Route, others: list[Route]) -> bool:
        """An end of another trace of the net lay on this one and would stick out past it now (PCB-STUB)."""
        on = lambda way, p, layer: any(x == layer and distance(Shape((p,)), Shape((a, b), way.width / 2)) <= 0.0 for a, b, x in zip(way.points, way.points[1:], way.layers))  # noqa: E731
        return any(on(r, p, layer) and not on(new, p, layer) for o in others if o.layers for p, layer in ((o.points[0], o.layers[0]), (o.points[-1], o.layers[-1]))
                   if not any(q.on(layer) and distance(Shape((p,)), q.shape) <= 0.0 for q in fixed if q.net == r.net))

    for _ in range(2):
        moved = 0
        for k, r in enumerate(out):
            if not r.layers:
                continue
            laid.lift(str(k))
            others = [(j, q) for j, q in enumerate(out) if q.net == r.net and j != k]
            mine = [p for p in fixed if p.net == r.net] + [Pad("via", "", r.net, None, Shape((v,), (q.via_pad or policy.via_pad) / 2), v, hole=q.via_drill or policy.via_drill, via=True)
                                                           for _j, q in others for v in q.vias]
            segs = [(p, q, layer) for _j, o in others for p, q, layer in zip(o.points, o.points[1:], o.layers)] + [(s.a, s.b, s.layer) for s in board.segments if s.net == r.net]
            pol = dataclasses.replace(policy, width=r.width, via_pad=r.via_pad or policy.via_pad, via_drill=r.via_drill or policy.via_drill)
            mates = [q for _j, q in others]
            line = [(p, q, layer, o.width) for o in out if r.net in other and o.net == other[r.net] for p, q, layer in zip(o.points, o.points[1:], o.layers)]
            for clean in (_clean(space, r, mine, segs), _along(space, r, line, mine, segs) if line else None):
                new = _off_middle(space, _snap_vias(space, clean, mine, pol, segs), mine) if clean else r
                if (new.points != r.points and _on_pads(board, r, new) and not let_go(r, new, mates) and _sound(space, [new], r.net) and _beside_chains(board, new, mates) <= _beside_chains(board, r, mates) + 1e-6
                        and (not line or parted(space.space, new, line) <= parted(space.space, r, line) + 1e-6) and all(a <= b for a, b in zip(pieces(r.net, k, new), pieces(r.net, k, r)))):
                    out[k], moved = new, moved + 1
                    break
            laid.lay(str(k), [out[k]])
        if not moved:
            break
    return out
