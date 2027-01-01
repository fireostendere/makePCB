"""Route the pieces of nets on the board model, for any CAD makePCB reads.

A grid search (0/45/90 degree moves, no turn sharper than 90 degrees, vias between layers) over distance fields of
the copper already on the board: a cell is free for a trace of a net when every other net's copper is half the
trace's width plus the fab's gap away; holes and pads are grown by what their own limits ask beyond that gap
(JLCPCB: 0.2 mm from a via's or unplated hole to a trace, 0.28 from a pin's, 0.1 from a pad), the board edge by its
own. A via goes only where its drill keeps the fab's hole-to-hole gap and its pad the mask web to every pad of any
net: never in a pad. A route leaves a pad square to one of its edges (cleanup.entries) and every finished route is
laid again by cleanup.clean_run: 0/45/90 runs, few bends, centres of pads and vias.

Nets are routed one after another; one that finds no way may cross routes laid in this run at a price that grows
each time a cell is fought over (PathFinder negotiation), and the routes it crosses go back in the queue. Copper on
the board before the run is never moved.

The result is makepcb.edits.v1 edits with "op": "add" (net, width, via size, points, the layer of each segment;
a via where two segments' layers differ), which cleanup.apply also makes on the model.

    python -m makepcb.router <board> --out edits.json --box x0,y0,x1,y1 [--nets A,B] [--rules <json>]
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import fnmatch
import heapq
import math
import re
import sys
import time
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

import numpy as np

from . import native
from .board_gates import (DEFAULT_SUPPLY_WIDTH_MM, JLCPCB_LIMITS, NECK_MM, NOISE_MM, neck_rise_c, SIGNAL_WIDTH_MM, Layout, _fab_value, _pieces, _rules_data,
                          switching)
from .board_gates import narrow_side as _narrow_side
from easyeda_conv.board_reader import Board, Pad, Segment, read_board
from .pour_fill import refill
from .cleanup import INK_MM, FabSpace, Run, _key, _meets, apply, board_ink, clean_run, direction, drc_space, entries, links, turn
from .iteration import Box, Plan, Snapshot, emit, output_options, parse_box
from .mains import ROUNDING_MM, WAY_OUT_MM, mark, of
from easyeda_conv.geom import Point, Shape, distance
from .route_guides import read_guides

DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]  # (dj, di)
KEEP_OFF = 0.8       # mm round the entries of a pad the fan-out found no place for: no other pad's via goes there
PORT_MM = 4.0        # two pads of a differential pair's two nets no further apart are the pair's port at a part
MARGIN = 0.005       # over every limit on the grid: a straight move between two cell centres comes at most
                     # 0.002 mm closer to a corner than either end (0.05 mm grid); the cleanup checks exact


@dataclasses.dataclass
class Policy:
    width: float = 0.127
    via_pad: float = 0.45          # JLCPCB's standard price: drill 0.2 mm under a pad of 0.45 mm or more
    via_drill: float = 0.2
    via_cost: float = 4.0          # mm a via is worth: a net changes layer only where it must
    turn_cost: float = 0.5         # mm each 45 degrees of a bend is worth: a route bends only for a reason
    layer_dir: dict[int, str] = dataclasses.field(default_factory=dict)      # layer -> 'h' or 'v', its preferred direction
    off_dir: float = 0.6           # a mm across the layer's direction costs this much more (a diagonal half of it)
    layer_cost: dict[int, float] = dataclasses.field(default_factory=dict)   # layer -> cost per mm (default 1)
    halo: float = 0.0              # mm beyond the fab's gap inside which a mm along other nets' copper costs more:
    halo_cost: float = 1.0         # up to this much more at the gap itself; routes leave the pins of others a way out
    lane: float = 0.0              # mm straight out of every pin of a part of 4 pads or more kept for that pin's own
    lane_cost: float = 4.0         # net: no other net's via there, and a mm of another net's trace costs this much more
    layers: tuple[int, ...] | None = None                                    # None: every copper layer
    min_width: float = 0.0         # a wide net narrows into fine-pitch pins, but never below this (a supply trunk)
    neck: float = 0.0              # mm along the route from a pad too narrow for the width that may still be narrower
    entry_turn: float = 2.0        # mm a right angle at a pad's entry point is worth: a trace leaves a pad straight on
                                   # or bent 45 degrees, and comes into one so (PCB-ANGLES fails the corner)


@dataclasses.dataclass(frozen=True)
class Search:
    """Work limits for route(), independent of copper, clearance and layer policies."""
    margin_mm: float = 2.0       # local box round a piece and the nearest part of its tree
    local_budget: int = 30_000
    escalate: bool = True        # allow the whole requested box if the local search failed
    unchanged_attempts: int = 1  # failures allowed for one net, geometry and width/via policy
    via_reach_mm: float = 1.5    # advisory escape check round fine-pitch pads; 0 disables it
    priority_nets: tuple[str, ...] = ()
    power_first: bool = False
    seconds: float | None = None  # wall-clock limit for one route() call, checked between and inside searches
    reference_window: bool = False  # a local A* path that bends, or none found, gets route_reference's exact search
    global_guide: bool = False      # a coarse global route first; each net's search leans to its corridor
    plan_seconds: float = 0.0       # so long for a plan of all nets at once (plan.py); each net keeps out of the others' ways
    plan_lay: bool = True           # the nets whose planned ways are clear as they are get them before the first round
    planes: tuple[str, ...] = ()    # with a plan: nets with a plane, whose surface-mount pads get their vias into it in the same plan
    plan_cost: float = 4.0          # a mm in another net's planned way costs this much more
    plan_res: tuple[float, ...] = (0.125, 0.05)      # the grids it is planned on in turn, each near the ways found on the one before
    relay: int = 0                  # when all is laid: so many times over each net is laid again round all the others, and the better kept

    def __post_init__(self) -> None:
        for name in ("margin_mm", "via_reach_mm"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and nonnegative")
        if self.seconds is not None and (not math.isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("seconds must be finite and positive")
        for name in ("local_budget", "unchanged_attempts"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if not math.isfinite(self.plan_seconds) or self.plan_seconds < 0 or type(self.relay) is not int or self.relay < 0:
            raise ValueError("plan_seconds and relay must be nonnegative")


@dataclasses.dataclass
class PairGuard:
    """Room kept round differential pairs, which the router never moves: other nets' traces keep `edge` from a
    pair's copper on its layer, stay `under` from it on the plane layer next to it (its return path, PCB-REFPLANE),
    and their vias keep `via` from pair copper on any layer. Inside a `relax` box (where the lanes run into their
    connector) only the fab's gap holds, so the connector's other pins can get out."""
    edge: float = 0.15
    under: float = 0.25
    via: float = 0.25          # past the pour's clearance (0.2 mm): its gap in the plane stays out from under the pair
    relax: tuple[tuple[float, float, float, float], ...] = ()


def supply_policies(board: Board, nets: list[str], rules: Path | None = None,
                    base: Policy | None = None) -> dict[str, Policy]:
    """A policy for each supply net among `nets`, as wide as PCB-WIDTH asks: IPC-2221 for the net's current in the
    rules file ({"nets": {"<name or pattern>": <amperes>}}, the outer layer's width, the inner layers' when the
    board has any to route on: they need more), else the house default for a net that is a supply by its name. A net with a
    declared current still narrows into a pin too fine for that width (Policy.min_width 0), which the gate judges
    as a neck by its heating. "width_mm" beside a net's "amps" asks for more than the heating does (a class of the
    designer's, a drop to keep down). The house default has no current to judge a neck by, so PCB-WIDTH fails any narrower
    segment and the route guard then turns down the whole plan: such a net is never laid narrower (min_width), but
    for the short neck the gate lets it take into a pin its width cannot enter (Policy.neck)."""
    import fnmatch

    from .board_gates import DEFAULT_SUPPLY_WIDTH_MM, _rules, ipc2221_width_mm, is_ground
    from easyeda_conv.text import SUPPLY_NAME
    base = base or Policy()
    currents: dict[str, float] = {}
    copper, rise = 1.0, 10.0
    data = _rules_data(rules) if rules is not None else {}
    if rules is not None and (not data or {"nets", "copper_oz", "temperature_rise_c"} & set(data)):
        currents, copper, rise, _feeds = _rules(rules)
    asked = {str(name): _asked_width(name, value) for name, value in (data.get("nets") or {}).items() if isinstance(value, dict) and "width_mm" in value}
    inner = any(layer not in board.plane_layers for layer in board.layers[1:-1])
    out: dict[str, Policy] = {}
    for net in nets:
        match = next((p for p in (net, *currents) if p in currents and fnmatch.fnmatchcase(net, p)), None)
        if match is not None:
            need = max(ipc2221_width_mm(currents[match], copper, rise, outer)
                       for outer in ((True, False) if inner else (True,)))
            need = max(need, asked.get(match, 0.0))
        elif rules is None and not is_ground(net) and SUPPLY_NAME.match(net):
            need = DEFAULT_SUPPLY_WIDTH_MM
        else:
            continue
        width = math.ceil(need * 100 - 1e-6) / 100
        if width > base.width:
            out[net] = dataclasses.replace(_wide(base, width), neck=NECK_MM, min_width=0.0 if match is not None else width)
    return out


def _asked_width(name: str, value: dict[str, Any]) -> float:
    width = float(value["width_mm"])
    if not (math.isfinite(width) and width > 0.0):
        raise ValueError(f"{name}: width_mm must be a finite number above zero")
    return width


@dataclasses.dataclass(frozen=True)
class Branches:
    """The currents of a net's branches, from the rules file: a branch is laid as wide as what it carries, not as
    wide as the whole net. `loads`: pad ("RefDes.pad") -> amperes drawn there."""
    sources: frozenset[str]
    loads: dict[str, float]
    total: float
    copper: float = 1.0
    rise: float = 10.0
    outer: bool = True          # no trace of the net can be on an inner layer
    wider: float = 1.0          # the rules ask for the net this much wider than its current needs ("width_mm"): each branch too

    def needs(self, amperes: float) -> float:
        from .board_gates import ipc2221_width_mm
        ways = (True,) if self.outer else (True, False)
        return max(ipc2221_width_mm(min(amperes, self.total), self.copper, self.rise, way) for way in ways)

    def width(self, amperes: float) -> float:
        return math.ceil(self.needs(amperes) * self.wider * 100 - 1e-6) / 100

    def order(self, groups: list[list[tuple[str, Point, float]]]) -> tuple[list[int], list[float]] | None:
        """The pieces of the net (each as its pads: name, middle, area) in the order they are joined, the source's
        first, and for each the amperes its joint carries: its own and those of the pieces that hang on it. The trunk
        runs from load to load by the least way; a part that draws a tenth of the whole or more is reached at the
        largest of the capacitors beside it and its pins are fed from there; the light pieces hang on what is laid.
        None when no piece holds the source."""
        first = next((k for k, g in enumerate(groups) if any(name in self.sources for name, *_ in g)), None)
        if first is None:
            return None
        ref = lambda name: name.split(".")[0]  # noqa: E731
        draws = [sum(self.loads.get(name, 0.0) for name, *_ in g) for g in groups]
        way = lambda a, b: min((abs(p[1][0] - q[1][0]) + abs(p[1][1] - q[1][1]) for p in groups[a] for q in groups[b]),  # noqa: E731
                               default=math.inf)
        rest = set(range(len(groups))) - {first}
        of_part: dict[str, set[int]] = defaultdict(set)        # a part that draws much -> its pieces that draw
        for k in rest:
            for name, *_ in groups[k]:
                if self.loads.get(name, 0.0) > 0:
                    of_part[ref(name)].add(k)
        blocks = [ks for ks in of_part.values() if sum(draws[k] for k in ks) >= 0.1 * self.total]
        for k in sorted(rest):                                  # its capacitors beside it
            if draws[k] or not groups[k] or not all(re.fullmatch(r"C\d+", ref(name)) for name, *_ in groups[k]):
                continue
            gap, block = min(((min(way(k, x) for x in ks if draws[x]), n) for n, ks in enumerate(blocks)), default=(math.inf, 0))
            if gap <= BESIDE_MM:
                blocks[block].add(k)
        twins = {k for k in rest if any(name in self.sources for name, *_ in groups[k])}
        order, hangs = [first], {}

        def join(ks: set[int], onto: list[int]) -> None:
            """The pieces ks, the nearest first, each onto the nearest of these and of one another."""
            left, onto = set(ks) & rest, list(onto)
            while left:
                _, k, at = min((way(k, x), k, x) for k in left for x in onto)
                hangs[k] = at
                order.append(k)
                onto.append(k)
                left.discard(k)
                rest.discard(k)

        join(twins, [first])
        trunk = list(order)             # what the trunk may go on from: never a pin fed for itself
        while blocks := [ks & rest for ks in blocks if ks & rest]:
            doors = [max(ks, key=lambda k: (not draws[k], max((p[2] for p in groups[k]), default=0.0), -k)) for ks in blocks]
            n = min(range(len(blocks)), key=lambda n: (min(way(doors[n], x) for x in trunk), n))
            join({doors[n]}, trunk)
            trunk.append(doors[n])
            join(blocks[n], [doors[n]])
        join(rest, order)
        carried = list(draws)
        for k in reversed(order[1:]):
            carried[hangs[k]] += carried[k]
        return order, carried


ROW_MM = 1.0         # pins of a part no further apart than this stand in one row
FINE_PIN_MM = 0.5     # pins narrower than this are fed by a finger each from a bar beside them
FINGER_MM = 0.25      # how far that bar stands off them
SHORT_NECK_MM = 4.0     # a trace narrower than the net between two wide pieces stays cool this short
BESIDE_MM = 4.0      # a capacitor no further (dx + dy) from a pin of a part belongs to it: the trunk comes in at it


def branches(board: Board, nets: list[str], rules: Path | None) -> dict[str, Branches]:
    """The branches of the nets the rules file gives a path for ({"amps", "from", "to"})."""
    from .board_gates import _rules
    data = _rules_data(rules) if rules is not None else {}
    if not isinstance(data.get("nets"), dict) or not data["nets"]:
        return {}
    currents, copper, rise, feeds = _rules(rules)
    outer = all(layer in board.plane_layers for layer in board.layers[1:-1])
    out = {net: Branches(frozenset(feeds[net].sources), dict(feeds[net].loads), currents[net], copper, rise, outer)
           for net in nets if net in feeds}
    asked = {net: _asked_width(net, data["nets"][net]) for net in out if "width_mm" in data["nets"][net]}
    return {net: dataclasses.replace(b, wider=max(1.0, asked[net] / b.needs(b.total))) if net in asked and b.total > 0 else b for net, b in out.items()}


def microstrip_width(ohms: float, height: float, er: float, copper: float = 0.035) -> float:
    """The width (mm) of a trace on an outer layer `height` mm over its plane for this impedance: IPC-2141A's
    surface microstrip, Z0 = 87 / sqrt(er + 1.41) * ln(5.98 h / (0.8 w + t)), solved for w. Within a few percent
    for 0.1 < w / h < 2; a fab's own calculator for its stackup is the last word."""
    return (5.98 * height * math.exp(-ohms * math.sqrt(er + 1.41) / 87.0) - copper) / 0.8


def pair_geometry(ohms: float, height: float, er: float, copper: float, space: float,
                  min_width: float) -> tuple[float, float]:
    """(width, gap) in mm of an edge-coupled pair on an outer layer for this differential impedance: IPC-2141A,
    Zdiff = 2 Z0 (1 - 0.48 exp(-0.96 s / h)). The gap is the least the fab makes; where the lines would come out
    narrower than its least trace the gap opens (looser coupling asks wider lines) up to three heights."""
    gap = space
    # Ordinary board stackups stop well before this guard. A nonphysical rule
    # must not keep adding an unrepresentably small step forever.
    for _ in range(10_000):
        width = microstrip_width(ohms / 2.0 / (1.0 - 0.48 * math.exp(-0.96 * gap / height)), height, er, copper)
        if width >= min_width or gap >= 3.0 * height:
            return max(width, min_width), gap
        gap += 0.01
    raise ValueError("impedance pair gap search exceeded 100 mm")


