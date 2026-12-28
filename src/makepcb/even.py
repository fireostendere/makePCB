"""A supply in one width from pad to pad (the owner, 2026-12-22: "the widths change for nothing"). It narrows only at a pin that takes no wider; anywhere
else what matters less (ranks.py: signals, pull-ups, a ground pad's way to its plane) makes room for it and is laid again round it."""
from __future__ import annotations

import dataclasses
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from .board_gates import DEFAULT_SUPPLY_WIDTH_MM, Layout, _pieces, is_ground, neck_rise_c
from easyeda_conv.board_reader import Board, Pad
from .cleanup import FabSpace, apply, direction
from .fatten import _amps, _bypassed, _key
from easyeda_conv.geom import Point, Shape, distance
from .plan import _Laid, _sound
from .ranks import SIGNAL, ranks
from .router import (MARGIN, NECK_MM, Map, Policy, Route, Search, _assemble, _clean, _crosses, _edit, _masks, _narrow_side, _off_middle, _pairs, _search, _snap_vias, _terminal_cells,
                     branches, route, supply_policies)
from .spare import LINE_MM

SAME_MM = 0.02           # widths no further apart are one
STEP_MM = 0.05
ROUND_MM = 3.0           # how far round a run another way for it is looked for
SLIGHT = 0.7             # a run no way takes at its width is narrower as a whole, but by no more than this
SHORT_MM = 3.0           # a run no longer than this that ends on a fine pin has the pin's width all along
MOSTLY = 0.6             # and one that is thin for this much of its way is thin all along
VIA_BUYS_MM = 2.0        # a via more is worth it for this much narrow trace made as wide as the rest, for less the supply stays as it is
VIA_AMPS = 1.0           # one via of 0.2 mm carries this much: a supply that draws more does not change its layer here
SHUNT_MM = 0.15          # so much more of the net's own copper beside it is still the same joint
KEEP_OFF_MM = 0.1        # from the net's own other copper: a supply does not run past its capacitor to the pin
AGAIN_S = 20.0           # for laying again what made room


@dataclasses.dataclass
class Run:
    """The copper of a supply between two places where something joins it, on one layer."""
    net: str
    layer: int
    points: list[Point]
    parts: list[Route]          # what it is laid as, in order


