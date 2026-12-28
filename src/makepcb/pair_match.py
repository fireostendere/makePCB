"""The two lines of a differential pair laid again side by side among the finished copper, then brought to one length (PCB-DIFFPAIR): the shorter
gets a loop where there is room for it."""
from __future__ import annotations

import dataclasses
import math
from pathlib import Path

from .board_gates import DIFFPAIR_LENGTH_MM, named_pairs
from easyeda_conv.board_reader import Board
from .cleanup import FabSpace, apply, direction
from easyeda_conv.geom import Shape, distance
from .router import Policy, Route, Search, _edit, _pairs, route

CORNER_MM = 0.25         # each corner of a loop is cut at 45 degrees by this much
TOP_MM = 0.25            # the loop's far side between its corners; its two legs stand 2 * CORNER_MM + TOP_MM apart
STEP_MM = 0.25           # places tried along a line
HIGH_MM = 3.0            # how far a loop may stand out of its line
GOOD_MM = 0.3            # lines this near in length are left
APART_MM = 8.0           # a pair is laid again when its lines run apart for longer
LONGER = 1.35            # and may get so much longer by it, and LONGER_MM
LONGER_MM = 3.0


def _length(routes: list[Route]) -> float:
    return sum(math.dist(a, b) for r in routes for a, b in zip(r.points, r.points[1:]))


def _loop(a: tuple[float, float], b: tuple[float, float], start: float, side: int, high: float) -> list[tuple[float, float]]:
    """A loop `high` out of the straight line a-b, from `start` along it."""
    n = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / n, (b[1] - a[1]) / n
    c, t = CORNER_MM, TOP_MM
    spots = [(0, 0), (c, c), (c, high - c), (2 * c, high), (2 * c + t, high), (3 * c + t, high - c), (3 * c + t, c), (4 * c + t, 0)]
    return [(round(a[0] + ux * (start + x) - uy * side * y, 4), round(a[1] + uy * (start + x) + ux * side * y, 4)) for x, y in spots]


def _longer(space: FabSpace, routes: list[Route], more: float, held: list[Shape]) -> list[Route] | None:
    """The net's routes with one loop that adds `more` mm, or None without a place for it. `held`: the mate's copper by which it keeps off."""
    high = (more + 4 * CORNER_MM * (2 - math.sqrt(2))) / 2          # each cut corner takes (2 - sqrt 2) * CORNER_MM off the way
    foot = 4 * CORNER_MM + TOP_MM
    if not 2 * CORNER_MM <= high <= HIGH_MM:
        return None
    best = None
    for n, r in enumerate(routes):
        for k, (a, b, layer) in enumerate(zip(r.points, r.points[1:], r.layers)):
            free = math.dist(a, b) - foot - 0.4
            if free < 0 or direction(a, b) is None:
                continue
            own = [Shape((p, q), o.width / 2) for m, o in enumerate(routes) for j, (p, q, on) in enumerate(zip(o.points, o.points[1:], o.layers)) if on == layer and (m, j) != (n, k)]
            own += [Shape((v,), o.via_pad / 2) for o in routes for v in o.vias]
            for s in range(int(free / STEP_MM) + 1):
                for side in (1, -1):
                    loop = _loop(a, b, 0.2 + s * STEP_MM, side, high)
                    parts = [Shape((p, q), r.width / 2) for p, q in zip(loop, loop[1:])]
                    if not all(space.segment_ok(p, layer, r.net) for p in parts) or any(distance(p, o) < space.space for p in parts[1:-1] for o in own):
                        continue
                    far = min((distance(p, o) for p in parts for o in held), default=9.0)          # beside the mate it stands on the outer side
                    if best is None or far > best[0]:
                        best = (far, n, k, loop)
    if best is None:
        return None
    _far, n, k, loop = best
    r = routes[n]
    new = dataclasses.replace(r, points=[*r.points[:k + 1], *loop, *r.points[k + 1:]], layers=[*r.layers[:k], *[r.layers[k]] * (len(loop) + 1), *r.layers[k + 1:]])
    return [*routes[:n], new, *routes[n + 1:]]


