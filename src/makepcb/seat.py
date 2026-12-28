"""A plane pad's via moved to where the poured copper closes round it (PCB-POUREDGE): its ring wholly inside the pour of each layer, not half over
the gap the pour keeps from the next net's via or trace. The way to it stays one trace of at most one bend, and nothing the drawing gates find is
added. A via with no such place in reach stays, or goes where fewer layers cut it."""
from __future__ import annotations

import dataclasses
import math
from typing import Any

import numpy as np

from easyeda_conv.board_reader import Board
from .cleanup import FabSpace, apply, links
from easyeda_conv.geom import Point, Shape, distance
from .plan import _Laid, _on_pads, _sound
from .router import Policy, Route, _edit, _found
from .spare import _at, _in_the_plane

SURE_MM = 0.06           # past the pour's clearance (PCB-POUREDGE asks 0.05)
REACH_MM = 1.6           # how far from its pad the via may go
STEP_MM = 0.1


def seat(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy) -> list[Route]:
    need = {net: max(p.clearance or 0.0 for p in board.pours if p.net == net) + SURE_MM for net in {p.net for p in board.pours if p.net}}
    if not need:
        return routes
    space = FabSpace(board, spec, box)
    laid = _Laid(space)
    out = list(routes)
    for k, r in enumerate(out):
        laid.lay(str(k), [r])
    whole = apply(board, [_edit(r, policy) for r in out])
    deep = _in_the_plane(whole)
    for k, r in enumerate(out):
        # a pad's own way into the plane: one trace, one layer, the via at its end and nothing else at it
        if r.net not in need or r.chain or len(r.vias) != 1 or len(set(r.layers)) != 1 or not r.points:
            continue
        flip = math.dist(r.vias[0], r.points[0]) < 1e-3
        pts = r.points[::-1] if flip else r.points
        if math.dist(r.vias[0], pts[-1]) > 1e-3 or _at(pts[-1]) not in deep.get(r.net, set()) \
                or any(j != k and q.net == r.net and any(math.dist(p, pts[-1]) < 0.3 for p in (*q.points, *q.vias)) for j, q in enumerate(out)):
            continue
        near = _foreign(whole, r.net, pts[0], REACH_MM + need[r.net] + r.via_pad)
        ring = r.via_pad / 2
        cut = lambda v, near=near, ring=ring, net=r.net: sum(any(distance(Shape((v,), ring), s) < need[net] for s in shapes) for shapes in near.values())  # noqa: E731
        now = cut(pts[-1])
        if not now:
            continue
        alone = dataclasses.replace(board, pads=[p for p in board.pads if p.net == r.net and math.dist(p.at, pts[0]) < 6.0],
                                    segments=[s for s in board.segments if s.net == r.net], turns=[], pours=[])
        laid.lift(str(k))
        flaws = len(_found(alone, [r], policy))
        best = r
        steps = np.arange(-math.ceil(REACH_MM / STEP_MM), math.ceil(REACH_MM / STEP_MM) + 1) * STEP_MM
        spots = sorted((math.hypot(dx, dy), (round(pts[0][0] + dx, 4), round(pts[0][1] + dy, 4))) for dx in steps for dy in steps if math.hypot(dx, dy) <= REACH_MM)
        for _far, v in spots:
            if not space.via_ok(v, r.via_pad, r.via_drill, r.net) or (bad := cut(v)) >= now:
                continue
            for way in links(pts[0], v):
                line = [pts[0], *way, v]
                line = [p for n, p in enumerate(line) if not n or math.dist(p, line[n - 1]) > 1e-6]
                new = dataclasses.replace(r, points=line, layers=[r.layers[0]] * (len(line) - 1), vias=[v])
                if len(line) < 2 or len(line) > 3 or not _sound(space, [new], r.net) or not _on_pads(alone, dataclasses.replace(r, points=pts), new):
                    continue
                if len(_found(alone, [new], policy)) <= flaws:
                    best, now = new, bad
                    break
            if not now:
                break
        out[k] = best
        laid.lay(str(k), [best])
        if best is not r:
            whole = apply(board, [_edit(q, policy) for q in out])
    return out


def _foreign(board: Board, net: str, at: Point, reach: float) -> dict[int, list[Shape]]:
    """Per copper layer what of the other nets stands within reach."""
    x0, y0, x1, y1 = at[0] - reach, at[1] - reach, at[0] + reach, at[1] + reach
    beside = lambda b: b[0] < x1 and b[2] > x0 and b[1] < y1 and b[3] > y0  # noqa: E731
    found: dict[int, list[Shape]] = {layer: [] for layer in board.layers}
    for p in board.pads:
        if p.net != net and beside(p.shape.box):
            for layer in board.layers:
                if p.on(layer) and (not p.via or p.drilled):
                    found[layer].append(p.shape)
    for s in board.segments:
        if s.net != net and beside(s.shape.box):
            found[s.layer].append(s.shape)
    return found
