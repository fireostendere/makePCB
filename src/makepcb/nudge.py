"""Straight runs of finished traces slid sideways until the drawing gates find less: a zigzag drawn out straight or wide enough to be a step round
something, a run brought onto the centre of its via, an entry moved off the corner of its pad. The runs beside it are lengthened or cut to meet it,
so every direction stays as it was. Whatever moves keeps its room from other nets, and the net stays in one piece."""
from __future__ import annotations

import dataclasses
import itertools
import math
from collections import defaultdict
from typing import Any, Iterator

from .board_gates import JOG_OFFSET_MM, Layout, _pieces
from easyeda_conv.board_reader import Board, Pad
from .cleanup import MARGIN, FabSpace, apply
from easyeda_conv.geom import Point, Shape, distance
from .plan import _Laid, _beside_chains, _on_pads, _sound, parted
from .router import Policy, Route, _edit, _found, _pairs

CRUMB_MM = 0.02          # a run shorter than this is no run
SLIM_MM = 0.15
LINK_MM = 1.5
PARTED_MM = 1.0          # so much longer a line of a pair may run apart from the other for a flaw mended
NEAR_MM = 0.5            # how far a run may be slid
STEPS_MM = (0.05, -0.05, 0.1, -0.1, 0.15, -0.15, 0.2, -0.2, 0.3, -0.3, 0.4, -0.4)
ROUNDS = 6
TRIES = 40               # ways looked at that other traces may be moved for
ASIDE, DEEP = 2, 3        # how many traces may be moved aside for one, and how many one after another
LOOKS = 80               # places tried in all for one trace and those it moves
BESIDE_MM = 2.0          # copper of the net within this of a trace is looked at with it


