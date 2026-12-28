"""Placement candidates judged one way whoever proposed them (the greedy placer, a learned model, a human): checked
against the immutable constraints, legalized, and described by features a ranker can use later. No model runs here.

A candidate is {ref: {"x": mm, "y": mm, "rotation": degrees, "side": "Top" | "Bottom"}} for the parts it places; a
part left out stays where the board has it. (x, y) is where the centre of the box round the part's pads
(placement.centre) goes, the part turned about that centre; rotation is counter-clockwise from the part as the board
has it (0 keeps it as it is), as placement.move turns it; side is the side the board has it on: the board model
cannot turn a part over, so a candidate that asks for it is rejected.

A part takes up its footprint: the box round its courtyard (placement.courtyard) and its body (board_gates.bodies,
the assembly drawing) where the board has one. Two parts whose footprints overlap on a common copper side overlap.

Track: FULL when the constraints give no ECO scope (every part movable but the fixed ones), ECO when they do (only the
scope movable). The roadmap keeps them as separate benchmark tracks: summarize() refuses to mix them.
"""

from __future__ import annotations

import dataclasses
import math
import re
from pathlib import Path
from typing import Any

from .board_gates import (JLCPCB_LIMITS, SUPPLY_NET, WIDE_PART, _fab_value, _rules_data, bodies, hand_assembly,
                          is_ground)
from easyeda_conv.board_reader import Board, Pad
from easyeda_conv.geom import Shape, box_of, distance, point_in_polygon
from .placement import _side, _turn, centre, courtyard, free_places, move

Box = tuple[float, float, float, float]
SIDES = ("Top", "Bottom")
TOLERANCE_MM = 0.001        # a part this near where the board has it has not moved (file rounding)
TOLERANCE_DEG = 0.001
CONGESTION_TILE_MM = 2.5


@dataclasses.dataclass(frozen=True)
class Constraints:
    fixed: frozenset[str] = frozenset()        # locked parts, connectors flagged fixed: where the board has them
    scope: frozenset[str] | None = None        # the authorized ECO scope: only these may move; None: the FULL track
    # name -> (its parts, spread: the largest distance in mm between two of their centres)
    groups: dict[str, tuple[frozenset[str], float]] = dataclasses.field(default_factory=dict)
    heights_mm: dict[str, float] = dataclasses.field(default_factory=dict)   # part -> body height over the board
    height_limits: tuple[tuple[str, Box, float], ...] = ()        # (side, region, tallest body allowed in it, mm)
    access: tuple[tuple[str, str, Box, float], ...] = ()          # (name, side, zone kept free, tallest body, mm)

    @property
    def track(self) -> str:
        return "FULL" if self.scope is None else "ECO"


@dataclasses.dataclass
class Report:
    track: str                                 # FULL or ECO
    status: str                                # "legal"; "refused": no legal placement; "rejected": breaks a constraint
    reasons: list[str]
    candidate: dict[str, dict[str, Any]] | None   # the legal candidate: the input's parts and the ones moved; else None
    board: Board | None                        # the board with it; None unless legal
    moves: dict[str, float]                    # part -> mm the legalizer moved it
    unplaced: list[str]                        # parts the legalizer found no legal place for
    features: dict[str, Any] | None            # features(board, ...) of the legal board; None unless legal


def _parts(board: Board) -> dict[str, list[Pad]]:
    parts: dict[str, list[Pad]] = {}
    for p in board.pads:
        if p.owner and not p.via:
            parts.setdefault(p.owner, []).append(p)
    return parts


def _side_name(board: Board, ref: str) -> str:
    return "Bottom" if board.footprints.get(ref, ("", False))[1] else "Top"


def _overlap(a: Box, b: Box) -> bool:
    return min(a[2], b[2]) - max(a[0], b[0]) > 1e-6 and min(a[3], b[3]) - max(a[1], b[1]) > 1e-6


