"""Move parts on the board model, for any CAD makePCB reads, and find free places for one.

A part is its pads (the model keeps no outline): its courtyard is taken as the box round its pads grown by
COURTYARD on each side, as IPC-7351 grows a land pattern's. A free place for a part keeps its courtyard off every
other part's courtyard on the same side, every pad of it the fab's pad-to-pad gap from other parts' pads (for hand
soldering, the default, the room a soldering iron needs: board_gates.hand_gap, PCB-SPACING), its pads off
holes and the board edge, and off copper of other nets that is not to be moved (frozen copper, differential pairs);
other copper in the way is counted, as it gets routed again.

Edits: {"op": "move", "ref": R, "dx": .., "dy": .., "rotate": degrees counter-clockwise, "about": [x, y]} — the part
turned about the point, then shifted; cleanup.apply makes it on the model (placement.move).
"""

from __future__ import annotations

import dataclasses
import math
import sys
from pathlib import Path
from typing import Any

from .board_gates import JLCPCB_LIMITS, _fab_value, _pair_nets, _rules_data, hand_gap
from easyeda_conv.board_reader import Board, Pad
from easyeda_conv.geom import Shape, box_of, distance, point_in_polygon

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
                               routing_envelope=shape(p.routing_envelope) if p.routing_envelope else None,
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
                spec: dict[str, Any] | None = None, spacing: float = 0.0,
                window: tuple[float, float, float, float] | None = None,
                courtyards: bool = True, hard_copper: bool = False, hand: bool = True) -> list[dict[str, Any]]:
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
    gaps = {r: max(pad_gap, hand_gap(board, ref, r) if hand else 0.0) for r in others}
    frozen_keys = {(s.layer, round(s.a[0], 3), round(s.a[1], 3), round(s.b[0], 3), round(s.b[1], 3))
                   for s in frozen.segments} if frozen is not None else set()
    pairs = _pair_nets(board)
    fixed = [s for s in board.segments if s.layer in side and (hard_copper or s.net in pairs or (
        s.layer, round(s.a[0], 3), round(s.a[1], 3), round(s.b[0], 3), round(s.b[1], 3)) in frozen_keys)]
    vias = [p for p in board.pads if p.via and p.drilled]
    # each hole with its own gap to a pad: a pin's (PTH) the fab's pin-hole gap, a via's its via-hole gap, and a
    # via's copper the solder mask web to a soldered pad (PCB-VIAINPAD)
    via_gap = _fab_value(spec, "via_hole_to_trace_mm", multi) or 0.2
    holes = [(p.at, p.hole / 2, via_gap if p.via else hole_gap) for p in board.pads
             if p.hole > 0 and p.owner != ref and (p.drilled or not p.via)] + \
        [(at, d / 2, hole_gap) for at, d, owner in board.holes if owner != ref]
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
                if window is not None and not (window[0] <= yard[0] and yard[2] <= window[2]
                                               and window[1] <= yard[1] and yard[3] <= window[3]):
                    continue
                yard = (yard[0] - spacing, yard[1] - spacing, yard[2] + spacing, yard[3] + spacing)
                near = lambda b, r=1.0: not (b[0] > yard[2] + r or b[2] < yard[0] - r  # noqa: E731
                                             or b[1] > yard[3] + r or b[3] < yard[1] - r)
                if courtyards and any(near(y, 0.0) and not (y[0] >= yard[2] or y[2] <= yard[0] or y[1] >= yard[3]
                                                            or y[3] <= yard[1]) for y in yards.values()):
                    continue
                if any(distance(m, p.shape) < gaps[r] for r, ps in others.items() if near(yards[r], 1.6)
                       for p in ps for m in (q.shape for q in moved)):
                    continue
                if any(distance(q.shape, Shape((at,), rr)) < gap for q in moved for at, rr, gap in holes
                       if near((at[0] - rr, at[1] - rr, at[0] + rr, at[1] + rr))):
                    continue
                if any(v.net != q.net and distance(q.shape, v.shape) < (max(space, 0.1) if hard_copper else 0.1)
                       for q in moved for v in vias if near(v.shape.box)):
                    continue
                if any(distance(q.shape, Shape((a, b))) < edge for q in moved for a, b in edges):
                    continue
                # clear of the edge is not enough: a part wholly outside the outline is clear of it too
                if edges and not all(point_in_polygon(q.at, board.outline) for q in moved):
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