def impedance_policies(board: Board, nets: list[str], rule: dict[str, Any], base: Policy, space: float,
                       min_width: float) -> tuple[dict[str, Policy], dict[frozenset[str], float]]:
    """The widths the rules file's impedances ask, as a policy per net, and the gap of each pair among them:
    {"impedance": {"height_mm": <outer layer to its plane>, "er": <dielectric>, "copper_oz": 1,
    "nets": {"<name or pattern>": <ohms>}}}. A net of a differential pair (declared, or named as one) takes the
    number as the pair's differential impedance, any other net as its own to the plane. Such nets stay on the
    outer layers: the formulas are a surface microstrip's. Return only policies for the requested
    nets, but include the full pair key in the gap table even for a one-lane repair."""
    import fnmatch

    def positive(value: Any) -> float:
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("impedance inputs must be finite positive numbers")
        return float(value)

    height, er = positive(rule.get("height_mm")), positive(rule.get("er"))
    copper = 0.035 * positive(rule.get("copper_oz", 1.0))
    wanted = rule.get("nets")
    if er < 1.0 or not isinstance(wanted, dict):
        raise ValueError('"impedance" needs {"height_mm": > 0, "er": >= 1, "nets": {"<name or pattern>": <ohms>}}')
    # --nets is permission to *write*, not the netlist for differential recognition.
    # Keep _pairs(board, nets) narrowly scoped for pair_trunks, which writes BOTH lines.
    write = set(nets)
    known = (write | {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
             | {n for pos, neg, _ in board.diff_pairs for n in (pos, neg)})
    pairs = [(a, b, gap) for a, b, gap in _pairs(board, sorted(known)) if a in write or b in write]
    read = write | {n for a, b, _ in pairs for n in (a, b)}
    ohms = {net: positive(value) for net in sorted(read) for pattern, value in wanted.items()
            if fnmatch.fnmatchcase(net, pattern)}
    outer = tuple(dict.fromkeys((board.layers[0], board.layers[-1]))) if board.layers else None
    if outer and base.layers is not None:
        outer = tuple(k for k in outer if k in base.layers)
        if not outer and ohms:
            raise ValueError("impedance routing requires an allowed outer layer")
    out: dict[str, Policy] = {}
    gaps: dict[frozenset[str], float] = {}
    mates: dict[str, str] = {}
    for pos, neg, ruled in pairs:
        if pos not in ohms and neg not in ohms:
            continue
        if pos in ohms and neg in ohms and ohms[pos] != ohms[neg]:
            raise ValueError(f"conflicting impedance targets for {pos} and {neg}")
        for net, mate in ((pos, neg), (neg, pos)):
            if net == mate or mates.setdefault(net, mate) != mate:
                raise ValueError(f"ambiguous impedance pair for {net}")
        key = frozenset((pos, neg))
        width, gap = pair_geometry(ohms[pos] if pos in ohms else ohms[neg], height, er, copper,
                                   max(space, ruled, gaps.get(key, 0.0)), min_width)
        gaps[key] = math.ceil(gap * 1000 - 1e-9) / 1000
        width = max(round(width, 3), min_width)
        if base.min_width > width:
            raise ValueError(f"impedance width for {pos}/{neg} below policy minimum")
        for net in (pos, neg):
            if net in write:
                out[net] = dataclasses.replace(base, width=width, min_width=width, layers=outer)
    for net, value in ohms.items():
        if net in write and net not in out:
            width = max(round(microstrip_width(value, height, er, copper), 3), min_width)
            out[net] = dataclasses.replace(base, width=width, layers=outer)
    return out, gaps


def _wide(base: Policy, width: float) -> Policy:
    """The policy at this width, its via no narrower than the trace: a trace wider than the via it ends on runs past
    the via's edge (PCB-APPENDIX). Ring 0.15 mm, drill 0.6 mm at most: so a pad of 0.9 mm at most, however wide the
    current asks the trace (a 3.6 mm trunk does not get a 3.7 mm via; it takes several)."""
    pad = max(base.via_pad, min(0.9, round(width + 0.1, 2)))
    return dataclasses.replace(base, width=width, via_pad=pad,
                               via_drill=max(base.via_drill, min(0.6, round(pad - 0.3, 2))))


def _seg_dist(px: np.ndarray, py: np.ndarray, a: tuple[float, float], b: tuple[float, float]) -> np.ndarray:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return np.hypot(px - a[0], py - a[1])
    t = np.clip(((px - a[0]) * dx + (py - a[1]) * dy) / l2, 0, 1)
    return np.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _inside(px: np.ndarray, py: np.ndarray, poly: tuple) -> np.ndarray:
    inside = np.zeros(px.shape, bool)
    for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
        cond = (y0 > py) != (y1 > py)
        with np.errstate(divide="ignore", invalid="ignore"):
            xc = x0 + (py - y0) * (x1 - x0) / (y1 - y0)
        inside ^= cond & (px < xc)
    return inside


class Map:
    """Per layer and cell: the distance to the nearest copper (d1), its net (n1), and to the nearest copper of
    another net than that one (d2); per cell, the distance to the nearest hole edge and to the nearest pad."""

    def __init__(self, board: Board, box: tuple[float, float, float, float], spec: dict[str, Any], res: float = 0.05,
                 reach: float = 1.0) -> None:
        self.board, self.res, self.reach = board, res, reach
        self.x0, self.y0, self.x1, self.y1 = box
        self.nx = int(round((self.x1 - self.x0) / res)) + 1
        self.ny = int(round((self.y1 - self.y0) / res)) + 1
        self.layers = sorted(board.layers) or sorted({s.layer for s in board.segments})
        self.li = {layer: k for k, layer in enumerate(self.layers)}
        n = len(self.layers)
        self.d1 = np.full((n, self.ny, self.nx), np.inf, np.float32)
        self.d2 = np.full((n, self.ny, self.nx), np.inf, np.float32)
        self.n1 = np.full((n, self.ny, self.nx), -1, np.int32)
        self.holes = np.full((self.ny, self.nx), np.inf, np.float32)
        self.pads = np.full((self.ny, self.nx), np.inf, np.float32)
        self.ids: dict[str, int] = {}
        self.log: list[tuple] | None = None      # what the copper laid since changed, last first out (take_back)
        self._anon = -10
        # with a mains side: for each of its walls (Mains.walls) d1, d2 and n1 of the groups, in one plane where the gap holds across the layers
        self.mains = of(board)
        self.walls = [tuple(np.full((1 if across else n, self.ny, self.nx), fill, kind) for fill, kind in ((np.inf, np.float32), (np.inf, np.float32), (-1, np.int32)))
                      for _group, _gap, across in (self.mains.walls if self.mains else ())]
        self.sides: dict[int, list[tuple[int, int, float, bool]]] = {}      # net id -> (the wall, the net's group there, its gap, whether across the layers)
        self.needs: dict[tuple, np.ndarray | float] = {}
        multi = len(self.layers) > 2
        value = lambda key, default: _fab_value(spec, key, multi) or default  # noqa: E731
        self.space = max(value("space_mm", 0.1), drc_space(board))
        self.hole_hole = value("via_hole_to_hole_mm", 0.2)
        self.via_pad_gap = value("via_to_pad_mm", 0.1)   # a via's pad to any pad: the mask web, or what the house asks
        grow = {"via": value("via_hole_to_trace_mm", self.space) - self.space,
                "pth": value("pth_hole_to_trace_mm", self.space) - self.space,
                "npth": value("npth_hole_to_trace_mm", self.space) - self.space}
        self.via_grow = max(0.0, grow["via"])
        pad_grow = max(0.0, value("pad_to_trace_mm", self.space) - self.space)
        everywhere = list(range(n))
        for p in board.pads:
            if p.via and not p.drilled:
                continue
            k = self.nid(p.net)
            obstacle = p.routing_envelope or p.shape
            grown = Shape(obstacle.points, obstacle.radius + (0.0 if p.via else pad_grow), obstacle.filled)
            for L in (everywhere if p.layers is None else [self.li[x] for x in p.layers if x in self.li]):
                self._add(grown, k, L)
            if p.hole > 0:
                kind = "via" if p.via else "pth"
                for L in everywhere:
                    self._add(Shape((p.at,), p.hole / 2 + max(0.0, grow[kind])), k, L)
                self._field(self.holes, Shape((p.at,), p.hole / 2))
            if not p.via:
                self._field(self.pads, obstacle)
        plated = {(round(p.at[0], 3), round(p.at[1], 3)) for p in board.pads if p.hole > 0}
        for at, dia, _owner in board.holes:
            if (round(at[0], 3), round(at[1], 3)) in plated:
                continue
            for L in everywhere:
                self._add(Shape((at,), dia / 2 + max(0.0, grow["npth"])), self.nid(None), L)
            self._field(self.holes, Shape((at,), dia / 2))
        edge = max(0.0, value("copper_to_edge_mm", 0.2) - self.space)
        ol = list(board.outline)
        for a, b in zip(ol, ol[1:] + ol[:1]):
            for L in everywhere:
                self._add(Shape((a, b), edge), self.nid(None), L)
        for s in board.segments:
            if s.layer in self.li:
                self._add(s.shape, self.nid(s.net), self.li[s.layer])
        # route keepouts: per layer and cell, the distance to the nearest one (no copper of any net inside)
        self.keep = np.full((n, self.ny, self.nx), np.inf, np.float32) if board.keepouts else None
        for on, area in board.keepouts:
            for L in (everywhere if on is None else [self.li[x] for x in on if x in self.li]):
                self._field(self.keep[L], area)

        # to a signal a converter's switching copper is so much nearer that the gap it keeps is NOISE_MM (PCB-NOISE)
        node = switching(board)
        self.loud, self.meek, self.hush = set(node.nets), node.meek, np.full((n, self.ny, self.nx), np.inf, np.float32) if node.copper else None
        for on, shape in node.copper:
            for L in (everywhere if on is None else [self.li[on]] if on in self.li else []):
                self._noise(shape, L)

        self.ink = np.full((self.ny, self.nx), np.inf, np.float32) if (ink := board_ink(board)) else None      # to the board's own silk: no via there
        for shape in ink:
            self._field(self.ink, shape)

    def copy(self) -> Map:
        """A map to add copper to; the fields no copper changes (pads, keepouts) are shared."""
        out = copy.copy(self)
        out.d1, out.d2, out.n1, out.holes, out.ids = self.d1.copy(), self.d2.copy(), self.n1.copy(), \
            self.holes.copy(), dict(self.ids)
        out.hush = None if self.hush is None else self.hush.copy()
        if self.mains is not None:
            out.walls, out.sides = [tuple(a.copy() for a in planes) for planes in self.walls], dict(self.sides)
        return out

    def add_edit(self, edit: dict[str, Any]) -> None:
        """An "add" edit of _edit (layers by number) laid on the map as Map(cleanup.apply(board, [edit])) holds it:
        its vias as drilled pads, then its segments. foreign() and holes come out the same whatever the order."""
        k = self.nid(edit["net"])
        for at in edit["vias"]:
            at = tuple(at)
            for L in range(len(self.layers)):
                self._add(Shape((at,), edit["via"]["pad"] / 2), k, L)
            for L in range(len(self.layers)):
                self._add(Shape((at,), edit["via"]["drill"] / 2 + self.via_grow), k, L)
            self._field(self.holes, Shape((at,), edit["via"]["drill"] / 2))
        pts = [tuple(p) for p in edit["points"]]
        for (a, b), layer in zip(zip(pts, pts[1:]), edit["layers"]):
            if layer in self.li:
                self._add(Shape((a, b) if a != b else (a,), edit["width"] / 2.0), k, self.li[layer])
                if edit["net"] in self.loud:
                    self._noise(Shape((a, b) if a != b else (a,), edit["width"] / 2.0), self.li[layer])

    def nid(self, net: str | None) -> int:
        if net is None:
            self._anon -= 1
            return self._anon
        k = self.ids.setdefault(net, len(self.ids))
        if self.mains is not None and k not in self.sides:
            self.sides[k] = [(w, group[net], gap, across) for w, (group, gap, across) in enumerate(self.mains.walls) if net in group]
        return k

    def ij(self, x: float, y: float) -> tuple[int, int]:
        return int(round((y - self.y0) / self.res)), int(round((x - self.x0) / self.res))

    def xy(self, i: int, j: int) -> tuple[float, float]:
        return round(self.x0 + j * self.res, 4), round(self.y0 + i * self.res, 4)

    def _window(self, box: tuple[float, float, float, float], r: float) -> tuple[int, int, int, int]:
        j0 = max(0, int(math.floor((box[0] - r - self.x0) / self.res)))
        j1 = min(self.nx - 1, int(math.ceil((box[2] + r - self.x0) / self.res)))
        i0 = max(0, int(math.floor((box[1] - r - self.y0) / self.res)))
        i1 = min(self.ny - 1, int(math.ceil((box[3] + r - self.y0) / self.res)))
        return i0, i1, j0, j1

    def _dist(self, shape: Shape, i0: int, i1: int, j0: int, j1: int) -> np.ndarray:
        jj, ii = np.meshgrid(np.arange(j0, j1 + 1), np.arange(i0, i1 + 1))
        px, py = self.x0 + jj * self.res, self.y0 + ii * self.res
        pts = shape.points
        if len(pts) == 1:
            d = np.hypot(px - pts[0][0], py - pts[0][1])
        else:
            d = np.min([_seg_dist(px, py, a, b) for a, b in shape.edges()], axis=0)
            if shape.filled and len(pts) > 2:
                d = np.where(_inside(px, py, pts), 0.0, d)
        return np.maximum(d - shape.radius, 0.0).astype(np.float32)

    def _field(self, field: np.ndarray, shape: Shape) -> None:
        i0, i1, j0, j1 = self._window(shape.box, self.reach)
        if i0 <= i1 and j0 <= j1:
            view = field[i0:i1 + 1, j0:j1 + 1]
            if self.log is not None:
                self.log.append((view, view.copy()))
            np.minimum(view, self._dist(shape, i0, i1, j0, j1), out=view)

    def _noise(self, shape: Shape, L: int) -> None:
        """Switching copper on the layer, for the signals."""
        i0, i1, j0, j1 = self._window(shape.box, NOISE_MM + self.reach)
        if i0 <= i1 and j0 <= j1:
            view = self.hush[L, i0:i1 + 1, j0:j1 + 1]
            if self.log is not None:
                self.log.append((view, view.copy()))
            np.minimum(view, np.maximum(self._dist(shape, i0, i1, j0, j1) - NOISE_MM + self.space, 0.0), out=view)

    def _add(self, shape: Shape, k: int, L: int) -> None:
        self._lay((self.d1, self.d2, self.n1), shape, k, L, self.reach)
        for w, group, gap, across in self.sides.get(k, ()):
            self._lay(self.walls[w], shape, group, 0 if across else L, gap + self.reach)

    def _lay(self, planes: tuple[np.ndarray, np.ndarray, np.ndarray], shape: Shape, k: int, L: int, reach: float) -> None:
        i0, i1, j0, j1 = self._window(shape.box, reach)
        if i0 > i1 or j0 > j1:
            return
        d1, d2, n1 = planes
        was = native.lay(d1[L], d2[L], n1[L], (i0, i1, j0, j1), self.x0, self.y0, self.res, shape.points, shape.radius,
                         shape.filled, k, reach)
        if was is not None:
            if self.log is not None:
                self.log.append((planes, L, *was))
            return
        d = self._dist(shape, i0, i1, j0, j1)
        D1, D2, N1 = (a[L, i0:i1 + 1, j0:j1 + 1] for a in planes)
        if self.log is not None:
            self.log += [(view, view.copy()) for view in (D1, D2, N1)]
        same = N1 == k
        np.minimum(D1, np.where(same, d, np.inf), out=D1)
        closer = (~same) & (d < D1)
        D2[closer] = D1[closer]
        D1[closer] = d[closer]
        N1[closer] = k
        rest = (~same) & (~closer)
        np.minimum(D2, np.where(rest, d, np.inf), out=D2)

    def take_back(self, mark: int) -> None:
        """The map as it was when its log was `mark` entries long."""
        while len(self.log) > mark:
            there, *was = self.log.pop()
            if len(was) == 1:
                there[...] = was[0]
            else:
                L, at, *old = was
                for plane, values in zip(there, old):
                    plane[L].reshape(-1)[at] = values

    def add_route(self, net: str, points: list[tuple[float, float]], layers: list[int], width: float,
                  via_pad: float, via_drill: float, vias: list[tuple[float, float]]) -> None:
        k = self.nid(net)
        for (a, b), layer in zip(zip(points, points[1:]), layers):
            self._add(Shape((a, b), width / 2), k, self.li[layer])
        for p in vias:
            for L in range(len(self.layers)):
                self._add(Shape((p,), via_pad / 2), k, L)
            self._field(self.holes, Shape((p,), via_drill / 2))

    def guard(self, board: Board, guard: PairGuard, space: float) -> None:
        """Cells closed to every net but the pairs' own (see PairGuard). `vblocks`: the via cells by the nets a
        via of which is let in there (it cuts no gap in the pair's reference plane: the plane is its own net's)."""
        self.blocked = np.zeros((len(self.layers), self.ny, self.nx), bool)
        self.vblock = np.zeros((self.ny, self.nx), bool)
        self.vblocks: dict[frozenset[str], np.ndarray] = {}
        stack = self.layers
        relaxed = lambda pts: any(all(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in pts)  # noqa: E731
                                  for b in guard.relax)
        for shape, layer, own in pair_copper(board):
            if relaxed(shape.points) or (layer is not None and layer not in self.li):
                continue
            i0, i1, j0, j1 = self._window(shape.box, 1.0)
            if i0 > i1 or j0 > j1:
                continue
            d = self._dist(shape, i0, i1, j0, j1)
            if layer is not None:      # the trace's own layer, and the plane next to it toward the inside
                L = self.li[layer]
                self.blocked[L, i0:i1 + 1, j0:j1 + 1] |= d < guard.edge
                k = stack.index(layer)
                if k in (0, len(stack) - 1) and len(stack) > 2:
                    plane = self.li[stack[1] if k == 0 else stack[-2]]
                    self.blocked[plane, i0:i1 + 1, j0:j1 + 1] |= d < guard.under
            self.vblock[i0:i1 + 1, j0:j1 + 1] |= d < guard.via
            if own not in self.vblocks:
                self.vblocks[own] = np.zeros((self.ny, self.nx), bool)
            self.vblocks[own][i0:i1 + 1, j0:j1 + 1] |= d < guard.via

    def vblock_for(self, net: str) -> np.ndarray:
        """Via cells closed to this net by the pairs' guard."""
        out = np.zeros((self.ny, self.nx), bool)
        for own, mask in self.vblocks.items():
            if net not in own:
                out |= mask
        return out

    def barrier(self, w: int, group: int, net: str | None = None) -> np.ndarray:
        """Per layer and cell, the distance to the other groups' copper of the wall as foreign() counts it: `space` of it is the whole gap.
        No net: for the low side as a whole, by the pads of all of its nets."""
        far, near, whose = self.walls[w]
        return np.maximum(np.where(whose == group, near, far) - self._need(net if net is not None else False, self.mains.walls[w][2]) + self.space, 0.0)

    def _need(self, whose: str | bool, across: bool) -> np.ndarray | float:
        """Mains.need per cell: the gap, and round a pad that was placed nearer as far as that pad."""
        if (whose, across) not in self.needs:
            full = need = self.mains.gap if across else self.mains.between
            for net, to, pad, far in self.mains.tight:
                if to != across or whose not in (net, net in self.mains.nets):
                    continue
                r = full - far + WAY_OUT_MM
                i0, i1, j0, j1 = self._window(pad.box, r)
                if i0 <= i1 and j0 <= j1:
                    need = np.full((self.ny, self.nx), full, np.float32) if isinstance(need, float) else need
                    view, by = need[i0:i1 + 1, j0:j1 + 1], self._dist(pad, i0, i1, j0, j1) <= r
                    view[by] = np.minimum(view[by], far - ROUNDING_MM - MARGIN)
            self.needs[whose, across] = need
        return self.needs[whose, across]

    def foreign(self, net: str) -> np.ndarray:
        k = self.ids.get(net, -999999)
        d = np.where(self.n1 == k, self.d2, self.d1)
        if self.hush is not None and net in self.meek:
            d = np.minimum(d, self.hush)
        if self.mains is not None:
            for w, group, _gap, _across in self.sides.get(k, ()):
                d = np.minimum(d, self.barrier(w, group, net))
        # a keepout asks no gap beyond itself: `space` more makes "clear of other copper" mean "wholly outside it"
        return d if self.keep is None else np.minimum(d, self.keep + self.space)


def pair_copper(board: Board) -> list[tuple[Shape, int | None, frozenset[str]]]:
    """Differential pair copper the router guards: (shape, layer or None for a via, the nets whose via may stand
    by it at the fab's gap alone). A via cuts a gap in every plane of another net; next to a pair's trace on an
    outer layer that gap would open its reference plane (PCB-REFPLANE), unless the plane there is the via's own
    net: a ground via beside a pair over the ground plane cuts nothing."""
    from .board_gates import _pair_nets
    from easyeda_conv.geom import point_in_polygon, polygon_area
    pairs = _pair_nets(board)
    stack = list(board.layers)

    def plane_net(layer: int, pts: tuple[Point, ...]) -> str | None:
        over = [po for po in board.pours if po.layer == layer and po.poured and po.net
                and all(point_in_polygon(q, po.outline) for q in pts)]
        return min(over, key=lambda po: (po.priority, abs(polygon_area(po.outline)))).net if over else None

    out: list[tuple[Shape, int | None, frozenset[str]]] = []
    for sg in board.segments:
        if sg.net not in pairs:
            continue
        own: frozenset[str] = frozenset()
        if len(stack) > 2 and sg.layer in (stack[0], stack[-1]):
            net = plane_net(stack[1] if sg.layer == stack[0] else stack[-2], (sg.a, sg.b))
            own = frozenset({net}) if net else own
        out.append((sg.shape, sg.layer, own))
    out += [(p.shape, None, frozenset()) for p in board.pads if p.via and p.drilled and p.net in pairs]
    return out


VIA_GAP = 8          # cells: no layer change within the last 8 cells of a path, two vias that close crowd their drills


def moves(m: Map, policy: Policy) -> np.ndarray:
    """The cost of each move (layer index, direction in DIRS): its length, longer across the layer's preferred
    direction, times the layer's cost."""
    cost_of = np.array([policy.layer_cost.get(L, 1.0) for L in m.layers])
    return np.array([[(1.41421356 if dj and di else 1.0) * cost_of[k] * (
        1.0 + policy.off_dir * (0.0 if policy.layer_dir.get(L) not in ("h", "v") else
                                0.5 if dj and di else
                                float((di != 0) == (policy.layer_dir[L] == "h"))))
        for dj, di in DIRS] for k, L in enumerate(m.layers)])


def astar(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
          policy: Policy, allowed: list[int], penalty: np.ndarray | None = None,
          vpenalty: np.ndarray | None = None, budget: int = 4_000_000,
          start_dir: dict[tuple[int, int, int], int] | None = None,
          goal_dir: dict[tuple[int, int, int], int] | None = None,
          lean: float = 1.0, *, window: tuple[int, int, int, int] | None = None,
          stats: Counter[str] | None = None, deadline: float | None = None) -> list[tuple[int, int, int]] | None:
    """Cells (layer index, i, j) from a start to a goal cell: 0/45/90 moves, turns of at most 90 degrees, vias.
    When the budget runs out the search is made once more leaning to the goal (the distance left counts 1.2 times:
    a long way over a free board is found, at most a fifth longer than the best), before it gives up.
    `start_dir`, `goal_dir`: the direction into the pad whose entry point a start or goal cell is; the first move
    out of it and the last move into it turn no more than a right angle from the pad's stub, and a right angle
    costs `policy.entry_turn`. Gives up with None, counted in `stats` by why: "budget" (the expansion cap, twice),
    "deadline" (time.monotonic() past `deadline`, looked at every 4096 expansions) or "no-path" (every state it keeps
    expanded: astar keeps one heading per cell, so this is no proof that no legal path exists)."""
    start_dir, goal_dir = start_dir or {}, goal_dir or {}
    entry_step = policy.entry_turn / m.res
    i0, i1, j0, j1 = window or (0, m.ny - 1, 0, m.nx - 1)
    gi = np.argwhere(goal[:, i0:i1 + 1, j0:j1 + 1])
    gi[:, 1:] += (i0, j0)
    if len(gi) == 0:
        return None
    sample = gi[:: max(1, len(gi) // 64)][:, 1:].astype(float)
    r2 = math.sqrt(2) - 1
    turn_step, via_step = policy.turn_cost / m.res, policy.via_cost / m.res
    found = native.astar(free, vfree, goal, penalty, vpenalty, (i0, i1, j0, j1), moves(m, policy), turn_step, entry_step, via_step,
                         lean, r2, starts, sample, start_dir, goal_dir, allowed, VIA_GAP, budget, deadline)
    if found is not None:
        why, cells, n = found
        if stats is not None:
            stats["expanded"] += min(n, budget)
            if why != "found":
                stats[why] = stats.get(why, 0) + 1
        if why == "budget" and lean <= 1.0:
            return astar(m, free, vfree, starts, goal, policy, allowed, penalty, vpenalty, budget, start_dir, goal_dir, 1.2,
                         window=window, stats=stats, deadline=deadline)
        return cells
    move = moves(m, policy).tolist()
    # cells read through memoryviews: plain Python bools and floats, the same values as numpy's scalars, faster
    free_, goal_, vfree_ = memoryview(free), memoryview(goal), memoryview(vfree)
    pen_ = None if penalty is None else memoryview(penalty)
    vpen_ = None if vpenalty is None else memoryview(vpenalty)

    # the octile distance to the nearest sampled goal cell, worked out for a whole tile of cells on first use:
    # the same float operations as cell by cell, at a fraction of the calls
    tiles: dict[tuple[int, int], list[list[float]]] = {}
    si, sj = sample[:, 0], sample[:, 1]

    def h(i: int, j: int) -> float:
        tile = tiles.get((i >> 4, j >> 4))
        if tile is None:
            di = np.abs(si - np.arange(i & ~15, (i & ~15) + 16)[:, None, None])
            dj = np.abs(sj - np.arange(j & ~15, (j & ~15) + 16)[None, :, None])
            tile = tiles[(i >> 4, j >> 4)] = (
                lean * (np.maximum(di, dj) + r2 * np.minimum(di, dj)).min(axis=2)).tolist()
        return tile[i & 15][j & 15]

    # a cell is one state per layer: it keeps the direction of the best way found to it, and the turn rules
    # judge the next move against that way (nine times fewer states than one per incoming direction)
    g: dict[tuple[int, int, int], float] = {}
    came: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
    heading: dict[tuple[int, int, int], int] = {}
    q: list[tuple[float, float, tuple[int, int, int]]] = []
    for L, i, j in starts:
        s = (L, i, j)
        g[s], came[s], heading[s] = 0.0, None, 8
        heapq.heappush(q, (h(i, j), 0.0, s))
    n = 0
    while q:
        _f, gs, s = heapq.heappop(q)
        if gs > g.get(s, math.inf) + 1e-9:
            continue
        L, i, j = s
        d0 = heading[s]
        if goal_[L, i, j] and came[s] is not None:
            out = []
            while s is not None:
                out.append(s)
                s = came[s]
            if stats is not None:
                stats["expanded"] += n
            return out[::-1]
        n += 1
        if deadline is not None and not n & 4095 and time.monotonic() > deadline:
            if stats is not None:
                stats["expanded"] += n
                stats["deadline"] = stats.get("deadline", 0) + 1
            return None
        if n > budget:
            if stats is not None:
                stats["expanded"] += budget
                stats["budget"] += 1
            return None if lean > 1.0 else astar(m, free, vfree, starts, goal, policy, allowed, penalty, vpenalty,
                                                 budget, start_dir, goal_dir, 1.2, window=window, stats=stats,
                                                 deadline=deadline)
        for d, (dj, di) in enumerate(DIRS):
            t = 0 if d0 == 8 else min((d - d0) % 8, (d0 - d) % 8)
            if t > 2:
                continue
            ii, jj = i + di, j + dj
            if not (i0 <= ii <= i1 and j0 <= jj <= j1) or not (free_[L, ii, jj] or goal_[L, ii, jj]):
                continue
            step = move[L][d] + turn_step * t
            if pen_ is not None:
                step += pen_[L, ii, jj]
            nxt = (L, ii, jj)
            if d0 == 8 and s in start_dir:          # out of a pad: against the way out of it
                te = min((d - start_dir[s] - 4) % 8, (start_dir[s] + 4 - d) % 8)
                if te > 2:
                    continue
                step += entry_step * (te == 2)
            if nxt in goal_dir and goal_[L, ii, jj]:  # into a pad: against the way into it
                te = min((d - goal_dir[nxt]) % 8, (goal_dir[nxt] - d) % 8)
                if te > 2:
                    continue
                step += entry_step * (te == 2)
            ng = gs + step
            if ng < g.get(nxt, math.inf) - 1e-9:
                g[nxt], came[nxt], heading[nxt] = ng, s, d
                heapq.heappush(q, (ng + h(ii, jj), ng, nxt))
        if vfree_[i, j] and not _via_behind(came, s, VIA_GAP):
            for L2 in allowed:
                if L2 == L or not free_[L2, i, j]:
                    continue
                nxt = (L2, i, j)
                ng = gs + via_step + (vpen_[i, j] if vpen_ is not None else 0.0)
                if ng < g.get(nxt, math.inf) - 1e-9:
                    g[nxt], came[nxt], heading[nxt] = ng, s, 8
                    heapq.heappush(q, (ng + h(i, j), ng, nxt))
    if stats is not None:
        stats["expanded"] += n
        stats["no-path"] = stats.get("no-path", 0) + 1     # callers may pass a plain dict
    return None


def _reachable(free: np.ndarray, starts: list[tuple[int, int, int]], goal: np.ndarray,
               vfree: np.ndarray | None, allowed: list[int]) -> bool:
    """Cheap necessary condition, NOT a router. Flood horizontal runs, admitting all turns and via
    spacings. Every legal A* path is also a path here, including starts/goals outside the free mask.
    Failure rules out a much more expensive whole-box heap search; success still requires A*."""
    found = native.reachable(free, starts, goal, vfree, allowed)
    if found is not None:
        return found
    remaining = free | goal
    for s in starts:
        remaining[s] = True
    work = deque(starts)
    _, ny, nx = free.shape

    def enqueue(L: int, i: int, lo: int, cells: np.ndarray) -> None:
        # One seed per contiguous run in the overlap with this neighbour.
        if cells.any():
            for offset in np.flatnonzero(cells & ~np.r_[False, cells[:-1]]):
                work.append((L, i, lo + int(offset)))

    while work:
        L, i, j = work.popleft()
        row = remaining[L, i]
        if not row[j]:
            continue
        # Extend to the full horizontal run [lo, hi), not just to the incoming overlap.
        left = np.flatnonzero(~row[:j])
        right = np.flatnonzero(~row[j + 1:])
        lo = int(left[-1]) + 1 if len(left) else 0
        hi = j + 1 + int(right[0]) if len(right) else nx
        if goal[L, i, lo:hi].any():
            return True
        row[lo:hi] = False
        a, b = max(lo - 1, 0), min(hi + 1, nx)
        for ii in (i - 1, i + 1):
            if 0 <= ii < ny:
                enqueue(L, ii, a, remaining[L, ii, a:b])
        if vfree is not None and vfree[i, lo:hi].any():
            for other in allowed:
                if other != L:
                    enqueue(other, i, lo, remaining[other, i, lo:hi] & vfree[i, lo:hi])
    return False


def _local_window(m: Map, starts: list[tuple[int, int, int]], goal: np.ndarray,
                  margin: float) -> tuple[int, int, int, int] | None:
    """Keep every start, but do not enclose a whole plane when the nearest part is enough."""
    ys, xs = [s[1] for s in starts], [s[2] for s in starts]
    i0, i1, j0, j1 = min(ys), max(ys), min(xs), max(xs)
    rows, cols = np.nonzero(goal.any(axis=0))
    if not len(rows):
        return None
    dy = np.maximum(i0 - rows, rows - i1).clip(min=0)
    dx = np.maximum(j0 - cols, cols - j1).clip(min=0)
    k = int(np.argmin(dx * dx + dy * dy))
    pad = math.ceil(margin / m.res)
    return (max(0, min(i0, int(rows[k])) - pad), min(m.ny - 1, max(i1, int(rows[k])) + pad),
            max(0, min(j0, int(cols[k])) - pad), min(m.nx - 1, max(j1, int(cols[k])) + pad))


def _search(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list, goal: np.ndarray,
            pol: Policy, allowed: list[int], penalty: np.ndarray | None, vpenalty: np.ndarray | None,
            budget: int, start_dir: dict, goal_dir: dict, search: Search, stats: Counter[str], *,
            deadline: float | None = None) -> list | None:
    """Cells of a way from a start to the goal, the local window first. A search that gives up counts why once in
    `stats`: "fail-unreachable" (no way even admitting every turn and via: proved, in the window searched),
    "fail-no-path" (astar exhausted), "fail-cap" (its expansion budget), "fail-deadline" (wall time)."""
    if deadline is not None and time.monotonic() > deadline:
        stats["fail-deadline"] += 1
        return None
    window = _local_window(m, starts, goal, search.margin_mm)
    if window is None:
        stats["no-goal"] += 1
        stats["fail-unreachable"] += 1
        return None
    whole = window == (0, m.ny - 1, 0, m.nx - 1)
    if not whole or not search.escalate:
        stats["local"] += 1
        i0, i1, j0, j1 = window
        sl = np.s_[i0:i1 + 1, j0:j1 + 1]
        local_starts = [(L, i - i0, j - j0) for L, i, j in starts]
        if _reachable(free[:, *sl], local_starts, goal[:, *sl], vfree[sl], allowed):
            seen = stats["deadline"], stats["no-path"]
            spent = stats["expanded"]
            cells = astar(m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty,
                          min(budget, search.local_budget), start_dir, goal_dir, window=window, stats=stats,
                          deadline=deadline)
            if search.reference_window and (cells is None or _bends(cells)) and stats["deadline"] == seen[0]:
                cells = _exact(m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty, start_dir, goal_dir,
                               window, cells, stats["expanded"] - spent, stats)
            if cells is not None:
                return cells
            why = _gave_up(stats, seen)
        else:
            stats["local-cut"] += 1
            why = "unreachable"
        if not search.escalate or why == "deadline":
            stats["fail-" + why] += 1
            return None
    # A closed pocket at either end, or an unbroken barrier, needs a copper change, not more A* time.
    if not _reachable(free, starts, goal, vfree, allowed):
        stats["disconnected"] += 1
        stats["fail-unreachable"] += 1
        return None
    stats["full"] += 1
    seen = stats["deadline"], stats["no-path"]
    cells = astar(m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty, budget,
                  start_dir, goal_dir, stats=stats, deadline=deadline)
    if cells is None:
        stats["fail-" + _gave_up(stats, seen)] += 1
    return cells


REF_STATES = 4      # Search.reference_window: exact states per state astar expanded in the window


def _bends(cells: list[tuple[int, int, int]]) -> bool:
    """A change of direction between two moves on one layer."""
    last = None
    for a, b in zip(cells, cells[1:]):
        step = (a[0] == b[0]) and (b[1] - a[1], b[2] - a[2])
        if step and last and step != last:
            return True
        last = step
    return False


def _exact(m: Map, free: np.ndarray, vfree: np.ndarray, starts: list, goal: np.ndarray, pol: Policy,
           allowed: list[int], penalty: np.ndarray | None, vpenalty: np.ndarray | None, start_dir: dict,
           goal_dir: dict, window: tuple[int, int, int, int], cells: list | None, spent: int,
           stats: Counter[str]) -> list | None:
    """route_reference's exact search in astar's window, capped at REF_STATES times astar's expansions: its path
    when it is cheaper than astar's (which keeps one heading per cell) or astar found none; a cap keeps astar's."""
    from . import route_reference
    stats["ref-tried"] += 1
    r = route_reference.search(m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty, start_dir, goal_dir,
                               window=window, cap=REF_STATES * max(spent, 1000))
    stats["ref-expanded"] += r.expanded
    if r.reason != "ok":
        stats["ref-" + r.reason] += 1
        return cells
    if cells is None:
        stats["ref-found"] += 1
        return r.cells
    own = route_reference.path_cost(cells, m, free, vfree, starts, goal, pol, allowed, penalty, vpenalty, start_dir,
                                    goal_dir, window)
    if own is None or r.cost < own - 1e-6:
        stats["ref-better"] += 1
        return r.cells
    return cells


def _corridors(blank: Map, board: Board, nets: list[str], box: tuple[float, float, float, float], base: Policy,
               skip: set[str]) -> tuple[Any, dict[str, list[int]]]:
    """Search.global_guide: route_global's coarse plan over the board as it came, for the nets' pads in the box
    chained nearest first; and each net's connections in it."""
    from .route_global import global_route
    fd = blank.d1 if blank.keep is None else np.minimum(blank.d1, blank.keep + blank.space)
    free = fd >= base.width / 2 + blank.space + MARGIN
    free[[blank.li[x] for x in board.plane_layers if x in blank.li]] = False
    conns: list[tuple[tuple[int, int], tuple[int, int]]] = []
    of: dict[str, list[int]] = {}
    for net in dict.fromkeys(nets):
        if net in skip:
            continue
        at = sorted({blank.ij(*p.at) for p in board.pads if p.net == net and not p.via
                     and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]})
        joined, rest = at[:1], at[1:]
        while rest:
            a, b = min(((a, b) for a in joined for b in rest), key=lambda ab: math.dist(*ab))
            of.setdefault(net, []).append(len(conns))
            conns.append((a, b))
            joined.append(b)
            rest.remove(b)
    pitch = max(1, math.ceil((base.width + blank.space) / blank.res))
    return global_route(free, conns, pitch=pitch), of


def _stage(stats: Counter[str], key: str, since: float) -> float:
    """Add the seconds since `since` to stats[key]; return now."""
    now = time.perf_counter()
    stats[key] += now - since
    return now


def _gave_up(stats: Counter[str], seen: tuple[int, int]) -> str:
    """Why the astar call since `seen` (the deadline and no-path counts before it) returned None."""
    return "deadline" if stats["deadline"] > seen[0] else "no-path" if stats["no-path"] > seen[1] else "cap"


def _via_behind(came: dict, s: tuple[int, int, int], n: int) -> bool:
    """A layer change within the last n cells: two vias that close would crowd their drills."""
    L = s[0]
    for _ in range(n):
        s = came.get(s)
        if s is None:
            return False
        if s[0] != L:
            return True
    return False


@dataclasses.dataclass
class Route:
    net: str
    width: float
    points: list[tuple[float, float]]
    layers: list[int]          # the layer of each segment
    vias: list[tuple[float, float]] = dataclasses.field(default_factory=list)  # every via, a tap at an end too
    via_pad: float = 0.0       # the via the route was laid with (a wide net's is wider); 0: the policy's of the caller
    via_drill: float = 0.0
    chain: bool = False        # the way of a supply through its capacitor to the pin: of two ways this one stays


def _necked(r: Route, tight: list[Pad], reach: float, wide: float) -> list[Route]:
    """The route as a trunk `wide` with a neck of its own width at each end that stands on one of these pads: as far
    as the route stays within `reach` of the pad's middle, and on the pad's layer only (a via ends the neck)."""
    lens = [math.dist(a, b) for a, b in zip(r.points, r.points[1:])]
    total = sum(lens)

    def neck(points: list[Point], layers: list[int]) -> float:
        at = points[0]
        if not any(math.dist(at, pad.at) < 1e-3 for pad in tight):
            return 0.0
        same = 0.0
        for p, q, layer in zip(points, points[1:], layers):
            if layer != layers[0]:
                break
            length = math.dist(p, q)
            if math.dist(q, at) > reach:         # where the segment leaves the circle
                ux, uy = (q[0] - p[0]) / length, (q[1] - p[1]) / length
                px, py = p[0] - at[0], p[1] - at[1]
                along = -(px * ux + py * uy)
                return same + along + math.sqrt(max(0.0, reach ** 2 - (px * px + py * py - along ** 2)))
            same += length
        return same

    a, b = neck(r.points, r.layers), neck(r.points[::-1], r.layers[::-1])
    b = min(b, total - a)

    def piece(lo: float, hi: float, width: float, vias: list[Point]) -> list[Route]:
        pts: list[Point] = []
        lays: list[int] = []
        done = 0.0
        for (p, q), layer, length in zip(zip(r.points, r.points[1:]), r.layers, lens):
            ends = [p if d <= done + 1e-9 else q if d >= done + length - 1e-9 else
                    (round(p[0] + (q[0] - p[0]) * (d - done) / length, 4),
                     round(p[1] + (q[1] - p[1]) * (d - done) / length, 4))
                    for d in (max(lo, done), min(hi, done + length))]
            if min(hi, done + length) - max(lo, done) > 1e-6:
                pts += ends if not pts else ends[1:]
                lays.append(layer)
            done += length
        return [Route(r.net, width, pts, lays, vias, r.via_pad, r.via_drill)] if lays else []

    trunk = piece(a, total - b, wide, r.vias)
    return (piece(0.0, a, r.width, [] if trunk else r.vias) + trunk + piece(total - b, total, r.width, []))


def _terminal_cells(m: Map, board: Board, nodes: list[int], pad_of: dict[int, Pad], width: float,
                    allowed: list[int], free: np.ndarray | None = None,
                    dir_at: dict[tuple[int, int, int], int] | None = None
                    ) -> tuple[list[tuple[int, int, int]], dict[tuple[int, int, int], Pad]]:
    """Cells a route may start or end on for a piece of a net: outside its pads where a trace enters them square
    (remembering the pad, and in `dir_at` the direction into it), on its traces, at its vias. With `free`, only
    where a trace of this width is clear. Copper of the net no narrower than the trace covers it and is taken as
    it is (the pads of a fine-pitch part may stand closer than the board's clearance); a trace wider than the pad,
    via or trace it ends on sticks out of it, and must be clear at its end too (the next pin of the row)."""
    cells: list[tuple[int, int, int]] = []
    pad_at: dict[tuple[int, int, int], Pad] = {}
    ok = lambda L, i, j: 0 <= i < m.ny and 0 <= j < m.nx and (free is None or bool(free[L, i, j]))  # noqa: E731
    for node in nodes:
        if node in pad_of:
            p = pad_of[node]
            for layer in (m.layers if p.layers is None else sorted(p.layers)):
                if layer not in allowed:
                    continue
                if p.via:
                    i, j = m.ij(*p.at)
                    if 0 <= i < m.ny and 0 <= j < m.nx and (width <= 2 * p.shape.radius + 1e-6 or ok(m.li[layer], i, j)):
                        cells.append((m.li[layer], i, j))
                    continue
                if width > _narrow_side(p) + 1e-6 and not ok(m.li[layer], *m.ij(*p.at)):
                    continue
                for e, d in entries(p, width):
                    i, j = m.ij(*e)
                    if ok(m.li[layer], i, j):
                        c = (m.li[layer], i, j)
                        cells.append(c)
                        pad_at[c] = p
                        if dir_at is not None:
                            dir_at[c] = d
        else:
            seg = board.segments[node - len(board.pads)]
            if seg.layer not in allowed:
                continue
            steps = max(1, int(math.dist(seg.a, seg.b) / m.res))
            for k in range(steps + 1):
                t = k / steps
                i, j = m.ij(seg.a[0] + t * (seg.b[0] - seg.a[0]), seg.a[1] + t * (seg.b[1] - seg.a[1]))
                if 0 <= i < m.ny and 0 <= j < m.nx and (width <= seg.width + 1e-6 or ok(m.li[seg.layer], i, j)):
                    cells.append((m.li[seg.layer], i, j))
    return cells, pad_at


def _drawn(board: Board, net: str, feed: Branches, made: list[tuple[int, Route]], pol: Policy) -> dict[int, float]:
    """The most amperes any segment of each joint carries, as PCB-WIDTH finds it on the board with these routes."""
    from .board_gates import _carried, _Feed, _net_copper
    from .model import GateResult
    laid = apply(board, [_edit(r, pol) for _, r in made])
    layout = Layout(laid)
    at = {(sg.layer, *sorted((_key(sg.a), _key(sg.b)))): len(laid.pads) + k for k, sg in enumerate(laid.segments)
          if sg.net == net}
    carried, _ = _carried(layout, _net_copper(layout, {net}), net, _Feed(tuple(feed.sources), feed.loads), feed.total,
                          GateResult("", ""))
    out: dict[int, float] = {}
    for piece, r in made:
        for a, b, layer in zip(r.points, r.points[1:], r.layers):
            node = at.get((layer, *sorted((_key(a), _key(b)))))
            out[piece] = max(out.get(piece, 0.0), carried.get(node, 0.0) if node is not None else 0.0)
    return out


def _pour_goal(m: Map, filled: Board, net: str, tree: list, goal: np.ndarray, free: np.ndarray) -> None:
    """Cells of the poured islands of the net that the tree's copper reaches: a piece may end there, on a via."""
    for pour in filled.pours:
        if pour.net != net or pour.fill is None or pour.layer not in m.li:
            continue
        L = m.li[pour.layer]
        mine = set()
        for item in tree:
            layers = getattr(item, "layers", None)
            if hasattr(item, "layer") and item.layer != pour.layer:
                continue
            if layers is not None and pour.layer not in layers:
                continue
            mine |= pour.fill.islands_of(item.shape, 0.001)
        f = pour.fill
        for row, spans in f.rows.items():
            y = f.top - row * f.pitch
            i = int(round((y - m.y0) / m.res))
            if not 0 <= i < m.ny:
                continue
            for x0, x1, island in spans:
                if island not in mine:
                    continue
                j0, j1 = max(0, int(math.ceil((x0 - m.x0) / m.res))), min(m.nx - 1, int(math.floor((x1 - m.x0) / m.res)))
                if j1 >= j0:           # a span wholly left of the window gives a negative end: no slice from the row's end
                    goal[L, i, j0:j1 + 1] |= free[L, i, j0:j1 + 1]


def _assemble(m: Map, cells: list[tuple[int, int, int]], pad_at: dict) -> tuple[list, list[int], list]:
    """Grid cells to points and the layer of each segment (a via where it changes), with the centres of the pads
    the route leaves and reaches at its ends."""
    pts = [m.xy(*cells[0][1:])]
    lays: list[int] = []
    vias: list[tuple[float, float]] = []
    for (l0, i0, j0), (l1, i1, j1) in zip(cells, cells[1:]):
        if (i0, j0) != (i1, j1):
            pts.append(m.xy(i1, j1))
            lays.append(m.layers[l1])
        elif l0 != l1:
            vias.append(m.xy(i1, j1))
    # one point per bend, not per cell: the cleanup works over the points it is given
    keep_pts, keep_lays = [pts[0]], []
    via_set = {v for v in vias}
    for k in range(1, len(pts)):
        if k < len(pts) - 1 and lays[k - 1] == lays[k] and pts[k] not in via_set:
            d0 = (pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1])
            d1 = (pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
            if abs(d0[0] * d1[1] - d0[1] * d1[0]) < 1e-9 and d0[0] * d1[0] + d0[1] * d1[1] > 0:
                continue                   # straight on: this cell is no bend
        keep_pts.append(pts[k])
        keep_lays.append(lays[k - 1])
    pts, lays = keep_pts, keep_lays
    first, last = pad_at.get(cells[0]), pad_at.get(cells[-1])
    if first is not None:
        pts.insert(0, first.at)
        lays.insert(0, m.layers[cells[0][0]])
    if last is not None:
        pts.append(last.at)
        lays.append(m.layers[cells[-1][0]])
    return pts, lays, vias


def _joined(p: Point, layer: int, segs: list[tuple[Point, Point, int]], reach: float) -> tuple[Point, Point] | None:
    """The segment of the net's own copper on the layer that the point lies on (within `reach`), when it lies
    along it and not at one of its ends: a route's end that joins a trace may slide along that trace."""
    best, found = reach, None
    for a, b, lay in segs:
        if lay != layer or math.dist(a, b) < 1e-6:
            continue
        d = distance(Shape((p,), 0.0), Shape((a, b), 0.0))
        if d < best and min(math.dist(p, a), math.dist(p, b)) > 2 * reach:
            best, found = d, (a, b)
    return found


def _clean(space: FabSpace, route: Route, pads: list[Pad], segs: list[tuple[Point, Point, int]] | None = None) -> Route:
    """Each one-layer stretch of the route laid again by cleanup.clean_run. `segs`: the net's copper laid before
    (a, b, layer): where the route's first or last point joins one of them, it may slide along it."""
    out_pts: list[tuple[float, float]] = [route.points[0]]
    out_lay: list[int] = []
    k = 0
    n = len(route.layers)
    while k < n:
        z = k
        while z + 1 < n and route.layers[z + 1] == route.layers[k]:
            z += 1
        stretch = route.points[k:z + 2]
        run = Run(route.net, route.layers[k], route.width, stretch, -1, k == 0, z == n - 1,
                  _joined(stretch[0], route.layers[k], segs, 0.08) if segs and k == 0 else None,
                  _joined(stretch[-1], route.layers[k], segs, 0.08) if segs and z == n - 1 else None)
        new = clean_run(space, run, pads) if len(stretch) > 2 or k == 0 or z == n - 1 else None
        new = new or stretch
        out_pts[-1] = new[0]
        out_pts += new[1:]
        out_lay += [route.layers[k]] * (len(new) - 1)
        k = z + 1
    return dataclasses.replace(route, points=out_pts, layers=out_lay)


def _straight_in(space: FabSpace, away: list[Point], layer: int, w: float, net: str, reach: float) -> list[Point] | None:
    """`away`: a stretch from a via's centre outwards whose first bend lies inside the via's pad. The stretch with
    that bend slid out of the pad, along the run that leaves the pad or the one after it, to where a 0/45/90 ray
    from the centre meets that run at 45 degrees or less; None when there is no such place or it is not clear."""
    v = away[0]
    j = 1
    while j < len(away) and math.dist(away[j], v) < reach:
        j += 1
    if j == 1 or j >= len(away):
        return None
    best: tuple[float, list[Point]] | None = None
    for i in (j - 1, j):
        if i + 1 >= len(away):
            continue
        a, b = away[i], away[i + 1]
        n = math.dist(a, b)
        if n < 1e-6:
            continue
        # the run may begin a little before its own first point, where the ray from the centre meets its line
        back = (a[0] - (b[0] - a[0]) / n * reach, a[1] - (b[1] - a[1]) / n * reach)
        for x in _meets([v], (back, b), v, 2.0):
            rest = away[i + 1:] if math.dist(x, b) > 1e-6 else away[i + 2:]
            if math.dist(x, v) < reach or not rest or turn(direction(v, x), direction(x, rest[0])) > 1 \
                    or not space.segment_ok(Shape((v, x), w / 2), layer, net) or not space.segment_ok(Shape((x, rest[0]), w / 2), layer, net):
                continue
            new = [v, x, *rest]
            length = round(sum(math.dist(p, q) for p, q in zip(new, new[1:])), 6)       # equal ways: the first, on every Python (its sum() differs)
            if best is None or length < best[0]:
                best = (length, new)
    return best[1] if best else None


def _snap_vias(space: FabSpace, route: Route, pads: list[Pad], pol: Policy,
               segs: list[tuple[Point, Point, int]] | None = None) -> Route:
    """A via the search put on the grid, moved onto the lines its traces take. Where the cleaned trace leaves a
    via by a segment that ends inside the via's pad (the pad's axis or the next run lies a fraction of a cell off
    the grid: PCB-VIAJOINT, a trace ends on a via's centre), the via is tried at that segment's far end and where
    the line of the run before it meets the line of the run after; the stretches on both sides are laid again to
    it. Kept where the via may stand, the traces are clear and fewer short segments are left."""
    pts, lays, vias = list(route.points), list(route.layers), list(route.vias)
    w, reach, net = route.width, pol.via_pad / 2 + 0.01, route.net

    def relay(stretch: list[Point], layer: int, start_free: bool, end_free: bool) -> list[Point] | None:
        stretch = [q for k, q in enumerate(stretch) if k == 0 or math.dist(q, stretch[k - 1]) > 1e-6]
        if len(stretch) < 2:
            return None
        run = Run(net, layer, w, stretch, -1, start_free, end_free,
                  _joined(stretch[0], layer, segs, 0.08) if segs and start_free else None,
                  _joined(stretch[-1], layer, segs, 0.08) if segs and end_free else None)
        new = clean_run(space, run, pads)
        if new is None:      # as it is: good when it is on the directions and clear
            ok = all(direction(a, b) is not None and space.segment_ok(Shape((a, b), w / 2), layer, net)
                     for a, b in zip(stretch, stretch[1:]))
            new = stretch if ok else None
        return new

    def short(points: list[Point], via_at_start: bool, via_at_end: bool) -> int:
        """Segments of a stretch that are too short, ending inside a via's pad or under 0.1 mm anywhere, and its zigzags (PCB-JOGS)."""
        runs_ = list(zip(points, points[1:]))
        ways = [direction(a, b) for a, b in runs_]
        jogs = sum(1 for k in range(len(runs_) - 2) if ways[k] is not None and ways[k] == ways[k + 2] != ways[k + 1] and
                   abs((points[k + 2][0] - points[k + 1][0]) * (points[k][1] - points[k + 1][1]) - (points[k + 2][1] - points[k + 1][1]) * (points[k][0] - points[k + 1][0]))
                   < 0.5 * math.dist(points[k], points[k + 1]))
        return jogs + sum(1 for i, (a, b) in enumerate(runs_) if math.dist(a, b) < 0.1 or (math.dist(a, b) < reach and (
            (i == 0 and via_at_start) or (i == len(runs_) - 1 and via_at_end))))

    def cross(a: Point, b: Point, c: Point, d: Point) -> Point | None:
        """Where the line a-b meets the line c-d."""
        ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
        den = ux * vy - uy * vx
        if abs(den) < 1e-9:
            return None
        t = ((c[0] - a[0]) * vy - (c[1] - a[1]) * vx) / den
        return (a[0] + t * ux, a[1] + t * uy)

    def slid(away: list[Point], c: Point, layer: int) -> list[Point] | None:
        """The stretch from a via outwards with the via moved to c: its first run goes along, parallel, to the line of the next."""
        if len(away) < 3 or math.dist(away[0], away[1]) < 1e-6:
            return None
        x = cross(c, (c[0] + away[1][0] - away[0][0], c[1] + away[1][1] - away[0][1]), away[1], away[2])
        if x is None or math.dist(x, away[2]) < 0.1 or direction(c, x) != direction(away[0], away[1]) \
                or direction(x, away[2]) != direction(away[1], away[2]):
            return None
        new = [c, x, *away[2:]]
        return new if all(space.segment_ok(Shape((a, b), w / 2), layer, net) for a, b in zip(new[:2], new[1:3])) else None

    def linked(away: list[Point], c: Point, layer: int) -> list[Point] | None:
        """The stretch from a via outwards with the via at c, joined by a 0/45/90 way to one of its next points."""
        best = None
        for i in range(1, min(5, len(away))):
            # at the stretch's end, a pad: the way comes in as it did
            onward, most = (direction(away[i], away[i + 1]), 1) if i + 1 < len(away) else (direction(away[i - 1], away[i]), 0)
            for way in links(c, away[i]):
                if len(way) < 2 or math.dist(c, way[1]) < min(reach, math.dist(c, away[-1])) or math.dist(way[-2], way[-1]) < 0.1 \
                        or turn(direction(way[-2], way[-1]), onward) > most:
                    continue
                new = [*way, *away[i + 1:]]
                size = round(sum(math.dist(a, b) for a, b in zip(new, new[1:])), 6), len(new)
                if (best is None or size < best[0]) and all(space.segment_ok(Shape((a, b), w / 2), layer, net) for a, b in zip(way, way[1:])):
                    best = (size, new)
        return best[1] if best else None

    for _ in range(3):
        changed = False
        for v in list(vias):
            k = next((k for k in range(1, len(pts) - 1)
                      if math.dist(pts[k], v) < 1e-6 and lays[k - 1] != lays[k]), None)
            if k is None:
                continue
            last = len(pts) - 1
            a0 = k - 1
            while a0 > 0 and lays[a0 - 1] == lays[k - 1]:
                a0 -= 1
            b1 = k + 1
            while b1 < last and lays[b1] == lays[k]:
                b1 += 1
            now = short(pts[a0:k + 1], a0 > 0, True) + short(pts[k:b1 + 1], True, b1 < last)
            if not now:
                continue
            spots = [pts[k + 1], pts[k - 1]]
            if k + 2 <= b1:
                spots.append(cross(pts[k - 1], pts[k], pts[k + 1], pts[k + 2]))
            if k - 2 >= a0:
                spots.append(cross(pts[k], pts[k + 1], pts[k - 2], pts[k - 1]))
            # past a hair of a bend beside the via: straight across onto the line of the run behind it (a pad's axis is off the grid)
            for i, end in ((k + 1, k + 2), (k + 2, k + 3), (k - 1, k - 2), (k - 2, k - 3)):
                if a0 <= end <= b1 and (n := math.dist(pts[i], pts[end])) > 1e-6:
                    ux, uy = (pts[end][0] - pts[i][0]) / n, (pts[end][1] - pts[i][1]) / n
                    along = (v[0] - pts[i][0]) * ux + (v[1] - pts[i][1]) * uy
                    spots.append((round(pts[i][0] + ux * along, 4), round(pts[i][1] + uy * along, 4)))
            best = None
            for near in (False, True):           # on the lines of its traces; else a hair beside where it is, its traces led to it anew
                if near:
                    if best is not None and best[0] == 0:
                        break
                    spots = [v, *((round(v[0] + r * dx, 4), round(v[1] + r * dy, 4)) for r in (0.05, 0.1, 0.15, 0.2, 0.3, 0.4) for dx, dy in DIRS)]
                for c in spots:
                    if c is None or (not near and math.dist(c, v) <= 1e-6) or math.dist(c, v) > 0.6:
                        continue
                    heads = [relay(pts[a0:k] + [c], lays[k - 1], a0 == 0, False), (slid(pts[a0:k + 1][::-1], c, lays[k - 1]) or [])[::-1]] if not near else \
                        [(linked(pts[a0:k + 1][::-1], c, lays[k - 1]) or [])[::-1]]
                    head = min((h for h in heads if h), key=lambda h: (short(h, a0 > 0, True), len(h)), default=None)
                    if head is None:
                        continue
                    if b1 == last and math.dist(c, pts[last]) < 1e-6:
                        tail = [c]              # the via at the route's end: the stretch past it is gone
                    else:
                        tails = [relay([c] + pts[k + 1:b1 + 1], lays[k], False, b1 == last), slid(pts[k:b1 + 1], c, lays[k])] if not near else [linked(pts[k:b1 + 1], c, lays[k])]
                        tail = min((t for t in tails if t), key=lambda t: (short(t, True, b1 < last), len(t)), default=None)
                        if tail is None:
                            continue
                    left = short(head, a0 > 0, True) + short(tail, True, b1 < last)
                    at_via = any(q.via and q.drilled and math.dist(q.at, c) < 1e-3 for q in pads)
                    if left >= now or (not at_via and not space.via_ok(c, pol.via_pad, pol.via_drill, net)):
                        continue
                    length = round(sum(math.dist(a, b) for run_ in (head, tail) for a, b in zip(run_, run_[1:])), 6)
                    if best is None or (left, length) < best[:2]:
                        best = (left, length, c, head, tail, at_via)
            if best is None:
                # no better place for the via: the bend slides out of the via's pad instead, and the trace's last
                # run goes straight into the centre (PCB-VIAJOINT)
                h = _straight_in(space, pts[a0:k + 1][::-1], lays[k - 1], w, net, reach)
                t = _straight_in(space, pts[k:b1 + 1], lays[k], w, net, reach)
                if h is None and t is None:
                    continue
                head, tail = (h[::-1] if h else pts[a0:k + 1]), (t or pts[k:b1 + 1])
                lays = lays[:a0] + [lays[k - 1]] * (len(head) - 1) + [lays[k]] * (len(tail) - 1) + lays[b1:]
                pts = pts[:a0] + head + tail[1:] + pts[b1 + 1:]
                changed = True
                continue
            _left, _length, c, head, tail, at_via = best
            pts = pts[:a0] + head + tail[1:] + pts[b1 + 1:]
            lays = lays[:a0] + [lays[k - 1]] * (len(head) - 1) + [lays[k]] * (len(tail) - 1) + lays[b1:]
            vias = [x for x in vias if x != v] + ([] if at_via else [c])
            changed = True
        if not changed:
            break
    return dataclasses.replace(route, points=pts, layers=lays, vias=vias)


def _off_middle(space: FabSpace, route: Route, pads: list[Pad]) -> Route:
    """A trace that leaves a pad and steps aside at once onto the line it keeps (the middles of two pads all but on one line: PCB-JOGS)
    leaves the pad on that line instead, beside its middle, where the pad is wide enough for it."""
    for _ in range(2):
        pts, lays = route.points, route.layers
        if len(pts) >= 4 and lays[0] == lays[1] == lays[2]:
            ways = [direction(a, b) for a, b in zip(pts[:3], pts[1:4])]
            pad = next((p for p in pads if not p.via and p.on(lays[0]) and distance(Shape((pts[0],)), p.shape) <= 0.0), None)
            n = math.dist(pts[2], pts[3])
            if pad is not None and ways[0] is not None and ways[0] % 2 == 0 and ways[0] == ways[2] != ways[1] and n > 1e-6:
                ux, uy = (pts[3][0] - pts[2][0]) / n, (pts[3][1] - pts[2][1]) / n
                along = (pts[0][0] - pts[2][0]) * ux + (pts[0][1] - pts[2][1]) * uy
                foot = (round(pts[2][0] + ux * along, 4), round(pts[2][1] + uy * along, 4))
                x0, y0, x1, y1 = pad.shape.box
                aside = min(foot[1] - y0, y1 - foot[1]) if ux else min(foot[0] - x0, x1 - foot[0])
                new = dataclasses.replace(route, points=[foot, *pts[3:]], layers=lays[2:])
                if math.dist(foot, pts[0]) < 0.5 and aside >= route.width / 2 - 1e-6 and distance(Shape((foot,)), pad.shape) <= 0.0 \
                        and space.segment_ok(Shape((foot, pts[3]), route.width / 2), lays[0], route.net):
                    route = new
        route = dataclasses.replace(route, points=route.points[::-1], layers=route.layers[::-1])
    return route


def _pairs(board: Board, nets: list[str]) -> list[tuple[str, str, float]]:
    """The differential pairs among the nets, as PCB-DIFFPAIR finds them: those the board declares and nets named as
    one (USB_DP / USB_DM, D+ / D-); with the gap the board rules for the pair (0: none)."""
    from .board_gates import named_pairs
    names = set(nets)
    gap = {(pos, neg): g for pos, neg, g in board.diff_pairs}
    found = [*gap, *named_pairs(names)]
    return [(pos, neg, gap.get((pos, neg), 0.0)) for pos, neg in dict.fromkeys(found) if pos in names and neg in names]


def _frozen_pairs(board: Board, nets: list[str], policies: dict[str, Policy],
                  gaps: dict[frozenset[str], float]) -> dict[str, tuple[str, float]]:
    """A local repair must be compatible with the copper it cannot edit."""
    frozen = {}
    write = set(nets)
    for pair, gap in gaps.items():
        selected = pair & write
        if len(selected) != 1:
            continue
        net, = selected
        mate, = pair - selected
        pol = policies[net]
        traces = [s for s in board.segments if s.net in pair and s.length > 0]
        if not any(s.net == mate for s in traces):
            raise ValueError(f"{net}: frozen impedance mate {mate} has no trace; select both lanes")
        for s in traces:
            if abs(s.width - pol.width) > 0.0005 or (pol.layers is not None and s.layer not in pol.layers):
                raise ValueError(f"{net}/{mate}: fixed {s.net} copper incompatible with impedance policy "
                                 f"({pol.width:g} mm on allowed outer layers); review both lanes")
        frozen[net] = mate, gap
    return frozen


def _check_repaired_pairs(board: Board, routes: list[Route], frozen: dict[str, tuple[str, float]],
                          rules: Path | None, base: Policy) -> None:
    """Validate actual normalized copper, not the grid path before cleanup and via snapping."""
    from .board_gates import (CLEARANCE_ROUNDING_MM, PAIR_COUPLED_TOL_MM, PAIR_UNCOUPLED_MM,
                              diffpair, unrouted)

    repaired = {r.net for r in routes} & frozen.keys()
    if not repaired:
        return
    after = apply(board, [_edit(r, base) for r in routes])
    layout = Layout(refill(after))
    failures = [*diffpair(layout).findings, *unrouted(layout, rules).findings]
    added = after.segments[len(board.segments):]
    for net in sorted(repaired):
        mate, gap = frozen[net]
        for fault in failures:
            if fault.objects and fault.objects[0] in (net, mate):
                raise ValueError(f"{net}/{mate}: local pair repair failed: {fault.message}")
        fixed = [s for s in board.segments if s.net == mate and s.length > 0]
        # Via rings matter on every drilled layer. The pair gap can exceed the
        # ordinary trace clearance even when a board has no explicit pair class.
        targets = [(s.shape, {s.layer}) for s in fixed]
        targets += [(p.shape, p.layers) for p in board.pads if p.net == mate and (not p.via or p.drilled)]
        changes = [(s.shape, {s.layer}) for s in added if s.net == net]
        changes += [(p.shape, p.layers) for p in after.pads[len(board.pads):] if p.net == net]
        for shape, on in changes:
            for other, layers in targets:
                if (on is None or layers is None or on & layers) and distance(shape, other) < gap - CLEARANCE_ROUNDING_MM:
                    raise ValueError(f"{net}/{mate}: new copper violates the {gap:g} mm impedance gap")
        # Bound the total new breakout, not each segment separately. A long pair
        # routed at an arbitrary pitch could otherwise pass skew and layer checks.
        uncoupled = 0.0
        for s in added:
            if s.net != net or not s.length:
                continue
            ux, uy = (s.b[0] - s.a[0]) / s.length, (s.b[1] - s.a[1]) / s.length
            spans = []
            for other in fixed:
                if other.layer != s.layer:
                    continue
                # Only parallel projections within the pitch tolerance count as coupled.
                near = gap + (s.width + other.width) / 2 + PAIR_COUPLED_TOL_MM
                cross = [(x - s.a[0]) * uy - (y - s.a[1]) * ux for x, y in (other.a, other.b)]
                if max(map(abs, cross)) > near or abs(cross[1] - cross[0]) > math.sin(math.radians(1)) * other.length:
                    continue
                lo, hi = sorted((x - s.a[0]) * ux + (y - s.a[1]) * uy for x, y in (other.a, other.b))
                spans.append((max(lo, 0.0), min(hi, s.length)))
            end = 0.0
            uncoupled += s.length
            for lo, hi in sorted(spans):
                uncoupled -= max(0.0, hi - max(end, lo))
                end = max(end, hi)
        if uncoupled > PAIR_UNCOUPLED_MM:
            raise ValueError(f"{net}/{mate}: {uncoupled:.3f} mm uncoupled in local impedance repair; "
                             "review both lanes")


def _offset(points: list[Point], d: float) -> list[Point] | None:
    """The polyline moved `d` to its left (negative: to its right), its corners mitred; None where a segment
    would come out under 0.05 mm or turned round (a run too short between two bends)."""
    dirs = []
    for a, b in zip(points, points[1:]):
        length = math.dist(a, b)
        dirs.append(((b[0] - a[0]) / length, (b[1] - a[1]) / length))
    out = []
    for k, q in enumerate(points):
        u, v = dirs[max(k - 1, 0)], dirs[min(k, len(dirs) - 1)]
        c = 1.0 + u[0] * v[0] + u[1] * v[1]
        if c < 0.5:                    # sharper than a right angle
            return None
        out.append((round(q[0] - d * (u[1] + v[1]) / c, 4), round(q[1] + d * (u[0] + v[0]) / c, 4)))
    for (a, b), u in zip(zip(out, out[1:]), dirs):
        if (b[0] - a[0]) * u[0] + (b[1] - a[1]) * u[1] < 0.05:
            return None
    return out


def pair_trunks(board: Board, pairs: list[tuple[str, str, float]], box: tuple[float, float, float, float],
                spec: dict[str, Any], base: Policy, policies: dict[str, Policy], log: Any = None,
                budget: int = 300_000, search: Search | None = None) -> list[Route]:
    """The coupled run of each differential pair between two parts that carry both its nets: one way for the two
    lines together (a trace as wide as both and their gap, clear of every pad, the pair's own too), on one layer
    with no via, from beside the two pads of one part to beside those of the other; then the two lines a pitch
    apart either side of it, its right angles cut to two bends of 45 degrees. The lines end short of the pads:
    `route` joins each pad to its line as it joins any net in pieces. A pair with no such way (its parts on
    different sides, the lines the other way round at the far part, no room) gets no trunk and is routed as two
    nets, as before."""
    search = search or Search()
    m = Map(board, box, spec)
    space = FabSpace(board, spec, box)
    inside = lambda p: box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]  # noqa: E731
    out: list[Route] = []
    for pos, neg, ruled in pairs:
        w = max(policies.get(pos, base).width, policies.get(neg, base).width)
        # the gap a hair over the least: a route that joins a line ends on a cell of it, clear on the grid
        # a whole number of cells each side of the middle line (one more on one side when the pitch is odd): a
        # straight line of the pair then lies on cell centres, and the routes that end on the two lines stand the
        # pitch apart, not a cell closer
        cells = math.ceil((w + max(ruled, m.space) + 2 * MARGIN) / m.res - 1e-6)
        pitch, near, far = round(cells * m.res, 4), round(cells // 2 * m.res, 4), round((cells + 1) // 2 * m.res, 4)
        fat = 2 * far + w              # the two lines and the gap between them, about the middle line
        ends = [[p for p in board.pads if p.net == net and p.owner and not p.via and not p.copper and inside(p)]
                for net in (pos, neg)]
        # (a pad of pos, the pad of neg beside it): the nearest two first, two pins of one part or the two series
        # resistors of the lines; a pad with no pad of the other net within PORT_MM is a branch, no port
        ports: list[tuple[Pad, Pad]] = []
        for a, b in sorted(((a, b) for a in ends[0] for b in ends[1] if math.dist(a.at, b.at) <= PORT_MM),
                           key=lambda ab: math.dist(ab[0].at, ab[1].at)):
            if all(a is not x and b is not y for x, y in ports):
                ports.append((a, b))
        mid = lambda port: ((port[0].at[0] + port[1].at[0]) / 2, (port[0].at[1] + port[1].at[1]) / 2)  # noqa: E731
        # the ports joined as a tree, the nearest first (a connector, the ESD array by it, the chip)
        joined, links = ports[:1], []
        while len(joined) < len(ports):
            x, y = min(((x, y) for x in joined for y in ports if y not in joined),
                       key=lambda xy: math.dist(mid(xy[0]), mid(xy[1])))
            joined.append(y)
            links.append((x, y))
        for x, y in links:
            if {p.owner for p in x} == {p.owner for p in y}:
                continue                   # two ports of one part (a USB-C socket's two rows): no run between them
            lines, why = None, "its pads share no layer"
            stats: Counter[str] = Counter()
            for layer in policies.get(pos, base).layers or m.layers:
                if (layer not in m.li or layer in board.plane_layers
                        or layer not in (policies.get(neg, base).layers or m.layers)
                        or not all(p.on(layer) for p in (*x, *y))):
                    continue
                k = m.li[layer]
                free = np.zeros(m.d1.shape, bool)
                free[k] = m.d1[k] >= fat / 2 + m.space + MARGIN
                if m.keep is not None:
                    free[k] &= m.keep[k] >= fat / 2 + MARGIN

                def beside(port: tuple[Pad, Pad]) -> dict[int, list[tuple[int, int, int]]]:
                    """The cells nearest the middle of the port's two pads where the trunk may end, by the side of
                    the pads' row they lie on (+1: the first net's pad is to the left of the way out to them)."""
                    cx, cy = mid(port)
                    px, py = port[0].at[0] - port[1].at[0], port[0].at[1] - port[1].at[1]
                    i0, i1, j0, j1 = m._window((cx, cy, cx, cy), math.dist(port[0].at, port[1].at) / 2 + 2.0)
                    ij = np.argwhere(free[k, i0:i1 + 1, j0:j1 + 1]) + (i0, j0)
                    dx, dy = m.x0 + ij[:, 1] * m.res - cx, m.y0 + ij[:, 0] * m.res - cy
                    far, turn = np.hypot(dx, dy), dx * py - dy * px
                    out = {}
                    for sign in (1, -1):
                        on = turn * sign >= 0
                        out[sign] = [(k, int(i), int(j)) for i, j in ij[on][far[on] <= far[on].min() + 0.3]] \
                            if on.any() else []
                    return out

                # out of one side of the first part's row and in to the side of the second's that keeps each line
                # on its own net's hand: the shorter of the two such ways
                starts, ends = beside(x), beside(y)
                ways = []
                for sign in (1, -1):
                    goal = np.zeros(m.d1.shape, bool)
                    for c in ends[-sign]:
                        goal[c] = True
                    if starts[sign] and ends[-sign] and (found_ := _search(
                            m, free, np.zeros((m.ny, m.nx), bool), starts[sign], goal, base, [k],
                            None, None, budget, {}, {}, search, stats)):
                        ways.append(found_)
                if not ways:
                    why = "no room beside its pads for the two lines" if not (any(starts.values()) and any(
                        ends.values())) else "no way for the two lines together on one layer"
                for cells in sorted(ways, key=len):
                    pts = [m.xy(i, j) for _, i, j in cells]
                    pts = [q for n, q in enumerate(pts) if n in (0, len(pts) - 1)
                           or direction(pts[n - 1], q) != direction(q, pts[n + 1])]
                    # no short tail at either end: a pad's route joins the end of a straight run
                    while len(pts) > 2 and math.dist(pts[0], pts[1]) < 0.5:
                        del pts[0]
                    while len(pts) > 2 and math.dist(pts[-1], pts[-2]) < 0.5:
                        del pts[-1]
                    # a right angle becomes two bends of 45 degrees: the cut as long as the legs and the room let it be
                    trunk: list[Point] | None = [pts[0]]
                    for a, q, b in zip(pts, pts[1:], pts[2:]):
                        if trunk is None:
                            break
                        la, lb = math.dist(a, q), math.dist(q, b)
                        if abs((q[0] - a[0]) * (b[0] - q[0]) + (q[1] - a[1]) * (b[1] - q[1])) > 1e-6 * la * lb:
                            trunk.append(q)
                            continue
                        for cut in (1.0, 0.5, 0.25):
                            t = min(cut, la / 2, lb / 2)
                            c0 = (q[0] + (a[0] - q[0]) * t / la, q[1] + (a[1] - q[1]) * t / la)
                            c1 = (q[0] + (b[0] - q[0]) * t / lb, q[1] + (b[1] - q[1]) * t / lb)
                            if space.segment_ok(Shape((c0, c1), fat / 2), layer, ""):
                                trunk += [c0, c1]
                                break
                        else:
                            trunk = None
                    if trunk is None:
                        why = "no room to cut a right angle of the way"
                        continue
                    trunk.append(pts[-1])
                    # which line is whose: at each part the line that ends nearer the first net's pad (and the other
                    # nearer the second's); the same line at both parts, or the two would have to cross on this layer
                    sides = (_offset(trunk, near), _offset(trunk, -far))
                    if sides[0] is None or sides[1] is None:
                        why = "no room for the two lines along the way"
                        continue
                    first = [math.dist(sides[0][n], port[0].at) + math.dist(sides[1][n], port[1].at)
                             <= math.dist(sides[0][n], port[1].at) + math.dist(sides[1][n], port[0].at)
                             for port, n in ((x, 0), (y, -1))]
                    if first[0] != first[1]:
                        why = "the lines lie the other way round at the far part"
                        continue
                    why = "no room for the two lines along the way"
                    two = dict(zip((pos, neg) if first[0] else (neg, pos), sides))
                    if all(all(space.segment_ok(Shape((a, b), w / 2), layer, net)
                                                    for a, b in zip(line, line[1:])) for net, line in two.items()):
                        lines = (layer, two)
                        break
                if lines is not None:
                    break
            if log is not None:
                log(f"pair {pos} / {neg}: {x[0].owner} - {y[0].owner} " + (
                    f"coupled on {board.layer_name(lines[0])}, pitch {pitch:.2f} mm" if lines else f"no coupled way: {why}")
                    + "".join(f", {k}={v}" for k, v in stats.items()))
            if lines is None:
                continue
            for net, line in lines[1].items():
                out.append(Route(net, w, line, [lines[0]] * (len(line) - 1)))
                m.add_route(net, line, out[-1].layers, w, 0.0, 0.0, [])
                for a, b in zip(line, line[1:]):
                    space.add(lines[0], Shape((a, b), w / 2), net, "trace")
    return out


def _trim(trunk: Route, routes: list[Route]) -> Route | None:
    """The pair's line between the outermost places the net's routes end on it: the ends past them join nothing.
    A route's end beside the line (its grid cell, a fraction of a cell off) is moved to where the route's last
    segment meets the line, so the two join on their centre lines. None when fewer than two routes end on the
    line (the pads were joined another way)."""
    pts = trunk.points
    at: list[float] = []               # how far along the line each such end lies
    for r in routes:
        if r.net != trunk.net:
            continue
        for end, nxt in ((0, 1), (-1, -2)):
            q, back = r.points[end], r.points[nxt]
            run = 0.0
            for n, (a, b) in enumerate(zip(pts, pts[1:])):
                length = math.dist(a, b)
                ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
                t = (q[0] - a[0]) * ux + (q[1] - a[1]) * uy
                if abs((q[0] - a[0]) * uy - (q[1] - a[1]) * ux) < 0.05 and \
                        (-0.1 if n == 0 else -0.05) <= t <= length + (0.1 if n == len(pts) - 2 else 0.05):
                    vx, vy = q[0] - back[0], q[1] - back[1]
                    den = ux * vy - uy * vx
                    moved = q not in r.vias
                    if abs(den) > 1e-6 * math.hypot(vx, vy):
                        met = ((back[0] - a[0]) * vy - (back[1] - a[1]) * vx) / den
                        t = met if abs(met - t) < 0.1 else t
                    elif moved and len(r.points) > 2 and back not in r.vias:
                        # it comes along the line a hair beside it: its last run is moved onto the line, the corner
                        # before it to where the run before meets the line
                        prev = r.points[nxt + (1 if end == 0 else -1)]
                        wx, wy = back[0] - prev[0], back[1] - prev[1]
                        den = ux * wy - uy * wx
                        met = ((prev[0] - a[0]) * wy - (prev[1] - a[1]) * wx) / den if abs(den) > 1e-6 * math.hypot(wx, wy) else None
                        corner = (round(a[0] + ux * met, 4), round(a[1] + uy * met, 4)) if met is not None else None
                        if corner is not None and math.dist(corner, back) < 0.1:
                            r.points[nxt] = corner
                        else:
                            moved = False
                    at.append(run + t)
                    if moved:
                        r.points[end] = (round(a[0] + ux * t, 4), round(a[1] + uy * t, 4))
                    break
                run += length
    if len(at) < 2 or max(at) - min(at) < 0.1:
        return None
    out: list[Point] = []
    run = 0.0
    for n, (a, b) in enumerate(zip(pts, pts[1:])):
        length = math.dist(a, b)
        t0 = min(at) - run if n == 0 else max(min(at) - run, 0.0)
        t1 = max(at) - run if n == len(pts) - 2 else min(max(at) - run, length)
        if t0 < t1:
            for t in (t0, t1):
                q = (round(a[0] + (b[0] - a[0]) * t / length, 4), round(a[1] + (b[1] - a[1]) * t / length, 4))
                if not out or math.dist(q, out[-1]) > 1e-3:
                    out.append(q)
        run += length
    return dataclasses.replace(trunk, points=out, layers=trunk.layers[:len(out) - 1]) if len(out) > 1 else None


def _fine_pads(board: Board) -> set[tuple[str, str]]:
    """SMD pads with a neighbour of the same component on the same side at <= 0.8 mm pitch."""
    grouped: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.part and p.layers is not None and len(p.layers) == 1:
            grouped[p.owner].append(p)
    return {(p.owner, p.number) for pads in grouped.values() for p in pads
            if any(p.layers == q.layers and 0 < math.dist(p.at, q.at) <= 0.800001 for q in pads)}


def _escape_issue(m: Map, p: Pad, width: float, free: np.ndarray, vfree: np.ndarray,
                  allowed: list[int], reach: float) -> str | None:
    """Only an advisory: a via far from the pad or a same-side connection can still work."""
    layer = m.li.get(next(iter(p.layers)))
    if layer not in allowed:
        return "no allowed entry layer"
    i0, i1, j0, j1 = m._window(p.shape.box, reach)
    starts = [(0, i - i0, j - j0) for point, _ in entries(p, width) for i, j in [m.ij(*point)]
              if i0 <= i <= i1 and j0 <= j <= j1 and free[layer, i, j]]
    if not starts:
        return "no free entry"
    if len(allowed) < 2:
        return "no other allowed layer"
    around = free[:, i0:i1 + 1, j0:j1 + 1]
    source = around[layer:layer + 1]
    via = vfree[i0:i1 + 1, j0:j1 + 1] & source[0]
    via &= np.any(around[[L for L in allowed if L != layer]], axis=0)
    if not via.any() or not _reachable(source, starts, via[None, :, :], None, [0]):
        return f"no reachable via within {reach:g} mm of pad box; check fan-out"
    return None


def _check_limits(budget: int, max_tries: int) -> None:
    if type(budget) is not int or budget <= 0:
        raise ValueError("budget must be a positive integer")
    if type(max_tries) is not int or max_tries <= 0:
        raise ValueError("max_tries must be a positive integer")


def _lanes(board: Board, box: tuple[float, float, float, float], spec: dict[str, Any],
           base: Policy) -> list[tuple[str, int, tuple[int, int, int, int], np.ndarray]]:
    """Policy.lane: the way out of each pin of a part of 4 pads or more, as (net, layer index, cell window, distance
    to the lane there)."""
    lanes: list[tuple[str, int, tuple[int, int, int, int], np.ndarray]] = []
    if base.lane <= 0:
        return lanes
    m0 = Map(board, box, spec)
    owners: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if not p.via and p.owner:
            owners[p.owner].append(p)
    for ps in owners.values():
        if len(ps) < 4:
            continue
        cx, cy = sum(p.at[0] for p in ps) / len(ps), sum(p.at[1] for p in ps) / len(ps)
        for p in ps:
            if not p.net or p.layers is None or len(p.layers) != 1 or not (
                    box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]):
                continue
            bx0, by0, bx1, by1 = p.shape.box
            w, h = bx1 - bx0, by1 - by0
            dx, dy = p.at[0] - cx, p.at[1] - cy
            if abs(w - h) < 0.05:          # a square pad: out is away from the part's middle
                along_x = abs(dx) >= abs(dy)
            else:                          # a pin: out is along its length
                along_x = w > h
            ux, uy = ((1.0 if dx >= 0 else -1.0), 0.0) if along_x else (0.0, (1.0 if dy >= 0 else -1.0))
            half, side = (w / 2, h / 2) if along_x else (h / 2, w / 2)
            a0 = (p.at[0] + ux * half, p.at[1] + uy * half)
            a1 = (a0[0] + ux * base.lane, a0[1] + uy * base.lane)
            shape = Shape((a0, a1), min(side, 0.15))
            L = next(iter(p.layers))
            if L not in m0.li:
                continue
            win = m0._window(shape.box, 0.6)
            if win[0] <= win[1] and win[2] <= win[3]:
                lanes.append((p.net, m0.li[L], win, m0._dist(shape, *win)))
    return lanes


def _over_pins(m: Map, board: Board, net: str, width: float) -> np.ndarray:
    """The cells where a trace this wide lies on a pin of its own net narrower than it."""
    over = np.zeros((len(m.layers), m.ny, m.nx), bool)
    for q in board.pads:
        if q.net == net and not q.via and _narrow_side(q) < 0.9 * width:
            i0, i1, j0, j1 = m._window(q.shape.box, width / 2)
            near = m._dist(q.shape, i0, i1, j0, j1) < width / 2
            for L in range(len(m.layers)) if q.layers is None else [m.li[x] for x in q.layers if x in m.li]:
                over[L, i0:i1 + 1, j0:j1 + 1] |= near
    return over


def _masks(m: Map, hard: Map, board: Board, net: str, pol: Policy, allowed: list[int], base: Policy, *,
           guard: PairGuard | None = None, guards: dict | None = None, lanes: list = (), thermal: list = (),
           guide: Any = None) -> tuple:
    """The cells a trace of the net at pol's width may take (free) and its via (vfree), and what they are made of:
    (need, vneed, fd, mask, via_mask, free, vfree, lane_pen, region). `hard`: the map whose holes every via clears
    and on which the pair guard is laid (route(): the board with only the priority routes); `guards` caches that
    guard by width and via. `lanes`: _lanes(); `thermal`: thermal pads; `guide`: the net's route guide, whose
    corridors are `region`."""
    need = pol.width / 2 + m.space + MARGIN
    fd = m.foreign(net)
    if guard is not None:          # widths ride on the guard: the cell is a trace's centre; the pairs never move
        guards = {} if guards is None else guards
        key = (pol.width, pol.via_pad)
        if key not in guards:
            hard.guard(board, PairGuard(guard.edge + pol.width / 2, guard.under + pol.width / 2,
                                        guard.via + pol.via_pad / 2, guard.relax), hard.space)
            guards[key] = (hard.blocked.copy(), dict(hard.vblocks))
        m.blocked, m.vblocks = guards[key]
        m.vblock = m.vblock_for(net)
    mask = np.zeros_like(fd, dtype=bool)
    for L in allowed:
        mask[L] = True
    if guard is not None:
        mask &= ~m.blocked
    vneed = pol.via_pad / 2 + m.space + MARGIN
    # a via is drilled through: it must clear the copper of every layer, not only the layers this net may use
    drill_gap = pol.via_drill / 2 + m.hole_hole + MARGIN
    via_mask = (hard.holes >= drill_gap) & (m.pads >= pol.via_pad / 2 + m.via_pad_gap + MARGIN)
    if guard is not None:
        via_mask &= ~m.vblock
    if m.ink is not None:
        via_mask &= m.ink >= pol.via_pad / 2 + INK_MM
    lane_pen = None
    if lanes:
        lane_pen = np.zeros(fd.shape, np.float32)
        for n2, L2, (i0, i1, j0, j1), d in lanes:
            if n2 != net:
                via_mask[i0:i1 + 1, j0:j1 + 1] &= ~(d < pol.via_pad / 2 + m.space)
                np.maximum(lane_pen[L2, i0:i1 + 1, j0:j1 + 1], base.lane_cost * (d < pol.width / 2 + m.space),
                           out=lane_pen[L2, i0:i1 + 1, j0:j1 + 1])
    for t in thermal:                  # under a thermal pad every layer is its net's (PCB-THERMAL)
        if t.net != net:
            i0, i1, j0, j1 = m._window(t.shape.box, max(pol.width, pol.via_pad) / 2 + m.space + 0.05)
            if i0 <= i1 and j0 <= j1:
                d = m._dist(t.shape, i0, i1, j0, j1)
                under = d < pol.width / 2 + m.space
                mask[:, i0:i1 + 1, j0:j1 + 1] &= ~under
                via_mask[i0:i1 + 1, j0:j1 + 1] &= ~(d < pol.via_pad / 2 + m.space)
    region = None
    if guide is not None:
        xs = np.round(m.x0 + m.res * np.arange(m.nx), 4)
        ys = np.round(m.y0 + m.res * np.arange(m.ny), 4)
        region = guide.mask(xs, ys, m.layers, mask, via_mask)
    free = (fd >= need) & mask
    vfree = np.all(fd >= vneed, axis=0) & (m.holes >= drill_gap) & via_mask
    return need, vneed, fd, mask, via_mask, free, vfree, lane_pen, region


def route(board: Board, nets: list[str], box: tuple[float, float, float, float], *, rules: Path | None = None,
          policy: Policy | None = None, policies: dict[str, Policy] | None = None, rounds: int | None = None,
          present: float = 30.0, history: float = 15.0, budget: int = 400_000,
          log: Any = None, max_tries: int = 8, guard: PairGuard | None = None,
          patience: int = 120, short_first: bool = False, pairs: bool = False,
          search: Search | None = None, partial: bool = False,
          feeds: dict[str, Branches] | None = None) -> tuple[list[Route], list[str]]:
    """Routes joining the pieces of these nets inside the box, and the nets left in pieces. Nets that cannot all
    fit take each other up in turn; after `patience` rounds without fewer nets waiting, the state with the fewest
    is returned. `policies`: a policy per net; None: `supply_policies` (pass {} for one width for every net).
    `feeds`: the branch currents per net; None: `branches` of the rules file, for the nets whose widths it gives too.
    `rounds`: how many times a net is routed in all; None: four for every net, 60 at least (each net once, and
    room to take each other up). `pairs`: a differential pair among the nets gets its coupled run first
    (`pair_trunks`), which no other net is laid across; when nets are then left in pieces the board is routed
    again without, and the run that leaves less undone is the result. Off unless asked: on 26 bench boards with
    pairs it passed PCB-DIFFPAIR on 8 against 9 without (the routes from the pads to the lines are not matched).
    Search controls retry suppression and local-to-full escalation; ordinary nets cannot rip up
    priority nets. Nets within the same priority class still negotiate with one another. With a log, the router
    also reports fine-pitch via checks before routing each affected net.
    `partial`: a net with a piece no way leads to keeps the routes of its other pieces (it is still returned as
    left in pieces, and `log` names the piece); only where nothing was laid across another net's route. Without
    it one walled-in decoupling capacitor leaves a supply net of thirty pads with no route at all."""
    search = search or Search()
    _check_limits(budget, max_tries)
    deadline = None if search.seconds is None else time.monotonic() + search.seconds
    board = mark(board, rules)
    hot = [n for n in nets if (rule := of(board)) is not None and n in rule.nets]
    if hot and len(hot) < len(nets):
        # the mains side first, then the rest round it as it lies: the two never take each other up
        ask = {"rules": rules, "policy": policy, "policies": policies, "rounds": rounds, "present": present, "history": history, "budget": budget, "log": log,
               "max_tries": max_tries, "guard": guard, "patience": patience, "short_first": short_first, "pairs": pairs, "partial": partial, "feeds": feeds}
        laid, left = route(board, hot, box, search=dataclasses.replace(search, planes=()), **ask)
        there = apply(board, [_edit(r, (policies or {}).get(r.net, policy or Policy())) for r in laid])
        search = dataclasses.replace(search, seconds=None if deadline is None else max(0.001, deadline - time.monotonic()))
        rest, more = route(there, [n for n in nets if n not in rule.nets], box, search=search, **ask)
        return laid + rest, left + more
    if rounds is None:
        rounds = max(60, 4 * len(nets))
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    spec = spec if isinstance(spec, dict) else {}
    base = policy or Policy()
    board = _under_thermal_pads(board, data)
    auto: set[str] = set()
    if policies is None:               # no widths given: the supply nets get the widths their currents ask
        policies = supply_policies(board, nets, rules, base)
        auto = set(policies)
        feeds = branches(board, nets, rules) if feeds is None else feeds
    feeds = feeds or {}
    fine_width = max(_fab_value(spec, "trace_mm", len(board.layers) > 2) or 0.1,   # the least a neck may be
                     *(sizes.get("MinTrace", 0.0) for sizes in board.sizes.values()), 0.0)
    gaps: dict[frozenset[str], float] = {}
    if "impedance" in data:
        if not isinstance(data["impedance"], dict):
            raise ValueError("impedance must be a rule object")
        multi = len(board.layers) > 2
        minimum = max((sizes.get("MinTrace", 0.0) for layer, sizes in board.sizes.items()
                       if layer is None or layer in (board.layers[:1] + board.layers[-1:])), default=0.0)
        asked, gaps = impedance_policies(board, nets, data["impedance"], base,
                                         max(_fab_value(spec, "space_mm", multi) or 0.1, drc_space(board)),
                                         max(_fab_value(spec, "trace_mm", multi) or 0.1, minimum))
        policies = dict(policies)
        for pair in gaps:
            for name in sorted(pair.intersection(nets)):
                override = policies.get(name)
                if override is None:
                    continue
                required = asked[name]
                if override.width != required.width or override.min_width > required.width:
                    raise ValueError(f"{name}: per-net width conflicts with impedance policy")
                layers = tuple(k for k in (required.layers or board.layers)
                               if override.layers is None or k in override.layers)
                if not layers:
                    raise ValueError(f"{name}: impedance requires an allowed outer layer")
                policies[name] = dataclasses.replace(override, min_width=required.width, layers=layers)
        policies = {**asked, **policies}
        auto.difference_update(n for pair in gaps for n in pair)
    frozen = _frozen_pairs(board, nets, policies, gaps)
    guides = read_guides(board, data["route_guides"]) if "route_guides" in data else {}
    trunks: list[Route] = []
    taps: list[Route] = []
    plain = board
    if pairs and guard is None and (found := _pairs(board, nets)):
        if any(pos in guides or neg in guides for pos, neg, _ in found):
            raise ValueError("route_guides cannot be combined with automatic coupled trunks for that pair")
        found = [(pos, neg, gaps.get(frozenset((pos, neg)), gap)) for pos, neg, gap in found]
        trunks = pair_trunks(board, found, box, spec, base, policies, log, min(300_000, budget), search)
        if trunks:
            board = apply(board, [_edit(t, base) for t in trunks])
    routed: dict[str, list[Route]] = defaultdict(list)
    hist = None
    tries: Counter[str] = Counter()

    def span(net: str) -> float:
        """How far the net's pads in the window lie apart: the long ones go first, while there is room."""
        at = [p.at for p in board.pads if p.net == net and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]]
        return (max(x for x, _ in at) - min(x for x, _ in at) + max(y for _, y in at) - min(y for _, y in at)) if at else 0.0

    priority = set(search.priority_nets)
    if search.power_first:
        priority.update(auto or supply_policies(board, nets, rules, base))
    priority.update(switching(board).nets.keys() & set(nets))         # short and straight: the signals keep off the way it takes
    from .ranks import ranks
    weights = ranks(board, nets, [n for pair in _pairs(board, nets) for n in pair[:2]], auto) if auto else {}
    queue = deque(sorted(dict.fromkeys(nets), key=lambda n: (n not in priority, span(n) if short_first else -span(n))))
    fine = _fine_pads(board) if search.via_reach_mm and log is not None else set()
    # Only the other nets' copper is visible when re-routing a net. The source board, box, guards and
    # constraints are immutable within this call. Do not key on the round, route count or queue position.
    copper: dict[str, tuple] = {}
    failed: Counter[tuple] = Counter()
    branched = {p.net for p in board.pads if p.net in feeds and f"{p.owner}.{p.number}" in feeds[p.net].sources}

    whole = None
    if search.plan_seconds > 0 and board.layers and guard is None:
        from .plan import plan, realize
        for k, res in enumerate(search.plan_res):
            whole = plan(board, nets, box, rules=rules, policy=base, policies=policies, feeds=feeds, seconds=search.plan_seconds,
                         first=tuple(priority), planes=search.planes, res=res, after=whole, **({"slack": 0.0} if k else {}))
            if whole is None:
                break
            if log is not None:
                log(f"plan at {res:g} mm: {len(whole.ways)} net(s) in {len(whole.rounds)} round(s), in another's way still: "
                    + (", ".join(n for n, s in whole.state.items() if s) or "none"))
        if whole is not None and search.plan_lay:
            got = realize(whole, board, box, spec, base, policies)
            tapped = [r for n, rs in got.items() if n in whole.alias for r in rs]
            for n, rs in got.items():
                if rs and n not in whole.alias:
                    routed[n] = rs
                    copper[n] = tuple((r.width, tuple(r.points), tuple(r.layers), tuple(r.vias), r.via_pad, r.via_drill) for r in rs)
            # nearly every signal lies as planned: the few that do not go before the supplies, which can go round them, and not the other way
            queue = deque(sorted((n for n in queue if n not in copper), key=lambda n: policies.get(n, base).width > base.width))
            if tapped:                 # into the planes: they stay, the board is routed round them
                board = apply(board, [_edit(r, base) for r in tapped])
                taps += tapped
            if log is not None:
                missed = [n for n in whole.alias if n not in got]
                log(f"plan: {len(copper)} net(s) and {len(tapped)} plane pad(s) laid as planned, {len(queue)} net(s) waiting: "
                    + ", ".join(queue) + (f"; plane pads left: {', '.join(missed)}" if missed else ""))

    def trial(n: str) -> tuple[tuple, Policy] | None:
        if tries[n] >= max_tries:
            return None
        state = tuple(sorted((name, shape) for name, shape in copper.items() if name != n))
        original = policies.get(n, base)
        # a net held to its width has no narrower try, one whose branches have their own widths needs none
        falls = n in auto and original.min_width < original.width and n not in branched
        level = tries[n] // 2 if falls else 0
        while True:
            # Preserve the existing automatic supply fallback. If an identical failed width is
            # suppressed, try the next real width, not the same search with a different counter.
            pol = _wide(base, max(base.width, round(original.width / 2 ** level, 3))) if level else original
            key = (n, pol.width, pol.via_pad, pol.via_drill, state)
            if failed[key] < search.unchanged_attempts:
                return key, pol
            if not falls or pol.width <= base.width:
                return None
            level += 1

    from .board_gates import _thermal_pads
    thermal = [p for _name, p in _thermal_pads(board, data)]
    it = 0
    # what a state of the run leaves undone: the connections (pads less one) of the nets waiting in the queue and
    # of those taken up or failed for the last time. A supply net of twenty pads weighs twenty signal nets of two
    in_box = Counter(p.net for p in board.pads if p.net and not p.via
                     and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3])
    weight = {n: max(1, in_box[n] - 1) for n in nets}
    gone: set[str] = set()

    # a net with a plane of its own is not routed from the start: only what of it reaches no plane once the rest lies
    planed = [n for n in search.planes if n not in nets and any(p.net == n for p in board.pours)]
    weight.update({n: 1 for n in planed})

    def undone() -> int:
        return sum(weight[n] for n in (set(queue) - better.keys()) | gone)

    relays = search.relay
    better: dict[str, list[Route]] = {}      # polishing: what a net is laid as while it is tried again
    bends = 1.0
    best: tuple[int, int, dict[str, list[Route]]] = (undone() + 1, 0, {})   # connections undone, round, routes
    hard: Map | None = None
    hard_key: tuple = ()
    guards: dict[tuple[float, float], tuple[np.ndarray, np.ndarray]] = {}
    # the way out of each pin: pins of a fine-pitch row are fanned out together, no via of one in front of the next
    lanes = _lanes(board, box, spec, base)
    # the map of the board as it came, rasterised once: each net's map is a copy with this run's other routes added
    blank = Map(board, box, spec) if board.layers else None

    coarse, coarse_of = (_corridors(blank, board, nets, box, base, set(guides))
                     if search.global_guide and blank is not None else (None, {}))

    def board_map(edits: list[dict[str, Any]], after: Board) -> Map:
        if blank is None:
            return Map(after, box, spec)
        out = blank.copy()
        for e in edits:
            out.add_edit(e)
        return out

    live = blank.copy() if blank is not None else None        # the board with the routes in `stack` on it, in that order
    stack: list[tuple[str, list[Route], int]] = []             # (net, its routes, the length of the log before them)
    if live is not None:
        live.log = []

    def without(net: str) -> Map:
        """The map with every route of the run but this net's: what is on it already stays, what changed since is taken back."""
        good = next((k for k, (n2, rs, _) in enumerate(stack) if n2 == net or routed.get(n2) is not rs), len(stack))
        live.take_back(stack[good][2] if good < len(stack) else top[0])
        del stack[good:]
        there = {n2 for n2, *_ in stack}
        for n2, rs in routed.items():
            if n2 != net and rs and n2 not in there:
                stack.append((n2, rs, len(live.log)))
                for r in rs:
                    live.add_edit(_edit(r, (policies or {}).get(n2, base)))
        top[0] = len(live.log)
        return live

    top = [0]                          # the log's length with the stack on the map and nothing of the net being laid
    settled = None
    # the lines of a pair that lie as planned are not laid again one by one: they would part
    coupled = {n for pos, neg, _ in _pairs(plain, nets) for n in (pos, neg) if routed.get(pos) and routed.get(neg)} if whole is not None else set()
    while it < rounds or better:
        if deadline is not None and time.monotonic() > deadline:
            if log is not None:
                log(f"deadline: {search.seconds:g} s spent, {len(set(queue))} net(s) waiting")
            break
        if not queue:
            # routes laid later cut the pours earlier nets joined through: poured again, a net that fell apart
            # goes back in the queue
            apart = _in_pieces(board, routed, [*nets, *planed], box, base, policies, spec, blank)
            queue.extend(n for n in dict.fromkeys(apart) if trial(n) is not None)
            gone = set(apart) - set(queue)
            if queue and log is not None:
                log(f"pours cut: {list(queue)} back in")
            if not queue and relays > 0 and undone() > best[0]:
                routed = defaultdict(list, best[2])
                copper = {n: tuple((r.width, tuple(r.points), tuple(r.layers), tuple(r.vias), r.via_pad, r.via_drill) for r in rs) for n, rs in routed.items() if rs}
                gone = set(_in_pieces(board, routed, [*nets, *planed], box, base, policies, spec, blank))
            if not queue and relays > 0:
                # the worst drawn first: what they give up is room for the others
                relays -= 1
                # again only what is still drawn badly, with other prices for a bend
                bends = BEND_PRICES[min(search.relay - relays, len(BEND_PRICES)) - 1]
                queue.extend(sorted((n for n in nets if routed.get(n) and n not in coupled and (relays == search.relay - 1 or _flaws(board, routed[n], policies.get(n, base)))),
                                    key=lambda n: -_drawing_cost(board, routed[n], policies.get(n, base))
                                    / max(1.0, span(n))))
                better = {n: routed[n] for n in queue}
                if log is not None:
                    log(f"polish: {sum(_drawing_cost(board, rs, policies.get(n, base)) for n, rs in better.items()):.0f} mm in cost")
            if not queue:
                settled = apart        # nothing is laid after this: the end need not pour and count again
                break
        # laid again, no less is undone but it is drawn better: that is the state to keep
        if undone() < best[0] or (relays < search.relay and undone() == best[0]):
            best = (undone(), it, {n: list(rs) for n, rs in routed.items()})
        elif not better and it - best[1] > patience:
            # the nets go on taking each other up: the state with the least undone is the result
            routed = defaultdict(list, best[2])
            if log is not None:
                log(f"no better than {best[0]} connection(s) undone since round {best[1]}: that state is kept")
            break
        net = queue.popleft()
        old = better.pop(net, None)
        pending = trial(net) if old is None else (("polish", net), policies.get(net, base))
        if pending is None:
            gone.add(net)
            continue
        state_key, pol = pending
        true = pol
        if old is not None:
            pol = dataclasses.replace(pol, turn_cost=pol.turn_cost * bends)
        it += 1
        stats: Counter[str] = Counter(expanded=0)
        # the board with every route of this run but this net's: the map it routes on
        clock = time.perf_counter()
        others = [r for n2, rs in routed.items() if n2 != net for r in rs]
        laid_edits = [_edit(r, (policies or {}).get(r.net, base)) for r in others]
        current = apply(board, laid_edits) if others else board
        m = without(net) if live is not None else Map(current, box, spec)
        if hist is None:
            hist = np.zeros((len(m.layers), m.ny, m.nx), np.float32)
        # Ordinary signals may negotiate across one another, but not through priority copper.
        # Reuse the protected map until a priority route really changes, including its via sizes.
        reserved = tuple(sorted((n, copper[n]) for n in priority if n in copper)) if net not in priority else ()
        if hard is None or reserved != hard_key:
            fixed = [_edit(r, policies.get(n, base)) for n, _ in reserved for r in routed[n]]
            # with no priority copper the protected map is the blank one itself: route() only reads it (guard() sets
            # its own masks beside the distances), so no copy of the whole board is held for it
            hard = blank if blank is not None and not fixed else \
                board_map(fixed, apply(board, fixed) if fixed and blank is None else board)
            hard_key = reserved
        clock = _stage(stats, "t-map", clock)
        filled = refill(current, {net})   # only this net's pours: its pieces and plane goals need no other
        layout = Layout(filled)
        pieces = _pieces(layout, True)
        clock = _stage(stats, "t-refill", clock)
        nodes_of: dict[int, list[int]] = defaultdict(list)
        pad_of = {}
        for node, piece in enumerate(pieces[:len(current.pads)]):
            p = current.pads[node]
            if p.net == net and (p.drilled or not p.via):     # a via mark the CAD does not drill is no copper
                nodes_of[piece].append(node)
                pad_of[node] = p
        for k, s in enumerate(current.segments):
            if s.net == net:
                nodes_of[pieces[len(current.pads) + k]].append(len(current.pads) + k)
        allowed = [m.li[x] for x in (pol.layers or m.layers) if x in m.li and x not in board.plane_layers]
        names_all = [m.layers[L] for L in allowed]
        # a piece with no copper in the window is not this run's to join; the largest of the others is the tree
        # (at the narrowest width the net may take: a pad too narrow for a supply net's width is still to be joined)
        groups = [g for g in nodes_of.values()
                  if _terminal_cells(m, current, g, pad_of, min(pol.width, base.width), names_all)[0]]
        # a pair's line is the tree whatever its size: the pads are joined to it, not to each other past it
        lined = {t.net for t in trunks}
        groups.sort(key=lambda g: (net in lined and any(n >= len(current.pads) for n in g), len(g)), reverse=True)
        # a supply net with a path given: the source's piece is the tree, each joint as wide as what it carries
        joint: list[float] = []
        carried_by: list[float] = []
        if net in feeds and net not in lined and len(groups) > 1:
            tree_of = feeds[net].order([[(f"{p.owner}.{p.number}", p.at, (p.shape.box[2] - p.shape.box[0]) * (p.shape.box[3] - p.shape.box[1]))
                                         for p in (pad_of[n] for n in g if n in pad_of)]
                                        + [("", current.segments[n - len(current.pads)].a, 0.0) for n in g if n not in pad_of]
                                        for g in groups])
            if tree_of is not None:
                order, carried = tree_of
                # another source beside the first: how the current parts between them is not known
                carried = [max(c, feeds[net].total) if any(f"{pad_of[n].owner}.{pad_of[n].number}" in feeds[net].sources
                                                           for n in g if n in pad_of) else c for c, g in zip(carried, groups)]
                carried_by = [carried[k] for k in order]
                joint = [min(pol.width, max(feeds[net].width(carried[k]) if carried[k] > 0 else 0.0,
                                            DEFAULT_SUPPLY_WIDTH_MM, base.width)) for k in order]
                groups = [groups[k] for k in order]
        if len(groups) < 2:
            # _in_pieces sees all layers, even when the policy excludes a terminal. Do not spin
            # on an unchanged, unrouteable set of groups when the refill puts it back in the queue.
            failed[state_key] = search.unchanged_attempts
            tries[net] += 1
            if log is not None:
                log(f"{it:4d} {net:16s} skip: fewer than two terminal groups on allowed layers")
            continue
        guide = guides.get(net)
        clock = time.perf_counter()
        need, vneed, fd, mask, via_mask, free, vfree, lane_pen, region = _masks(
            m, hard, board, net, pol, allowed, base, guard=guard, guards=guards, lanes=lanes, thermal=thermal,
            guide=guide)
        _stage(stats, "t-masks", clock)
        if guide is not None:
            stats["guided"] += 1
        planned = whole.penalty(net, m, search.plan_cost) if whole is not None and old is None else None
        lean_to = None
        if net in coarse_of:
            from .route_global import corridor, fine_route
            lean_to = corridor(coarse, coarse_of[net], fd.shape)

        def _free_for(w: float, negotiate: bool) -> np.ndarray:
            """Cells free for a narrower trace of the net (the via rules stay those of the net's via)."""
            n_w = w / 2 + m.space + MARGIN
            return ((hard.foreign(net) if negotiate else fd) >= n_w) & mask

        def attempt(negotiate: bool, whole: bool = False) -> tuple[bool, list[Route]]:
            """Join the pieces: around this run's other routes, or (negotiate) across them at a price. `whole`: narrower than the net's width at its pins only."""
            f, vf = free.copy(), vfree.copy()
            # cells nets fought over cost every net more, so they spread out (PathFinder's history)
            near = None
            if pol.halo > 0:
                near = (pol.halo_cost * np.clip((need + pol.halo - fd) / pol.halo, 0.0, 1.0)).astype(np.float32)
            if lane_pen is not None:
                near = lane_pen if near is None else near + lane_pen
            if planned is not None:
                near = planned if near is None else near + planned
            penalty = (hist + near if near is not None else hist) if near is not None or hist.any() else None
            vpenalty = None
            occ = None
            if negotiate:        # crossing this run's routes costs, more as the run goes on
                hfd = hard.foreign(net)
                occ = (fd < need) & (hfd >= need) & mask
                pen = present * (1.0 + it / 10.0)
                penalty = (hist + occ * pen + (near if near is not None else 0.0)).astype(np.float32)
                f |= occ
                vocc = ~vfree & np.all(hfd >= vneed, axis=0) & via_mask
                vpenalty = vocc * pen
                vf |= vocc
            names = [m.layers[L] for L in allowed]
            tree, tree_pads = _terminal_cells(m, current, groups[0], pad_of, pol.width, names, f)
            goal = np.zeros_like(f)
            for c in tree:
                goal[c] = True
            _pour_goal(m, filled, net, [current.pads[n] if n < len(current.pads)
                                        else current.segments[n - len(current.pads)] for n in groups[0]], goal, f)
            space = FabSpace(current, spec, box)
            own_pads = list(pads_of_net)
            own_segs = [(sg.a, sg.b, sg.layer) for sg in current.segments if sg.net == net]
            own_widths = [(sg.width,) for sg in current.segments if sg.net == net]
            goal_dir: dict[tuple[int, int, int], int] = {}
            _terminal_cells(m, current, groups[0], pad_of, pol.width, names, f, goal_dir)
            done: list[Route] = []
            made.clear()
            tree_nodes = list(groups[0])     # the tree: the largest piece, and every piece joined to it since
            laid: list[tuple[Shape, int | None]] = []      # this attempt's copper: (shape, layer or None for a via)
            # with branch currents: what each part of the tree is laid to carry, as the width it was joined with
            wide_at: list[tuple[list, list[int], float]] = []     # (cells, nodes, width)
            first_goal = goal.copy() if joint else goal
            for piece, g in enumerate(groups[1:], 1):
                top = joint[piece] if joint else pol.width     # this joint's width
                # a route laid for an earlier piece may run over this one's pad: it is joined already
                mine = [(pad_of[n].shape, pad_of[n].layers) if n in pad_of else
                        (current.segments[n - len(current.pads)].shape, {current.segments[n - len(current.pads)].layer})
                        for n in g]
                if any((layer is None or on is None or layer in on) and distance(shape, sh) <= 0.0
                       for sh, on in mine for shape, layer in laid):
                    continue
                cells = None
                start = []
                why = ""
                # a wide net narrows where it must: into the pins of a fine-pitch connector or part
                # as wide as the narrowest pads of the two pieces let a trace in, before the fine widths
                sides = [x for x in (_narrow_side(pad_of[n]) for n in (*g, *tree_nodes) if n in pad_of)
                         if base.width <= x < top]
                # (no 0.2 mm fall-back for the whole way: an ordinary signal runs at the board's one signal width,
                # PCB-WIDTH, and the route guard turns down the whole plan for one net laid narrower; 2026-12-18)
                # (a supply much wider than that loses a part of its width before all of it)
                parts = [round(top * k, 2) for k in (0.75, 0.55, 0.4)] if top > 2.5 * base.width else []
                widths = [(x, False) for x in sorted({x for x in (top, *((max(sides), min(sides)) if sides else ()), *parts,
                                                                  min(top, base.width))
                                                      if x >= pol.min_width}, reverse=True)]
                # a net held to its width may still take a short neck into a pin that width cannot enter
                tight = [pad_of[n] for n in (*g, *tree_nodes) if n in pad_of and not pad_of[n].via
                         and _narrow_side(pad_of[n]) < top - 1e-9] if pol.neck else []
                if tight and pol.neck > 2 * m.res:
                    necks = {max(fine_width, _narrow_side(pad)) for pad in tight}
                    # before the whole way at a narrower width: the gate takes a neck, not a narrow run
                    # (less than the pad's edge too: neighbours at the clearance leave no room for all of it)
                    slim = {round(min(necks) * k, 2) for k in (0.8, 0.6)} if min(necks) > 0.3 else set()
                    widths[1:1] = [(x, True) for x in sorted({max(necks), min(necks), *slim}, reverse=True) if x < top]

                if whole:
                    widths = [(x, necked) for x, necked in widths if necked or x >= top - 1e-9]

                def neck_reach(w: float) -> float:
                    """How far a neck of this width may run: a joint of a known current, as far as it stays cool."""
                    if not joint or carried_by[piece] <= 0:
                        return pol.neck - 2 * m.res
                    a_mm = neck_rise_c(min(carried_by[piece], feeds[net].total), w, 1.0, feeds[net].copper, 1)
                    return max(pol.neck, min(3.0, math.sqrt(feeds[net].rise / 2 / a_mm))) - 2 * m.res

                def zone(reach: float) -> np.ndarray:
                    """The cells within reach of a pad too narrow for the joint's width."""
                    out = np.zeros(f.shape, bool)
                    k = int(reach / m.res)
                    for pad in tight:
                        i, j = m.ij(*pad.at)
                        i0, j0 = max(0, i - k), max(0, j - k)
                        ii, jj = np.ogrid[i0:min(m.ny, i + k + 1), j0:min(m.nx, j + k + 1)]
                        disk = (ii - i) ** 2 + (jj - j) ** 2 <= k * k
                        for L in range(f.shape[0]) if pad.layers is None else [m.li[x] for x in pad.layers if x in m.li]:
                            out[L, i0:i0 + disk.shape[0], j0:j0 + disk.shape[1]] |= disk
                    return out

                full = f if top == pol.width else _free_for(top, negotiate)
                if pol.neck and top > base.width:          # a pin narrower than the copper is come to by a neck, not run over
                    full = full & ~_over_pins(m, current, net, top)
                ends = goal, tree_nodes
                rounds_ = [(*step, ends) for step in widths]
                if any(width < top - 1e-6 for *_, width in wide_at):
                    # copper laid for less current is no place for this joint to end, while there is a way elsewhere
                    strong = first_goal.copy()
                    for cells_, _, width in wide_at:
                        if width >= top - 1e-6:
                            for c in cells_:
                                strong[c] = True
                    ends = strong, [*groups[0], *(n for _, nodes, width in wide_at if width >= top - 1e-6 for n in nodes)]
                    rounds_ = [(*step, ends) for step in widths] + rounds_
                for w, necked, (goal_, nodes_) in rounds_:
                    fw = full if w == top else _free_for(w, negotiate)
                    if necked:             # the net's own width everywhere but beside those pins
                        fw = full | (fw & zone(neck_reach(w)))
                    start_dir: dict[tuple[int, int, int], int] = {}
                    start, start_pads = _terminal_cells(m, current, g, pad_of, w, names, fw, start_dir)
                    if region is not None:
                        start = [c for c in start if region[c]]
                    if not start:
                        continue
                    gw = goal_
                    if w != pol.width:     # the tree's pads may only take the narrower trace too
                        more, more_pads = _terminal_cells(m, current, nodes_, pad_of, w, names, fw, goal_dir)
                        gw = goal_.copy()
                        for c in more:
                            gw[c] = True
                        tree_pads.update(more_pads)
                    if region is not None:
                        gw = gw & region
                    # two pads side by side share the entry point between them (two pins of one net in a row):
                    # they are joined straight across it, middle to middle
                    shared = next((c for c in start if c in start_pads and gw[c] and c in tree_pads
                                   and tree_pads[c] is not start_pads[c]), None)
                    if shared is not None and space.segment_ok(Shape((start_pads[shared].at, tree_pads[shared].at),
                                                                     w / 2), m.layers[shared[0]], net):
                        cells = [shared]
                        r = Route(net, w, [start_pads[shared].at, tree_pads[shared].at],
                                  [m.layers[shared[0]]], [], pol.via_pad, pol.via_drill)
                        parts = [r]
                        break
                    # a trace wider than some trace of the net laid so far may end only where it is clear itself
                    if w > min([r.width for r in done] + [sw for *_, sw in own_widths], default=math.inf) + 1e-6:
                        gw = gw & fw
                    clock = time.perf_counter()
                    if lean_to is not None:
                        cells, _fell_back = fine_route(
                            m, fw, vf, start, gw, pol, allowed, lean_to, budget * 5 if negotiate else budget,
                            penalty=penalty, vpenalty=vpenalty, start_dir=start_dir, goal_dir=goal_dir, search=search,
                            stats=stats, deadline=deadline)
                    else:
                        cells = _search(m, fw, vf, start, gw, pol, allowed, penalty, vpenalty,
                                        budget * 5 if negotiate else budget, start_dir, goal_dir, search, stats,
                                        deadline=deadline)
                    _stage(stats, "t-negotiate" if negotiate else "t-search", clock)
                    if cells is not None and w > base.width + 1e-6 and not all(
                            space.segment_ok(Shape((m.xy(*c[1:]), pads_[c].at), w / 2), m.layers[c[0]], net)
                            for c, pads_ in ((cells[0], start_pads), (cells[-1], tree_pads)) if c in pads_):
                        # wider than the least width, and its way into a pad comes too near the next pin (a neck as
                        # wide as the pad, in a row whose pads stand at the clearance): the next narrower width
                        cells = None
                        continue
                    if cells is None:
                        continue
                    pad_at = {**start_pads, **tree_pads}
                    if cells[0] in start_pads:     # an entry point two pads share: the route starts at its own
                        pad_at[cells[0]] = start_pads[cells[0]]
                    pts, lays, vias = _assemble(m, cells, pad_at)
                    raw = Route(net, w, pts, lays, vias, pol.via_pad, pol.via_drill)
                    r = _clean(space, raw, own_pads, own_segs)
                    if guard is None:      # a via by a guarded pair stays on the cell the guard let it have
                        r = _off_middle(space, _snap_vias(space, r, own_pads, pol, own_segs), own_pads)
                    if guide is not None:
                        # Cleanup can cut corners outside a corridor; snapping can move a via.
                        # Validate the normalized edit, then fall back to the original search.
                        for candidate in (r, raw):
                            geom = _edit(candidate, pol)
                            if guide.allows(geom["points"], geom["layers"], geom["vias"]):
                                r = candidate
                                break
                        else:
                            why, cells = "route_guides: no ordered path within corridors and via windows", None
                            continue
                    parts = [r]
                    if not necked:
                        break
                    # the cleanup may have cut a corner only the neck's width clears (a guide has made its choice already)
                    for candidate in (r, raw) if guide is None else (r,):
                        parts = _necked(candidate, tight, neck_reach(w), top)
                        if all(space.segment_ok(Shape((a, b), x.width / 2), layer, net) for x in parts
                               if x.width > w + 1e-9
                               for (a, b), layer in zip(zip(x.points, x.points[1:]), x.layers)):
                            r = candidate
                            break
                    else:
                        why, cells = "no room at the net's width past the neck at " + ", ".join(
                            f"{p.owner}.{p.number}" for p in tight[:3]), None
                        continue
                    break
                if cells is None:      # no way in, or none through: a failure, not a skip
                    ends_ = [pad_of[n] for n in g if n in pad_of]
                    stuck.append(why or ("no free entry at " if not start else "no way from ") + (", ".join(
                        f"{p.owner}.{p.number} ({p.at[0]:.2f}, {p.at[1]:.2f})" for p in ends_[:3]) or "a trace"))
                    if partial and not negotiate:
                        continue           # the other pieces still get their routes
                    return False, done
                done += parts
                made.extend((piece, x) for x in parts)
                # the piece is the tree's now: a later route may end on its pads and traces, not only on this route
                # (it ran on across the piece's pad to the route's centre line, copper beside copper)
                tree_nodes += g
                more, more_pads = _terminal_cells(m, current, g, pad_of, pol.width, names, f, goal_dir)
                for c in more:
                    goal[c] = True
                grown = list(more)
                tree_pads.update(more_pads)
                own_segs += [(a, b, layer) for (a, b), layer in zip(zip(r.points, r.points[1:]), r.layers)]
                laid += [(Shape((a, b), x.width / 2), layer) for x in parts
                         for (a, b), layer in zip(zip(x.points, x.points[1:]), x.layers)]
                laid += [(Shape((v,), pol.via_pad / 2), None) for v in r.vias]
                for v in r.vias:       # this net's vias laid so far: later routes end on their centres
                    space.add_via(v, pol.via_drill, net)
                    own_pads.append(Pad("via", "", net, None, Shape((v,), pol.via_pad / 2), v,
                                        hole=pol.via_drill, via=True))
                for x in parts:
                    m.add_route(net, x.points, x.layers, x.width, pol.via_pad, pol.via_drill, x.vias)  # its drills
                    for (a, b), layer in zip(zip(x.points, x.points[1:]), x.layers):
                        space.add(layer, Shape((a, b), x.width / 2), net, "trace")
                # the tree grows by the route as the cleanup laid it: its grid cells may lie 1 mm from that copper
                for (pa, pb), layer in zip(zip(r.points, r.points[1:]), r.layers):
                    steps = max(1, int(math.dist(pa, pb) / m.res))
                    for k in range(steps + 1):
                        i, j = m.ij(pa[0] + (pb[0] - pa[0]) * k / steps, pa[1] + (pb[1] - pa[1]) * k / steps)
                        if 0 <= i < m.ny and 0 <= j < m.nx:
                            goal[m.li[layer], i, j] = True
                for v in r.vias:
                    i, j = m.ij(*v)
                    if 0 <= i < m.ny and 0 <= j < m.nx:
                        goal[allowed, i, j] = True
                if joint and log is not None:
                    ends_ = [f"{p.owner}.{p.number}" for p in (pad_of[n] for n in g if n in pad_of) if not p.via]
                    log(f"{net} joint {', '.join(ends_[:4])}: {carried_by[piece]:.3g} A, {top:g} mm"
                        + (f", laid {w:g} mm" + (" at its neck" if necked else "") if w < top - 1e-9 else ""))
                if joint:              # a neck and the pins behind it carry no more than they were laid for
                    wide_at.append((grown, list(g), w))
                    for x in parts:
                        on = [(m.li[layer], *m.ij(pa[0] + (pb[0] - pa[0]) * t, pa[1] + (pb[1] - pa[1]) * t))
                              for (pa, pb), layer in zip(zip(x.points, x.points[1:]), x.layers)
                              for steps in (max(1, int(math.dist(pa, pb) / m.res)),) for t in np.linspace(0, 1, steps + 1)]
                        on += [(L, *m.ij(*v)) for v in x.vias for L in allowed]
                        wide_at.append(([c for c in on if 0 <= c[1] < m.ny and 0 <= c[2] < m.nx], [], x.width))
                for c in cells:
                    if occ is not None and occ[c]:     # a cell taken from another net: fought over
                        hist[c] += history
            return not stuck, done

        pads_of_net = [p for p in current.pads if p.net == net]
        probes = [p for p in pads_of_net if p.part and p.layers and len(p.layers) == 1 and (p.owner, p.number) in fine
                  and box[0] <= p.at[0] <= box[2] and box[1] <= p.at[1] <= box[3]]
        if probes:
            narrow = max(pol.min_width, min(pol.width, base.width))
            fw = free if narrow == pol.width else _free_for(narrow, False)
            for p in probes:
                issue = _escape_issue(m, p, narrow, fw, vfree, allowed, search.via_reach_mm)
                if issue:
                    log(f"{net} preflight {p.owner}.{p.number}: {issue} (advisory)")
            stats["pads-checked"] = len(probes)
        stuck: list[str] = []
        made: list[tuple[int, Route]] = []       # the joint each route of the attempt was laid for
        ok, new_routes = False, []
        if old is None and net in auto and pol.width > base.width and tries[net] < 2 and any(weights[r.net] < weights[net] for r in others):
            # what matters less makes room before a supply narrows (even.py does the same once all is laid)
            for across in (False, True):
                ok, new_routes = attempt(across, True)
                if ok and across and any(_crosses(r, r2, pol.via_pad / 2, m.space) for r2 in others if weights[r2.net] >= weights[net] or r2.net in priority for r in new_routes):
                    ok = False
                if ok:
                    break
                stuck.clear()
        if not ok:
            ok, new_routes = attempt(False)
        for _ in range(3 if joint and ok else 0):
            # the tree as laid is not the tree it was planned as: joints that carry more than they were laid for are
            # laid again as wide as that asks
            drawn = _drawn(current, net, feeds[net], made, pol)
            more = {k: amps for k, amps in drawn.items() if feeds[net].width(amps) > joint[k] + 1e-6}
            if not more:
                break
            for k, amps in more.items():
                carried_by[k], joint[k] = amps, min(pol.width, feeds[net].width(amps))
            again, wider = attempt(False)
            if not again:
                stuck.clear()
                break
            new_routes = wider
            stats["widened"] += len(more)
        if old is not None:
            was, now = (_drawing_cost(board, rs, true) if rs else math.inf for rs in (old, new_routes if ok else []))
            if now < was - 0.05:
                routed[net] = new_routes
                copper[net] = tuple((r.width, tuple(r.points), tuple(r.layers), tuple(r.vias), r.via_pad, r.via_drill) for r in new_routes)
            if log is not None:
                log(f"{it:4d} {net:16s} polish {was:.1f} -> {now:.1f}{'' if now < was - 0.05 else ', left as it was'}, queue {len(queue)}")
            continue
        kept = new_routes if partial else []       # laid round every other route: they cross nothing
        if not ok and any(net in priority or r.net not in priority for r in others):
            stats["negotiated"] += 1
            stuck.clear()
            ok, new_routes = attempt(True)
        if ok and any(_crosses(r, fixed, pol.via_pad / 2, m.space)
                      for n, _ in reserved for fixed in routed[n] for r in new_routes):
            stuck.append("would cross a priority net")
            ok = False
        tries[net] += 1
        routed[net] = new_routes if ok else kept
        gone.discard(net)
        detail = ", ".join(f"{k}={v:.3f}" if isinstance(v, float) else f"{k}={v}" for k, v in stats.items())
        if not ok:
            copper.pop(net, None)
            failed[state_key] += 1
            if trial(net) is not None:
                queue.append(net)
                reason = "retry"
            else:
                gone.add(net)
                reason = "max_tries" if tries[net] >= max_tries else "defer unchanged"
            if log is not None:
                log(f"{it:4d} {net:16s} FAIL: {'; '.join(dict.fromkeys(stuck))}, width={pol.width:g}, {reason}, {detail}"
                    + (f", {len(kept)} route(s) kept" if kept else "") + f", queue {len(queue)}")
            continue
        copper[net] = tuple((r.width, tuple(r.points), tuple(r.layers), tuple(r.vias), r.via_pad, r.via_drill)
                            for r in new_routes)
        took: list[str] = []
        # the routes this one crosses go back in the queue
        for n2 in list(routed):
            if n2 == net:
                continue
            hit = next((k for k, r2 in enumerate(routed[n2])
                        if any(_crosses(r, r2, pol.via_pad / 2, m.space) for r in new_routes)), None)
            if hit is not None:
                # the whole net goes back: taking up only the route crossed, or pricing a net by how often it was
                # taken up, both left this board's corner further from done (queue 12 and 22 against 2)
                routed[n2] = []
                copper.pop(n2, None)
                took.append(n2)
                if tries[n2] < max_tries and n2 not in queue:
                    queue.append(n2)
                elif n2 not in queue:
                    gone.add(n2)
        if log is not None:
            log(f"{it:4d} {net:16s} ok {len(new_routes)} route(s)" + (f", across {', '.join(took)}" if took else "")
                + (f", {detail}" if detail else "") + f", queue {len(queue)}")
    left = sorted(set(_in_pieces(board, routed, [*nets, *planed], box, base, policies, spec, blank) if settled is None
                      else settled))
    if undone() > best[0]:
        # the run ended with more undone than at its best state: that one is kept, if it is the better one with its
        # pours poured too (a state counts a net done that its pours, cut since, leave in pieces)
        was = defaultdict(list, best[2])
        was_left = sorted(set(_in_pieces(board, was, [*nets, *planed], box, base, policies, spec, blank)))
        if sum(weight[n] for n in was_left) < sum(weight[n] for n in left):
            if log is not None:
                log(f"ended with {undone()} connection(s) undone: the state of round {best[1]} is kept")
            routed, left = was, was_left
    routes = [r for rs in routed.values() for r in rs]
    if trunks:
        routes = [t for t in (_trim(t, routes) for t in trunks) if t is not None] + routes
        rest = None if deadline is None else deadline - time.monotonic()
        # the trunks may be in the way: without them, and the better of the two (in the time left)
        if left and search.escalate and (rest is None or rest > 0):
            again = route(plain, nets, box, rules=rules, policy=policy, policies=None if auto else policies,
                          rounds=rounds, present=present, history=history, budget=budget, log=log,
                          max_tries=max_tries, patience=patience, short_first=short_first, pairs=False,
                          search=search if rest is None else dataclasses.replace(search, seconds=rest))
            if sum(weight[n] for n in again[1]) < sum(weight[n] for n in left):
                return again
    routes = taps + routes
    if frozen:
        _check_repaired_pairs(plain, routes, frozen, rules, base)
    return routes, left