def validate(board: Board, candidate: dict[str, Any], cons: Constraints) -> list[str]:
    """Why the candidate breaks an immutable constraint; [] when it does not."""
    parts = _parts(board)
    named = cons.fixed | (cons.scope or frozenset()) | set(cons.heights_mm)
    named |= {r for members, _ in cons.groups.values() for r in members}
    reasons = [f"{r}: in the constraints, no such part on the board" for r in sorted(named - set(parts))]
    for ref, place in sorted(candidate.items()):
        if ref not in parts:
            reasons.append(f"{ref}: no such part on the board")
            continue
        if not (isinstance(place, dict) and set(place) == {"x", "y", "rotation", "side"} and place["side"] in SIDES
                and all(isinstance(place[k], (int, float)) and not isinstance(place[k], bool)
                        and math.isfinite(place[k]) for k in ("x", "y", "rotation"))):
            reasons.append(f"{ref}: a place is {{x, y, rotation, side}}: mm, mm, degrees, Top or Bottom")
            continue
        side = _side_name(board, ref)
        if place["side"] != side:
            reasons.append(f"{ref}: stands on the {side} side; turning a part over is not supported")
        home = centre(parts[ref])
        shift = math.dist((place["x"], place["y"]), home)
        turn = abs((place["rotation"] + 180.0) % 360.0 - 180.0)
        if shift <= TOLERANCE_MM and turn <= TOLERANCE_DEG:
            continue
        what = f"moved {shift:.3f} mm, turned {place['rotation']:g} degrees"
        if ref in cons.fixed:
            reasons.append(f"{ref}: fixed, the candidate {what}")
        elif cons.scope is not None and ref not in cons.scope:
            reasons.append(f"{ref}: outside the ECO scope, the candidate {what}")
    return reasons


class _State:
    """The board with the candidate on it, each part's pose (rotation, centre) and footprint."""

    def __init__(self, board: Board, cons: Constraints, spec: dict[str, Any]) -> None:
        self.board, self.cons = board, cons
        parts = _parts(board)
        self.refs = sorted(parts)
        self.home = {r: centre(ps) for r, ps in parts.items()}
        self.pose = {r: (0.0, self.home[r]) for r in self.refs}
        self.npads = {r: len(ps) for r, ps in parts.items()}
        self.layers = {r: _side(ps, board) for r, ps in parts.items()}
        self.sides = {r: _side_name(board, r) for r in self.refs}
        self.body = {r: [(x0, y0), (x1, y0), (x1, y1), (x0, y1)] for r, (_s, (x0, y0, x1, y1)) in bodies(board).items()}
        self.boxes = {r: self._box(r) for r in self.refs}
        self.edge = _fab_value(spec, "copper_to_edge_mm", len(board.layers) > 2) or 0.2
        self.edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []

    def pads(self, ref: str) -> list[Pad]:
        return [p for p in self.board.pads if p.owner == ref and not p.via]

    def _box(self, ref: str) -> Box:
        x0, y0, x1, y1 = courtyard(self.pads(ref))
        rot, at = self.pose[ref]
        c0 = self.home[ref]
        body = [_turn(q, c0, rot, at[0] - c0[0], at[1] - c0[1]) for q in self.body.get(ref, [])]
        return box_of([(x0, y0), (x1, y1), *body])

    def put(self, ref: str, rot: float, at: tuple[float, float]) -> None:
        rot0, at0 = self.pose[ref]
        self.board = move(self.board, ref, at[0] - at0[0], at[1] - at0[1], rot - rot0, about=at0)
        self.pose[ref] = (rot, at)
        self.boxes[ref] = self._box(ref)

    def faults(self, ref: str) -> list[tuple[str, tuple[str, ...], str]]:
        """What is wrong where the part stands: (kind, the parts involved, why)."""
        cons, box, out = self.cons, self.boxes[ref], []
        for other in self.refs:
            if other != ref and self.layers[ref] & self.layers[other] and _overlap(box, self.boxes[other]):
                out.append(("overlap", tuple(sorted((ref, other))), f"{min(ref, other)} and {max(ref, other)} overlap"))
        pads = self.pads(ref)
        if self.edges and (any(distance(q.shape, Shape((a, b))) < self.edge for q in pads for a, b in self.edges)
                           or not all(point_in_polygon(q.at, self.board.outline) for q in pads)):
            out.append(("edge", (ref,), f"{ref}: a pad within {self.edge:g} mm of the board edge or outside it"))
        height = cons.heights_mm.get(ref)
        zones = [(f"height limit {lim:g} mm", side, zone, lim) for side, zone, lim in cons.height_limits]
        zones += [(f"access zone {name} (bodies up to {lim:g} mm)", side, zone, lim)
                  for name, side, zone, lim in cons.access]
        for what, side, zone, lim in zones:
            if side == self.sides[ref] and _overlap(box, zone) and (height is None or height > lim + 1e-9):
                tall = "of unknown height" if height is None else f"{height:g} mm tall"
                out.append(("height", (ref,), f"{ref}: {tall}, in the {what}"))
        for name, (members, spread) in sorted(cons.groups.items()):
            if ref in members:
                at = [self.pose[r][1] for r in sorted(members)]
                far = max((math.dist(a, b) for a in at for b in at), default=0.0)
                if far > spread + 1e-6:
                    out.append(("group", tuple(sorted(members)),
                                f"group {name} spreads {far:.2f} mm, more than {spread:g}"))
        return out

    def all_faults(self) -> list[tuple[str, tuple[str, ...], str]]:
        return list(dict.fromkeys(f for r in self.refs for f in self.faults(r)))

    def blame(self, kind: str, refs: tuple[str, ...], movable: set[str]) -> list[str]:
        """Who of these parts moves first: in a group the one farthest from its centre, else the one with fewer pads."""
        mine = [r for r in refs if r in movable]
        if kind == "group":
            at = [self.pose[r][1] for r in refs]
            mid = (sum(x for x, _ in at) / len(at), sum(y for _, y in at) / len(at))
            return sorted(mine, key=lambda r: (-math.dist(self.pose[r][1], mid), r))
        return sorted(mine, key=lambda r: (self.npads[r], r))


