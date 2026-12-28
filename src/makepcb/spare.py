"""Copper without a job taken off finished routing (what PCB-APPENDIX finds): a second way between pads the net joins already, an end that runs on
past the last thing it joins, a round end that looks out over the far edge of a narrow pin. A net keeps every joint between its pads; the
wider of two ways stays, a supply's way through its capacitor before any other."""
from __future__ import annotations

import dataclasses
import math
from collections import defaultdict

from .board_gates import Layout, _pieces, pad_entry
from easyeda_conv.board_reader import Board, Pad
from .cleanup import apply
from easyeda_conv.geom import Point, Shape, distance
from .pour_fill import refill
from .router import Policy, Route, _edit

ON_MM = 1e-3
LINE_MM = 0.002          # a trace this thin touches what its centre line reaches
NECK_MM = 0.6             # how long a trace is as narrow as the pin it comes to
SLIMMEST_MM = 0.15        # no trace is made narrower than this
SLIMMER_MM = (0.175, 0.15)
THICK_MM = 0.3            # a supply's copper keeps its width: what may narrow is set where it is laid


def drop(board: Board, routes: list[Route], policy: Policy) -> list[Route]:
    """The routes that have a job, each as short as its job lets it be. The order of what stays is kept."""
    nets: dict[str, list[int]] = defaultdict(list)
    for k, r in enumerate(routes):
        nets[r.net].append(k)
    out: list[Route | None] = list(routes)
    deep = _in_the_plane(apply(board, [_edit(r, policy) for r in routes]))
    for net, mine in nets.items():
        reached = deep.get(net, set())
        alone = dataclasses.replace(board, pads=[p for p in board.pads if p.net == net], segments=[s for s in board.segments if s.net == net], turns=[], pours=[])

        def joined(trial: dict[int, Route | None]) -> tuple[frozenset[frozenset[int]], ...]:
            """Which of the net's pads hang together, by their copper and by the centre lines of it: a round end that only grazes a pad is no joint."""
            laid = [r for k in mine if (r := trial.get(k, out[k])) is not None]
            return groups(laid), groups([dataclasses.replace(r, width=LINE_MM) for r in laid])

        def groups(laid: list[Route]) -> frozenset[frozenset[int]]:
            """The vias that reach the net's plane hang together."""
            filled = apply(alone, [_edit(r, policy) for r in laid])
            piece = _pieces(Layout(filled), False)
            ties = {piece[i] for i, p in enumerate(filled.pads) if (p.via or p.hole) and _at(p.at) in reached}
            found: dict[int, set[int]] = defaultdict(set)
            for i, _p in enumerate(alone.pads):
                found[-1 if piece[i] in ties else piece[i]].add(i)
            return frozenset(map(frozenset, found.values()))

        want = joined({})
        # vias alone (under a thermal pad, tying planes) were put there for more than a joint
        for k in sorted((k for k in mine if routes[k].layers), key=lambda k: (routes[k].chain, routes[k].width, -_long(routes[k]))):
            if joined({k: None}) == want:
                out[k] = None
                continue
            for back in (False, True):
                r = _turned(out[k]) if back else out[k]
                best = r
                for cut in range(1, len(r.layers)):
                    short = _shorter(r, cut)
                    if _held(alone, [q for j in mine if j != k and (q := out[j]) is not None], r, short, reached) and joined({k: _turned(short) if back else short}) == want:
                        best = short
                out[k] = _turned(best) if back else best
    return [r for r in out if r is not None]


def tuck(board: Board, routes: list[Route]) -> list[Route]:
    """Each trace wider than the edge of the pin it comes to narrowed to it over its last NECK_MM, then each round end that looks out over the far
    edge of a narrow pin drawn back by as much."""
    return [_inside(board, r) for whole in routes for r in _necked(board, whole)]


def _necked(board: Board, r: Route) -> list[Route]:
    parts = [r]
    for back in (False, True) if r.layers else ():
        r = parts.pop()
        t = _turned(r) if back else r
        a, b = t.points[0], t.points[1]
        long = math.dist(a, b)
        pad = next((q for q in board.pads if q.net == r.net and not q.via and not q.hole and q.on(t.layers[0]) and distance(Shape((a,)), q.shape) <= 0.0), None)
        # as wide as the pin is across the way it is come to
        edge = 0.0
        if pad is not None and long > ON_MM:
            nx, ny = -(b[1] - a[1]) / long, (b[0] - a[0]) / long
            edge = sum(_reach(pad, a, s * nx, s * ny, r.width) for s in (1, -1))
        if not SLIMMEST_MM <= edge < r.width - ON_MM or r.width > THICK_MM:
            parts.append(r)
            continue
        # a pin with round corners takes less than it is wide
        slim = min((round(edge, 3), *(w for w in SLIMMER_MM if w < edge)), key=lambda w: (_entries(board, dataclasses.replace(t, width=w)), -w))
        if _long(t) <= 2 * NECK_MM:        # no room for two widths
            parts.append(dataclasses.replace(r, width=slim))
            continue
        k, run = 0, 0.0
        while k < len(t.layers) - 1 and t.layers[k + 1] == t.layers[0] and run + math.dist(t.points[k], t.points[k + 1]) < NECK_MM:
            run += math.dist(t.points[k], t.points[k + 1])
            k += 1
        p, q = t.points[k], t.points[k + 1]
        step = min(1.0, (NECK_MM - run) / max(math.dist(p, q), ON_MM))
        cut = (round(p[0] + (q[0] - p[0]) * step, 4), round(p[1] + (q[1] - p[1]) * step, 4)) if step < 1.0 else q
        neck = dataclasses.replace(t, width=slim, points=[*t.points[:k + 1], cut], layers=t.layers[:k + 1], vias=[])
        rest = dataclasses.replace(t, points=[cut, *t.points[k + 1:]], layers=t.layers[k:]) if step < 1.0 else dataclasses.replace(t, points=t.points[k + 1:], layers=t.layers[k + 1:])
        if any(math.dist(v, x) <= ON_MM for v in t.vias for x in neck.points) or not rest.layers:
            parts.append(r)
            continue
        parts += [neck, _turned(rest) if back else rest]
    return parts