def fanout(board: Board, box: tuple[float, float, float, float], nets: list[str], *, rules: Path | None = None,
           policy: Policy | None = None, policies: dict[str, Policy] | None = None,
           guard: PairGuard | None = None, reach: float = 2.0) -> list[Route]:
    """Ground and supply pads into their planes before any signal is routed: for every SMD pad of these nets in the
    window with no trace on it yet, a straight stub into a pad of its net on its layer that holds vias (a thermal
    pad), or else a via on a line the pad is entered by, or a short 45 degree leg off it, inside the net's poured
    copper on an inner layer (another outer layer when it has none), and the stub to it. The via keeps the fab's
    gaps on every layer, the solder mask web to every pad and the guard round differential pairs; the stub keeps the
    gaps on its layer. The pad with the fewest places left takes its best one first, and a pad with a choice keeps
    KEEP_OFF from the entries of the pads that have no place at all (the router needs the room there). Pads with no
    place are left to the router."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    space = FabSpace(board, spec if isinstance(spec, dict) else {})
    filled = refill(board)
    pours: dict[str, list] = defaultdict(list)
    for pour in filled.pours:
        if pour.net in nets and pour.fill is not None and pour.poured:
            pours[pour.net].append(pour)
    lands = [p for p in board.pads if not p.via]
    drilled = [p for p in board.pads if p.via and p.drilled]
    guarded = pair_copper(board) if guard is not None else []
    relaxed = lambda pts: guard is not None and any(  # noqa: E731
        all(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in pts) for b in guard.relax)
    guarded = [g for g in guarded if not relaxed(g[0].points)]
    web = space.via_pad
    inside = lambda q: box[0] <= q[0] <= box[2] and box[1] <= q[1] <= box[3]  # noqa: E731
    stack = list(board.layers)
    inner = set(stack[1:-1])
    # every pad gets its own way into a plane: the pour of its own layer that reaches it now is cut by the
    # signals routed after (a run left ground in 35 pieces); an inner plane first, the far outer layer else
    Place = tuple[tuple[int, float], list[Point], Shape | None, list[Shape]]   # rank, points, via, stub
    places: dict[int, list[Place]] = {}
    none: list[Pad] = []
    for k, pad in enumerate(board.pads):
        if pad.via or pad.net not in nets or pad.layers is None or not inside(pad.at) or not pours[pad.net]:
            continue
        layer = next(iter(pad.layers))
        if layer in board.plane_layers:
            continue
        if any(s.net == pad.net and s.layer == layer and distance(Shape((s.a, s.b)), pad.shape) <= 0.0
               for s in board.segments):
            continue                   # it has a trace: its way out is laid already
        planes = [po for po in pours[pad.net] if po.layer != layer and po.layer in inner] or \
            [po for po in pours[pad.net] if po.layer != layer]
        pol = (policies or {}).get(pad.net, policy or Policy())
        w, r = pol.width, pol.via_pad / 2
        near_lands = [q for q in lands if q is not pad and abs(q.at[0] - pad.at[0]) < reach + 6
                      and abs(q.at[1] - pad.at[1]) < reach + 6]
        found: list[Place] = []

        def via_ok(v: Point) -> bool:
            if not any(po.fill.island_at(v) is not None for po in planes):
                return False
            via = Shape((v,), r)
            if any(distance(via, q.shape) < web for q in near_lands if q.shape.box[0] - 1 < v[0] < q.shape.box[2] + 1
                   and q.shape.box[1] - 1 < v[1] < q.shape.box[3] + 1):
                return False           # the solder mask web to every pad (PCB-VIAINPAD), a thermal pad's too
            if any(pad.net not in own and distance(via, c) < guard.via for c, _l, own in guarded  # type: ignore[union-attr]
                   if c.box[0] - 1 < v[0] < c.box[2] + 1 and c.box[1] - 1 < v[1] < c.box[3] + 1):
                return False
            if not all(space.segment_ok(via, L, pad.net) for L in board.layers):
                return False
            return not any(math.dist(h[0], v) - h[1] - pol.via_drill / 2 < 0.2 for h in space.holes
                           if abs(h[0][0] - v[0]) < 1 and abs(h[0][1] - v[1]) < 1)   # hole to hole, its own net's too

        for e, _d in entries(pad, w):
            ux, uy = e[0] - pad.at[0], e[1] - pad.at[1]
            n = math.hypot(ux, uy)
            ux, uy = ux / n, uy / n
            t = n
            joined = False
            while t <= n + reach:
                a = (round(pad.at[0] + ux * t, 4), round(pad.at[1] + uy * t, 4))
                t += 0.05
                if not space.segment_ok(Shape((pad.at, a), w / 2), layer, pad.net):
                    break              # the stub is blocked here: farther along this line it stays blocked
                # straight into a pad of the net that its own vias take to the plane
                home = next((q for q in near_lands if q.net == pad.net and q.on(layer) and q.owner == pad.owner
                             and distance(Shape((a,)), q.shape) <= 0.0
                             and distance(Shape(((a[0] - ux * 0.1, a[1] - uy * 0.1),)), q.shape) <= 0.0
                             and all(distance(Shape((a,), w / 2), c.shape) > 0.0 for c in drilled
                                     if abs(c.at[0] - a[0]) < 1 and abs(c.at[1] - a[1]) < 1)
                             and any(v.net == q.net and distance(Shape((v.at,)), q.shape) <= 0.0 for v in drilled)), None)
                if home is not None and not joined:
                    found.append(((-1, t), [pad.at, a], None, [Shape((pad.at, a), w / 2)]))
                    joined = True
                if t - 0.05 < n + r + web:
                    continue
                for lat in (0.0, 0.1, -0.1, 0.2, -0.2, 0.3, -0.3):
                    v = a if not lat else (round(a[0] + ux * abs(lat) - uy * lat, 4), round(a[1] + uy * abs(lat) + ux * lat, 4))
                    if not via_ok(v):
                        continue
                    stub = [Shape((pad.at, a), w / 2)] + ([Shape((a, v), w / 2)] if lat else [])
                    if lat and not space.segment_ok(stub[1], layer, pad.net):
                        continue
                    found.append(((1 if lat else 0, t + abs(lat)), [pad.at, a] + ([v] if lat else []), Shape((v,), r), stub))
        if found:
            places[k] = sorted(found, key=lambda f: f[0])
        else:
            none.append(pad)
    # a pad with no place is the router's: the others keep off its entries when they can
    keep_off = [e for p in none for e, _d in entries(p, (policies or {}).get(p.net, policy or Policy()).width)]
    for k in list(places):
        places[k] = [f for f in places[k] if f[2] is None or all(math.dist(f[1][-1], e) >= KEEP_OFF for e in keep_off)]
        if not places[k]:              # its only places are another pad's only room: the router settles the two
            del places[k]
    far = {k: max(math.dist(board.pads[k].at, p) for c in cs for p in c[1]) + 1.0 for k, cs in places.items()}   # past all copper of its places
    routes: list[Route] = []
    while places:
        k = min(places, key=lambda q: len(places[q]))
        pad = board.pads[k]
        _rank, pts, via, stub = places.pop(k)[0]
        layer = next(iter(pad.layers))  # type: ignore[arg-type]
        pol = (policies or {}).get(pad.net, policy or Policy())
        routes.append(Route(pad.net, pol.width, pts, [layer] * (len(pts) - 1),  # type: ignore[arg-type]
                            vias=[pts[-1]] if via is not None else []))
        for k2 in list(places):        # the places this tap takes from the pads still waiting
            p2 = board.pads[k2]
            if math.dist(p2.at, pad.at) > far[k] + far[k2]:
                continue
            l2 = next(iter(p2.layers))  # type: ignore[arg-type]
            gap = space.space if p2.net != pad.net else 0.0

            def fits(c: Place) -> bool:
                if via is not None and c[2] is not None and \
                        math.dist(c[1][-1], pts[-1]) < via.radius + c[2].radius + space.space:
                    return False       # the drills' gap too
                if via is not None and any(distance(sh, via) < gap for sh in c[3]):
                    return False
                if c[2] is not None and any(distance(c[2], sh) < gap for sh in stub):
                    return False
                return l2 != layer or all(distance(x, y) >= gap for x in c[3] for y in stub)
            places[k2] = [c for c in places[k2] if fits(c)]
            if not places[k2]:
                del places[k2]
    return routes


def escapes(board: Board, ref: str, *, rules: Path | None = None, policy: Policy | None = None,
            guard: PairGuard | None = None, near: float = 1.5, far: float = 2.0, open_mm2: float = 10.0) -> bool:
    """Whether the part where it stands leaves a way out for each of its pads and of the pads of other parts within
    `near` of it that have no trace yet: from a pad's entry over free cells of its layer to a place a via fits, to
    other copper of its net, or into `open_mm2` of free board (a long dead end between two traces is no way out;
    the window searched reaches `near` + `far` round the part). A placement asks this before it takes a place: a pad shut in between copper that never
    moves (differential pairs, kept copper) cannot be routed."""
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    spec = spec if isinstance(spec, dict) else {}
    pol = policy or Policy()
    mine = [p for p in board.pads if p.owner == ref and not p.via]
    if not mine:
        return True
    x0, y0 = min(p.shape.box[0] for p in mine), min(p.shape.box[1] for p in mine)
    x1, y1 = max(p.shape.box[2] for p in mine), max(p.shape.box[3] for p in mine)
    count = Counter(p.net for p in board.pads if p.net and not p.via)
    todo = [p for p in board.pads if not p.via and p.net and count[p.net] > 1 and p.layers is not None
            and (p.owner == ref or (x0 - near <= p.at[0] <= x1 + near and y0 - near <= p.at[1] <= y1 + near))
            and not any(s.net == p.net and s.layer in p.layers and distance(Shape((s.a, s.b)), p.shape) <= 0.0
                        for s in board.segments)]
    if not todo:
        return True
    box = (x0 - near - far - 0.5, y0 - near - far - 0.5, x1 + near + far + 0.5, y1 + near + far + 0.5)
    m = Map(board, box, spec)
    if guard is not None:
        m.guard(board, PairGuard(guard.edge + pol.width / 2, guard.under + pol.width / 2,
                                 guard.via + pol.via_pad / 2, guard.relax), m.space)
    pour_nets = {po.net for po in board.pours if po.poured}
    for p in todo:
        if p.net in pour_nets:
            continue                   # a plane's pad: the fan-out's
        fd = m.foreign(p.net)
        free = fd >= pol.width / 2 + m.space + MARGIN
        vfree = np.all(fd >= pol.via_pad / 2 + m.space + MARGIN, axis=0) \
            & (m.holes >= pol.via_drill / 2 + m.hole_hole + MARGIN) & (m.pads >= pol.via_pad / 2 + m.via_pad_gap + MARGIN)
        if guard is not None:
            free &= ~m.blocked
            vfree &= ~m.vblock_for(p.net)
        L = m.li[next(iter(p.layers))]
        seen = np.zeros((m.ny, m.nx), bool)
        own = m._dist(p.shape, 0, m.ny - 1, 0, m.nx - 1) <= pol.width     # the pad itself is no way out
        todo_cells = deque()
        for e, _d in entries(p, pol.width):
            i, j = m.ij(*e)
            if 0 <= i < m.ny and 0 <= j < m.nx and free[L, i, j] and not seen[i, j]:
                seen[i, j] = True
                todo_cells.append((i, j))
        out = False
        room = int(open_mm2 / (m.res * m.res))
        while todo_cells and not out:
            i, j = todo_cells.popleft()
            room -= 1
            if vfree[i, j] or room <= 0 or (
                    not own[i, j] and m.n1[L, i, j] == m.ids.get(p.net, -9) and m.d1[L, i, j] <= pol.width / 2):
                out = True
                break
            for dj, di in DIRS:
                ii, jj = i + di, j + dj
                if 0 <= ii < m.ny and 0 <= jj < m.nx and free[L, ii, jj] and not seen[ii, jj]:
                    seen[ii, jj] = True
                    todo_cells.append((ii, jj))
        if not out:
            return False
    return True


def rip(board: Board, box: tuple[float, float, float, float], *, frozen: Board | None = None,
        keep: set[str] = frozenset(), escapes: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Remove edits for the routing wholly inside the box: every run but those of differential pairs, of the nets
    kept and of the frozen board, and the vias only those runs reached. `escapes`: parts whose runs out of their
    pads stay (a fine-pitch connector's way out between its pairs, solved once)."""
    from .board_gates import _pair_nets
    from .cleanup import _segment_keys, runs
    inside = lambda p: box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]  # noqa: E731
    frozen_segs = _segment_keys(frozen) if frozen is not None else set()
    frozen_vias = {(round(p.at[0], 3), round(p.at[1], 3)) for p in frozen.pads if p.via} if frozen else set()
    skip = _pair_nets(board) | set(keep)
    found, _stop = runs(board)
    held = [p for p in board.pads if p.owner in escapes and not p.via]
    edits, gone = [], set()
    for r in found:
        if r.net in skip or not all(inside(p) for p in r.points):
            continue
        if held and any(p.net == r.net and distance(Shape((e,)), p.shape) <= 1e-3
                        for p in held for e in (r.points[0], r.points[-1])):
            continue
        keys = [(r.layer, *sorted((_key(a), _key(b)))) for a, b in zip(r.points, r.points[1:])]
        if any(k in frozen_segs for k in keys):
            continue
        gone |= set(keys)
        edits.append({"op": "remove", "net": r.net, "layer": board.layer_name(r.layer),
                      "points": [list(p) for p in r.points]})
    # a zero-length segment (a layer change some CADs draw as one) holds no via: it goes with the via
    left = [s for s in board.segments if (s.layer, *sorted((_key(s.a), _key(s.b)))) not in gone
            and math.dist(s.a, s.b) > 1e-6]
    vias: dict[str, list] = defaultdict(list)
    own_pads: dict[str, list[Pad]] = defaultdict(list)
    for q in board.pads:
        if not q.via and q.net and inside(q.at):
            own_pads[q.net].append(q)
    for p in board.pads:
        if not (p.via and p.net and p.net not in skip and inside(p.at)) \
                or (round(p.at[0], 3), round(p.at[1], 3)) in frozen_vias:
            continue
        if p.trace is None and any(distance(Shape((p.at,)), q.shape) <= 0.0 for q in own_pads.get(p.net, ())):
            continue                   # a via of no trace in a pad of its net: a thermal pad's, the part's land pattern
        if not any(s.net == p.net and distance(Shape((s.a, s.b)), p.shape) <= 0.0 for s in left):
            vias[p.net].append(list(p.at))
            for s in board.segments:
                if s.net == p.net and math.dist(s.a, s.b) <= 1e-6 and math.dist(s.a, p.at) < 1e-3:
                    edits.append({"op": "remove", "net": s.net, "layer": board.layer_name(s.layer),
                                  "points": [list(s.a), list(s.b)]})
    # a few vias an edit: a CAD may cap how much one write changes (DipTrace MCP: 500 objects; 60 vias were 555)
    edits += [{"op": "remove", "net": net, "vias": spots[k:k + 8]} for net, spots in vias.items()
              for k in range(0, len(spots), 8)]
    return edits