def _attraction(board: Board, ref: str, crowd: int = 8, skip: frozenset[str] = frozenset()) -> tuple[float, float] | None:
    """Where the part would like to be: the mean of the nearest pad of each net it shares with parts already in
    place (`skip`: parts not placed yet). Nets on more than `crowd` pads, ground and supplies, pull from everywhere
    and are left out."""
    mine = [p for p in board.pads if p.owner == ref and not p.via]
    here = centre(mine)
    count: dict[str, int] = {}
    for p in board.pads:
        if p.net and not p.via:
            count[p.net] = count.get(p.net, 0) + 1
    pulls = []
    for p in mine:
        if not p.net or count.get(p.net, 0) > crowd:
            continue
        others = [q.at for q in board.pads if q.net == p.net and q.owner != ref and q.owner not in skip and not q.via]
        if others:
            pulls.append(min(others, key=lambda q: math.dist(q, here)))
    if not pulls:
        return None
    return sum(x for x, _ in pulls) / len(pulls), sum(y for _, y in pulls) / len(pulls)


def _wirelength(pads: list[Pad], boxes: dict[str, tuple[float, float, float, float]]) -> float:
    """Half the perimeter of each net's box with these pads in it (ground and supplies left out)."""
    grown = dict(boxes)
    for p in pads:
        if p.net in grown:
            b = grown[p.net]
            grown[p.net] = (min(b[0], p.at[0]), min(b[1], p.at[1]), max(b[2], p.at[0]), max(b[3], p.at[1]))
    return sum((b[2] - b[0]) + (b[3] - b[1]) for n, b in grown.items() if n in {p.net for p in pads})


LIFT = 1000.0   # parts not placed yet wait this far off the board, out of everyone's way


