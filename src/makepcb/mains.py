"""The mains side of a board: how far its copper keeps off the rest, and the cut-outs no copper enters.

The rules file says which nets are on the mains side and the gaps; makePCB guesses neither:

    "mains": {"nets": ["L", "N", "L_FUSED", "HV_*"], "wires": ["L", "N"], "earth": ["PE"], "gap_mm": 5.6, "between_mm": 3.0, "slots": [[x0, y0, x1, y1]]}

`nets`: every net of the mains side. `gap_mm`: their copper to every other net, on whatever layers the two lie. `between_mm` (optional): on one
layer, one of the `wires` to another, and the protective `earth` to the whole mains side. `slots` (optional): boxes milled out between the sides, beside the cut-outs the board file holds
itself. A slot gives no allowance: the gap is measured straight across it.

`mark` puts the rule on the board (its stats, its keep-outs); the router's map, the clean-up, the plan and the pours ask `of(board)`."""

from __future__ import annotations

import dataclasses
import fnmatch
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from easyeda_conv.board_reader import Board, Fill
from easyeda_conv.geom import Grid, Point, Shape, box_gap, distance, nearest_point, rectangle

from .electrical_gates import _rules_data
from .model import Finding, GateResult

SLOT_MM = 0.3       # copper to a milled edge (JLCPCB mills to 0.2 mm)
ROUNDING_MM = 0.002
WAY_OUT_MM = 0.5    # a trace of a pad nearer than the gap comes out to the whole gap within as much as the pad lacks, and this


@dataclass(frozen=True)
class Mains:
    nets: frozenset[str]
    low: frozenset[str]                                        # the other nets of the board, the earth left out
    gap: float
    between: float
    walls: tuple[tuple[dict[str, int], float, bool], ...]      # (net -> its group, the gap between two groups, whether across the layers too); the first: the two sides
    tight: tuple[tuple[str, bool, Shape, float], ...] = ()     # pads placed nearer than the gap: (net, to the other side or to a mains net, pad, distance)

    def asks(self, a: str | None, b: str | None) -> tuple[float, bool] | None:
        """The gap two nets keep and whether it holds across layers; None: no more than any two nets."""
        return next(((gap, across) for group, gap, across in self.walls if a in group and b in group and group[a] != group[b]), None)

    def need(self, net: str | None, across: bool, at: Point | None = None, more: float = 0.0) -> float:
        """The gap copper of the net keeps here (`more`: a caller's margin): by a pad of its own that was placed nearer, as far as that pad."""
        full = self.gap if across else self.between
        here = Shape((at,)) if at is not None else None
        return min([full + more, *(far - ROUNDING_MM for n, to, pad, far in self.tight if here is not None and n == net and to == across
                                   and distance(here, pad) <= full - far + WAY_OUT_MM)])


def of(board: Board) -> Mains | None:
    """The mains rule the board was marked with."""
    return board.stats.get("mains")


def _names(rule: dict[str, Any], key: str, nets: set[str]) -> frozenset[str]:
    asked = rule.get(key, [])
    if not isinstance(asked, list) or not all(isinstance(n, str) for n in asked):
        raise ValueError(f'mains: "{key}" is a list of net names or patterns')
    if lost := [n for n in asked if not fnmatch.filter(nets, n)]:
        raise ValueError(f"mains: no net of the board is called {', '.join(lost)}")
    return frozenset(n for n in nets if any(fnmatch.fnmatchcase(n, w) for w in asked))


def mark(board: Board, rules: Path | None) -> Board:
    """The board with the rules file's mains side on it and its cut-outs as keep-outs of every layer; the board itself when it has neither.
    Raises ValueError for a rule that cannot be used: a board must not be laid as if none had been given."""
    if "mains" in board.stats:
        return board
    rule = _rules_data(rules).get("mains") if rules is not None else None
    cuts = [Shape(tuple(ring), SLOT_MM, filled=True) for ring in board.stats.get("cutouts") or [] if len(ring) > 2]
    if rule is None:
        return dataclasses.replace(board, keepouts=[*board.keepouts, *((None, c) for c in cuts)], stats={**board.stats, "mains": None}) if cuts else board
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)  # noqa: E731
    if not isinstance(rule, dict) or (odd := set(rule) - {"nets", "wires", "earth", "gap_mm", "between_mm", "slots"}):
        raise ValueError('mains: an object of "nets", "wires", "earth", "gap_mm", "between_mm" and "slots"' + (f", not {', '.join(sorted(odd))}" if isinstance(rule, dict) else ""))
    if not number(rule.get("gap_mm")) or rule["gap_mm"] <= 0 or not number(rule.get("between_mm", 0)) or rule.get("between_mm", 0) < 0:
        raise ValueError('mains: "gap_mm" is needed, and it and "between_mm" are millimetres')
    boxes = rule.get("slots", [])
    if not isinstance(boxes, list) or not all(isinstance(b, list) and len(b) == 4 and all(map(number, b)) and b[0] < b[2] and b[1] < b[3] for b in boxes):
        raise ValueError('mains: "slots" is a list of boxes [x0, y0, x1, y1] in the board\'s millimetres')
    every = {p.net for p in board.pads if p.net} | {s.net for s in board.segments if s.net} | {p.net for p in board.pours if p.net}
    nets = _names(rule, "nets", every)
    wires, earth = _names(rule, "wires", every), _names(rule, "earth", every)
    if not nets or nets & earth or not wires <= nets:
        raise ValueError('mains: "nets" names every net of the mains side, the "wires" among them and no "earth"')
    cuts += [dataclasses.replace(rectangle(tuple(b)), radius=SLOT_MM) for b in boxes]
    low, gap, between = frozenset(every - nets - earth), float(rule["gap_mm"]), float(rule.get("between_mm", 0))
    walls = [({**dict.fromkeys(nets, 1), **dict.fromkeys(low, 0)}, gap, True)]
    if between and len(wires) > 1:
        walls.append(({n: k for k, n in enumerate(sorted(wires))}, between, False))
    if between and earth:
        walls.append(({**dict.fromkeys(nets, 1), **dict.fromkeys(earth, 0)}, between, False))
    found = Mains(nets, low, gap, between, tuple(walls))
    pads = [p for p in board.pads if p.net and not p.via]
    tight = []
    for p in pads:
        for across in (True, False):
            full = found.gap if across else found.between
            far = min((distance(p.shape, q.shape) for q in pads if (asked := found.asks(p.net, q.net)) is not None and asked[1] == across
                       and box_gap(p.shape.box, q.shape.box) < full + 0.05 and (across or _meet(p.layers, q.layers))), default=math.inf)
            if far < full + 0.05:
                tight.append((p.net, across, p.shape, min(far, full)))
    return dataclasses.replace(board, keepouts=[*board.keepouts, *((None, c) for c in cuts)],
                               stats={**board.stats, "mains": dataclasses.replace(found, tight=tuple(tight))})