def _under_thermal_pads(board: Board, data: dict[str, Any]) -> Board:
    """The board with no way for a trace under a thermal pad: on every other layer that copper is the pad's net's (PCB-THERMAL)."""
    from .board_gates import _thermal_pads
    under = [(frozenset(set(board.layers) - set(p.layers or board.layers)), p.shape) for _name, p in _thermal_pads(board, data)]
    under = [k for k in under if k[0] and k not in board.keepouts]
    return dataclasses.replace(board, keepouts=[*board.keepouts, *under]) if under else board


def _in_pieces(board: Board, routed: dict[str, list[Route]], nets: list[str], box: tuple[float, float, float, float],
               base: Policy, policies: dict[str, Policy] | None, spec: dict[str, Any],
               grid: Map | None = None) -> list[str]:
    """Nets that are still in pieces inside the window with every route of the run laid and the pours poured.
    `grid`: any map of this box and board stack (only its cells are used), not to rasterise one again."""
    pols = policies or {}
    current = apply(board, [_edit(r, pols.get(r.net, base)) for rs in routed.values() for r in rs])
    m = grid or Map(current, box, spec)
    pieces = _pieces(Layout(refill(current, set(nets))), True)
    found = []
    for net in nets:
        nodes_of: dict[int, list[int]] = defaultdict(list)
        pad_of = {}
        for node, p in enumerate(current.pads):
            if p.net == net and (p.drilled or not p.via):
                nodes_of[pieces[node]].append(node)
                pad_of[node] = p
        for k, s in enumerate(current.segments):
            if s.net == net:
                nodes_of[pieces[len(current.pads) + k]].append(len(current.pads) + k)
        # at the narrowest width the net may take: a pad too narrow for a supply net's width is still its pad
        width = min(pols.get(net, base).width, base.width)
        inside = [g for g in nodes_of.values() if _terminal_cells(m, current, g, pad_of, width, m.layers)[0]]
        if len(inside) > 1:
            found.append(net)
    return found