def even(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy, rules: Path | None, log: Any = None) -> list[Route]:
    """The routes with every supply run seen once: as it is, in one width, or by another way with what matters less laid again round it; never with a net
    parted or a run too narrow for its current. `log` tells each change and each run that stays uneven."""
    nets = sorted({r.net for r in routes})
    held, feeds = supply_policies(board, nets, rules, policy), branches(board, nets, rules)
    held = {n: p for n, p in held.items() if p.width > policy.width + SAME_MM}
    if not held:
        return routes
    weights = ranks(board, nets, [n for pair in _pairs(board, nets) for n in pair[:2]], held)
    cut = [(r, _cut(board, r, routes) if r.net in held else [r]) for r in routes]
    out = [piece for _r, pieces in cut for piece in pieces]
    tried: set[tuple[Any, ...]] = set()
    while True:
        amps = _amps(board, out, policy, feeds, rules)
        space = FabSpace(board, spec, box)
        laid = _Laid(space)
        for k, r in enumerate(out):
            laid.lay(str(k), [r])
        for run in _runs(board, [r for r in out if r.net in held]):
            key = (run.net, run.layer, run.points[0], run.points[-1])
            if key in tried:
                continue
            tried |= {key, (*key[:2], key[3], key[2])}
            drawn = max((amps.get(_key(run.net, run.layer, a, b), 0.0) for a, b in zip(run.points, run.points[1:])), default=0.0)
            if drawn <= 0 and run.net in feeds and any(q.net == run.net and f"{q.owner}.{q.number}" in feeds[run.net].sources and distance(Shape((p,)), q.shape) <= 0.0 for q in board.pads for p in (run.points[0], run.points[-1])):
                drawn = feeds[run.net].total        # the rules' path led over the source's other pin
            asked = min(held[run.net].width, max(DEFAULT_SUPPLY_WIDTH_MM, feeds[run.net].width(drawn) if run.net in feeds and drawn > 0 else 0.0))
            want = max(asked, *(r.width for r in run.parts))
            # a branch the rules' path does not lead over (the second pin of a source): no thinner than it is at its widest
            least = 0.0 if run.net not in feeds else _least(feeds[run.net], drawn, run, out) if drawn > 0 else max(r.width for r in run.parts)
            mine = [k for k, r in enumerate(out) if any(r is p for p in run.parts)]
            for k in mine:
                laid.lift(str(k))
            now, long = min(r.width for r in run.parts), _long(run.parts)
            if long < 2 * STEP_MM or (len(run.parts) == 1 and now > want - SAME_MM):
                for k in mine:
                    laid.lay(str(k), [out[k]])
                continue
            # the ways to have it even, the best first; a run is nowhere made thinner than it is at its thinnest
            pin = min((_takes(p, a, b) for p, a, b in zip(_ends(board, run), (run.points[0], run.points[-1]), (run.points[1], run.points[-2])) if p is not None), default=math.inf)
            pin = math.floor(pin * 100 + 1e-6) / 100 if pin < want and (long <= SHORT_MM or pin >= SLIGHT * want) and (pin >= least or long <= SHORT_MM / 2) else 0.0
            own = [r for k, r in enumerate(out) if r.net == run.net and k not in mine]
            met = _met(board, run.parts, own)
            # nothing past a capacitor; and where it is too thin for its current, no more of a resistance than it was
            apart = lambda n: n is not None and (m := _met(board, n, own))[0] <= met[0] and m[1] <= met[1] + SHUNT_MM and (min(r.width for r in n if r.layers) >= least - 1e-6 or _squares(n) <= 1.02 * _squares(run.parts))  # noqa: E731,B023
            fit = lambda w: n if apart(n := _fit(space, board, run, run.points, w)) else None  # noqa: E731,B023
            even_ = lambda widths: next((n for w in widths if (n := fit(w)) is not None and len(n) == 1), None)  # noqa: E731,B023
            new = even_(w for f in (1.0, 0.95, 0.9, 0.85, 0.8) for w in (math.floor(pin * f * 100 + 1e-6) / 100,) if w >= min(now, pin) - SAME_MM) if pin else None
            new = new or fit(want)
            new = new if new is None or min(r.width for r in new) > now - SAME_MM else None
            if new is not None and _same(new, run.parts):
                new = run.parts                    # as it should be already
            moved: list[Route] = []
            if new is None and (len(run.parts) > 1 or now < min(asked, pin or math.inf) - SAME_MM):
                for width, open_ in ((pin or want, False), (want, True))[:2 if len(run.parts) > 1 or long > SHORT_MM else 1]:      # no via for a short one that is even already
                    if new is None and (found := _whole(board, out, run, mine, width, window_of(run, box), spec, policy, rules, weights, held, apart, amps=drawn, open_=open_)) is not None:
                        new, gone, moved = found
                        mine += gone
            if new is None:
                lower = [w for f in (0.95, 0.9, 0.85, 0.8, 0.75, SLIGHT) for w in (math.floor((pin or want) * f * 100) / 100,) if w >= now]
                lower += [now] if now >= SLIGHT * want or _thin(run.parts) > MOSTLY * long else []
                lower = [w for w in lower if w >= least or long <= SHORT_MM / 2]
                new = even_(lower) or next((n for w in lower if (n := fit(w)) is not None and min(r.width for r in n) > now - SAME_MM), None)
            if new is None and len(run.parts) == 1:
                new = run.parts
            if new is not None and new is not run.parts and not moved:
                new = _with_vias(run, new)
            after = [r for k, r in enumerate(out) if k not in set(mine)] + (new or []) + moved
            if new is not None and new is not run.parts and (any(a > b for n in {r.net for r in (*new, *moved)} for a, b in zip(_apart(board, after, n, policy), _apart(board, out, n, policy)))
                                                                 or _bypassed(board, after, new, policy) - _bypassed(board, out, new, policy)):
                new, moved, mine = None, [], [k for k, r in enumerate(out) if any(r is p for p in run.parts)]      # it would part a net or feed a pin past its capacitor
            if log is not None and new is not run.parts:
                a, b = run.points[0], run.points[-1]
                log(f"{run.net} ({a[0]:.1f}, {a[1]:.1f})-({b[0]:.1f}, {b[1]:.1f}) " + "+".join(f"{r.width:.2f}" for r in run.parts) + (
                    " stays: no way in one width" if new is None else " -> " + "+".join(f"{r.width:.2f}" for r in new if r.layers)) + (f", made room: {', '.join(sorted({r.net for r in moved}))}" if moved else "") + (
                    f", {more:+d} via(s) for {_thin(run.parts):.1f} mm" if new is not None and (more := sum(len(r.vias) for r in (*new, *moved)) - sum(len(out[k].vias) for k in mine)) else ""))
            if new is None or new is run.parts:
                for k in mine:
                    laid.lay(str(k), [out[k]])
                continue
            out = after
            break
        else:
            return _uncut(cut, out)