def nudge(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy) -> list[Route]:
    space = FabSpace(board, spec, box)
    laid = _Laid(space)
    out = [_plain(_uncrumbed(r)) for r in routes]
    boxes = [_box(r) for r in out]
    for k, r in enumerate(out):
        laid.lay(str(k), [r])
    nets: dict[str, list[int]] = defaultdict(list)
    for k, r in enumerate(out):
        if r.layers:
            nets[r.net].append(k)
    alone = {net: dataclasses.replace(board, pads=[p for p in board.pads if p.net == net], segments=[s for s in board.segments if s.net == net], turns=[], pours=[])
             for net in nets}
    other = {a: b for pair in _pairs(board, sorted(nets)) for a, b in (pair[:2], pair[1::-1])}

    def pieces(k: int, r: Route) -> int:
        return len(set(_pieces(Layout(apply(alone[r.net], [_edit(r if j == k else out[j], policy) for j in nets[r.net]])), False)))

    def flaws(k: int, r: Route) -> int:
        return len(found(k, r))

    def flawed(k: int) -> int:
        """What is found there, 0 when none of it is the trace's own."""
        all_ = found(k, out[k])
        own = f"trace {out[k].net} #{max((s.trace for s in alone[out[k].net].segments), default=-1) + 1}"
        return len(all_) if any(own in f.objects for f in all_) else 0

    def found(k: int, r: Route) -> list[Any]:
        """Of the trace and what of its net lies beside it."""
        x0, y0, x1, y1 = boxes[k]
        beside = [out[j] for j in nets[r.net] if j != k and (b := boxes[j])[0] < x1 and b[2] > x0 and b[1] < y1 and b[3] > y0]
        here = dataclasses.replace(alone[r.net], pads=[p for p in alone[r.net].pads if x0 < p.at[0] < x1 and y0 < p.at[1] < y1])
        return _found(here, [r, *beside], policy)

    def ways(k: int) -> Iterator[Route]:
        return _slid(board, out[k], [v for j in nets[out[k].net] if j != k for v in out[j].vias])

    def whole(k: int, r: Route) -> bool:
        mates = [out[j] for j in nets[r.net] if j != k]
        return _on_pads(alone[r.net], out[k], r) and _beside_chains(alone[r.net], r, mates) <= _beside_chains(alone[r.net], out[k], mates) + 1e-6 \
            and pieces(k, r) <= pieces(k, out[k]) and beside(k, r)

    def beside(k: int, r: Route) -> bool:
        """A line of a pair stays with the other line."""
        line = [(p, q, layer, o.width) for j in nets.get(other.get(r.net, ""), ()) for o in (out[j],) for p, q, layer in zip(o.points, o.points[1:], o.layers)]
        return not line or parted(space.space, r, line) <= parted(space.space, out[k], line) + PARTED_MM

    def alone_better(k: int) -> bool:
        bad = flawed(k)
        laid.lift(str(k))
        new = next((r for r in ways(k) if _sound(space, [r], r.net) and flaws(k, r) < bad and whole(k, r)), None) if bad else None
        if new is not None:
            out[k], boxes[k] = new, _box(new)
        laid.lay(str(k), [out[k]])
        return new is not None

    journal: list[tuple[int, Route]] = []
    looks = 0

    def put(k: int, r: Route) -> None:
        journal.append((k, out[k]))
        laid.lift(str(k))
        out[k], boxes[k] = r, _box(r)
        laid.lay(str(k), [r])

    def back(mark: int) -> None:
        while len(journal) > mark:
            k, r = journal.pop()
            laid.lift(str(k))
            out[k], boxes[k] = r, _box(r)
            laid.lay(str(k), [r])

    def in_the_way(new: Route) -> list[int]:
        x0, y0, x1, y1 = _box(new)
        return [j for j, (a, b, c, d) in enumerate(boxes) if a < x1 and c > x0 and b < y1 and d > y0 and out[j].net != new.net and _apart(new, out[j]) < space.space + MARGIN]

    def place(k: int, new: Route, deep: int, held: tuple[int, ...]) -> bool:
        """The trace laid so, and each trace of another net it comes too near to moved aside, up to `deep` one after another; or nothing done."""
        nonlocal looks
        looks -= 1
        if looks < 0:
            return False
        near = in_the_way(new)
        if len(near) > ASIDE or (near and not deep) or any(j in held or not out[j].layers for j in near):
            return False
        for j in (k, *near):
            laid.lift(str(j))
        clear = _sound(space, [new], new.net)            # nothing that cannot move is in the way
        for j in (k, *near):
            laid.lay(str(j), [out[j]])
        if not clear:
            return False
        mark = len(journal)
        put(k, new)
        for j in near:
            worst = flaws(j, out[j])
            if not any(flaws(j, o) <= worst and whole(j, o) and place(j, o, deep - 1, (*held, k)) for o in _aside(out[j], new, space.space + 2 * MARGIN)):
                back(mark)
                return False
        return True

    def with_others(k: int) -> bool:
        nonlocal looks
        bad, looks = flawed(k), LOOKS
        return bool(bad) and any(in_the_way(new) and flaws(k, new) < bad and whole(k, new) and place(k, new, DEEP, ()) for new in itertools.islice(ways(k), TRIES))

    for better in (alone_better, with_others):
        waiting = [k for mine in nets.values() for k in mine]
        for _ in range(ROUNDS):
            waiting = [k for k in waiting if better(k)]
            if not waiting:
                break
            waiting = [j for k in waiting for j in nets[out[k].net]]
            waiting = list(dict.fromkeys(waiting))
    return out


def _aside(r: Route, new: Route, gap: float) -> Iterator[Route]:
    """r with one of its runs, or two that follow each other, slid just far enough from `new`."""
    copper = [(Shape((p, q), new.width / 2), layer) for p, q, layer in zip(new.points, new.points[1:], new.layers)] + [(Shape((v,), new.via_pad / 2), None) for v in new.vias]
    short: dict[int, float] = {}
    for i, (p, q, layer) in enumerate(zip(r.points, r.points[1:], r.layers)):
        ways = [(Shape((p, q), r.width / 2), layer)] + [(Shape((v,), r.via_pad / 2), None) for v in r.vias if min(math.dist(v, p), math.dist(v, q)) < 1e-3]
        near = min((distance(x, y) for x, m in ways for y, n in copper if m == n or m is None or n is None), default=math.inf)
        if near < gap:
            short[i] = gap - near
    for i, by in sorted(short.items(), key=lambda e: e[1]):
        for more in (1.0, 1.42, 2.0):
            for side in (1, -1):
                one = _slide(r, i, side * by * more)
                if one is None:
                    continue
                yield one
                if len(one.points) == len(r.points):
                    for j in (i - 1, i + 1):
                        if 0 <= j < len(one.layers):
                            for turn in (1, -1):
                                if (two := _slide(one, j, turn * by * more)) is not None:
                                    yield two