BEND_PRICES = (1.0, 4.0, 0.3, 10.0)  # what a bend costs in the first, second, ... pass that lays the nets again, against the policy's price
FLAW_MM = 3.0                      # what a flaw the drawing gates find is worth: a detour of this length, no more


def _drawing_cost(board: Board, routes: list[Route], pol: Policy) -> float:
    """What a net's traces cost in mm: their length (more where they are narrower than the net's width), the vias and bends as
    the search prices them, and what the drawing gates find on the net alone."""
    cost = 0.0
    for r in routes:
        cost += pol.via_cost * len(r.vias)
        ways = [direction(a, b) for a, b in zip(r.points, r.points[1:])]
        cost += sum(math.dist(a, b) for a, b in zip(r.points, r.points[1:])) * (1.0 + max(0.0, pol.width - r.width) / pol.width)
        cost += sum(pol.turn_cost * turn(a, b) for k, (a, b) in enumerate(zip(ways, ways[1:])) if r.layers[k] == r.layers[k + 1])
    return cost + FLAW_MM * _flaws(board, routes, pol)


def _flaws(board: Board, routes: list[Route], pol: Policy) -> int:
    """How much the drawing gates find on the net alone: corners, jogs, pad entries, via joints, ends."""
    return len(_found(board, routes, pol))