def _met(board: Board, parts: list[Route], own: list[Route]) -> tuple[frozenset[int], float]:
    """The pads of the net the copper lies on, and how much (mm) of the net's other traces it touches off the pads and the joints at its ends: a supply that
    meets the copper beyond its capacitor there no longer goes through it."""
    net, layers, long = parts[0].net, {x for r in parts for x in r.layers}, 0.0
    copper = [(Shape((a, b)), r.width / 2, layer) for r in parts for a, b, layer in zip(r.points, r.points[1:], r.layers)]
    x0, y0, x1, y1 = (f(p[k] for r in parts for p in r.points) for f, k in ((min, 0), (min, 1), (max, 0), (max, 1)))
    pads = [(k, p) for k, p in enumerate(board.pads) if p.net == net and not p.via and p.shape.box[0] < x1 + 2 and p.shape.box[2] > x0 - 2 and p.shape.box[1] < y1 + 2 and p.shape.box[3] > y0 - 2]
    ends = [p for r in parts for p in (r.points[0], r.points[-1])]
    joints = [p for p in ends if sum(math.dist(p, q) < 5e-3 for q in ends) == 1 and not any(distance(Shape((p,)), q.shape) <= 0.0 for _k, q in pads)]
    for r in own:
        for a, b, layer in zip(r.points, r.points[1:], r.layers):
            if layer not in layers or min(a[0], b[0]) > x1 + 2 or max(a[0], b[0]) < x0 - 2 or min(a[1], b[1]) > y1 + 2 or max(a[1], b[1]) < y0 - 2:
                continue
            n = max(1, round(math.dist(a, b) / 0.1))
            for k in range(n):
                spot = (a[0] + (b[0] - a[0]) * (k + 0.5) / n, a[1] + (b[1] - a[1]) * (k + 0.5) / n)
                if any(m == layer and distance(Shape((spot,)), c) < w + r.width / 2 for c, w, m in copper) and not any(math.dist(spot, j) < r.width / 2 + max(w for _c, w, _m in copper) for j in joints) \
                        and all(distance(Shape((spot,)), q.shape) > r.width / 2 for _k, q in pads if q.on(layer)):
                    long += math.dist(a, b) / n
    return frozenset(k for k, p in pads if any(p.on(m) and distance(c, p.shape) < w for c, w, m in copper)), long


def _least(feed: Any, drawn: float, run: Run, routes: list[Route]) -> float:
    """How narrow the run may be for its current: as wide as that asks, or, where it ends on copper that wide, as a neck that gets half as hot as allowed."""
    cool, ends = feed.needs(drawn), (run.points[0], run.points[-1])
    if not any(r.net == run.net and r.layers and r.width >= cool - 1e-6 and not any(r is p for p in run.parts) and min(math.dist(p, q) for p in ends for q in (r.points[0], r.points[-1])) < 5e-3 for r in routes):
        return cool
    return min(cool, math.sqrt(neck_rise_c(drawn, 1.0, _long(run.parts), feed.copper, 1) / (feed.rise / 2)))


def _with_vias(run: Run, new: list[Route]) -> list[Route]:
    """The run's vias with what it is laid as now: each on the piece that ends on it, or by itself (the other layer's trace may still end there)."""
    out = list(new)
    for v in {v for r in run.parts for v in r.vias}:
        home = next((r for r in new if r.layers and min(math.dist(v, r.points[0]), math.dist(v, r.points[-1])) < 2e-3), None)
        if home is None:
            out.append(Route(run.net, run.parts[0].width, [v], [], [v], run.parts[0].via_pad, run.parts[0].via_drill))
        elif v not in home.vias:
            home.vias.append(v)
    return out


def _apart(board: Board, routes: list[Route], net: str, policy: Policy) -> tuple[int, int]:
    """In how many pieces the net's pads are, by its traces and vias, and by their middle lines alone: round ends that graze each other are no joint."""
    alone = dataclasses.replace(board, pads=[p for p in board.pads if p.net == net and (p.drilled or not p.via)], segments=[x for x in board.segments if x.net == net], turns=[], pours=[])
    count = []
    for laid in ([r for r in routes if r.net == net], [dataclasses.replace(r, width=LINE_MM) for r in routes if r.net == net]):
        whole = apply(alone, [_edit(r, policy) for r in laid])
        pieces = _pieces(Layout(whole), True)
        count.append(len({pieces[k] for k, p in enumerate(whole.pads) if not p.via}))
    return count[0], count[1]


def _on(p: Point, a: Point, b: Point) -> tuple[float, float]:
    """How far p is from a-b, and where along it (0 to 1)."""
    long = math.dist(a, b)
    t = 0.0 if long < 1e-9 else max(0.0, min(1.0, ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / long ** 2))
    return math.dist(p, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))), t