def _meet(a: Any, b: Any) -> bool:
    return a is None or b is None or bool(set(a) & set(b))


def _to_fill(fill: Fill, shape: Shape, reach: float) -> float:
    if fill.islands_of(shape, 0.0):
        return 0.0
    return min((distance(Shape(tuple(ring), fill.line_width / 2), shape) for ring, _ in fill.outlines
                if box_gap(Shape(tuple(ring)).box, shape.box) < reach), default=math.inf)


def mains(board: Board) -> GateResult:
    """Copper of the mains side keeps `gap_mm` from every other net, across the layers too, and `between_mm` from another mains net and
    the earth on its layer: pads, traces, vias and the poured copper. Two pads too near are the placement's or the part's own; a trace
    of such a pad has to come no nearer than the pad. shortcut: copper of no net (an unused pin) is not judged; count it when a board has
    one between its sides."""
    rule = of(board)
    assert rule is not None
    gate = GateResult("PCB-MAINS", "the mains side keeps its gap from the rest of the board", limits={"gap_mm": rule.gap, "between_mm": rule.between})
    items = [(p.net, p.layers, p.shape, p.label, p) for p in board.pads if p.net and (p.drilled or not p.via)]
    items += [(s.net, {s.layer}, s.shape, s.label, None) for s in board.segments if s.net]
    hot = [k for k, item in enumerate(items) if item[0] in rule.nets]
    grid = Grid(max(rule.gap, 1.0))
    for k in hot:
        grid.add(items[k][2].box)
    worst: dict[tuple, Finding] = {}

    def add(key: tuple, far: float, need: float, where: str, nets: tuple[str, str], text: str, at: Point) -> None:
        """The worst of each kind: a trace beside a row of pads is one finding, not one for each."""
        if far < need - ROUNDING_MM and (key not in worst or far - need < worst[key].measured - worst[key].limit):
            worst[key] = Finding(where, nets, f"{text}, {need:g} mm needed", at, far, need)

    for k, (net, layers, shape, label, pad) in enumerate(items):
        for j in grid.near(shape.box, rule.gap):
            other, there, copper, name, land = items[hot[j]]
            asked = rule.asks(net, other)
            if asked is None or (net in rule.nets and k > hot[j]) or not (asked[1] or _meet(layers, there)):
                continue
            far = distance(shape, copper)
            if far >= asked[0]:
                continue
            placed = pad is not None and land is not None and not pad.via and not land.via
            # a trace of a pad placed nearer is let come as near as that pad, and no other
            need = min([asked[0], *(rule.need(n, asked[1], nearest_point(a, b)) for n, a, b, p in ((net, shape, copper, pad), (other, copper, shape, land))
                                    if p is None or p.via)])
            what = "" if not placed else f" ({pad.owner} itself is too narrow for the gap)" if pad.owner == land.owner else " (move the parts apart)"
            add((*sorted((net, other)), placed, pad.owner if placed else None, land.owner if placed else None), far, need, "board", (net, other),
                f"{label} ({net}) stands {far:.2f} mm off {name} ({other}){what}", nearest_point(shape, copper))
    for pour in board.pours:
        if not pour.poured or pour.fill is None or pour.net is None:
            continue
        rings = [(p.net, {p.layer}, Shape(tuple(ring), p.fill.line_width / 2), f"the pour of {p.net}", None)
                 for p in board.pours if p is not pour and p.poured and p.fill is not None and p.net in rule.nets for ring, _ in p.fill.outlines]
        for net, layers, shape, label, _pad in [*items, *rings]:
            asked = rule.asks(pour.net, net)
            if asked is None or not (asked[1] or _meet(layers, {pour.layer})):
                continue
            far = _to_fill(pour.fill, shape, asked[0])
            add(("pour", pour.net, pour.layer, net), far, asked[0], board.layer_name(pour.layer), (pour.net, net),
                f"the poured copper of {pour.net} comes within {far:.2f} mm of {label} ({net}): cut the pour back", shape.points[0])
    for finding in worst.values():
        gate.add(finding)
    gate.numbers.update(mains_nets=len(rule.nets), other_nets=len(rule.low), pads_nearer_than_the_gap=sum(to for _n, to, _p, far in rule.tight if far < rule.gap - ROUNDING_MM))
    return gate.close()