def _found(board: Board, routes: list[Route], pol: Policy) -> list[Any]:
    from . import board_gates as gates
    net = routes[0].net
    alone = dataclasses.replace(board, pads=[p for p in board.pads if p.net == net], segments=[s for s in board.segments if s.net == net],
                                turns=[t for t in board.turns if t.net == net], pours=[p for p in board.pours if p.net == net])
    layout = gates.Layout(apply(alone, [_edit(r, pol) for r in routes]))
    return [f for g in (gates.angles, gates.jogs, gates.pad_entry, gates.via_joint, gates.appendix) for f in g(layout).findings]


def _crosses(a: Route, b: Route, via_r: float, space: float) -> bool:
    """Copper of the two routes closer than the gap: their segments on a layer, and their vias on every layer."""
    def copper(r: Route) -> list[tuple[Shape, int | None]]:
        return [(Shape((p, q), r.width / 2), layer) for (p, q), layer in zip(zip(r.points, r.points[1:]), r.layers)] \
            + [(Shape((v,), r.via_pad / 2 if r.via_pad else via_r), None) for v in r.vias]
    theirs = copper(b)
    for sa, la in copper(a):
        for sb, lb in theirs:
            if (la is None or lb is None or la == lb) and distance(sa, sb) < space:
                return True
    return False