def _cut(board: Board, r: Route, routes: list[Route]) -> list[Route]:
    """The route cut where its layer changes and where something of its net joins it on its way: an end, a via, a pad's middle."""
    if not r.layers:
        return [r]
    marks = [(p, layer) for q in routes if q.net == r.net and q is not r and q.layers for p, layer in ((q.points[0], q.layers[0]), (q.points[-1], q.layers[-1]))]
    marks += [(v, None) for q in routes if q.net == r.net for v in q.vias]
    marks += [(p.at, layer) for p in board.pads if p.net == r.net for layer in (p.layers or (None,))]
    marks += [(p, s.layer) for s in board.segments if s.net == r.net for p in (s.a, s.b)]
    out: list[Route] = []
    points, layer = [r.points[0]], r.layers[0]

    def close() -> None:
        nonlocal points
        if len(points) > 1:
            out.append(dataclasses.replace(r, points=points, layers=[layer] * (len(points) - 1), vias=[]))
        points = [points[-1]]

    for a, b, on in zip(r.points, r.points[1:], r.layers):
        if on != layer:
            close()
            layer = on
        ends = sorted({round(t, 9): p for p, x in marks if x in (None, on) for d, t in (_on(p, a, b),) if d < 2e-3}.items())
        for t, p in ends:
            q = a if t * math.dist(a, b) < 2e-3 else b if (1 - t) * math.dist(a, b) < 2e-3 else p
            if q != points[-1]:
                points.append(q)
            close()
        if points[-1] != b:
            points.append(b)
    close()
    for v in r.vias:
        home = next((p for p in out if min(math.dist(v, p.points[0]), math.dist(v, p.points[-1])) < 2e-3), None)
        if home is None:
            return [r]
        home.vias.append(v)
    return out or [r]


def _uncut(cut: list[tuple[Route, list[Route]]], out: list[Route]) -> list[Route]:
    """The routes none of whose pieces was touched as they were, before the cut."""
    left = {id(r) for r in out}
    whole = {id(pieces[0]): r for r, pieces in cut if all(id(p) in left for p in pieces) and sorted(v for p in pieces for v in p.vias) == sorted(r.vias)}
    rest = {id(p) for r, pieces in cut if id(pieces[0]) in whole for p in pieces[1:]}
    return [whole.get(id(r), r) for r in out if id(r) not in rest]


def _away(r: Route, p: Point) -> Point:
    """The way the route leaves its end p."""
    a, b = (r.points[0], r.points[1]) if math.dist(r.points[0], p) <= math.dist(r.points[-1], p) else (r.points[-1], r.points[-2])
    return (b[0] - a[0]) / math.dist(a, b), (b[1] - a[1]) / math.dist(a, b)


def _runs(board: Board, routes: list[Route]) -> list[Run]:
    """The pieces of _cut put together again where one only goes on as the next, whatever their widths."""
    place = lambda p: (round(p[0] / 4e-3), round(p[1] / 4e-3))  # noqa: E731
    ends: dict[tuple[Any, ...], list[Route]] = defaultdict(list)
    vias = {(r.net, *place(v)) for r in routes for v in r.vias}
    for r in routes:
        if r.layers:
            for p in (r.points[0], r.points[-1]):
                ends[(r.net, r.layers[0], *place(p))].append(r)

    def onward(r: Route, p: Point) -> Route | None:
        met = ends[(r.net, r.layers[0], *place(p))]
        if len(met) != 2 or met[0] is met[1] or (r.net, *place(p)) in vias or any(
                q.net == r.net and q.on(r.layers[0]) and distance(Shape((p,)), q.shape) <= 0.0 for q in board.pads):
            return None
        n = met[1] if met[0] is r else met[0]
        (ax, ay), (bx, by) = (_away(q, p) for q in (r, n))
        return n if ax * bx + ay * by < -1e-6 else None      # a finger that leaves a bar squarely is a joint too

    seen: set[int] = set()
    out = []
    for r in routes:
        if not r.layers or id(r) in seen:
            continue
        seen.add(id(r))
        parts, points = [r], list(r.points)
        for _ in range(2):                         # on from its end, then from its start
            while (n := onward(parts[-1], points[-1])) is not None and id(n) not in seen:
                seen.add(id(n))
                way = n.points if place(n.points[0]) == place(points[-1]) else n.points[::-1]
                parts.append(n)
                points += way[1:]
            parts, points = parts[::-1], points[::-1]
        out.append(Run(r.net, r.layers[0], points, parts))
    return out