def _apart(a: Route, b: Route) -> float:
    """The room between the copper of two traces."""
    ax0, ay0, ax1, ay1 = _box(a)
    bx0, by0, bx1, by1 = _box(b)
    if ax0 > bx1 or bx0 > ax1 or ay0 > by1 or by0 > ay1:
        return math.inf
    parts = [[(Shape((p, q), r.width / 2), layer) for p, q, layer in zip(r.points, r.points[1:], r.layers)] + [(Shape((v,), r.via_pad / 2), None) for v in r.vias] for r in (a, b)]
    return min((distance(x, y) for x, m in parts[0] for y, n in parts[1] if m == n or m is None or n is None), default=math.inf)


def _box(r: Route) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in r.points], [p[1] for p in r.points]
    return min(xs) - BESIDE_MM, min(ys) - BESIDE_MM, max(xs) + BESIDE_MM, max(ys) + BESIDE_MM


def _plain(r: Route) -> Route:
    """r without the points in the middle of its straight runs that no via stands on."""
    if len(r.points) < 3:
        return r
    points, layers = [r.points[0]], [r.layers[0]]
    for a, p, b, l0, l1 in zip(r.points, r.points[1:], r.points[2:], r.layers, r.layers[1:]):
        a = points[-1]
        cross = (p[0] - a[0]) * (b[1] - p[1]) - (p[1] - a[1]) * (b[0] - p[0])
        ahead = (p[0] - a[0]) * (b[0] - p[0]) + (p[1] - a[1]) * (b[1] - p[1])
        if l0 == l1 and ahead > 0 and abs(cross) <= 1e-6 and all(math.dist(p, v) > 1e-3 for v in r.vias):
            continue
        points.append(p)
        layers.append(l1)
    return dataclasses.replace(r, points=[*points, r.points[-1]], layers=layers)


def _uncrumbed(r: Route) -> Route:
    """r without its runs too short to be seen (7 um between two square runs hid a square corner): the runs on both sides meet instead."""
    for i in range(1, len(r.points) - 2):
        a, b, c, d = r.points[i - 1:i + 3]
        if math.dist(b, c) > CRUMB_MM or len(set(r.layers[i - 1:i + 2])) > 1 or any(math.dist(v, p) < 1e-3 for v in r.vias for p in (b, c)):
            continue
        ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
        across = ux * vy - uy * vx
        if abs(across) < 0.1 * math.hypot(ux, uy) * math.hypot(vx, vy):
            continue
        t = ((c[0] - a[0]) * vy - (c[1] - a[1]) * vx) / across
        x = (round(a[0] + ux * t, 4), round(a[1] + uy * t, 4))
        if t > 0.0 and math.dist(x, b) <= 2 * CRUMB_MM:
            return _uncrumbed(dataclasses.replace(r, points=[*r.points[:i], x, *r.points[i + 2:]], layers=[*r.layers[:i], *r.layers[i + 1:]]))
    return r