def legalize(board: Board, candidate: dict[str, Any], cons: Constraints, rules: Path | None = None, *,
             radii: tuple[float, ...] = (2.0, 5.0, 10.0), step: float = 0.25) -> Report:
    """The candidate checked, then made legal: each offending movable part goes to the nearest free place within
    `radii` (placement.free_places, turned as the candidate has it) where nothing is wrong with it; fixed parts and,
    on the ECO track, parts outside the scope never move. A part no place takes is reported and the result refused."""
    reasons = validate(board, candidate, cons)
    if reasons:
        return Report(cons.track, "rejected", reasons, None, None, {}, [], None)
    data = _rules_data(rules) if rules is not None else {}
    spec, hand = data.get("fab", JLCPCB_LIMITS), hand_assembly(data)
    st = _State(board, cons, spec)
    for ref, place in candidate.items():
        st.put(ref, float(place["rotation"]), (place["x"], place["y"]))
    movable = set(cons.scope if cons.scope is not None else st.refs) - cons.fixed
    start = dict(st.pose)
    tried: set[str] = set()
    moves: dict[str, float] = {}
    unplaced: list[str] = []
    while True:
        pending = [(kind, refs) for kind, refs, _ in st.all_faults()
                   if any(r in movable and r not in tried for r in refs)]
        if not pending:
            break
        ref = next(r for r in st.blame(*pending[0], movable) if r not in tried)
        tried.add(ref)
        if _relocate(st, ref, radii, step, spec, hand):
            moves[ref] = round(math.dist(start[ref][1], st.pose[ref][1]), 4)
        else:
            unplaced.append(ref)
    left = st.all_faults()
    if left or unplaced:
        reasons = [why for _, _, why in left] + [f"{r}: no legal place within {radii[-1]:g} mm" for r in unplaced]
        return Report(cons.track, "refused", reasons, None, None, moves, unplaced, None)
    out = {r: dict(place) for r, place in candidate.items()}
    for r in moves:
        rot, at = st.pose[r]
        out[r] = {"x": round(at[0], 4), "y": round(at[1], 4), "rotation": rot, "side": st.sides[r]}
    return Report(cons.track, "legal", [], out, st.board, moves, [], features(st.board, spec, moves))


def _relocate(st: _State, ref: str, radii: tuple[float, ...], step: float, spec: dict[str, Any], hand: bool) -> bool:
    rot, at = st.pose[ref]
    seen = -1.0
    for radius in radii:
        here = centre(st.pads(ref))
        found = sorted(free_places(st.board, ref, here, radius, step=step, angles=(0.0,), spec=spec, hand=hand),
                       key=lambda e: e["distance"])
        for e in found:
            if e["distance"] <= seen:
                continue
            st.put(ref, rot, (at[0] + e["dx"], at[1] + e["dy"]))
            if not st.faults(ref):
                return True
        seen = radius
    st.put(ref, rot, at)
    return False