def _as_route(edit: dict[str, Any], board: Board) -> Route:
    """The edit of a chain to a capacitor as a route again."""
    number = {board.layer_name(k): k for k in board.layers}
    return Route(edit["net"], edit["width"], [tuple(p) for p in edit["points"]], [number.get(x, x) for x in edit["layers"]],
                 [tuple(v) for v in edit["vias"]], edit["via"]["pad"], edit["via"]["drill"], chain=True)


def finish(board: Board, routes: list[Route], box: tuple[float, float, float, float], spec: dict[str, Any], policy: Policy, rules: Path | None = None, log: Any = None) -> list[Route]:
    """All the copper laid on `board` (the chains to the capacitors too, marked as such) seen once more as a whole: what has no job goes, each trace is drawn again
    among the others as they stand now, its runs are slid to where the drawing gates find less, the lines of a pair are made as long as each other,
    a plane's vias stand where the pour closes round them, a supply is as wide as its current asks and in one width from pad to pad."""
    from .even import even
    from .fatten import fatten
    from .nudge import nudge
    from .pair_match import match, together
    from .plan import settle
    from .seat import seat
    from .spare import drop, tuck
    routes = drop(board, together(board, routes, box, spec, policy, rules), policy)
    routes = drop(board, even(board, routes, box, spec, policy, rules, log), policy)
    routes = nudge(board, drop(board, settle(board, routes, box, spec, policy), policy), box, spec, policy)
    routes = tuck(board, seat(board, match(board, drop(board, routes, policy), spec, policy=policy), box, spec, policy))
    return drop(board, even(board, fatten(board, routes, box, spec, policy, rules), box, spec, policy, rules, log), policy)


def _edit(r: Route, pol: Policy, board: Board | None = None) -> dict[str, Any]:
    """The route as an edit; layers by name when the board is given (for a CAD), by number for the model."""
    # no segment a CAD rounds to nothing (its files keep 0.1 um): such a point joins the one before it, keeping the
    # later place (a pad's centre); the vias are listed, so a repeated point at a layer change goes too
    pts, lays = [r.points[0]], []
    for p, layer in zip(r.points[1:], r.layers):
        if math.dist(p, pts[-1]) < 1e-3:
            pts[-1] = p
            continue
        pts.append(p)
        lays.append(layer)
    layers = [board.layer_name(x) for x in lays] if board is not None else lays
    return {"op": "add", "net": r.net, "width": r.width,
            "via": {"pad": r.via_pad or pol.via_pad, "drill": r.via_drill or pol.via_drill},
            "points": [list(p) for p in pts], "layers": layers, "vias": [list(p) for p in r.vias]}


def _straight(path: list[Point]) -> list[Point] | None:
    """The path without repeated or in-line points; None when it turns back or more than 45 degrees anywhere."""
    pts: list[Point] = []
    for p in path:
        if pts and math.dist(p, pts[-1]) < 1e-3:
            continue
        if len(pts) >= 2:
            ux, uy = pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]
            vx, vy = p[0] - pts[-1][0], p[1] - pts[-1][1]
            cos = (ux * vx + uy * vy) / math.hypot(ux, uy) / math.hypot(vx, vy)
            if cos > 1 - 1e-9:
                pts[-1] = p
                continue
            if cos < math.cos(math.radians(45)) - 1e-6:
                return None
        pts.append(p)
    return pts


OUT_MM = 1.3         # how far the way out of a fine-pitch pin is kept open beside a chain
BESIDE_PIN_MM = 0.35  # between the edges of two pins that stand beside each other at a fine pitch


def _ways_out(board: Board, pins: list[Pad], layer: int, width: float) -> list[Segment]:
    """The start of the way out of each fine-pitch pin of another net beside these pins, straight away from the part: a chain
    as wide as its current asks right at the pins shuts such a neighbour in."""
    out = []
    of = {p.owner: [q for q in board.pads if q.owner == p.owner and not q.via] for p in pins}
    middle = {k: (sum(q.at[0] for q in v) / len(v), sum(q.at[1] for q in v) / len(v)) for k, v in of.items()}
    chained = {id(p) for p in pins}
    for p in pins:
        for q in of[p.owner]:
            if id(q) in chained or not q.net or q.net == p.net or q.layers is None or layer not in q.layers or distance(p.shape, q.shape) > BESIDE_PIN_MM:
                continue
            chained.add(id(q))
            x0, y0, x1, y1 = q.shape.box
            tall = y1 - y0 > x1 - x0
            way = math.copysign(1.0, q.at[1] - middle[p.owner][1] if tall else q.at[0] - middle[p.owner][0])
            far = (y1 - y0 if tall else x1 - x0) / 2 + OUT_MM
            end = (q.at[0], q.at[1] + way * far) if tall else (q.at[0] + way * far, q.at[1])
            out.append(Segment(q.net, layer, width, q.at, end, -1))
    return out