def _slid(board: Board, r: Route, vias: list[Point]) -> Iterator[Route]:
    """r with one run slid: an end onto the centre of the via of another trace (`vias`) it stands on, then by what would mend it exactly, then by
    small steps."""
    for turned in (False, True):
        t = dataclasses.replace(r, points=r.points[::-1], layers=r.layers[::-1]) if turned else r
        a, b = t.points[0], t.points[1]
        for v in [*vias, *r.vias]:
            long = math.dist(a, b)
            if not 1e-3 < math.dist(a, v) <= r.via_pad / 2 + r.width / 2 or long < 1e-6:
                continue
            by = ((v[0] - a[0]) * -(b[1] - a[1]) + (v[1] - a[1]) * (b[0] - a[0])) / long
            new = _slide(t, 0, by) if abs(by) > 1e-4 else t
            if new is not None and len(new.points) == len(t.points):
                new = dataclasses.replace(new, points=[v, *new.points[1:]])
                if (new.points[1][0] - v[0]) * (b[0] - a[0]) + (new.points[1][1] - v[1]) * (b[1] - a[1]) > 0:
                    yield dataclasses.replace(new, points=new.points[::-1], layers=new.layers[::-1]) if turned else new
    pads = [p for p in board.pads if p.net == r.net and not p.via]
    yield from _straight_across(r, pads)
    yield from _cut(r)
    exact, wide, plain = [], [], []
    for i, (a, b) in enumerate(zip(r.points, r.points[1:])):
        long = math.dist(a, b)
        if long < 1e-6:
            continue
        nx, ny = -(b[1] - a[1]) / long, (b[0] - a[0]) / long
        off = lambda p, a=a, nx=nx, ny=ny: (p[0] - a[0]) * nx + (p[1] - a[1]) * ny  # noqa: E731
        wants = [off(v) for v in r.vias if min(math.dist(v, a), math.dist(v, b)) < NEAR_MM]
        wants += [off(p.at) for p in pads for q in (a, b) if math.dist(p.at, q) < 2 * NEAR_MM]
        wants += [off(r.points[j]) for j in (i - 1, i + 2) if 0 <= j < len(r.points)]      # the short run beside it gone
        for j in (i - 2, i + 2):
            if 0 <= j < len(r.layers) and r.layers[j] == r.layers[i]:
                c, d = r.points[j], r.points[j + 1]
                if abs((d[0] - c[0]) * nx + (d[1] - c[1]) * ny) < 1e-6 * max(1.0, math.dist(c, d)):
                    step = off(c)
                    wants.append(step)
                    wide.append((abs(step - math.copysign(JOG_OFFSET_MM + 0.002, step)), i, step - math.copysign(JOG_OFFSET_MM + 0.002, step)))
        exact += [(abs(w), i, w) for w in wants if 1e-4 < abs(w) <= NEAR_MM + 0.01]
        plain += [(abs(w), i, w) for w in STEPS_MM]
    # drawn out straight before drawn out wide
    for _far, i, by in [*sorted(set(exact)), *sorted(w for w in set(wide) if w[0] <= NEAR_MM), *sorted(plain)]:
        new = _slide(r, i, by)
        if new is not None:
            yield new
    # a pin's link into the pad under its own part, whose edge it stands almost on: a little thinner and a hair inside
    ends = [{p.owner for p in pads if p.owner and distance(p.shape, Shape((q,))) <= 0.0} for q in (r.points[0], r.points[-1])]
    if len(r.points) == 2 and r.width > SLIM_MM and ends[0] & ends[1]:
        for by in (0.0, 0.025, -0.025, 0.05, -0.05):
            new = _slide(dataclasses.replace(r, width=SLIM_MM), 0, by)
            if new is not None and math.dist(*new.points) < LINK_MM:
                yield new


def _straight_across(r: Route, pads: list[Pad]) -> Iterator[Route]:
    """One straight run between the pads r joins, where they stand side by side: beside their middles if need be."""
    if len(r.points) < 3 or r.vias or len(set(r.layers)) > 1:
        return
    one, two = ([p for p in pads if p.on(r.layers[0]) and distance(p.shape, Shape((q,))) <= 0.0] for q in (r.points[0], r.points[-1]))
    for p in one:
        for q in two:
            for k in (0, 1) if p is not q else ():
                lo, hi = (f(p.shape.box[j], q.shape.box[j]) for f, j in ((max, k), (min, k + 2)))
                lo, hi = lo + r.width / 2, hi - r.width / 2
                for at in dict.fromkeys(min(max(v, lo), hi) for v in (p.at[k], q.at[k], (lo + hi) / 2)) if lo <= hi else ():
                    ends = [tuple(round(at if j == k else o.at[j], 4) for j in (0, 1)) for o in (p, q)]
                    yield dataclasses.replace(r, points=ends, layers=r.layers[:1])


