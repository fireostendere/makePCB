"""Places for the RefDes texts on the silk, all of a board at once (what PCB-REFDES, PCB-SILK and a reader with an iron ask).

    makepcb-refdes BOARD.dipxml OUT.dipxml [--keep C1,C2]

A name stands beside its own part and nearer to it than to any other, on no body, clear of pads, vias, holes, the silk's lines and
texts, level rather than turned, in the board's letters rather than smaller ones. Where two parts want the same place the one with
fewer places left gets it and the other moves on (the price of a contested place rises, as in negotiated routing). A name with no
place stays where it was and is listed. Only RefDesMarking/Silk and the part's marking font are written.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import math
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .board_gates import SILK_MIN_HEIGHT_MM, bodies
from easyeda_conv.board_reader import Board, BoardText, read_board
from easyeda_conv.geom import Shape, distance, rectangle
from easyeda_conv.text import HEIGHT_MM_PER_PT, marking_size

Box = tuple[float, float, float, float]

PAD_GAP = 0.12           # ink to a pad, a via's ring or a hole
SILK_GAP = 0.05          # ink to other ink (a text's box has its own 0.06 mm round the letters)
EDGE_GAP = 0.5
OWN_MARGIN = 0.15        # how much nearer the name is to its own part than to the next
LEAST_MARGIN = 0.03      # ... where there is no better place
REACH = 3.0              # how far from its part a name may stand
FAR = 1.0                # up to here a place is near
STEP = 0.1
SMALLER = 0.88           # the smaller letters, of the board's
ROUNDS = 60
FEW = 150                # a name with no more places than this (of a few thousand) may lose them all to vias


@dataclass(frozen=True)
class Spot:
    x: float
    y: float
    turned: bool
    points: float         # the letters' size
    box: Box
    cost: float


def _gap(a: Any, b: Box) -> Any:
    """Between two boxes; `a` may hold arrays."""
    return np.hypot(np.maximum(np.maximum(b[0] - a[2], a[0] - b[2]), 0.0), np.maximum(np.maximum(b[1] - a[3], a[1] - b[3]), 0.0))


def _fills_its_box(s: Shape) -> bool:
    if len(s.points) == 2:
        return s.radius < 0.15 and min(abs(s.points[0][0] - s.points[1][0]), abs(s.points[0][1] - s.points[1][1])) < 0.01
    return s.filled and not s.radius and len(s.points) == 4 and all(min(abs(x - s.box[0]), abs(x - s.box[2])) < 0.01 and min(abs(y - s.box[1]), abs(y - s.box[3])) < 0.01
                                                                    for x, y in s.points)


def reserve(board: Board, few: int = FEW) -> Board:
    """The board before it is routed, with the places of the names that have only a few drawn on it as silk of its own: the router
    puts no via there (cleanup.board_ink). The other names find a place after the routing."""
    heights = [t.height for t in board.texts if t.height and t.owner in board.footprints]
    if not heights:
        return board
    points = max(set(heights), key=heights.count) / HEIGHT_MM_PER_PT
    spots, _none = place(board, points, few=few)
    return dataclasses.replace(board, texts=[*board.texts, *(BoardText("Top Silk", "", ref, rectangle(s.box), s.points * HEIGHT_MM_PER_PT, 0.0, False, True) for ref, s in spots.items())])


def place(board: Board, points: float, only: set[str] | None = None, few: int | None = None) -> tuple[dict[str, Spot], list[str]]:
    """RefDes -> its place, and the names without one. `points`: the size of the board's letters. `only`: the names to place; the
    others stay where they are. `few`: only names with no more places than that are given back. Parts on the bottom are left alone. shortcut: top side only, until a board with names below needs it."""
    pads: dict[str, list[Box]] = defaultdict(list)
    for p in board.pads:
        if p.owner in board.footprints and not p.via:
            pads[p.owner].append(p.shape.box)
    top = {ref for ref, (_f, bottom) in board.footprints.items() if not bottom and pads.get(ref)}
    body = {ref: box for ref, (_side, box) in bodies(board).items()}
    mine = sorted(top if only is None else top & only)
    layer = board.silk_layer("Top Silk")
    fixed: list[tuple[Shape, float]] = [(p.shape, PAD_GAP) for p in board.pads if p.via or layer is None or p.on(layer)]
    fixed += [(Shape((at,), size / 2), PAD_GAP) for at, size, _owner in board.holes]
    fixed += [(s, SILK_GAP) for side, s, _label in board.strokes if side == "Top Silk"]
    fixed += [(t.shape, SILK_GAP) for t in board.texts if t.layer == "Top Silk" and not (t.owner in mine and t.text == t.owner)]
    edge = (min(x for x, _ in board.outline) + EDGE_GAP, min(y for _, y in board.outline) + EDGE_GAP,
            max(x for x, _ in board.outline) - EDGE_GAP, max(y for _, y in board.outline) - EDGE_GAP)
    around = {ref: [*pads[ref], *([body[ref]] if ref in body else [])] for ref in pads}
    extent = {ref: (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)) for ref, bs in around.items()}
    sizes = [z for z in (points, SMALLER * points) if z * HEIGHT_MM_PER_PT >= SILK_MIN_HEIGHT_MM] or [points]

    def spots(ref: str) -> list[Spot]:
        """Every free place of the name on a grid, the best first."""
        ex = extent[ref]
        found: list[Spot] = []
        long = REACH + marking_size(ref, points)[0]
        zone = (ex[0] - long, ex[1] - long, ex[2] + long, ex[3] + long)
        near = [(s, need) for s, need in fixed if _gap(zone, s.box) <= need + s.radius]
        # of a slanted line or a round pad the box says too much: those are looked at one by one
        square = [_fills_its_box(s) for s, _need in near]
        blocks = [(s.box, need) for (s, need), full in zip(near, square) if full]
        slanted = [found_ for found_, full in zip(near, square) if not full]
        others = [r for r in around if r != ref and _gap(zone, extent[r]) == 0.0]
        mid = ((ex[0] + ex[2]) / 2, (ex[1] + ex[3]) / 2)
        for size in sizes:
            for turned in (False, True):
                w, h = marking_size(ref, size)
                w, h = (h, w) if turned else (w, h)
                # a grid round the part's middle, and right beside its pads
                xs, ys = (np.unique(np.round([*(mid[k] + STEP * np.arange(-math.ceil((mid[k] - ex[k] + REACH) / STEP), math.ceil((ex[k + 2] - mid[k] + REACH) / STEP) + 1)),
                                              *(e for b in pads[ref] for e in (b[k] - PAD_GAP - 0.002 - half, b[k + 2] + PAD_GAP + 0.002 + half))], 3)) for k, half in ((0, w / 2), (1, h / 2)))
                x, y = (g.ravel() for g in np.meshgrid(xs, ys))
                keep = (x - w / 2 >= edge[0]) & (x + w / 2 <= edge[2]) & (y - h / 2 >= edge[1]) & (y + h / 2 <= edge[3])
                x, y = x[keep], y[keep]
                box = lambda: (x - w / 2, y - h / 2, x + w / 2, y + h / 2)  # noqa: B023, E731
                clear = np.ones(len(x), bool)
                for b, need in blocks:
                    clear &= _gap(box(), b) > need
                x, y = x[clear], y[clear]
                own = np.min([_gap(box(), b) for b in around[ref]], axis=0) if len(x) else x
                good, next_ = own <= REACH, np.full(len(x), np.inf)
                for r in (ref, *others):              # under a body, its own too, nobody reads it
                    if r in body:
                        good &= _gap(box(), body[r]) > SILK_GAP
                for r in others:
                    next_ = np.minimum(next_, np.min([_gap(box(), b) for b in around[r]], axis=0))
                good &= next_ > own + LEAST_MARGIN
                x, y, own, next_ = x[good], y[good], own[good], next_[good]
                sure = np.ones(len(x), bool)
                for s, need in slanted:
                    for k in np.flatnonzero(sure & (_gap(box(), s.box) <= need)):
                        if distance(rectangle((x[k] - w / 2, y[k] - h / 2, x[k] + w / 2, y[k] + h / 2)), s) <= need:
                            sure[k] = False
                x, y, own, next_ = x[sure], y[sure], own[sure], next_[sure]
                # level, full-sized and near first; then in line with the part's middle
                off = np.minimum(np.abs(x - mid[0]), np.abs(y - mid[1]))
                cost = 2.0 * own + 6.0 * np.maximum(own - FAR, 0.0) + 0.3 * off + (1.5 if turned else 0.0) + (0.0 if size == points else 1.0) \
                    + 3.0 * (next_ < own + OWN_MARGIN)
                found += [Spot(round(float(a), 3), round(float(b), 3), turned, size, (float(a) - w / 2, float(b) - h / 2, float(a) + w / 2, float(b) + h / 2), float(c))
                          for a, b, c in zip(x, y, cost)]
        return sorted(found, key=lambda s: s.cost)

    places = {ref: spots(ref) for ref in mine}
    boxes = {ref: np.array([s.box for s in found]).reshape(-1, 4).T for ref, found in places.items()}
    costs = {ref: np.array([s.cost for s in found]) for ref, found in places.items()}
    chosen: dict[str, int] = {}
    dear: dict[str, Any] = {ref: np.zeros(len(found)) for ref, found in places.items()}         # what a place has come to cost
    todo = sorted((r for r in mine if places[r]), key=lambda r: len(places[r]))
    for _ in range(ROUNDS * max(len(mine), 1)):
        if not todo:
            break
        ref = todo.pop(0)
        price = costs[ref] + dear[ref]
        in_the_way: dict[str, Any] = {}
        for r, k in chosen.items():
            if _gap(extent[ref], places[r][k].box) <= REACH + 10.0:
                hit = _gap(tuple(boxes[ref]), places[r][k].box) <= SILK_GAP
                if hit.any():
                    in_the_way[r] = hit
                    price = price + 4.0 * hit
        best = int(np.argmin(price))
        chosen[ref] = best
        for r, hit in in_the_way.items():
            if hit[best]:
                # it goes, and will think twice about coming back
                k = chosen.pop(r)
                dear[r] += 2.0 * (_gap(tuple(boxes[r]), places[ref][best].box) <= SILK_GAP)
                dear[r][k] += 1.0
                todo.append(r)
    out = {ref: places[ref][k] for ref, k in chosen.items()}
    return {ref: s for ref, s in out.items() if few is None or len(places[ref]) <= few}, sorted(set(mine) - set(out))


def write(source: Path, target: Path, keep: set[str]) -> tuple[int, list[str]]:
    """The board with its names placed; how many were, and those without a place."""
    tree = ET.parse(source)
    root = tree.getroot()
    parts = {c.findtext("RefDes"): c for c in root.iterfind("Board/Components/*") if c.get("Type") != "Via" and c.find("RefDesMarking/Silk") is not None}
    points = float(root.findtext("Board/Settings/Markings/FontSizeFloat") or 0)
    if points <= 0:
        raise ValueError(f"{source}: the board names no size for its markings")
    spots, none = place(read_board(source), points, {r for r in parts if r} - keep)
    for ref, spot in spots.items():
        comp = parts[ref]
        silk = comp.find("RefDesMarking/Silk")
        assert silk is not None
        silk.attrib.update(Show="Show", Align="Position", Horz="Center", Vert="Center", X=f"{spot.x - float(comp.get('X', 0)):.3f}",
                           Y=f"{spot.y - float(comp.get('Y', 0)):.3f}", Angle="1.5708" if spot.turned else "0")
        if spot.points != points or comp.get("CustomMarkingFont") == "Y":
            comp.set("CustomMarkingFont", "Y")
            comp.set("MarkingFontSizeFloat", f"{spot.points:g}")
            comp.set("MarkingFontSize", f"{round(spot.points)}")
    tree.write(target, encoding="utf-8", xml_declaration=True)
    return len(spots), none


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-refdes", description=__doc__.split("\n")[0])
    parser.add_argument("board", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--keep", default="", help="names that stay where they are, comma separated")
    args = parser.parse_args(argv)
    if args.out.resolve() == args.board.resolve():
        parser.error("the board is not written over: give another file")
    placed, none = write(args.board, args.out, {r for r in args.keep.split(",") if r})
    print(json.dumps({"placed": placed, "no_place": none, "file": str(args.out)}))
    return 0 if not none else 1


if __name__ == "__main__":
    sys.exit(main())