def window_of(run: Run, box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    lo, hi = (tuple(f(p[k] for p in run.points) for k in (0, 1)) for f in (min, max))
    return max(box[0], lo[0] - ROUND_MM), max(box[1], lo[1] - ROUND_MM), min(box[2], hi[0] + ROUND_MM), min(box[3], hi[1] + ROUND_MM)


def _long(parts: list[Route]) -> float:
    return sum(math.dist(a, b) for r in parts for a, b in zip(r.points, r.points[1:]))


def _squares(parts: list[Route]) -> float:
    """Its resistance, in squares of copper."""
    return sum(math.dist(a, b) / r.width for r in parts for a, b in zip(r.points, r.points[1:]))


def _same(new: list[Route], old: list[Route]) -> bool:
    """The same widths along it to a tenth of a millimetre: no reason to touch it."""
    near = lambda x, y: all(abs(a.width - b.width) < SAME_MM and abs(_long([a]) - _long([b])) < 0.1 for a, b in zip(x, y))  # noqa: E731
    return len(new) == len(old) and (near(new, old) or near(new, old[::-1]))


def _ends(board: Board, run: Run) -> list[Pad | None]:
    return [_pin(board, run.net, run.layer, p) for p in (run.points[0], run.points[-1])]


def _thin(parts: list[Route]) -> float:
    """How much of it is narrower than its widest part."""
    wide = max(r.width for r in parts)
    return _long([r for r in parts if r.width < wide - SAME_MM])


def _takes(pad: Pad, at: Point, on: Point) -> float:
    """How wide a trace may be that leaves the pad from `at` towards `on`: as wide as the side it leaves through, if it leaves squarely."""
    (x0, y0, x1, y1), side = pad.shape.box, _narrow_side(pad)
    if abs(min(x1 - x0, y1 - y0) - side) > 1e-3:      # a pad that stands askew
        return side
    if abs(at[1] - on[1]) < 1e-6:
        return max(side, 2 * min(y1 - at[1], at[1] - y0))
    return max(side, 2 * min(x1 - at[0], at[0] - x0)) if abs(at[0] - on[0]) < 1e-6 else side


def _pin(board: Board, net: str, layer: int, p: Point) -> Pad | None:
    return next((q for q in board.pads if q.net == net and not q.via and q.on(layer) and distance(Shape((p,)), q.shape) <= 0.0), None)


def _fit(space: FabSpace, board: Board, run: Run, points: list[Point], width: float) -> list[Route] | None:
    """The run along these points in this width, but for a neck at an end on a pin that lets no more in; None where something else is in its way."""
    marks, at = [points[0]], [0]                   # places along it, and the corner each follows
    for k, (a, b) in enumerate(zip(points, points[1:])):
        n = max(1, math.ceil(math.dist(a, b) / STEP_MM))
        marks += [(a[0] + (b[0] - a[0]) * j / n, a[1] + (b[1] - a[1]) * j / n) if j < n else b for j in range(1, n + 1)]
        at += [k] * n
    pins = [_pin(board, run.net, run.layer, p) for p in (points[0], points[-1])]
    sides = [_takes(p, a, b) if p is not None else 0.0 for p, a, b in zip(pins, (points[0], points[-1]), (points[1], points[-2]))]
    own = [q for q in board.pads if q.net == run.net and not q.via and q.on(run.layer) and _narrow_side(q) < width - 1e-6 and not any(q is p and side >= width - 1e-6 for p, side in zip(pins, sides)) and not any(      # nor a bar laid over a row of pins
        r.width > _narrow_side(q) + SAME_MM and distance(Shape((a, b), r.width / 2), q.shape) <= 0.0 for r in run.parts for a, b in zip(r.points, r.points[1:]))]
    free = [space.segment_ok(Shape((p,), width / 2), run.layer, run.net) and all(distance(Shape((p,), width / 2), q.shape) > 0.0 for q in own) for p in marks]
    if True not in free:
        return None
    first, last = free.index(True), len(free) - 1 - free[::-1].index(True)
    if first == last or not all(free[first:last + 1]):
        return None
    necks = []
    for pin, side, stretch in zip(pins, sides, (marks[:first + 1], marks[last:][::-1])):
        if len(stretch) == 1:
            necks.append(0.0)
            continue
        if pin is None or max(distance(Shape((p,)), pin.shape) for p in stretch) > NECK_MM + width / 2:
            return None
        fits = lambda w: all(space.segment_ok(Shape((a, b), w / 2), run.layer, run.net) for a, b in zip(stretch, stretch[1:]))  # noqa: E731,B023
        top = min(width, math.floor(side * 100 + 1e-6) / 100)
        neck = next((w for w in (round(top * f, 3) for f in (1.0, 0.95, 0.9, 0.85, 0.8, 0.7, 0.6, 0.5, 0.4)) if w >= min(0.2, top) and fits(w)), None)
        if neck is None:
            return None
        necks.append(neck)
    if (last - first) * STEP_MM < NECK_MM and max(necks) >= SLIGHT * width:      # hardly any of it is wider than its necks: no lump between them
        width = max(necks)
        first, last = (0 if necks[0] == width else first), (len(marks) - 1 if necks[1] == width else last)
    cuts = [(0, first, necks[0]), (first, last, width), (last, len(marks) - 1, necks[1])]
    out = []
    for lo, hi, w in cuts:
        if hi <= lo:
            continue
        way = [marks[lo], *(points[k] for k in range(at[lo] + (lo > 0) * (marks[lo] == points[at[lo] + 1]) + 1, at[hi] + 1) if points[k] not in (marks[lo], marks[hi])), marks[hi]]
        way = [(round(x, 4), round(y, 4)) if q not in (0, len(marks) - 1) else (x, y) for (x, y), q in zip(way, [lo, *[-1] * (len(way) - 2), hi])]
        out.append(dataclasses.replace(run.parts[0], width=w, points=way, layers=[run.layer] * (len(way) - 1), vias=[], chain=any(r.chain for r in run.parts)))
    return out if out and _sound(space, out, run.net) else None


def _whole(board: Board, routes: list[Route], run: Run, mine: list[int], width: float, window: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy,
           rules: Path | None, weights: dict[str, int], held: dict[str, Policy], good: Any, amps: float, open_: bool) -> tuple[list[Route], list[int], list[Route]] | None:
    """Another way for the run in this width, the routes (their places in the list) that make room for it and what they are laid as after; None when there is
    none, something that made room finds no way itself or it takes more vias than it is worth. `open_`: from anywhere on the one side of the net to anywhere on the other, on either layer."""
    if math.dist(run.points[0], run.points[-1]) < STEP_MM:
        return None
    rest = [(k, r) for k, r in enumerate(routes) if k not in mine]
    soft = [(k, r) for k, r in rest if r.net not in held and r.layers and not r.chain and weights.get(r.net, SIGNAL) <= SIGNAL]
    narrow = _long([r for r in run.parts if r.width < width - SAME_MM])
    best: tuple[int, tuple[list[Route], list[int], list[Route]]] | None = None
    for level in (sorted({weights[r.net] for _, r in soft}) or [0]):        # the lightest make room first; without a via more if any of them can
        light = {k: r for k, r in soft if weights[r.net] <= level}
        laid = [r for k, r in rest if k not in light]
        firm = apply(board, [_edit(r, policy) for r in laid])
        new = _way(firm, run, width, window, spec, policy, list(light.values()), laid, good, amps if open_ else None)
        if new is None:
            continue
        new = _with_vias(run, new)
        gap = FabSpace(board, spec, (0, 0, 0, 0)).space
        gone = [k for k, r in light.items() if any(_crosses(n, r, policy.via_pad / 2, gap) for n in new)]
        again = _again(board, [r for k, r in rest if k not in gone] + new, [routes[k] for k in gone], window, policy, rules) if gone else []
        if again is None:
            continue
        more = sum(len(r.vias) for r in (*new, *again)) - sum(len(r.vias) for r in (*run.parts, *(routes[k] for k in gone)))
        if more <= 0:
            return new, gone, again
        if more * VIA_BUYS_MM <= narrow and (best is None or more < best[0]):
            best = more, (new, gone, again)
    return best[1] if best is not None else None


def _sides(board: Board, run: Run, width: float, laid: list[Route]) -> tuple[list[int], list[int]] | None:
    """The net's copper at each end of the run, now that the run is out: the pads and segments (their places in the board's lists) as wide as it that it may end on.
    A capacitor's own way to its pin is none of them, nor is a pad on that way but the one the run came to. None when both ends hang together without it."""
    pieces = _pieces(Layout(dataclasses.replace(board, pours=[])), True)
    n = len(board.pads)
    chained = [Shape((p, q), r.width / 2) for r in laid if r.net == run.net and r.chain for p, q in zip(r.points, r.points[1:])]
    out = []
    for p in (run.points[0], run.points[-1]):
        at = Shape((p,))
        touch = [k for k, q in enumerate(board.pads) if q.net == run.net and q.on(run.layer) and distance(at, q.shape) <= 1e-3]
        touch += [n + k for k, x in enumerate(board.segments) if x.net == run.net and x.layer == run.layer and distance(at, x.shape) <= 1e-3]
        if not touch:
            return None
        if (cap := [k for k in touch if k < n and re.match(r"C\d", board.pads[k].owner or "")]):       # the supply goes through its capacitor
            out.append(cap)
            continue
        piece = pieces[touch[0]]
        out.append([k for k, x in enumerate(pieces) if x == piece and (
            (board.pads[k].via or k in touch or (_narrow_side(board.pads[k]) >= width - 1e-6 and not any(distance(board.pads[k].shape, c) <= 0.0 for c in chained))) if k < n else
            board.segments[k - n].width >= width - SAME_MM and not any(distance(board.segments[k - n].shape, c) <= -1e-6 or c.points == (board.segments[k - n].a, board.segments[k - n].b) for c in chained))])
        out[-1] = [k for k in out[-1] if (board.pads[k] if k < n else board.segments[k - n]).net == run.net]
    if set(out[0]) & set(out[1]):
        return None
    return out[0], out[1]


def _way(board: Board, run: Run, width: float, window: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy, light: list[Route], laid: list[Route],
         good: Any, amps: float | None) -> list[Route] | None:
    """The shortest way in this width between the run's ends on its layer, or (`amps` given) between the copper on its two sides on any layer, clear of the
    board's copper and of the net's own that is not at the ends; through `light` copper at a price."""
    m = Map(board, window, spec)
    open_ = amps is not None
    allowed = [m.li[x] for x in m.layers if x not in board.plane_layers] if open_ and amps <= VIA_AMPS else [m.li[run.layer]]
    pol = dataclasses.replace(policy, width=width, via_pad=run.parts[0].via_pad or policy.via_pad, via_drill=run.parts[0].via_drill or policy.via_drill)
    _need, _v, fd, _mask, _vmask, free, vfree, _pen, _region = _masks(m, m, board, run.net, pol, allowed, policy)
    pins, points = _ends(board, run), (run.points[0], run.points[-1])
    n = len(board.pads)
    sides = _sides(board, run, width, laid) if open_ else None
    if open_ and sides is None:
        return None
    ends_on = {k for side in sides for k in side} if sides else {k for k, q in enumerate(board.pads) if any(q is p for p in pins)}
    own = Map(dataclasses.replace(board, pads=[dataclasses.replace(q, net="own") for k, q in enumerate(board.pads) if q.net == run.net and k not in ends_on],
                                  segments=[dataclasses.replace(x, net="own") for k, x in enumerate(board.segments) if x.net == run.net and n + k not in ends_on],
                                  holes=[], keepouts=[], outline=()), window, spec)
    x, y = (m.x0 + m.res * np.arange(m.nx))[None, :], (m.y0 + m.res * np.arange(m.ny))[:, None]
    near = np.zeros((m.ny, m.nx), bool)
    for p, pin in zip(points, pins):               # where it joins the net's own copper: on the pad it ends on, or about the joint
        x0, y0, x1, y1 = pin.shape.box if pin is not None else (0.0, 0.0, 0.0, 0.0)
        near |= (x >= x0) & (x <= x1) & (y >= y0) & (y <= y1) if pin is not None else np.hypot(x - p[0], y - p[1]) < width + 0.7
    for L in allowed:
        free[L] &= (own.d1[L] >= width / 2 + KEEP_OFF_MM) | near
        for p, pin in zip(points, pins):           # the neck at a pin
            if pin is not None and pin.on(m.layers[L]):
                slim, reach = min(width, _narrow_side(pin)), max(pin.shape.box[2] - pin.shape.box[0], pin.shape.box[3] - pin.shape.box[1]) / 2 + NECK_MM
                free[L] |= (fd[L] >= max(0.2, 0.5 * slim) / 2 + m.space + MARGIN) & ((own.d1[L] >= slim / 2 + KEEP_OFF_MM) | near) & (np.hypot(x - p[0], y - p[1]) < reach)
    price = None
    if light:
        full = m.copy()
        for r in light:
            full.add_edit(_edit(r, policy))
        price = np.where(full.foreign(run.net) < width / 2 + m.space + MARGIN, np.float32(2.0), np.float32(0.0))
    pad_at: dict[tuple[int, int, int], Pad] = {}
    dirs: tuple[dict[tuple[int, int, int], int], dict[tuple[int, int, int], int]] = ({}, {})
    names, ends = [m.layers[L] for L in allowed], []
    for e, (p, pin) in enumerate(zip(points, pins)):
        cells: list[tuple[int, int, int]] = []
        if sides:
            wide = [k for k in sides[e] if k >= n or _narrow_side(board.pads[k]) >= width - 1e-6 or board.pads[k].via]
            cells, at = _terminal_cells(m, board, wide, {k: board.pads[k] for k in wide if k < n}, width, names, free, dirs[e])
            pad_at.update(at)
        if pin is not None and (not sides or _narrow_side(pin) < width) and math.dist(p, pin.at) < 2e-3:
            more, at = _terminal_cells(m, board, [0], {0: pin}, min(width, _narrow_side(pin)), names, free, dirs[e])
            cells, pad_at = cells + more, {**pad_at, **at}
        if not cells and not sides:
            c = (m.li[run.layer], *m.ij(*p))
            free[c] = True
            cells = [c]
            pad_at[c] = Pad("via", "", run.net, frozenset({run.layer}), Shape((p,), width / 2), p, via=True)
        ends.append(cells)
    if not ends[0] or not ends[1]:
        return None
    goal = np.zeros(free.shape, bool)
    for c in ends[1]:
        goal[c] = True
    cells = _search(m, free, vfree, ends[0], goal, pol, allowed, price, price.max(axis=0) if price is not None else None, 400_000, dirs[0], dirs[1], Search(margin_mm=ROUND_MM), Counter())
    if cells is None or len(cells) < 2:
        return None
    points_, layers, vias = _assemble(m, cells, pad_at)
    # drawn straight among everything the search kept off, the net's own copper too, but for what it joins at its ends
    about = [Shape((q,)) for q in (points_[0], points_[-1])]
    joined = lambda shape: any(distance(q, shape) < width + 0.7 for q in about)  # noqa: E731
    beside = FabSpace(dataclasses.replace(board, pads=[dataclasses.replace(q, net="own") if q.net == run.net and k not in ends_on and q.owner else q for k, q in enumerate(board.pads)],
                                          segments=[dataclasses.replace(x, net="own") if x.net == run.net and n + k not in ends_on and not joined(x.shape) else x for k, x in enumerate(board.segments)]),
                      spec, window)
    space = FabSpace(board, spec, window)
    raw = Route(run.net, width, points_, layers, vias, pol.via_pad, pol.via_drill)
    joints = [*pad_at.values(), *(q for q in board.pads if q.net == run.net and q.via)]
    segs = [(q.a, q.b, q.layer) for q in board.segments if q.net == run.net] if open_ else []
    ways = []
    for room in (beside, space):
        clean = _clean(room, raw, joints, segs)
        ways += [_off_middle(room, _snap_vias(room, clean, joints, pol, segs), joints) if vias else _off_middle(room, clean, [j for j in joints if not j.via]), clean]
    for r in (*ways, raw):
        if any(direction(p, q) is None for p, q in zip(r.points, r.points[1:])) or (not open_ and (r.points[0], r.points[-1]) != points):
            continue
        out: list[Route] = []
        k = 0
        while k < len(r.layers):                   # each layer's stretch for itself
            z = k
            while z + 1 < len(r.layers) and r.layers[z + 1] == r.layers[k]:
                z += 1
            part = _fit(space, board, dataclasses.replace(run, layer=r.layers[k]), r.points[k:z + 2], width)
            if part is None:
                break
            if z + 1 < len(r.layers):
                part[-1].vias.append(r.points[z + 1])
            out += part
            k = z + 1
        else:
            ending = [v for v in r.vias if v in (r.points[0], r.points[-1]) and not any(v in q.vias for q in out)]
            if ending:
                out[0 if ending[0] == r.points[0] else -1].vias.extend(ending[:1])
            if _sound(space, out, run.net) and good(out):
                return out
    return None


def _again(board: Board, routes: list[Route], gone: list[Route], window: tuple[float, float, float, float], policy: Policy, rules: Path | None) -> list[Route] | None:
    """What made room laid again round the rest, or None when some of it finds no way."""
    lo = [min(p[k] for r in gone for p in r.points) for k in (0, 1)]
    hi = [max(p[k] for r in gone for p in r.points) for k in (0, 1)]
    x0, y0, x1, y1 = min(window[0], lo[0] - 1), min(window[1], lo[1] - 1), max(window[2], hi[0] + 1), max(window[3], hi[1] + 1)
    outline = Shape(board.outline).box
    area = (max(x0, outline[0]), max(y0, outline[1]), min(x1, outline[2]), min(y1, outline[3]))
    there = apply(board, [_edit(r, policy) for r in routes])
    grounds = tuple(sorted({r.net for r in gone if is_ground(r.net) and any(p.net == r.net for p in board.pours)}))
    nets = sorted({r.net for r in gone} - set(grounds))
    if grounds:                                    # only a pad that had a way of its own to the plane gets one again: the others are the pour's
        before = apply(board, [_edit(r, policy) for r in (*routes, *gone)])
        bare = {k: _tapped(b, grounds) for k, b in (("before", before), ("now", there))}
        there = dataclasses.replace(there, pads=[dataclasses.replace(p, net=None) if p.net in grounds and not p.via and p.layers is not None and k not in bare["before"] and k not in bare["now"] else p
                                                 for k, p in enumerate(there.pads)])
    got, left = route(there, nets, area, rules=rules, policy=policy, policies={}, budget=1_000_000, max_tries=4,
                      search=Search(seconds=AGAIN_S, plan_seconds=AGAIN_S / 4, planes=grounds, plan_res=(0.05,)))
    if left or (grounds and bare["before"] - _tapped(apply(there, [_edit(r, policy) for r in got]), grounds)):
        return None
    return got


def _tapped(board: Board, grounds: tuple[str, ...]) -> set[int]:
    """The pads of these nets that traces join to a via or a plated hole (their places in the board's list)."""
    alone = dataclasses.replace(board, pours=[])
    pieces = _pieces(Layout(alone), True)
    deep = {pieces[k] for k, p in enumerate(board.pads) if p.net in grounds and p.layers is None}
    return {k for k, p in enumerate(board.pads) if p.net in grounds and not p.via and p.layers is not None and pieces[k] in deep}