def _cut(r: Route) -> Iterator[Route]:
    """r with a few short runs taken out: the run before them goes on to where it meets the run after them, and the one via among them goes there.
    Then with a square corner cut off."""
    n = len(r.points)
    for skip in (2, 3, 4):
        for i in range(n - 1 - skip):
            a, b, c, d = r.points[i], r.points[i + 1], r.points[i + skip], r.points[i + skip + 1]
            if sum(math.dist(p, q) for p, q in zip(r.points[i + 1:i + skip + 1], r.points[i + 2:i + skip + 1])) > 3 * NEAR_MM:
                continue
            ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
            across = ux * vy - uy * vx
            if abs(across) < 1e-3 * math.hypot(ux, uy) * math.hypot(vx, vy) or across == 0.0:
                continue
            t = ((c[0] - a[0]) * vy - (c[1] - a[1]) * vx) / across
            x = (round(a[0] + ux * t, 4), round(a[1] + uy * t, 4))
            inside = r.points[i + 1:i + skip + 1]
            gone = [v for v in r.vias if any(math.dist(v, p) < 1e-3 for p in inside)]
            before, after = r.layers[i], r.layers[i + skip]
            if t <= 0.0 or (d[0] - x[0]) * vx + (d[1] - x[1]) * vy <= 0.0 or len(gone) != (before != after):
                continue
            yield _plain(dataclasses.replace(r, points=[*r.points[:i + 1], x, *r.points[i + skip + 1:]], layers=[*r.layers[:i + 1], *r.layers[i + skip:]],
                                             vias=[x if v in gone else v for v in r.vias]))
    for k in range(1, n - 1):
        a, p, b = r.points[k - 1:k + 2]
        la, lb = math.dist(a, p), math.dist(p, b)
        if r.layers[k - 1] != r.layers[k] or min(la, lb) < 1e-6 or abs((a[0] - p[0]) * (b[0] - p[0]) + (a[1] - p[1]) * (b[1] - p[1])) > 1e-3 * la * lb:
            continue
        for leg in (1.0, 0.6, 0.35, 0.2):
            if leg < min(la, lb) and all(math.dist(p, v) > 1e-3 for v in r.vias):
                ends = [(round(p[0] + (q[0] - p[0]) / size * leg, 4), round(p[1] + (q[1] - p[1]) / size * leg, 4)) for q, size in ((a, la), (b, lb))]
                yield dataclasses.replace(r, points=[*r.points[:k], *ends, *r.points[k + 1:]], layers=[*r.layers[:k], r.layers[k], *r.layers[k:]])


def _slide(r: Route, i: int, by: float) -> Route | None:
    """r with its i-th run moved `by` along its normal, the runs beside it brought to where they meet it, a via at a bend with them."""
    a, b = r.points[i], r.points[i + 1]
    long = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / long, (b[1] - a[1]) / long
    ends = []
    for at, far in ((i, i - 1), (i + 1, i + 2)):
        p = r.points[at]
        moved = (p[0] - uy * by, p[1] + ux * by)
        if 0 <= far < len(r.points):
            q = r.points[far]
            wx, wy = p[0] - q[0], p[1] - q[1]
            across = -wx * uy + wy * ux
            size = math.hypot(wx, wy)
            if size < 1e-6 or abs(across) < 1e-3 * size:
                return None
            t = 1.0 + by / across          # along q -> p, to the slid line
            if t < 0.0:
                return None
            moved = (q[0] + wx * t, q[1] + wy * t)
        ends.append((round(moved[0], 4), round(moved[1], 4)))
    if (ends[1][0] - ends[0][0]) * ux + (ends[1][1] - ends[0][1]) * uy < -1e-6:
        return None
    points = list(r.points)
    vias = list(r.vias)
    for at, new in zip((i, i + 1), ends):
        vias = [new if math.dist(v, points[at]) < 1e-3 else v for v in vias]
        points[at] = new
    # a run that has shrunk to nothing goes; where the layer changes at it the via stands there
    kept, layers = [points[0]], []
    for p, layer in zip(points[1:], r.layers):
        if math.dist(p, kept[-1]) < 1e-3:
            continue
        kept.append(p)
        layers.append(layer)
    return _plain(dataclasses.replace(r, points=kept, layers=layers, vias=vias)) if layers else None