def together(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict, policy: Policy, rules: Path | None = None) -> list[Route]:
    """Each pair whose lines run apart taken up and laid again, as a pair with all the other copper where it is: the plan of all nets at once lets
    the lines go apart where many nets want one place, and most of those have moved on by the end. Kept where the two run together for longer."""
    from .plan import parted
    space = FabSpace(board, spec, box).space

    def apart(laid: list[Route], pair: tuple[str, str]) -> float:
        far = 0.0
        for net, other in (pair, pair[::-1]):
            line = [(p, q, layer, o.width) for o in laid if o.net == other for p, q, layer in zip(o.points, o.points[1:], o.layers)]
            far += sum(parted(space, r, line) for r in laid if r.net == net) / 2
        return far

    pairs = [(a, b) for a, b, _ in _pairs(board, sorted({r.net for r in routes}))]
    was = {pair: apart(routes, pair) for pair in pairs}
    for pair in sorted((p for p in pairs if was[p] > APART_MM), key=lambda p: -was[p]):
        mine, rest = [r for r in routes if r.net in pair], [r for r in routes if r.net not in pair]
        new, left = route(apply(board, [_edit(r, policy) for r in rest]), list(pair), box, rules=rules, policy=policy, max_tries=3,
                          search=Search(power_first=True, seconds=25, plan_seconds=20), log=lambda _: None)
        if not left and apart(new, pair) < was[pair] - 1.0 and _length(new) < LONGER * _length(mine) + 2 * LONGER_MM:
            routes = rest + new
    return routes


def match(board: Board, routes: list[Route], spec: dict, *, limit: float = DIFFPAIR_LENGTH_MM, policy: Policy | None = None) -> list[Route]:
    """The routes with the pairs whose lengths differ by more than half the limit made equal: one loop, or several smaller ones."""
    pol = policy or Policy()
    by_net: dict[str, list[Route]] = {}
    for r in routes:
        by_net.setdefault(r.net, []).append(r)
    pairs = [p for p in dict.fromkeys([*((a, b) for a, b, _ in board.diff_pairs), *named_pairs(by_net)]) if all(n in by_net for n in p)]
    if not pairs:
        return routes
    space = FabSpace(board, spec)
    for r in routes:
        for a, b, layer in zip(r.points, r.points[1:], r.layers):
            space.add(layer, Shape((a, b) if a != b else (a,), r.width / 2), r.net, "trace")
        for v in r.vias:
            for layer in space.layers:
                space.add(layer, Shape((v,), (r.via_pad or pol.via_pad) / 2), r.net, "via")
            space.add_via(v, r.via_drill or pol.via_drill, r.net)
    before = {net: sum(s.length for s in board.segments if s.net == net) for net in by_net}
    for pair in pairs:
        plus, minus = (before[n] + _length(by_net[n]) for n in pair)
        short, more = pair[plus > minus], abs(plus - minus)
        if more <= max(GOOD_MM, limit / 2):
            continue
        held = [Shape((p, q), r.width / 2) for r in by_net[pair[plus <= minus]] for p, q in zip(r.points, r.points[1:])]
        for pieces in range(1, 9):
            now: list[Route] | None = by_net[short]
            for _ in range(pieces):
                now = _longer(space, now, more / pieces, held) if now is not None else None
            if now is not None:
                for r in now:                       # the next pair keeps off the loop
                    for a, b, layer in zip(r.points, r.points[1:], r.layers):
                        space.add(layer, Shape((a, b) if a != b else (a,), r.width / 2), r.net, "trace")
                by_net[short] = now
                break
    out, taken = [], dict.fromkeys(by_net, 0)
    for r in routes:
        out.append(by_net[r.net][taken[r.net]])
        taken[r.net] += 1
    return out