def features(board: Board, spec: dict[str, Any] | None = None,
             moves: dict[str, float] | None = None) -> dict[str, Any]:
    """Numbers a ranker can compare candidates by, units in their names; None where unknown (no part of the kind, no
    outline, no legalizer run: `moves` None). Distances between pads are edge to edge (geom.distance)."""
    spec = spec or JLCPCB_LIMITS
    multi = len(board.layers) > 2
    pitch = (_fab_value(spec, "trace_mm", multi) or 0.1) + (_fab_value(spec, "space_mm", multi) or 0.1)
    parts = _parts(board)
    nets: dict[str, list[Pad]] = {}
    for ps in parts.values():
        for p in ps:
            if p.net:
                nets.setdefault(p.net, []).append(p)
    hpwl = {}
    for net, ps in sorted(nets.items()):
        if len(ps) > 1:
            xs, ys = [p.at[0] for p in ps], [p.at[1] for p in ps]
            hpwl[net] = round(max(xs) - min(xs) + max(ys) - min(ys), 4)
    # supply capacitors as PCB-DECOUPLING finds them: to the nearest pin of their net of an IC (3+ pads) or inductor
    decap: dict[str, float | None] = {}
    for ref, ps in sorted(parts.items()):
        hot = [p for p in ps if p.net and not is_ground(p.net)]
        if re.fullmatch(r"C\d+", ref) and len(ps) == 2 and len(hot) == 1 and any(is_ground(p.net) for p in ps) \
                and SUPPLY_NET.match(hot[0].net):
            pins = [q for o, qs in parts.items() if o != ref and (len(qs) >= 3 or re.fullmatch(r"L\d+", o))
                    for q in qs if q.net == hot[0].net]
            decap[ref] = round(min(distance(hot[0].shape, q.shape) for q in pins), 4) if pins else None
    edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
    connector = {r: round(min(distance(p.shape, Shape((a, b))) for p in ps for a, b in edges), 4) if edges else None
                 for r, ps in sorted(parts.items()) if WIDE_PART.match(r)}
    # a pad side is free when a strip as wide as the side and one trace pitch plus a space long, out from it, stays
    # inside the outline and clear of other nets' pads on a common layer
    probe = pitch + (_fab_value(spec, "space_mm", multi) or 0.1)
    free_sides: dict[str, int] = {}
    blocked = 0
    every = [p for ps in parts.values() for p in ps]
    for ref, ps in sorted(parts.items()):
        free_sides[ref] = 0
        for p in ps:
            x0, y0, x1, y1 = p.shape.box
            strips = [(x1, y0, x1 + probe, y1), (x0 - probe, y0, x0, y1), (x0, y1, x1, y1 + probe),
                      (x0, y0 - probe, x1, y0)]
            n = sum(1 for s in strips if (not edges or all(point_in_polygon(c, board.outline) for c in
                                                            ((s[0], s[1]), (s[2], s[1]), (s[2], s[3]), (s[0], s[3]))))
                    and not any(q is not p and (q.net != p.net or not p.net) and _overlap(s, q.shape.box)
                                and (p.layers is None or q.layers is None or p.layers & q.layers) for q in every))
            free_sides[ref] += n
            blocked += n == 0
    pins = [p.at for p in every if p.net]
    area = box_of(board.outline) if edges else (box_of(pins) if pins else None)
    capacity = len(board.layers) * 2 * int(CONGESTION_TILE_MM // pitch)   # tracks across a tile, both ways, all layers
    tiles: dict[tuple[int, int], int] = {}
    for x, y in pins:
        k = (int((x - area[0]) // CONGESTION_TILE_MM), int((y - area[1]) // CONGESTION_TILE_MM))
        tiles[k] = tiles.get(k, 0) + 1
    known_decap = [d for d in decap.values() if d is not None]
    known_edge = [d for d in connector.values() if d is not None]
    return {
        "hpwl_total_mm": round(sum(hpwl.values()), 4),
        "hpwl_mm_by_net": hpwl,
        "decap_pin_distance_mm_by_ref": decap,
        "decap_pin_distance_max_mm": max(known_decap) if known_decap else None,
        "connector_edge_distance_mm_by_ref": connector,
        "connector_edge_distance_max_mm": max(known_edge) if known_edge else None,
        "escape_free_pad_sides_by_ref": free_sides,
        "escape_blocked_pads_count": blocked,
        "congestion_peak_pins_per_capacity_ratio": round(max(tiles.values()) / capacity, 4)
        if tiles and capacity else None,
        "congestion_overfull_tiles_count": sum(1 for n in tiles.values() if n > capacity) if capacity else None,
        "legalizer_moved_parts_count": None if moves is None else len(moves),
        "legalizer_displacement_total_mm": None if moves is None else round(sum(moves.values()), 4),
    }


def summarize(reports: list[Report]) -> dict[str, Any]:
    """Counts and the mean of each scalar feature over the legal candidates of one track; FULL and ECO never mixed."""
    tracks = {r.track for r in reports}
    if len(tracks) != 1:
        raise ValueError(f"a summary is of one track, FULL or ECO, never both: got {sorted(tracks) or 'none'}")
    legal = [r.features for r in reports if r.status == "legal" and r.features is not None]
    names = [k for k, v in (legal[0].items() if legal else ()) if not isinstance(v, dict)]
    stats = {}
    for name in names:
        known = [f[name] for f in legal if f[name] is not None]
        stats[name] = {"mean": sum(known) / len(known) if known else None, "known_count": len(known)}
    return {"track": tracks.pop(), "candidates": len(reports),
            **{s: sum(1 for r in reports if r.status == s) for s in ("legal", "refused", "rejected")},
            "features": stats}
