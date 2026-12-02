"""Move parts on the board model, for any CAD makePCB reads, and find free places for one.

A part is its pads (the model keeps no outline): its courtyard is taken as the box round its pads grown by
COURTYARD on each side, as IPC-7351 grows a land pattern's. A free place for a part keeps its courtyard off every
other part's courtyard on the same side, every pad of it the fab's pad-to-pad gap from other parts' pads, its pads off
holes and the board edge, and off copper of other nets that is not to be moved (frozen copper, differential pairs);
other copper in the way is counted, as it gets routed again.

Edits: {"op": "move", "ref": R, "dx": .., "dy": .., "rotate": degrees counter-clockwise, "about": [x, y]} — the part
turned about the point, then shifted; cleanup.apply makes it on the model (placement.move).
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any

from .board_gates import JLCPCB_LIMITS, _fab_value, _pair_nets
from .board_reader import Board, Pad
from .geom import Shape, box_of, distance

COURTYARD = 0.25


def _turn(p: tuple[float, float], about: tuple[float, float], deg: float, dx: float, dy: float) -> tuple[float, float]:
    a = math.radians(deg)
    x, y = p[0] - about[0], p[1] - about[1]
    return (round(about[0] + x * math.cos(a) - y * math.sin(a) + dx, 4),
            round(about[1] + x * math.sin(a) + y * math.cos(a) + dy, 4))


def _moved_pad(p: Pad, about: tuple[float, float], deg: float, dx: float, dy: float) -> Pad:
    def shape(s: Shape) -> Shape:
        return Shape(tuple(_turn(q, about, deg, dx, dy) for q in s.points), s.radius, s.filled)
    return dataclasses.replace(p, shape=shape(p.shape), at=_turn(p.at, about, deg, dx, dy),
                               paste=tuple(shape(s) for s in p.paste), angle=p.angle + math.radians(deg))


def move(board: Board, ref: str, dx: float, dy: float, rotate: float = 0.0,
         about: tuple[float, float] | None = None) -> Board:
    """The board with the part's pads (and holes) turned about the point and shifted."""
    mine = [p for p in board.pads if p.owner == ref and not p.via]
    if not mine:
        raise ValueError(f"no part {ref} on the board")
    about = about or centre(mine)
    pads = [_moved_pad(p, about, rotate, dx, dy) if p.owner == ref and not p.via else p for p in board.pads]
    holes = [(_turn(at, about, rotate, dx, dy), d, owner) if owner == ref else (at, d, owner)
             for at, d, owner in board.holes]
    return dataclasses.replace(board, pads=pads, holes=holes)


def centre(pads: list[Pad]) -> tuple[float, float]:
    x0, y0, x1, y1 = box_of([q for p in pads for q in (p.shape.box[:2], p.shape.box[2:])])
    return round((x0 + x1) / 2, 4), round((y0 + y1) / 2, 4)


def courtyard(pads: list[Pad]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = box_of([q for p in pads for q in (p.shape.box[:2], p.shape.box[2:])])
    return x0 - COURTYARD, y0 - COURTYARD, x1 + COURTYARD, y1 + COURTYARD


def _side(pads: list[Pad], board: Board) -> set[int]:
    return set(board.layers) if any(p.layers is None for p in pads) else {x for p in pads for x in (p.layers or ())}


def free_places(board: Board, ref: str, target: tuple[float, float], radius: float, *, frozen: Board | None = None,
                step: float = 0.1, angles: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0),
                spec: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Places for the part with its centre within `radius` of `target`, nearest first: each a move edit with the
    distance and the routed copper in the way."""
    spec = spec or JLCPCB_LIMITS
    multi = len(board.layers) > 2
    pad_gap = _fab_value(spec, "smd_pad_to_pad_mm", multi) or 0.15
    space = _fab_value(spec, "space_mm", multi) or 0.1
    hole_gap = _fab_value(spec, "pth_hole_to_trace_mm", multi) or 0.28
    edge = _fab_value(spec, "copper_to_edge_mm", multi) or 0.2
    mine = [p for p in board.pads if p.owner == ref and not p.via]
    side = _side(mine, board)
    here = centre(mine)
    others: dict[str, list[Pad]] = {}
    for p in board.pads:
        if p.owner != ref and not p.via and p.owner and (p.layers is None or set(p.layers) & side):
            others.setdefault(p.owner, []).append(p)
    yards = {r: courtyard(ps) for r, ps in others.items()}
    frozen_keys = {(s.layer, round(s.a[0], 3), round(s.a[1], 3), round(s.b[0], 3), round(s.b[1], 3))
                   for s in frozen.segments} if frozen is not None else set()
    pairs = _pair_nets(board)
    fixed = [s for s in board.segments if s.layer in side and (s.net in pairs or (
        s.layer, round(s.a[0], 3), round(s.a[1], 3), round(s.b[0], 3), round(s.b[1], 3)) in frozen_keys)]
    vias = [p for p in board.pads if p.via and p.drilled]
    holes = [(p.at, p.hole / 2) for p in board.pads if p.hole > 0 and p.owner != ref] + \
        [(at, d / 2) for at, d, owner in board.holes if owner != ref]
    edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
    found = []
    n = int(radius / step)
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            c = (target[0] + i * step, target[1] + j * step)
            if math.dist(c, target) > radius:
                continue
            for deg in angles:
                dx, dy = c[0] - here[0], c[1] - here[1]
                moved = [_moved_pad(p, here, deg, dx, dy) for p in mine]
                yard = courtyard(moved)
                near = lambda b, r=1.0: not (b[0] > yard[2] + r or b[2] < yard[0] - r  # noqa: E731
                                             or b[1] > yard[3] + r or b[3] < yard[1] - r)
                if any(near(y, 0.0) and not (y[0] >= yard[2] or y[2] <= yard[0] or y[1] >= yard[3] or y[3] <= yard[1])
                       for y in yards.values()):
                    continue
                if any(distance(m, p.shape) < pad_gap for r, ps in others.items() if near(yards[r])
                       for p in ps for m in (q.shape for q in moved)):
                    continue
                if any(distance(q.shape, Shape((at,), rr)) < hole_gap for q in moved for at, rr in holes
                       if near((at[0] - rr, at[1] - rr, at[0] + rr, at[1] + rr))):
                    continue
                if any(distance(q.shape, Shape((a, b))) < edge for q in moved for a, b in edges):
                    continue
                if any(s.net != q.net and distance(q.shape, s.shape) < space for q in moved for s in fixed
                       if near(s.shape.box)):
                    continue
                in_way = {s.net for q in moved for s in board.segments
                          if s.layer in side and s.net != q.net and near(s.shape.box) and distance(q.shape, s.shape) < space}
                in_way |= {v.net for q in moved for v in vias
                           if v.net != q.net and near(v.shape.box) and distance(q.shape, v.shape) < space}
                if any(v.net in pairs for v in vias if v.net in in_way):
                    continue
                found.append({"op": "move", "ref": ref, "dx": round(dx, 4), "dy": round(dy, 4), "rotate": deg,
                              "about": list(here), "distance": round(math.dist(c, target), 3),
                              "in_the_way": sorted(n for n in in_way if n)})
    found.sort(key=lambda e: (len(e["in_the_way"]), e["distance"]))
    return found