def _decoupling_chains(board: Board, nets: list[str], rules: Path | None, policy: Policy,
                       spec: dict[str, Any], feeds: dict[str, Branches] | None = None
                       ) -> tuple[list[dict[str, Any]], Board, dict[str, Branches]]:
    """Supply capacitors on the supply trace (PCB-DECOUPLING): per part and supply net, the capacitors whose supply pad
    stands within DECOUPLING_MM of a pin of the part, still bare of copper with the part's pins of the net, are chained
    farthest -> ... -> nearest -> the nearest pin, the part's other pins of the net to that pin, square into the pads,
    each link the shortest 0/45 way that keeps the fab's limits. Returns those edits, laid after the rest, and the board
    to route the rest on: the chain's pads but the farthest capacitor's under a net of their own, and the chain's
    links a keep-out the fab's gap wide (all but the farthest capacitor's own pad), so the rest of the supply comes to
    the farthest capacitor and to nothing else of the chain. A part whose chain cannot be laid so is left to the
    router as it is. `feeds` (`branches`): a chain is as wide as its pins' currents ask, and what they draw is drawn
    at the farthest capacitor in the ones returned."""
    from .board_gates import BULK_DECOUPLING_MM, CHAIN_DECOUPLING_MM, SUPPLY_NET, is_ground
    from .plan import _foot
    feeds = dict(feeds or {})
    named = list((_rules_data(rules).get("nets") or {}).keys())
    supply = lambda n: bool(SUPPLY_NET.match(n)) or any(fnmatch.fnmatchcase(n, x) for x in named)  # noqa: E731
    parts: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.owner and not p.via:
            parts[p.owner].append(p)
    bare = lambda p: not any(distance(p.shape, s.shape) <= 0.0 for s in board.segments if s.net == p.net)  # noqa: E731
    groups: dict[tuple[str, str], list[Pad]] = defaultdict(list)
    for ref, pads in parts.items():
        hot = [p for p in pads if p.net and not is_ground(p.net)]
        if not (re.fullmatch(r"C\d+", ref) and len(pads) == 2 and len(hot) == 1 and hot[0].net in nets
                and supply(hot[0].net) and any(is_ground(p.net) for p in pads)):
            continue
        pins = [q for owner, qs in parts.items() if owner != ref and (len(qs) >= 3 or re.fullmatch(r"L\d+", owner))
                for q in qs if q.net == hot[0].net]
        if pins:
            gap, pin = min(((distance(hot[0].shape, q.shape), q) for q in pins), key=lambda found: found[0])
            if gap <= (BULK_DECOUPLING_MM if hot[0].through else CHAIN_DECOUPLING_MM):
                groups[(pin.owner, hot[0].net)].append(hot[0])
    space = FabSpace(board, spec)
    edits: list[dict[str, Any]] = []
    masked: dict[int, str] = {}          # id of a pad -> its net of its own while the rest is routed
    keep: list[tuple[frozenset[int] | None, Shape]] = []
    renamed: dict[int, str] = {}          # id of a segment or via pad already laid -> the chain's net of its own
    for (owner, net), caps in sorted(groups.items()):
        pins = _row_of([q for q in parts[owner] if q.net == net], caps)
        if not all(bare(p) for p in [*pins, *caps]):
            # laid before (a pre-route): when the copper from the pins, short of the farthest capacitor's pad, reaches
            # no other part, the rest of the supply may come to that capacitor only
            caps = sorted(caps, key=lambda c: -min(distance(c.shape, q.shape) for q in pins))
            island = _island(board, net, pins, caps[0])
            if island is not None:
                own = f"{net}@{owner}"
                renamed.update({id(item): own for item in island})
            continue
        layers = set.intersection(*(set(p.layers) if p.layers is not None else set(board.layers) for p in [*pins, *caps]))
        if not layers:
            continue
        layer = min(layers)
        caps = _in_line(caps, pins)
        nearest = min(pins, key=lambda q: (round(distance(q.shape, caps[-1].shape), 3), math.dist(q.at, caps[-1].at)))
        wanted = list(zip([*caps], [*caps[1:], nearest])) + [(q, None) for q in pins if q is not nearest]
        held = supply_policies(board, [net], rules, policy).get(net, policy)
        want, gives = held.width, False
        if net in feeds:
            drawn = sum(feeds[net].loads.get(f"{q.owner}.{q.number}", 0.0) for q in pins)
            gives = any(f"{q.owner}.{q.number}" in feeds[net].sources for q in pins)    # the net's source: all of it
            if gives:
                drawn = feeds[net].total
            want = min(want, max(feeds[net].width(drawn) if drawn > 0 else 0.0, DEFAULT_SUPPLY_WIDTH_MM, policy.width))
        laid: list[tuple[float, list[Point], Point]] = []
        beside = _ways_out(board, pins, layer, policy.width)
        for way_out in beside:
            space.add(layer, way_out.shape, way_out.net, "trace")
        held_open = [len(space.items[layer]) - 1 - k for k in range(len(beside))]
        fits = lambda a, b, w: space.segment_ok(Shape((a, b), w / 2), layer, net)  # noqa: E731
        fingers: list[tuple[float, list[Point], Point]] = []
        bar = next((b for b in _bars(pins, want) if fits(*b)), None)
        if min(_narrow(q) for q in pins) < FINE_PIN_MM:
            for comb in _combs(pins, want, caps[-1].at):
                if fits(*comb) and all(fits(q.at, _foot(q.at, *comb[:2]), _narrow(q)) for q in pins):
                    bar, fingers = comb, [(_narrow(q), [q.at, _foot(q.at, *comb[:2])], q.at) for q in pins]
                    break
        if bar is not None:
            wanted = wanted[:len(caps)]
            middle = (round((bar[0][0] + bar[1][0]) / 2, 4), round((bar[0][1] + bar[1][1]) / 2, 4))       # over two fine pins the only place for a wide link
        for a, b in wanted:
            best = None
            # a source's link is held to its width: no neck, but as wide as the pads over the short way between two that stand side by side
            least = held.min_width if not gives else min(want, _narrow(a), _narrow(b)) if b is not None and distance(a.shape, b.shape) <= SHORT_NECK_MM else want
            foot = _onto(bar, a, b) if bar is not None and b is nearest and not fingers else None       # straight onto the bar, through the pin's own edge
            if foot is not None and gives:
                least = min(least, foot[1])
            for width in sorted({want, 0.5, 0.4, 0.3, policy.width, *([least] if gives else [])}, reverse=True):
                if width > want + 1e-9 or width < least - 1e-9:
                    continue
                for e1, _d in entries(a, width):
                    if b is nearest and fingers:
                        ways = [[a.at, *way] for to in {_foot(a.at, *bar[:2]), bar[0], bar[1], middle} for way in links(e1, to)]
                        ways += [way for way in links(a.at, middle) if len(way) > 2]          # aside within the capacitor's own pad
                    elif b is not None:
                        ways = [[a.at, *way, b.at] for e2, _d2 in entries(b, width) for way in links(e1, e2)]
                        if foot is not None and width <= foot[1] + 1e-9:
                            ways.append([a.at, foot[0]])
                    else:
                        # another pin of the part: a T at 45 degrees or square onto the link past the nearest capacitor
                        ways = []
                        last = laid[len(caps) - 1][1]
                        for p0, p1 in zip(last, last[1:]):
                            for dx, dy in DIRS:
                                n = math.hypot(dx, dy)
                                ux, uy = dx / n, dy / n
                                sx, sy = p1[0] - p0[0], p1[1] - p0[1]
                                den = ux * sy - uy * sx
                                if abs(den) < 1e-9:
                                    continue
                                t = ((p0[0] - e1[0]) * sy - (p0[1] - e1[1]) * sx) / den
                                v = ((p0[0] - e1[0]) * uy - (p0[1] - e1[1]) * ux) / den
                                if t > 1e-6 and 0.0 <= v <= 1.0:
                                    ways.append([a.at, e1, (round(e1[0] + t * ux, 4), round(e1[1] + t * uy, 4))])
                    for way in ways:
                        path = _straight(way)
                        if path is None or any(not space.segment_ok(Shape((p, q), width / 2), layer, net)
                                               for p, q in zip(path, path[1:])):
                            continue
                        cost = sum(math.dist(p, q) for p, q in zip(path, path[1:])) + 0.4 * (len(path) - 2)
                        if best is None or cost < best[0]:
                            best = (cost, width, path, e1)
                if best is not None:
                    break
            if best is None:
                break
            laid.append(best[1:])
        if bar is not None and len(laid) == len(wanted):
            if fingers:                    # under the round end of a link as wide as the pins together the bar is only what joins the centre lines
                room = laid[-1][0] - 2 * max(math.dist(laid[-1][1][-1], q) for q in bar[:2])
                bar = (*bar[:2], round(min(bar[2], room), 4)) if room >= fingers[0][0] - 1e-6 else bar
            laid += [(bar[2], list(bar[:2]), bar[0]), *fingers]
        if len(laid) < len(wanted):
            now, found = apply(board, edits) if edits else board, None
            for open_ in ([beside, []] if beside else [[]]):
                found = found or _searched_chain(dataclasses.replace(now, segments=[*now.segments, *open_]), net, caps, pins, layer, spec, rules, policy, held, want,
                                                 feeds.get(net), gives)
            if found is None:
                continue
            for r in found:
                edits.append(_edit(r, policy, board))
                for p, q, lay in zip(r.points, r.points[1:], r.layers):
                    space.add(lay, Shape((p, q), r.width / 2), net, "trace")
                    keep += _shut(p, q, lay, r.width, caps[0], want, space.space)
                for v in r.vias:
                    keep.append((None, Shape((v,), r.via_pad / 2 + max(space.space, space.via_pad))))
                    for lay in board.layers:
                        space.add(lay, Shape((v,), r.via_pad / 2), net, "via")
            laid = []
        # as wide as wanted between the pads that hold a link narrower
        runs: list[tuple[int, float, list[Point]]] = []
        for k, (width, path, _e1) in enumerate(laid):
            tight = [p for p in wanted[k] if p is not None and _narrow(p) < want] if k < len(wanted) and width < want - 0.05 else []
            if fingers and k == len(wanted) - 1:            # it ends on the bar beside the pin
                tight = [dataclasses.replace(p, at=path[-1]) if p is nearest else p for p in tight]
            reach = max((max(p.shape.box[2] - p.shape.box[0], p.shape.box[3] - p.shape.box[1]) for p in tight), default=0.0) / 2 + want / 2 + 0.05
            cut: list[Route] = []
            for further in (0.0, 0.3, 0.6, 0.9) if tight else ():        # the neck as short as leaves the pins beside it their way out
                parts_ = _necked(Route(net, width, path, [layer] * (len(path) - 1)), tight, reach + further, want)
                if any(r.width == want and sum(math.dist(p, q) for p, q in zip(r.points, r.points[1:])) >= want for r in parts_) \
                        and all(space.segment_ok(Shape((p, q), r.width / 2), layer, net) for r in parts_ for p, q in zip(r.points, r.points[1:])):
                    cut = parts_
                    break
            runs += [(k, r.width, r.points) for r in cut] or [(k, width, path)]
        for k in held_open:
            space.drop(layer, k)
        for k, width, path in runs:
            edits.append({"op": "add", "net": net, "width": width,
                          "via": {"pad": policy.via_pad, "drill": policy.via_drill},
                          "points": [list(p) for p in path], "layers": [board.layer_name(layer)] * (len(path) - 1),
                          "vias": []})
            for p, q in zip(path, path[1:]):
                space.add(layer, Shape((p, q), width / 2), net, "trace")
            for a, b in zip(path, path[1:]):
                keep += _shut(a, b, layer, width, caps[0], want, space.space) if k == 0 else [(frozenset({layer}), Shape((a, b), width / 2 + space.space))]
        masked.update({id(p): f"{net}@{owner}" for p in [*pins, *caps[1:]]})
        if net in feeds:
            loads = dict(feeds[net].loads)
            at = f"{caps[0].owner}.{caps[0].number}"
            loads[at] = loads.get(at, 0.0) + sum(loads.pop(f"{q.owner}.{q.number}", 0.0) for q in pins)
            own = {f"{q.owner}.{q.number}" for q in pins}
            feeds[net] = dataclasses.replace(feeds[net], loads={k: v for k, v in loads.items() if v > 0},
                                             sources=(feeds[net].sources - own) | ({at} if gives else set()))
    if not edits and not renamed:
        return [], board, feeds
    masked.update(renamed)
    pads = [dataclasses.replace(p, net=masked[id(p)]) if id(p) in masked else p for p in board.pads]
    segments = [dataclasses.replace(s, net=renamed[id(s)]) if id(s) in renamed else s for s in board.segments]
    return edits, dataclasses.replace(board, pads=pads, segments=segments, keepouts=[*board.keepouts, *keep]), feeds


def _shut(a: Point, b: Point, layer: int, width: float, cap: Pad, trunk: float, gap: float) -> list[tuple[frozenset[int] | None, Shape]]:
    """The keep-outs of a run of the link from the farthest capacitor, whose own pad stays open to the rest of the supply: the gap round it from
    where a trace that ends on the pad's middle is clear of it, and its own copper right from the pad's edge, so that the supply does not come in
    along the way it is to leave by (as near as a trunk that ends on the middle, no wider there than the pad, allows)."""
    out: list[tuple[frozenset[int] | None, Shape]] = []
    for grown, radius in ((width / 2 + gap, width / 2 + gap), (max(0.0, (min(trunk, _narrow(cap)) + width - _narrow(cap)) / 2 + 0.01), width / 2)):
        p, q = _outside(a, b, dataclasses.replace(cap, shape=dataclasses.replace(cap.shape, radius=cap.shape.radius + grown)))
        if math.dist(p, q) > 1e-6:
            out.append((frozenset({layer}), Shape((p, q), radius)))
    return out


def _bars(pins: list[Pad], want: float) -> Iterator[tuple[Point, Point, float]]:
    """One trace over all the pins that stand in a row, as wide as wanted or as the pads are long, then narrower: each of a switch's drains
    then gives its share, and no 0.2 mm link from pin to pin carries the others'."""
    for k in (0, 1):
        row = sorted(pins, key=lambda q: q.at[k])
        long = min(q.shape.box[3 - k] - q.shape.box[1 - k] for q in row)
        if row[-1].at[k] - row[0].at[k] > 0.1 and all(abs(q.at[1 - k] - row[0].at[1 - k]) < 0.01 for q in row):
            for width in sorted({w for w in (want, long, 0.5, 0.4, 0.3) if w <= min(want, long)}, reverse=True):
                yield row[0].at, row[-1].at, width


def _combs(pins: list[Pad], want: float, cap: Point) -> Iterator[tuple[Point, Point, float]]:
    """A bar beside a row of fine pins, on the capacitor's side, for each pin to come to by its own short finger: laid over such pins it would
    be thin, and a wide link would have to enter one of them."""
    for k in (0, 1):
        row = sorted(pins, key=lambda q: q.at[k])
        if row[-1].at[k] - row[0].at[k] <= 0.1 or any(abs(q.at[1 - k] - row[0].at[1 - k]) >= 0.01 for q in row):
            continue
        side = math.copysign(1.0, cap[1 - k] - row[0].at[1 - k])
        edge = max(side * v for q in row for v in (q.shape.box[1 - k], q.shape.box[3 - k]))
        if side * cap[1 - k] <= edge:
            continue
        for width in sorted({w for w in (want, 0.5, 0.4, 0.3) if w <= want}, reverse=True):
            level = round(side * (edge + FINGER_MM + width / 2), 4)
            a, b = (row[0].at[k], level), (row[-1].at[k], level)
            yield (a, b, width) if k == 0 else (a[::-1], b[::-1], width)


def _onto(bar: tuple[Point, Point, float], cap: Pad, pin: Pad) -> tuple[Point, float] | None:
    """Where the straight way from the capacitor meets the bar, and how wide it may be to go in through the pin's own edge."""
    k = 0 if abs(bar[1][0] - bar[0][0]) > abs(bar[1][1] - bar[0][1]) else 1
    off = abs(cap.at[k] - pin.at[k])
    room = min(pin.shape.box[2 + k] - pin.shape.box[k] - 2 * off, cap.shape.box[2 + k] - cap.shape.box[k])
    foot = (cap.at[0], pin.at[1]) if k == 0 else (pin.at[0], cap.at[1])
    return (foot, room) if room > 0.0 and bar[0][k] - 1e-6 <= cap.at[k] <= bar[1][k] + 1e-6 else None


def _narrow(pad: Pad) -> float:
    return min(pad.shape.box[2] - pad.shape.box[0], pad.shape.box[3] - pad.shape.box[1])


def _row_of(pins: list[Pad], caps: list[Pad]) -> list[Pad]:
    """The pin nearest to the capacitors and those that stand beside it, one next to the other. The part's other pins of the net (the far
    side of a connector) are fed from the net: a trace round to them would shut the pins between them in."""
    row = [min(pins, key=lambda q: min(distance(q.shape, c.shape) for c in caps))]
    for q in row:
        row += [p for p in pins if not any(p is r for r in row) and distance(p.shape, q.shape) <= ROW_MM]
    return row


def _in_line(caps: list[Pad], pins: list[Pad]) -> list[Pad]:
    """The capacitors in the order the supply passes them on its way to the pins: the shortest such way."""
    from itertools import permutations
    if len(caps) > 6:
        return sorted(caps, key=lambda c: -min(distance(c.shape, q.shape) for q in pins))
    return list(min(permutations(caps), key=lambda way: sum(distance(a.shape, b.shape) for a, b in zip(way, way[1:]))
                    + min(1.5 * distance(way[-1].shape, q.shape) + 0.01 * math.dist(way[-1].at, q.at) for q in pins)))     # of two as near, the one in line


def _outside(a: Point, b: Point, pad: Pad) -> tuple[Point, Point]:
    """The part of the segment outside the pad, from the end that is out of it; a point when there is none."""
    inside = [distance(Shape((p,)), pad.shape) <= 0.0 for p in (a, b)]
    if all(inside):
        return a, a
    if not any(inside):
        return a, b
    near, far = (a, b) if inside[0] else (b, a)
    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = (lo + hi) / 2
        at = (near[0] + (far[0] - near[0]) * mid, near[1] + (far[1] - near[1]) * mid)
        lo, hi = (mid, hi) if distance(Shape((at,)), pad.shape) <= 0.0 else (lo, mid)
    return far, (near[0] + (far[0] - near[0]) * hi, near[1] + (far[1] - near[1]) * hi)


def _searched_chain(board: Board, net: str, caps: list[Pad], pins: list[Pad], layer: int, spec: dict[str, Any], rules: Path | None,
                    base: Policy, held: Policy, want: float, feed: Branches | None, gives: bool) -> list[Route] | None:
    """The chain's links looked for by route(), one after another from the pins outwards: for each only its own two ends are of
    one net, everything else of the supply is another's, so none can pass a capacitor by. None when a link has no way."""
    from .plan import plan, realize
    name = lambda q: f"{q.owner}.{q.number}"  # noqa: E731
    mine = f"{net}@link"
    # what goes through the links: what the pins draw, or, the pins being the net's source, all of it
    drawn = {name(q): feed.total / len(pins) if gives else feed.loads.get(name(q), 0.0) for q in pins} if feed is not None else {}
    total = sum(drawn.values())
    out: list[Route] = []
    for ends in [[caps[-1], *pins], *([a, b] for a, b in zip(reversed(caps[:-1]), reversed(caps[1:])))]:
        own = {id(q) for q in ends}
        pads = [dataclasses.replace(p, net=mine) if id(p) in own else p for p in board.pads]
        cut = []                     # the links laid before, but for what of them lies in these two pads
        for r in out:
            for p, q, lay in zip(r.points, r.points[1:], r.layers):
                for end in ends[:2]:
                    if any(end is c for c in caps):      # clear of the pad by its own width: a link wider than the pad stands beside it
                        p, q = _outside(p, q, dataclasses.replace(end, shape=dataclasses.replace(end.shape, radius=end.shape.radius + r.width / 2 + FabSpace(board, spec).space)))
                if math.dist(p, q) > 1e-6:
                    cut.append(Segment(net, lay, r.width, p, q, -1))
        there = dataclasses.replace(board, pads=pads, segments=[*board.segments, *cut])
        xs, ys = [v for q in ends for v in q.shape.box[::2]], [v for q in ends for v in q.shape.box[1::2]]
        box = (min(xs) - 3.0, min(ys) - 3.0, max(xs) + 3.0, max(ys) + 3.0)
        loads = {k: v for k, v in drawn.items() if v > 0} if len(ends) != 2 or ends[1] in pins else {name(ends[1]): total}
        branch = {mine: Branches(frozenset({name(ends[0])}), loads, max(total, 1e-6), feed.copper, feed.rise, feed.outer, feed.wider)} if feed is not None and total > 0 else {}
        got: list[Route] = []
        for layers in ((layer,), None):
            pol = dataclasses.replace(held, width=want, min_width=min(held.min_width, want), layers=layers)
            whole = plan(there, [mine], box, rules=rules, policy=dataclasses.replace(base, layers=layers), policies={mine: pol}, feeds=branch, res=0.05, slack=0.0, seconds=3.0, stout=gives)
            got = realize(whole, there, box, spec, base, {mine: pol}).get(mine, []) if whole is not None else []
            if not got:
                for least in sorted({want if gives else pol.min_width, pol.min_width}, reverse=True):
                    got, left = route(there, [mine], box, policy=dataclasses.replace(base, layers=layers), policies={mine: dataclasses.replace(pol, min_width=least)},
                                      feeds=branch, search=Search(seconds=3.0))
                    got = [] if left else got
                    if got:
                        break
            if got:
                break
        if not got:
            return None
        out += [dataclasses.replace(r, net=net) for r in got if r.vias or r.points[0] != r.points[-1]]      # not out of a pad and back into it
    return out


def _island(board: Board, net: str, pins: list[Pad], stop: Pad) -> list[Pad | Segment] | None:
    """The net's copper reached from the pins without passing the stop pad (two traces that meet inside it meet
    through it), when that copper holds pads of no other part than the pins' and capacitors'; else None."""
    def layers(item: Pad | Segment) -> set[int] | None:
        return {item.layer} if isinstance(item, Segment) else (None if item.layers is None else set(item.layers))

    def touch(a: Pad | Segment, b: Pad | Segment) -> bool:
        la, lb = layers(a), layers(b)
        if la is not None and lb is not None and not la & lb:
            return False
        if isinstance(a, Segment) and isinstance(b, Segment) and distance(a.shape, stop.shape) <= 0.0 \
                and distance(b.shape, stop.shape) <= 0.0:
            return False
        return distance(a.shape, b.shape) <= 0.0

    items: list[Pad | Segment] = [p for p in board.pads if p.net == net and p is not stop]
    items += [s for s in board.segments if s.net == net]
    seen, edge = {id(p) for p in pins}, list(pins)
    out: list[Pad | Segment] = list(pins)
    while edge:
        here = edge.pop()
        if isinstance(here, Pad) and not here.via and here.owner != pins[0].owner \
                and not re.fullmatch(r"C\d+", here.owner or ""):
            return None
        for q in items:
            if id(q) not in seen and touch(here, q):
                seen.add(id(q))
                edge.append(q)
                out.append(q)
    # only a chain laid up to that capacitor (run m28: J8's VBUS vias stood apart from C51; renamed, they were left
    # out of the net and never joined)
    if not any(touch(item, stop) for item in out):
        return None
    return out


def plan_route(board: Board, box: Box, *, nets: list[str] | None = None,
               rules: Path | None = None, width: float | None = None, search: Search | None = None,
               budget: int = 400_000, max_tries: int = 8, log: Any = None) -> tuple[Plan, list[str], list[str]]:
    """Return the edit plan, requested nets and nets left in pieces in the window."""
    from .route_guard import guarded_route

    _check_limits(budget, max_tries)
    board = mark(board, rules)
    clock = time.perf_counter()
    before = Snapshot(board, rules)
    guard_s = time.perf_counter() - clock
    if width is None:
        spec = _rules_data(rules).get("fab", JLCPCB_LIMITS)
        fab_min = _fab_value(spec, "trace_mm", len(board.layers) > 2) if isinstance(spec, dict) else None
        # This policy has one width across all signal layers. Never default below
        # their MinTrace, even when the board asks for more than the fab.
        minimum = max((limits.get("MinTrace", 0.0) for layer, limits in board.sizes.items()
                       if layer not in board.plane_layers), default=0.0)
        # every ordinary signal at the board's one signal width (PCB-WIDTH), not the fab's minimum
        signal = _rules_data(rules).get("signal_width_mm", SIGNAL_WIDTH_MM)
        width = max(Policy().width, minimum, fab_min or 0.0,
                    signal if isinstance(signal, (int, float)) and not isinstance(signal, bool) else SIGNAL_WIDTH_MM)
    if not math.isfinite(width) or width <= 0:
        raise ValueError("trace width must be positive and finite")
    if nets is None:
        nets = sorted({f.objects[0] for f in before.connectivity.findings if f.where == "board" and f.objects})
    if not nets:
        return guarded_route(before, before, [], box, [], [], width), [], []
    policy = Policy(width=width)
    spec = _rules_data(rules).get("fab", JLCPCB_LIMITS)
    chains, work, feeds = _decoupling_chains(board, nets, rules, policy, spec if isinstance(spec, dict) else {},
                                             branches(board, nets, rules))
    clock = time.perf_counter()
    routes, left = route(work, nets, box, rules=rules, policy=policy, search=search, budget=budget,
                         max_tries=max_tries, log=log, feeds=feeds)
    route_s, clock = time.perf_counter() - clock, time.perf_counter()
    if search is not None and search.relay:
        routes = finish(board, routes + [_as_route(e, board) for e in chains], box, spec if isinstance(spec, dict) else {}, policy, rules, log)
        chains = []
    edits = [_edit(r, policy, board) for r in routes] + chains
    after = Snapshot(apply(board, edits), rules) if edits else before
    plan = guarded_route(before, after, edits, box, nets, left, width)
    if log is not None:
        log(f"timing: route {route_s:.3f} s, guard {guard_s + time.perf_counter() - clock:.3f} s")
    if plan.rejected:
        # Never claim a connection made only by the rejected attempt.
        spec = _rules_data(rules).get("fab", JLCPCB_LIMITS)
        left = _in_pieces(board, {}, nets, box, policy, None, spec if isinstance(spec, dict) else {})
        plan = dataclasses.replace(plan, review={**plan.review, "left": list(left)})
        if log is not None:
            for issue in plan.review["issues"]:
                log(f"rejected {issue['gate']}: {issue['objects']} {issue['message']}")
    return plan, nets, left


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb.router", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("board", type=Path)
    output_options(parser)
    parser.add_argument("--box", required=True, type=parse_box, help="x0,y0,x1,y1: the routing window")
    parser.add_argument("--nets", help="comma-separated nets to route; default every net in pieces in the window")
    parser.add_argument("--rules", type=Path)
    parser.add_argument("--width", type=float, help="trace width in mm (default respects board and fab minima)")
    parser.add_argument("--priority-nets", help="comma-separated names to try first within the selected nets")
    parser.add_argument("--power-first", action="store_true", help="prioritise nets with automatic supply widths")
    parser.add_argument("--unchanged-attempts", type=int, default=Search.unchanged_attempts,
                        help="failures allowed per net and unchanged geometry/width (default 1)")
    parser.add_argument("--max-tries", type=int, default=8, help="overall attempts per net, across geometry changes")
    parser.add_argument("--local-margin", type=float, default=Search.margin_mm, help="local window margin in mm")
    parser.add_argument("--local-budget", type=int, default=Search.local_budget, help="local A* expansion limit")
    parser.add_argument("--local-only", action="store_true", help="leave detours outside local windows open")
    parser.add_argument("--budget", type=int, default=4_000_000 if native.library() else 400_000, help="A* expansions per pass (5x for negotiation)")
    parser.add_argument("--via-reach", type=float, default=Search.via_reach_mm, help="via preflight mm; 0 disables")
    parser.add_argument("--seconds", type=float, help="wall-clock limit for the routing search (default none)")
    parser.add_argument("--plan", type=float, default=Search.plan_seconds, metavar="SECONDS",
                        help="plan all nets at once first, for so long at most on each grid (default: no plan)")
    parser.add_argument("--plane-nets", help="with --plan: comma-separated nets with a plane, whose pads get their vias in the same plan")
    parser.add_argument("--relay", type=int, default=Search.relay, metavar="N",
                        help="when all is laid, lay each net again N times round the others, then take off spare copper and draw it clean (default 0)")
    parser.add_argument("--verbose", action="store_true", help="log preflight and search stages to stderr")
    args = parser.parse_args(argv)
    try:
        board = read_board(args.board)
        nets = args.nets.split(",") if args.nets else None
        search = Search(margin_mm=args.local_margin, local_budget=args.local_budget, escalate=not args.local_only,
                        unchanged_attempts=args.unchanged_attempts, via_reach_mm=args.via_reach,
                        priority_nets=tuple(args.priority_nets.split(",")) if args.priority_nets else (),
                        power_first=args.power_first, seconds=args.seconds, plan_seconds=args.plan, relay=args.relay,
                        planes=tuple(args.plane_nets.split(",")) if args.plane_nets else ())

        def report(line: str) -> None:
            if args.verbose or " preflight " in line:
                print(line, file=sys.stderr, flush=True)

        plan, requested, left = plan_route(board, args.box, nets=nets, rules=args.rules, width=args.width,
                                           search=search, budget=args.budget, max_tries=args.max_tries, log=report)
        emit(plan, args, f"{len(plan.edits)} routes for {len(requested)} nets; left in pieces: {left}")
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