def place(board: Board, refs: list[str], *, frozen: Board | None = None, spacing: float = 0.4,
          radii: tuple[float, ...] = (4.0, 6.0, 8.0), step: float = 0.25, crowd: int = 8,
          window: tuple[float, float, float, float] | None = None,
          log: Any = None, accept: Any = None, tries: int = 40,
          hand: bool = True) -> tuple[Board, list[dict[str, Any]], list[str]]:
    """Place these parts again: all of them lifted off the board, then put back one after another (the most pads
    first), each where its nets to the parts already in place come out shortest among the free places near them,
    inside the window, courtyards `spacing` apart for the traces between them (narrower where nothing else fits).
    `accept(board, ref)`: a place is taken only if this holds for the board with the part there (the router's
    `escapes`: every pad keeps a way out); the `tries` best places are asked, the best of all is kept if none holds.
    The other parts stay. Returns the board, the move edits (one per part, from where it was) and the parts no
    place took (they stay lifted, off the board: the caller decides)."""
    from .cleanup import apply
    count: dict[str, int] = {}
    for p in board.pads:
        if p.net and not p.via:
            count[p.net] = count.get(p.net, 0) + 1
    order = sorted(refs, key=lambda r: -sum(1 for p in board.pads if p.owner == r and not p.via))
    home = {r: centre([p for p in board.pads if p.owner == r and not p.via]) for r in refs}
    board = apply(board, [{"op": "move", "ref": r, "dx": LIFT, "dy": LIFT, "rotate": 0.0, "about": list(home[r])}
                          for r in refs])
    waiting = set(refs)
    total: dict[str, dict[str, Any]] = {}
    unplaced: list[str] = []
    for ref in order:
        waiting.discard(ref)
        mine = [p for p in board.pads if p.owner == ref and not p.via]
        target = _attraction(board, ref, crowd, frozenset(waiting)) or home[ref]
        nets = {p.net for p in mine if p.net and count.get(p.net, 0) <= crowd}
        boxes = {}
        for n in nets:
            at = [q.at for q in board.pads if q.net == n and q.owner != ref and q.owner not in waiting and not q.via]
            if at:
                boxes[n] = (min(x for x, _ in at), min(y for _, y in at), max(x for x, _ in at), max(y for _, y in at))
        def cost(e: dict[str, Any]) -> float:
            moved = [_moved_pad(p, tuple(e["about"]), e["rotate"], e["dx"], e["dy"]) for p in mine]
            return _wirelength(moved, boxes) + 0.2 * e["distance"]

        strip = lambda e: {k: v for k, v in e.items() if k not in ("distance", "in_the_way")}  # noqa: E731
        best, first = None, None
        # the channel narrows before the search reaches farther, down to the fab's gaps alone; a place no pad can
        # be routed out of is no place: the search goes on
        for gap in sorted({spacing, min(spacing, 0.25), min(spacing, 0.15), 0.0}, reverse=True):
            for radius in radii:
                found = free_places(board, ref, target, radius, frozen=frozen, step=step, spacing=gap, window=window,
                                    hard_copper=True, hand=hand)
                if not found:
                    continue
                ranked = sorted(found, key=cost)
                first = first or ranked[0]
                best = ranked[0] if accept is None else \
                    next((e for e in ranked[:tries] if accept(apply(board, [strip(e)]), ref)), None)
                if best is not None:
                    break
            if best is not None:
                break
        if best is None and first is not None:
            best = first
            if log is not None:
                log(f"{ref}: no place within {radii[-1]} mm leaves every pad a way out; the nearest free one taken")
        if best is None:           # its old place, if that keeps every rule; else it stays off the board
            # the fab's gaps alone: a part placed tight before may keep a courtyard that touches a neighbour's
            back = free_places(board, ref, home[ref], 0.001, frozen=frozen, step=0.001, window=window,
                               courtyards=False, hard_copper=True, hand=hand)
            back = [e for e in back if e["rotate"] == 0.0]
            if not back:
                unplaced.append(ref)
                if log is not None:
                    log(f"{ref}: no free place within {radii[-1]} mm of its nets in the window, nor its old one")
                continue
            best = back[0]
            if log is not None:
                log(f"{ref}: no new place; its old one keeps the fab's gaps (courtyard tight)")
        pick = strip(best)
        board = apply(board, [pick])
        # one edit per part from its old place: the turn about the old centre, then the shift
        now = centre([p for p in board.pads if p.owner == ref and not p.via])
        total[ref] = {"op": "move", "ref": ref, "rotate": pick["rotate"], "about": list(home[ref]),
                      "dx": round(now[0] - home[ref][0], 4), "dy": round(now[1] - home[ref][1], 4)}
        if log is not None:
            log(f"{ref}: {total[ref]['dx']:+.2f}, {total[ref]['dy']:+.2f}, turned {pick['rotate']:.0f}")
    moves = [e for e in total.values() if abs(e["dx"]) > 1e-6 or abs(e["dy"]) > 1e-6 or e["rotate"]]
    return board, moves, unplaced