def _entries(board: Board, r: Route) -> int:
    """What PCB-PADENTRY finds on the trace alone."""
    alone = dataclasses.replace(board, pads=[p for p in board.pads if p.net == r.net], segments=[], turns=[], pours=[])
    return len(pad_entry(Layout(apply(alone, [_edit(r, Policy())]))).findings)


def _reach(pad: Pad, p: Point, ux: float, uy: float, most: float) -> float:
    """How far the pad goes on from p."""
    far = 0.0
    while far < most and distance(Shape(((p[0] + ux * far, p[1] + uy * far),)), pad.shape) <= 0.0:
        far += 0.005
    return max(0.0, far - 0.005)


def _long(r: Route) -> float:
    return sum(math.dist(a, b) for a, b in zip(r.points, r.points[1:]))


def _turned(r: Route) -> Route:
    return dataclasses.replace(r, points=r.points[::-1], layers=r.layers[::-1])


def _shorter(r: Route, cut: int) -> Route:
    """r without its last `cut` pieces and the vias only they reach."""
    points, layers = r.points[:-cut], r.layers[:-cut]
    gone = [p for p in r.points[-cut:] if all(math.dist(p, q) > ON_MM for q in points)]
    vias = [v for v in r.vias if all(math.dist(v, p) > ON_MM for p in gone)]
    return dataclasses.replace(r, points=points, layers=layers, vias=vias)


def _at(p: Point) -> tuple[int, int]:
    return round(p[0] * 100), round(p[1] * 100)


def _in_the_plane(board: Board) -> dict[str, set[tuple[int, int]]]:
    """Net -> where its vias and through holes stand in the poured copper that most of them share. The others stand in a pocket the pour does not
    reach, between the vias of other nets: they join nothing."""
    nets = {p.net for p in board.pours if p.net}
    if not nets:
        return {}
    layout = Layout(refill(board, nets))
    islands: dict[str, list[tuple[set[int], set[int]]]] = defaultdict(list)       # the vias and the poured islands that hang together
    poured: dict[int, set[int]] = defaultdict(set)
    for node, island in layout.pour_links():
        if node < len(layout.board.pads) and (layout.board.pads[node].via or layout.board.pads[node].hole):
            poured[node].add(island)
    for node, into in poured.items():
        mine = islands[layout.board.pads[node].net or ""]
        met = [g for g in mine if g[1] & into]
        mine[:] = [g for g in mine if not g[1] & into] + [({node}.union(*(g[0] for g in met)), into.union(*(g[1] for g in met)))]
    return {net: {_at(layout.board.pads[node].at) for node in max(found, key=lambda g: len(g[0]))[0]} for net, found in islands.items()}


def _held(alone: Board, others: list[Route], was: Route, r: Route, reached: set[tuple[int, int]]) -> bool:
    """Does r's last point lie on something else of its net? What ended on a pad (`was`) ends on a pad or a via: a supply that came to its capacitor
    is not to end on the capacitor's way to the pin."""
    p, layer = r.points[-1], r.layers[-1]
    padded = any(q.on(was.layers[-1]) and distance(Shape((was.points[-1],)), q.shape) <= 0.0 for q in alone.pads if not q.via)
    spot = Shape((p,))
    if any(math.dist(v, p) <= ON_MM for v in r.vias):
        if _at(p) in reached:
            return True
        layer = None
    return any((layer is None or q.on(layer)) and distance(spot, q.shape) <= 0.0 for q in alone.pads) \
        or any(math.dist(v, p) <= ON_MM for q in others for v in q.vias) \
        or not padded and any(layer in (None, b) and distance(spot, Shape((x, y))) <= ON_MM for q in others for x, y, b in zip(q.points, q.points[1:], q.layers))


def _inside(board: Board, r: Route) -> Route:
    """r with an end that looks out over the far edge of its narrow pin drawn back by as much."""
    points = list(r.points)
    for at, near, layer in ((0, 1, r.layers[0]), (-1, -2, r.layers[-1])) if r.layers else ():
        end, before = points[at], points[near]
        long = math.dist(end, before)
        pad = next((q for q in board.pads if q.net == r.net and not q.via and q.on(layer) and distance(Shape((end,)), q.shape) <= 0.0), None)
        if pad is None or long < ON_MM or distance(Shape((before,)), pad.shape) <= 0.0:
            continue
        ux, uy = (end[0] - before[0]) / long, (end[1] - before[1]) / long
        over = 0.0
        while over < r.width / 2 and distance(Shape((_step(end, ux, uy, r.width / 2 - over),)), pad.shape) > 0.0:
            over += 0.005
        back = _step(end, -ux, -uy, over)
        if 0.0 < over < min(r.width / 2, long) and distance(Shape((back,)), pad.shape) <= 0.0:
            points[at] = back
    return dataclasses.replace(r, points=points)


def _step(p: Point, ux: float, uy: float, by: float) -> Point:
    return (round(p[0] + ux * by, 4), round(p[1] + uy * by, 4))