def legalize(board: Board, rules: Path | None = None, *, radius: float = 3.0, step: float = 0.1,
             passes: int = 4, log: Any = None) -> tuple[Board, list[dict[str, Any]], list[tuple[str, ...]]]:
    """Move parts until PCB-SPACING passes: of each pair too close for its assembly (hand soldering by default) the
    part with fewer pads, never one with more than four or a connector or module, goes to the nearest free place
    within `radius`, turned as it is; a part under another's body comes out from under it; a supply capacitor stays
    within PCB-DECOUPLING's reach of the pin it serves. Returns the board, one move edit per part moved (from where it
    was) and the pairs left as they were."""
    from .board_gates import DECOUPLING_MM, bodies, hand_assembly, is_ground, spacing
    from .cleanup import apply
    data = _rules_data(rules) if rules is not None else {}
    hand = hand_assembly(data)
    spec = data.get("fab", JLCPCB_LIMITS)
    pads_of = lambda b, r: [p for p in b.pads if p.owner == r and not p.via]  # noqa: E731
    home = {}
    boxes = bodies(board)
    side_of = {board.layer_name(k): k for k in board.layers}

    def under_body(b: Board, ref: str) -> bool:
        mine = pads_of(b, ref)
        side = _side(mine, b)
        return any(r != ref and side_of.get(s) in side and any(x0 < p.at[0] < x1 and y0 < p.at[1] < y1 for p in mine)
                   for r, (s, (x0, y0, x1, y1)) in boxes.items())

    def serves(b: Board, ref: str) -> tuple[Pad, float] | None:
        """A supply capacitor's supply pad and how far it may stand from its nearest pin, None for other parts."""
        mine = pads_of(b, ref)
        hot = [p for p in mine if p.net and not is_ground(p.net)]
        if not (ref.startswith("C") and len(mine) == 2 and len(hot) == 1 and any(is_ground(p.net) for p in mine)):
            return None
        return hot[0], DECOUPLING_MM

    def pin_gap(b: Board, ref: str) -> float:
        hot, _ = serves(b, ref)
        counts: dict[str, int] = {}
        for p in b.pads:
            if p.owner and not p.via:
                counts[p.owner] = counts.get(p.owner, 0) + 1
        return min((distance(hot.shape, q.shape) for q in b.pads if q.net == hot.net and q.owner != ref and not q.via
                    and (counts.get(q.owner, 0) >= 3 or q.owner.startswith("L"))), default=0.0)

    left: list[tuple[str, ...]] = []
    for _ in range(passes):
        findings = [f for f in spacing(board, rules).findings if f.where != "rules"]
        if not findings:
            break
        moved, left = set(), []
        for f in findings:
            if "body" in f.message:
                candidates = [f.objects[0]]
            else:
                counts = {r: len(pads_of(board, r)) for r in f.objects}
                # the smaller part first, the other if the smaller finds no place
                candidates = sorted((r for r in f.objects if counts[r] <= 4 and hand_gap(board, r) == hand_gap(board)),
                                    key=lambda r: (counts[r], r))
            if any(r in moved for r in f.objects):
                continue           # judged again next pass, from where the part now stands
            for ref in candidates:
                reach = serves(board, ref)
                limit = max(reach[1], pin_gap(board, ref)) if reach else None
                here = centre(pads_of(board, ref))
                found = sorted(free_places(board, ref, here, radius, step=step, angles=(0.0,), spec=spec, hand=hand),
                               key=lambda e: e["distance"])
                for e in found:
                    trial = apply(board, [{k: v for k, v in e.items() if k not in ("distance", "in_the_way")}])
                    if under_body(trial, ref) or (limit is not None and pin_gap(trial, ref) > limit + 1e-6):
                        continue
                    board = trial
                    home.setdefault(ref, here)
                    moved.add(ref)
                    if log is not None:
                        log(f"{ref}: {e['dx']:+.2f}, {e['dy']:+.2f} ({', '.join(f.objects)})")
                    break
                if ref in moved:
                    break
            else:
                left.append(f.objects)
        if not moved:
            break
    edits = []
    for ref, was in home.items():
        now = centre(pads_of(board, ref))
        edits.append({"op": "move", "ref": ref, "rotate": 0.0, "about": list(was),
                      "dx": round(now[0] - was[0], 4), "dy": round(now[1] - was[1], 4)})
    return board, edits, left


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import sys
    from easyeda_conv.board_reader import read_board
    parser = argparse.ArgumentParser(prog="makepcb.placement", description="Move parts until PCB-SPACING passes "
                                     "(hand soldering by default; the rules file's \"assembly\": \"machine\" for "
                                     "machine assembly): writes the move edits.")
    parser.add_argument("board", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--radius", type=float, default=3.0, help="mm a part may move (default 3)")
    args = parser.parse_args(argv)
    try:
        _board, edits, left = legalize(read_board(args.board), args.rules, radius=args.radius,
                                       log=lambda line: print(line, file=sys.stderr))
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    args.out.write_text(json.dumps({"schema": "makepcb.edits.v1", "edits": edits, "left": left}, indent=1))
    print(f"{len(edits)} parts moved, {len(left)} pairs left: {left}")
    return 0 if not left else 1


if __name__ == "__main__":
    sys.exit(main())
