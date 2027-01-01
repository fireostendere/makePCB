"""Board gates. Limits live here, at the top; docs/QUALITY_GATES.md gives their source."""

from __future__ import annotations

import fnmatch
import heapq
import json
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from easyeda_conv.board_reader import Board, Fill, Pad, Segment, read_board
from .pour_fill import refill as refill_pours
from .electrical_gates import _rules_data
from .mains import mains, mark, of
from .mcad_bridge import read_parts
from easyeda_conv.geom import (
    Grid,
    Point,
    Shape,
    box_gap,
    box_inside,
    box_of,
    distance,
    nearest_point,
    point_in_polygon,
    point_segment_distance,
    polygon_area,
    segment_distance,
    transform,
)
from .model import Finding, GateResult, not_run
from easyeda_conv.schematic_reader import Schematic, read_schematic, hierarchy_nets
from easyeda_conv.text import GROUND_NAME, SUPPLY_NAME

# PCB-UNROUTED
CONTACT_TOLERANCE_MM = 0.001  # copper nearer than this is joined
# DipTrace's router sets copper at exactly the clearance and the file keeps four decimals:
# its own traces measure 0.19997 mm against a 0.2 mm rule. Half a micrometre is rounding.
CLEARANCE_ROUNDING_MM = 0.0005
# PCB-ANGLES
ANGLE_TOLERANCE_DEG = 0.5
ANGLE_MIN_SEGMENT_MM = 0.05  # a shorter segment is rounding (a stub at a pad's neck), not a direction
# PCB-WIDTH
DEFAULT_SUPPLY_WIDTH_MM = 0.5
DEFAULT_COPPER_OZ = 1.0
DEFAULT_TEMPERATURE_RISE_C = 10.0
IPC2221_K_OUTER, IPC2221_K_INNER, IPC2221_B, IPC2221_C = 0.048, 0.024, 0.44, 0.725
MIL_PER_OZ, MM_PER_MIL = 1.378, 0.0254
COPPER_RESISTIVITY_OHM_M = 2.0e-8  # at about 60 degrees C
COPPER_CONDUCTIVITY_W_MK = 385.0
# PCB-VIAS
LAYER_CHANGE_TOLERANCE_MM = 0.01  # two trace ends this close on two layers are one point
# PCB-STITCH
STITCH_CM2_PER_VIA = 4.0
STITCH_REACH_MM = 25.0
STITCH_SAMPLE_MM = 1.0
# PCB-SILK
SILK_MIN_HEIGHT_MM = 0.8
SILK_UPSIDE_DOWN_TOLERANCE_DEG = 1.0
# PCB-DIFFPAIR
DIFFPAIR_LENGTH_MM = 1.5
DIFFPAIR_SUFFIXES = (("_DP", "_DM"), ("D+", "D-"))


def named_pairs(names: Iterable[str]) -> list[tuple[str, str]]:
    """(plus, minus) of the nets named as a pair: USB_DP / USB_DM, D+ / D-, and the same with a tail after the mark,
    _<word> (ESP_DP_SER / ESP_DM_SER, the pair past its series resistors: fixture Rev I, owner 2026-12-18)."""
    names = set(names)
    out = []
    for n in sorted(names):
        for plus, minus in DIFFPAIR_SUFFIXES:
            at = n.rfind(plus)
            if at < 0 or not (at + len(plus) == len(n) or re.fullmatch(r"_[A-Za-z0-9]+", n[at + len(plus):])):
                continue
            mate = n[:at] + minus + n[at + len(plus):]
            if mate in names:
                out.append((n, mate))
    return out
DIFFPAIR_BUMP_SKEW_MM = 0.1   # house: a stretch whose lines differ by more, with a length bump that adds to it
DIFFPAIR_BUMP_RUNS = 7        # a bump leaves its line and comes back within this many straight runs
# PCB-CLEARANCE: which DRC value applies to a pair of copper kinds
CLEARANCE_KEYS = {
    ("trace", "trace"): "TraceToTrace", ("trace", "via"): "TraceToVia",
    ("pad", "trace"): "TraceToPad", ("smd", "trace"): "TraceToSmd",
    ("via", "via"): "ViaToVia", ("pad", "via"): "ViaToPad", ("smd", "via"): "ViaToSmd",
}
REFILL = "open the board in DipTrace, run Objects > Update All Copper Pours, save, export again"
# PCB-LANDPATTERN
LAND_TOLERANCE_MM = 0.01  # data sheet land patterns are dimensioned to 0.01 mm
LAND_MIN_PADS = 3  # a two-pad part (R, C, L, diode) takes the IPC-7351 chip land, not a record
# PCB-VIAINPAD
VIA_PAD_WEB_MM = 0.1  # solder-mask web between a via and a soldered pad
# PCB-THERMAL
THERMAL_MARGIN_MM = 0.15  # the zone kept to the pad's net extends this far beyond the pad


@dataclass(frozen=True)
class Copper:
    kind: str  # trace | via | pad | smd
    label: str
    net: str | None
    shape: Shape
    node: int
    ref: Any


class Layout:
    """Copper of every layer, indexed for neighbour queries."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self.node_count = len(board.pads) + len(board.segments)
        self._pour_links: list[tuple[str, int, int]] | None = None
        self.pour_nodes = 0
        self.pour_layer: dict[int, int] = {}  # pour node -> its layer
        self.pours_by_outline = 0
        self.layers: dict[int, tuple[list[Copper], Grid]] = {}
        for layer in sorted(set(board.layers) | {s.layer for s in board.segments}):
            items: list[Copper] = []
            for node, pad in enumerate(board.pads):
                if pad.on(layer) and (pad.drilled or not pad.via):   # a mark DipTrace does not drill is no copper
                    kind = "via" if pad.via else "shape" if pad.copper else "pad" if pad.through else "smd"
                    items.append(Copper(kind, pad.label, pad.net, pad.shape, node, pad))
            for offset, seg in enumerate(board.segments):
                if seg.layer == layer:
                    items.append(Copper("trace", seg.label, seg.net, seg.shape,
                                        len(board.pads) + offset, seg))
            grid = Grid(2.0)
            for item in items:
                grid.add(item.shape.box)
            self.layers[layer] = (items, grid)

    def pour_links(self, nets: set[str] | None = None) -> list[tuple[int, int]]:
        """(copper node, pour node) for the copper a poured pour of its net joins. With the
        poured copper in the file (a board DipTrace filled and saved) a pour is as many nodes
        as it has islands, and copper is joined to the island that covers it or sends a spoke
        into it. Without it the pour is one node and joins all copper of its net inside its
        outline, which is more than a real fill reaches."""
        if self._pour_links is None:
            links: list[tuple[str, int, int]] = []
            node = self.node_count
            for item in self.board.pours:
                if not (item.poured and item.net and item.layer in self.layers):
                    continue
                coppers = [c for c in self.layers[item.layer][0] if c.net == item.net]
                if item.fill is None:
                    if len(item.outline) > 2:
                        links += [(item.net, c.node, node) for c in coppers
                                  if point_in_polygon(c.shape.centre(), item.outline)]
                        self.pours_by_outline += 1
                    self.pour_layer[node] = item.layer
                    node += 1
                    continue
                islands: dict[int, int] = {}
                for c in coppers:
                    for island in item.fill.islands_of(c.shape, CONTACT_TOLERANCE_MM):
                        target = islands.setdefault(island, node + len(islands))
                        self.pour_layer[target] = item.layer
                        links.append((item.net, c.node, target))
                node += len(islands)
            self._pour_links, self.pour_nodes = links, node - self.node_count
        return [(a, b) for net, a, b in self._pour_links if nets is None or net in nets]

    def pairs(self, layer: int, reach: float) -> Iterator[tuple[Copper, Copper]]:
        items, grid = self.layers[layer]
        for i, a in enumerate(items):
            for j in grid.near(a.shape.box, reach):
                if j > i:
                    yield a, items[j]


def _mid(seg: Segment) -> Point:
    return ((seg.a[0] + seg.b[0]) / 2.0, (seg.a[1] + seg.b[1]) / 2.0)


def is_ground(net: str | None) -> bool:
    return bool(net) and bool(GROUND_NAME.match(net or ""))


def _reader_limits(gate: GateResult, board: Board) -> None:
    for key in ("bottom_components", "arc_segments_as_chords", "outline_arcs_as_chords"):
        gate.numbers[key] = board.stats[key]
    gate.numbers["pad_shapes_as_rectangle"] = sum(board.stats["pad_shapes_as_rectangle"].values())


class _Worst:
    """Keeps, per pair of objects, the closest approach."""

    def __init__(self) -> None:
        self.found: dict[tuple[str, ...], Finding] = {}

    def add(self, key: tuple[str, ...], finding: Finding) -> None:
        old = self.found.get(key)
        if old is None or (finding.measured or 0.0) < (old.measured or 0.0):
            self.found[key] = finding


# --------------------------------------------------------------------------- PCB-UNROUTED


def _pieces(layout: Layout, with_pours: bool, joined_inside: frozenset[str] = frozenset()) -> list[int]:
    """For every pad and segment (the nodes of the layout) the piece of copper it is part of.
    ``joined_inside``: RefDes of the parts whose InternalConnection pad groups are metal."""
    links = layout.pour_links() if with_pours else []
    parent = list(range(layout.node_count + layout.pour_nodes))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for layer in layout.layers:
        for a, b in layout.pairs(layer, CONTACT_TOLERANCE_MM):
            if a.net and a.net == b.net and find(a.node) != find(b.node) \
                    and distance(a.shape, b.shape) <= CONTACT_TOLERANCE_MM:
                parent[find(a.node)] = find(b.node)
    for copper_node, pour_node in links:
        parent[find(copper_node)] = find(pour_node)
    # A footprint's InternalConnection groups join pads only for the parts the rules file names
    # (a connector's shell). Believed for every part, the marking hid 24 lines cut under
    # flow-through ESD arrays whose far pins the data sheet calls NC (kvm_modem, 2026-12-06).
    inside: dict[tuple[str, int], int] = {}
    for node, pad in enumerate(layout.board.pads):
        if not pad.via and pad.internal >= 0 and pad.owner in joined_inside:
            first = inside.setdefault((pad.owner, pad.internal), node)
            parent[find(node)] = find(first)
    return [find(node) for node in range(layout.node_count)]


def _islands(layout: Layout, pieces: list[int]) -> dict[str, list[list[Pad]]]:
    """Net -> groups of component pads that copper joins, largest first."""
    groups: dict[str, dict[int, list[Pad]]] = defaultdict(lambda: defaultdict(list))
    for node, pad in enumerate(layout.board.pads):
        if pad.net and pad.part:
            groups[pad.net][pieces[node]].append(pad)
    return {net: sorted(found.values(), key=lambda g: (-len(g), g[0].label))
            for net, found in groups.items()}


def unrouted(layout: Layout, rules: Path | None = None, *, pad_pieces: list[int] | None = None) -> GateResult:
    board = layout.board
    trusted = frozenset(str(n) for n in _rules_data(rules).get("joined_inside") or [])
    gate = GateResult("PCB-UNROUTED", "every net is joined by copper, no ratlines",
                      limits={"contact_tolerance_mm": CONTACT_TOLERANCE_MM})
    pieces = _pieces(layout, True, trusted)
    if pad_pieces is not None:
        # A planner compares the pad partition, not changing lists of example
        # pins in findings. Share this revision's computed connectivity.
        pad_pieces[:] = pieces[:len(board.pads)]
    bare, full = _islands(layout, _pieces(layout, False, trusted)), _islands(layout, pieces)
    for name in sorted(trusted - {p.owner for p in board.pads if p.internal >= 0}):
        gate.add(Finding("rules", (name,), "joined_inside names a part without InternalConnection pads"))
    # DipTrace does not take a ratline out of the file when a pour joins its two pads. With the
    # poured copper in the file those are told apart; without it every ratline counts.
    open_lines = board.ratlines
    if board.ratlines and not layout.pours_by_outline and any(p.fill for p in board.pours):
        cells: dict[tuple[int, int], list[tuple[Point, int]]] = defaultdict(list)
        for node, pad in enumerate(board.pads):
            cells[round(pad.at[0] * 10), round(pad.at[1] * 10)].append((pad.at, pieces[node]))

        def pieces_at(p: Point) -> set[int]:  # of the pads whose middle is this point
            x, y = round(p[0] * 10), round(p[1] * 10)
            return {piece for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1)
                    for at, piece in cells.get((i, j), ()) if math.dist(at, p) <= 0.01}

        open_lines = sum(1 for a, b in board.ratline_ends if not pieces_at(a) & pieces_at(b))
    if open_lines:
        gate.add(Finding("board", (), "the file holds ratlines between pads that copper does "
                         "not join" if open_lines < board.ratlines else "the file holds ratlines",
                         measured=float(open_lines), limit=0.0))
    nets = by_pour = 0
    for net in sorted(full):
        groups = full[net]
        if sum(len(g) for g in groups) < 2:
            continue
        nets += 1
        by_pour += len(groups) == 1 and len(bare[net]) > 1
        if len(groups) > 1:
            loose = [pad.label for group in groups[1:] for pad in group]
            marked = any(pad.internal >= 0 and pad.owner not in trusted for group in groups for pad in group)
            gate.add(Finding("board", (net, *loose[:6]),
                             f"net is in {len(groups)} pieces: {len(loose)} pad(s) are not joined "
                             "to the largest piece by traces, vias or a poured pour"
                             + ("; the footprint marks pads as joined inside the part, which is "
                                "not copper: lay a trace between them, or name the part under "
                                "joined_inside in the rules file with the data sheet page that "
                                "says so" if marked else ""),
                             at=groups[1][0].at, measured=float(len(groups)), limit=1.0))
    # A via or trace that joins none of its net's pads: DipTrace's Check Net Connectivity counts
    # it as an area of its own ("GND is broken (3 areas)" for two stitching vias in pockets the
    # pour did not reach, run 14 of the fixture's Rev I board).
    with_pads: dict[str, set[int]] = defaultdict(set)
    for node, pad in enumerate(board.pads):
        if pad.net and pad.part:
            with_pads[pad.net].add(pieces[node])
    loose_copper: dict[tuple[str, int], Pad | Segment] = {}
    items: list[Pad | Segment] = [*board.pads, *board.segments]
    for node, item in enumerate(items):
        if isinstance(item, Pad) and item.via and not item.drilled:
            continue                                  # a via mark DipTrace does not drill
        if item.net in with_pads and pieces[node] not in with_pads[item.net]:
            loose_copper.setdefault((item.net, pieces[node]), item)
    for (net, _), item in sorted(loose_copper.items(), key=lambda kv: (kv[0][0], kv[1].label)):
        gate.add(Finding("board", (net, item.label), "copper that joins none of the net's pads: "
                         "DipTrace's connectivity check counts it as a piece of its own",
                         at=item.at if isinstance(item, Pad) else item.a, measured=1.0, limit=0.0))
    gate.numbers.update(nets=nets, ratlines=board.ratlines, loose_copper=len(loose_copper),
                        ratlines_between_joined_pads=board.ratlines - open_lines,
                        joined_only_through_a_pour=by_pour,
                        pours_without_their_fill_in_the_file=layout.pours_by_outline,
                        pour_fill=_fill_used(board))
    _reader_limits(gate, board)
    return gate.close()


# --------------------------------------------------------------------------- PCB-ANGLES


CORNER_MAX_TURN_DEG = 89.0  # a trace that turns more than this at one vertex has a right or sharper corner


def angles(layout: Layout) -> GateResult:
    return track_angles(layout.board.segments, layout.board.layer_name, layout.board.pads)


def track_angles(segments: list[Segment], layer_name: Callable[[int], str],
                 pads: Sequence[Pad] = ()) -> GateResult:
    """Segments run at 0, 45 or 90 degrees, and a trace bends in 45 degree steps: two segments of one
    trace that meet on a layer at 90 degrees or sharper are a corner. A vertex inside a pad or via of
    the net is that pad's copper, not a corner; where a third segment ends (a T) is not one either."""
    gate = GateResult("PCB-ANGLES", "trace segments run at 0, 45 or 90 degrees and bend in 45 degree steps",
                      limits={"tolerance_deg": ANGLE_TOLERANCE_DEG,
                              "min_segment_mm": ANGLE_MIN_SEGMENT_MM,
                              "corner_max_turn_deg": CORNER_MAX_TURN_DEG})
    by_trace: dict[tuple[str, int], list[Segment]] = defaultdict(list)
    ends: Counter[tuple[str, int, int, int]] = Counter()   # segment ends at a point: three and more are a T
    for seg in segments:
        if not seg.arc and seg.length >= ANGLE_MIN_SEGMENT_MM:
            by_trace[(seg.net, seg.trace)].append(seg)
            ends.update((seg.net, seg.layer, round(p[0] * 50), round(p[1] * 50)) for p in (seg.a, seg.b))
    corners = 0
    for run in by_trace.values():
        for one, two in zip(run, run[1:], strict=False):
            if one.layer != two.layer or math.dist(one.b, two.a) > ANGLE_MIN_SEGMENT_MM:
                continue
            turn = abs(math.degrees(math.atan2(two.b[1] - two.a[1], two.b[0] - two.a[0])
                                    - math.atan2(one.b[1] - one.a[1], one.b[0] - one.a[0]))) % 360.0
            turn = min(turn, 360.0 - turn)
            if turn <= CORNER_MAX_TURN_DEG or ends[(one.net, one.layer, round(one.b[0] * 50), round(one.b[1] * 50))] > 2:
                continue
            if any(pad.net == one.net and (pad.layers is None or one.layer in pad.layers)
                   and distance(Shape((one.b,), 0.0), pad.shape) <= 0.0 for pad in pads):
                continue
            corners += 1
            gate.add(Finding(layer_name(one.layer), (one.label,),
                             f"corner of {180.0 - turn:.0f} degrees: bend the trace in 45 degree steps",
                             at=one.b, measured=turn, limit=CORNER_MAX_TURN_DEG))
    gate.numbers.update(corners=corners)
    measured = stubs = 0
    total = odd = 0.0
    for seg in segments:
        if seg.arc or seg.length < ANGLE_MIN_SEGMENT_MM:
            continue
        measured += 1
        total += seg.length
        turn = math.degrees(math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0])) % 45.0
        off = min(turn, 45.0 - turn)
        if off > ANGLE_TOLERANCE_DEG and _entry_stub(seg, pads):
            stubs += 1
            continue
        if off > ANGLE_TOLERANCE_DEG:
            odd += seg.length
            gate.add(Finding(layer_name(seg.layer), (seg.label,),
                             f"segment of {seg.length:.2f} mm is off the 0/45/90 directions",
                             at=_mid(seg), measured=off, limit=ANGLE_TOLERANCE_DEG))
    gate.numbers.update(segments=measured, off_grid_mm=round(odd, 1),
                        off_grid_percent=round(100.0 * odd / total, 1) if total else 0.0,
                        arc_segments_skipped=sum(seg.arc for seg in segments), turned_pad_stubs=stubs)
    return gate.close()


def _entry_stub(seg: Segment, pads: Sequence[Pad]) -> bool:
    """The way into a pad turned off the 0/45/90 directions: a segment from the centre of a pad of its net, along
    one of the pad's own axes (square to the edge it leaves by, as PCB-PADENTRY asks), that ends no further out
    than the trace's width past the pad. It runs with the pad, not with the board's directions."""
    heading = math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0])
    for pad in pads:
        if pad.via or pad.net != seg.net or not (pad.layers is None or seg.layer in pad.layers):
            continue
        for at, far in ((seg.a, seg.b), (seg.b, seg.a)):
            if math.dist(at, pad.at) > 1e-3:
                continue
            along = math.degrees(heading - pad.angle) % 90.0
            if min(along, 90.0 - along) <= ANGLE_TOLERANCE_DEG \
                    and distance(Shape((far,), 0.0), pad.shape) <= seg.width + 1e-6:
                return True
    return False


# --------------------------------------------------------------------------- PCB-WIDTH


def ipc2221_width_mm(amperes: float, copper_oz: float, rise_c: float, outer: bool = True) -> float:
    """Minimum trace width for a current, IPC-2221: I = k * dT^0.44 * A^0.725, A in mil2."""
    k = IPC2221_K_OUTER if outer else IPC2221_K_INNER
    area_mil2 = math.pow(amperes / (k * math.pow(rise_c, IPC2221_B)), 1.0 / IPC2221_C)
    return area_mil2 / (copper_oz * MIL_PER_OZ) * MM_PER_MIL


@dataclass(frozen=True)
class _Feed:
    """Where a supply net's current comes in and where it goes: pads as "RefDes.pad"."""

    sources: tuple[str, ...]
    loads: dict[str, float]


def _rules(path: Path) -> tuple[dict[str, float], float, float, dict[str, _Feed]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    nets = data.get("nets") if isinstance(data, dict) else None
    if not isinstance(nets, dict) or not nets:
        raise ValueError('it needs {"nets": {"<name or pattern>": <amperes>}}')
    copper = float(data.get("copper_oz", DEFAULT_COPPER_OZ))
    rise = float(data.get("temperature_rise_c", DEFAULT_TEMPERATURE_RISE_C))
    currents: dict[str, float] = {}
    feeds: dict[str, _Feed] = {}
    checked: list[tuple[str, float]] = [("copper_oz", copper), ("temperature_rise_c", rise)]
    for name, value in nets.items():
        if isinstance(value, dict):
            sources, loads = value.get("from"), value.get("to")
            if isinstance(sources, str):
                sources = [sources]
            if not (isinstance(sources, list) and sources and isinstance(loads, dict) and loads):
                raise ValueError(f'{name} needs {{"amps": <amperes>, "from": ["<RefDes.pad>"], '
                                 '"to": {"<RefDes.pad>": <amperes>}}')
            feeds[str(name)] = _Feed(tuple(str(s) for s in sources),
                                     {str(pad): float(amps) for pad, amps in loads.items()})
            checked += [(f"{name} to {pad}", amps) for pad, amps in feeds[str(name)].loads.items()]
            value = value.get("amps", sum(feeds[str(name)].loads.values()))
        currents[str(name)] = float(value)
        checked.append((str(name), currents[str(name)]))
    for label, number in checked:
        if not (math.isfinite(number) and number > 0.0):
            raise ValueError(f"{label} must be a finite number above zero")
    return currents, copper, rise, feeds


def neck_rise_c(amperes: float, width_mm: float, length_mm: float, copper_oz: float,
                cooled_ends: int) -> float:
    """How much hotter a narrow run gets than the wider copper it ends on.

    A copper bar heated by its own current and cooled only along itself, into the wider
    copper at one end (dT = rho I^2 L^2 / (2 k A^2)) or at both (.. / (8 k A^2)). The board
    under it and the air take heat away too, so the real figure is lower."""
    area = width_mm * 1e-3 * copper_oz * MIL_PER_OZ * MM_PER_MIL * 1e-3
    heat = COPPER_RESISTIVITY_OHM_M * amperes ** 2 * (length_mm * 1e-3) ** 2
    return heat / ((8.0 if cooled_ends >= 2 else 2.0) * COPPER_CONDUCTIVITY_W_MK * area ** 2)


def _net_copper(layout: Layout, nets: set[str]) -> dict[int, set[int]]:
    """Which copper of the given nets touches which: node -> nodes. A poured pour is a node
    of its own, or one per island of its fill (Layout.pour_links)."""
    touch: dict[int, set[int]] = defaultdict(set)
    for layer in layout.layers:
        for a, b in layout.pairs(layer, CONTACT_TOLERANCE_MM):
            if a.net in nets and a.net == b.net and b.node not in touch[a.node] \
                    and distance(a.shape, b.shape) <= CONTACT_TOLERANCE_MM:
                touch[a.node].add(b.node)
                touch[b.node].add(a.node)
    for copper_node, pour_node in layout.pour_links(nets):
        touch[copper_node].add(pour_node)
        touch[pour_node].add(copper_node)
    return touch


def _carried(layout: Layout, touch: dict[int, set[int]], net: str, feed: _Feed, limit: float,
             gate: GateResult) -> tuple[dict[int, float], dict[str, float]]:
    """Segment node -> amperes, when every load draws its current along the widest copper
    path from a source (the shortest of them when several are as wide). Also the narrowest
    width on each load's path."""
    board = layout.board
    first = len(board.pads)
    named = {f"{pad.owner}.{pad.number}": node for node, pad in enumerate(board.pads)
             if pad.net == net and pad.part}
    for name in (*feed.sources, *feed.loads):
        if name not in named:
            gate.add(Finding("rules", (net, name), "rule names no pad of this net"))
    wide: dict[int, tuple[float, float]] = {}
    back: dict[int, int | None] = {}
    heap: list[tuple[float, float, int, int | None]] = [
        (-math.inf, 0.0, named[name], None) for name in feed.sources if name in named]
    heapq.heapify(heap)
    while heap:
        negative, length, node, origin = heapq.heappop(heap)
        if node in wide:
            continue
        wide[node], back[node] = (-negative, length), origin
        for other in touch.get(node, ()):
            if other in wide:
                continue
            seg = board.segments[other - first] if first <= other < layout.node_count else None
            heapq.heappush(heap, (max(negative, -seg.width) if seg else negative,
                                  length + (seg.length if seg else 0.0), other, node))
    carried: dict[int, float] = defaultdict(float)
    narrowest: dict[str, float] = {}
    for name, amperes in feed.loads.items():
        at: int | None = named.get(name)
        if at is None:
            continue
        if at not in wide:
            gate.add(Finding("board", (net, name), "no copper joins this load to the net's source"))
            continue
        if math.isfinite(wide[at][0]):
            narrowest[name] = round(wide[at][0], 3)
        while at is not None:
            if first <= at < layout.node_count:
                carried[at] = min(limit, carried[at] + amperes)
            at = back[at]
    return carried, narrowest


def _straight_runs(lane: list[Segment], stops: frozenset[Point] = frozenset()) -> Iterator[Segment]:
    """A lane is one net on one layer. Drop redundant collinear vertices before sampling:
    splitting or reversing a line in the editor must not change the sampling lattice."""
    ends: dict[Point, list[int]] = defaultdict(list)
    for i, s in enumerate(lane):
        ends[s.a].append(i)
        ends[s.b].append(i)
    seen: set[int] = set()
    for i, s in enumerate(lane):
        if i in seen:
            continue
        seen.add(i)
        if s.arc:
            yield s
            continue
        a, b, trace = s.a, s.b, s.trace
        for _ in range(2):  # extend both ends; do not skip a bend, junction or width change
            while b not in stops and len(ends[b]) == 2:
                j = next((k for k in ends[b] if k not in seen), None)
                if j is None:
                    break
                other = lane[j]
                c = other.b if b == other.a else other.a
                if other.arc or other.width != s.width or point_segment_distance(b, a, c) > 1e-9:
                    break
                b, trace = c, min(trace, other.trace)
                seen.add(j)
            a, b = b, a
        yield Segment(s.net, s.layer, s.width, min(a, b), max(a, b), trace)


def _width_layout(layout: Layout, currents: dict[str, float]) -> Layout:
    """Keep the length and cooling model independent of cuts in a straight trace.

    The caps of adjacent short segments overlap. In the raw contact graph a load
    can jump over several such segments, or one wide end can count as two coolers.
    Leave real junctions and component/via capture points in place. This view is
    local to the width check; never edit the board or its other gates' geometry.
    """
    if not currents:
        return layout
    board = layout.board
    lines: dict[tuple[str, int], list[Segment]] = defaultdict(list)
    others = []
    for s in board.segments:
        if s.length > 0 and any(fnmatch.fnmatchcase(s.net, pattern) for pattern in currents):
            lines[s.net, s.layer].append(s)
        else:
            others.append(s)
    for (net, layer), lane in lines.items():
        stops = frozenset(p.at for p in board.pads if p.net == net and p.on(layer)
                          and (not p.via or p.drilled))
        others.extend(_straight_runs(lane, stops))
    if len(others) == len(board.segments):
        return layout
    return Layout(replace(board, segments=others))


def width(layout: Layout, rules: Path | None) -> GateResult:
    gate = GateResult("PCB-WIDTH", "power traces are wide enough for their current, signal traces all one width",
                      limits={"default_supply_width_mm": DEFAULT_SUPPLY_WIDTH_MM})
    currents: dict[str, float] = {}
    feeds: dict[str, _Feed] = {}
    copper, rise = DEFAULT_COPPER_OZ, DEFAULT_TEMPERATURE_RISE_C
    # a rules file with nothing on currents (only land patterns, say) is read as declaring none:
    # each supply net then fails until the file gives its current
    data = _rules_data(rules) if rules is not None else {}
    if rules is not None and (not data or {"nets", "copper_oz", "temperature_rise_c"} & set(data)):
        try:
            currents, copper, rise, feeds = _rules(rules)
        except (OSError, ValueError, TypeError) as error:
            gate.add(Finding("rules", (str(rules),), f"rules file cannot be used: {error}"))
            return gate.close()
        gate.limits.update(copper_oz=copper, temperature_rise_c=rise, source="IPC-2221")
    layout = _width_layout(layout, currents)
    board = layout.board
    first = len(board.pads)
    by_net: dict[str, list[int]] = defaultdict(list)
    for offset, seg in enumerate(board.segments):
        if seg.length > 0.0:  # the 0.05 mm display tolerance in PCB-ANGLES is not an electrical exemption
            by_net[seg.net].append(first + offset)
    names = sorted({pad.net for pad in board.pads if pad.net} | set(by_net))
    outer = {board.layers[0], board.layers[-1]} if board.layers else set()
    for pattern in currents:
        if not any(fnmatch.fnmatchcase(name, pattern) for name in names):
            gate.add(Finding("rules", (pattern,), "rule matches no net of the board"))
    ruled = {name: next((p for p in (name, *currents) if p in currents
                         and fnmatch.fnmatchcase(name, p)), None) for name in names}
    touch = _net_copper(layout, {name for name, match in ruled.items() if match})
    narrowest: dict[str, float] = {}
    required: dict[str, float] = {}
    on_path: dict[str, dict[str, float]] = {}
    undeclared: list[str] = []
    for name in names:
        match = ruled[name]
        if match is None and (is_ground(name) or not SUPPLY_NAME.match(name)):
            continue
        if match is None and rules is not None:  # the rules file is the place for its current
            undeclared.append(name)
            gate.add(Finding("rules", (name,), "supply net has no current in the rules file: "
                             'declare its current ("nets")'))
            continue
        nodes = by_net.get(name, [])
        if not nodes:
            continue
        narrowest[name] = min(board.segments[n - first].width for n in nodes)
        if match is None:  # a supply net by its name, current unknown
            tight = [pad for pad in board.pads if pad.net == name and not pad.via
                     and narrow_side(pad) < DEFAULT_SUPPLY_WIDTH_MM - 1e-9]
            short = [board.segments[n - first] for n in nodes
                     if board.segments[n - first].width < DEFAULT_SUPPLY_WIDTH_MM - 1e-9
                     and not _supply_neck(board.segments[n - first], tight)]
            required[name] = DEFAULT_SUPPLY_WIDTH_MM
            if short:
                seg = min(short, key=lambda s: (s.width, s.trace))
                gate.add(Finding(board.layer_name(seg.layer), (name, seg.label),
                                 f"{len(short)} segment(s), "
                                 f"{sum(s.length for s in short):.1f} mm, are narrower than "
                                 f"{DEFAULT_SUPPLY_WIDTH_MM:.2f} mm (house default for a supply "
                                 "net)", at=_mid(seg), measured=seg.width,
                                 limit=DEFAULT_SUPPLY_WIDTH_MM))
            continue
        if match in feeds:
            carried, on_path[name] = _carried(layout, touch, name, feeds[match],
                                              currents[match], gate)
        else:  # no path given: every segment may carry the net's whole current
            carried = dict.fromkeys(nodes, currents[match])
        need = {n: ipc2221_width_mm(carried[n], copper, rise,
                                    board.segments[n - first].layer in outer)
                for n in nodes if carried.get(n, 0.0) > 0.0}
        required[name] = max(need.values(), default=0.0)
        narrow = {n for n, value in need.items() if board.segments[n - first].width < value - 1e-9}
        while narrow:  # one run: narrow segments that touch each other
            run, edge = set(), [next(iter(narrow))]
            while edge:
                node = edge.pop()
                if node in run:
                    continue
                run.add(node)
                edge += [other for other in touch.get(node, ()) if other in narrow]
            narrow -= run
            segs = sorted((board.segments[n - first] for n in run),
                          key=lambda s: (s.width, s.trace))
            amperes, wanted = max(carried[n] for n in run), max(need[n] for n in run)
            cooled = {other for n in run for other in touch.get(n, ()) if other not in run and (
                other >= layout.node_count or first <= other
                and board.segments[other - first].width >= wanted - 1e-9)}
            length = sum(s.length for s in segs)
            if segs[0].width <= 0:
                said = "non-positive trace width"
            elif not cooled:
                said = "no wider copper at either end"
            else:
                hotter = neck_rise_c(amperes, segs[0].width, length, copper, len(cooled))
                if hotter <= rise:
                    continue
                said = f"{hotter:.0f} K hotter than the wider copper at {min(len(cooled), 2)} end(s)"
            gate.add(Finding(board.layer_name(segs[0].layer), (name, segs[0].label),
                             f"{len(segs)} segment(s), {length:.1f} mm, are narrower than "
                             f"{wanted:.2f} mm (IPC-2221 for {amperes:g} A): {said}",
                             at=_mid(segs[0]), measured=segs[0].width, limit=round(wanted, 3)))
    # the net's DipTrace class lays it that wide: DipTrace's router and DRC go by the class (owner, 2026-12-20:
    # "ты не используешь такие моменты как неткласс"); a net the file gives no class is not judged here
    for name, need in sorted(required.items()):
        kind, laid = board.net_classes.get(name, ("", math.inf))
        if laid < need - 1e-9:
            gate.add(Finding("board", (name, kind), f"net class {kind!r} lays it {laid:g} mm wide, its current needs "
                             f"{need:.2f} mm: put the net in a class of that width", measured=laid,
                             limit=round(need, 3)))
    signal = _signal_widths(board, names, ruled, data, gate)
    gate.numbers.update(power_nets=len(narrowest), net_classes=len(set(board.net_classes.values())), rules_file=rules is not None, signal_width_mm=signal,
                        supply_nets_without_current=undeclared,
                        pour_fill=_fill_used(board), narrowest_mm=narrowest,
                        required_mm={k: round(v, 3) for k, v in required.items()},
                        narrowest_on_the_path_mm=on_path)
    return gate.close()


SIGNAL_WIDTH_MM = 0.25   # every ordinary signal trace (owner, 2026-12-18, from a reviewer: "толщина дорожек сигнальных разная")
FINE_PAD_MM = 0.4        # a pin narrower than this (fine pitch) may be met by a narrower neck
NECK_MM = 1.0            # that far from such a pin of its net


def narrow_side(pad: Pad) -> float:
    """The widest trace that enters the pad through its narrow side (PCB-PADENTRY: no wider than the edge),
    down to 0.01 mm: a pin's end, a round pad's diameter."""
    shape = pad.shape
    pts = shape.points
    if shape.filled and len(pts) > 2:
        ca, sa = math.cos(pad.angle), math.sin(pad.angle)
        local = [(x * ca + y * sa, -x * sa + y * ca) for x, y in pts]
        side = min(max(q[0] for q in local) - min(q[0] for q in local),
                   max(q[1] for q in local) - min(q[1] for q in local))
        return math.floor((side + 2 * shape.radius) * 100 + 1e-6) / 100
    return math.floor(2 * shape.radius * 100 + 1e-6) / 100


def _supply_neck(seg: Segment, pads: list[Pad]) -> bool:
    """A supply net with no declared current may be narrower only as a short neck into a pin a trace of the default
    width cannot enter (PCB-PADENTRY: no wider than the pad's edge): the whole segment within NECK_MM of such a pad
    of its net (owner, 2026-12-20: «Делай»; before, such a pin had no legal trace without a rules file)."""
    return any(all(distance(Shape((pt,), 0.0), pad.shape) <= NECK_MM + 1e-6 for pt in seg.shape.points)
               for pad in pads)


def _signal_widths(board: Board, names: list[str], ruled: dict[str, str | None], data: dict[str, Any],
                   gate: GateResult) -> float:
    """Every ordinary signal net (not ground, not a supply by its name or the rules file's currents, not a differential
    pair, whose width its impedance sets) runs at one width: the rules file's "signal_width_mm", else SIGNAL_WIDTH_MM.
    A narrower neck within NECK_MM of a fine-pitch pin of its net (narrower than FINE_PAD_MM) is no exception."""
    width = data.get("signal_width_mm", SIGNAL_WIDTH_MM)
    if not isinstance(width, (int, float)) or isinstance(width, bool) or not 0 < width < 5:
        gate.add(Finding("rules", ("signal_width_mm",), f"signal_width_mm is a width in mm, not {width!r}"))
        return SIGNAL_WIDTH_MM
    pairs = _pair_nets(board)
    fine: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.net and not pad.via and min(pad.shape.box[2] - pad.shape.box[0], pad.shape.box[3] - pad.shape.box[1]) \
                < FINE_PAD_MM:
            fine[pad.net].append(pad)
    odd: dict[str, list[Segment]] = defaultdict(list)
    for seg in board.segments:
        name = seg.net
        if (seg.layer in board.plane_layers or seg.length <= 0.0 or abs(seg.width - width) < 1e-6 or ruled.get(name)
                or is_ground(name) or SUPPLY_NAME.match(name) or name in pairs):
            continue
        if seg.width < width and any(distance(seg.shape, pad.shape) <= NECK_MM for pad in fine[name]):
            continue
        odd[name].append(seg)
    for name, segs in sorted(odd.items()):
        seg = max(segs, key=lambda s: (abs(s.width - width), s.length))
        widths = ", ".join(f"{w:g}" for w in sorted({round(s.width, 3) for s in segs}))
        gate.add(Finding(board.layer_name(seg.layer), (name, seg.label),
                         f"signal net runs {sum(s.length for s in segs):.1f} mm at {widths} mm, not the board's one "
                         f"signal width {width:g} mm: lay it at {width:g} mm", at=_mid(seg), measured=seg.width,
                         limit=width))
    return width


# --------------------------------------------------------------------------- PCB-VIAS


def vias(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-VIAS", "a trace changes layer only at a via",
                      limits={"layer_change_tolerance_mm": LAYER_CHANGE_TOLERANCE_MM})
    # A ViaStyle attribute can be an undrilled mark or refer to no known style.
    # Check actual barrels in this revision, not the XML mark count or the turn flag.
    drilled = [pad for pad in board.pads if pad.through and pad.drilled and pad.hole > 0]
    barrels: dict[str, list[Pad]] = defaultdict(list)
    for pad in drilled:
        if pad.net:
            barrels[pad.net].append(pad)

    def plated(net: str, at: Point) -> bool:
        spot = Shape((at,))
        return any(distance(spot, pad.shape) <= LAYER_CHANGE_TOLERANCE_MM for pad in barrels[net])

    changes = 0
    seen: set[tuple[str, int, int]] = set()
    for turn in board.turns:
        changes += 1
        seen.add((turn.net, round(turn.at[0] * 10), round(turn.at[1] * 10)))
        if not plated(turn.net, turn.at):
            gate.add(Finding("board", (turn.net, f"trace {turn.net} #{turn.trace}"),
                             "trace changes layer where there is no via", at=turn.at))
    # the two ends of every trace: a corner inside a trace is no place where it could change layer
    met: dict[tuple[str, int], Counter[Point]] = defaultdict(Counter)
    for seg in board.segments:
        met[seg.net, seg.trace].update((seg.a, seg.b))
    grids: dict[str, Grid] = {}
    ends: dict[str, list[tuple[Point, Segment]]] = defaultdict(list)
    for seg in board.segments:
        for end in (seg.a, seg.b):
            if met[seg.net, seg.trace][end] > 1:
                continue
            grids.setdefault(seg.net, Grid(1.0)).add(box_of([end]))
            ends[seg.net].append((end, seg))
    for net, grid in grids.items():
        for i, (end, seg) in enumerate(ends[net]):
            for j in grid.near(box_of([end]), LAYER_CHANGE_TOLERANCE_MM):
                other_end, other = ends[net][j]
                key = (net, round(end[0] * 10), round(end[1] * 10))
                if j <= i or other.layer == seg.layer or key in seen or \
                        math.dist(end, other_end) > LAYER_CHANGE_TOLERANCE_MM:
                    continue
                seen.add(key)
                changes += 1
                if not plated(net, end):
                    gate.add(Finding("board", (net, seg.label, other.label),
                                     f"traces on {board.layer_name(seg.layer)} and "
                                     f"{board.layer_name(other.layer)} meet where there is no via "
                                     "or through-hole pad", at=end))
    count = sum(p.via for p in drilled)
    if len(board.layers) == 2 and len({seg.layer for seg in board.segments}) > 1 and count == 0:
        gate.add(Finding("board", (), "traces run on both layers and the board has no via"))
    gate.numbers.update(layer_changes=changes, vias=count,
                        vias_on_traces=sum(p.via and p.trace is not None for p in drilled))
    return gate.close()


# --------------------------------------------------------------------------- PCB-POUR


def stale_fill(board: Board) -> dict[str, int]:
    """Per layer, the traces, vias and pads of other nets that lie in a pour's saved fill.
    DipTrace keeps poured copper clear of every other net: copper inside the saved fill was laid
    after the last refill, and the fill is about a board that no longer exists."""
    copper = set(board.layers) | {s.layer for s in board.segments}
    stale: dict[str, int] = defaultdict(int)
    for item in board.pours:
        if not (item.poured and item.fill is not None) or item.layer not in copper:
            continue
        shapes = [p.shape for p in board.pads if p.on(item.layer) and (p.drilled or not p.via)
                  and p.net != item.net]
        shapes += [s.shape for s in board.segments if s.layer == item.layer and s.net != item.net]
        for shape in shapes:
            if item.fill.island_at(shape.centre()) is not None:
                stale[board.layer_name(item.layer)] += 1
    return stale


# protection parts by the part number in their value: TVS diodes (SMAJ/SMBJ/SMCJ, P6KE, 1.5KE, ...) and ESD arrays
PROTECTION_PARTS = re.compile(r"^(SM[ABCF]J|SMF\d|P[46]KE|1\.?5KE|PESD|TPD\d|USBLC|SRV0|PRTR|RCLAMP|LESD|SP0\d|NUP\d)"
                              r"|\b(TVS|ESD)", re.IGNORECASE)


def solid_joints(board: Board, rules_data: dict[str, Any]) -> dict[tuple[str, str], str]:
    """(RefDes, pad number) -> why the pad joins its pour solid, not by thermal spokes: every pad of a protection part
    (owner, 2026-12-18: "защитный диод должен быть без термобарьера": a spoke is a neck the surge current burns through),
    and the rules file's `solid_pour_joints` ({"D11": why, "J1.A12": why}: a part or one of its pads that its data
    sheet says to join solid, or that a large current runs through, even in theory: from 1 A, house)."""
    found = {(pad.owner, pad.number): f"{pad.owner} is a protection part ({value})"
             for pad in board.pads if pad.part for refdes, value in board.parts
             if refdes == pad.owner and PROTECTION_PARTS.search(value)}
    for name, why in (rules_data.get("solid_pour_joints") or {}).items():
        ref, _, number = name.partition(".")
        found.update({(pad.owner, pad.number): str(why) for pad in board.pads
                      if pad.part and pad.owner == ref and number in ("", pad.number)})
    return found


def pour(layout: Layout, stale: dict[str, int] | None = None, rules: Path | None = None) -> GateResult:
    """`stale`: stale_fill of the board as saved, when the gates judge copper computed here."""
    board = layout.board
    gate = GateResult("PCB-POUR", "poured GND planes on both outer layers, thermal spokes on the pads they join "
                      "(solid where a protection part, the data sheet or a large current asks for it)")
    data = _rules_data(rules)
    solid = solid_joints(board, data)
    exposed = {(p.owner, p.number) for _, p in _thermal_pads(board, data)}   # joined solid by design, their vias too
    outer = list(dict.fromkeys([board.layers[0], board.layers[-1]])) if board.layers else []
    holes = sum(1 for pad in board.pads if pad.through and not pad.via and is_ground(pad.net))
    poured = 0
    if not outer:
        gate.add(Finding("board", (), "the file names no copper layer"))
    for layer in outer:
        found = [p for p in board.pours if p.layer == layer and is_ground(p.net)]
        if not found:
            gate.add(Finding(board.layer_name(layer), (), "no GND pour on this outer layer"))
        for item in found:
            poured += item.poured
            if not item.poured:
                gate.add(Finding(board.layer_name(layer), (item.net or "",),
                                 f"pour is not poured: {REFILL}"))
            if holes and "spoke" not in item.spoke.casefold():
                gate.add(Finding(board.layer_name(layer), (item.net or "",),
                                 f"through-hole pads join the pour '{item.spoke or 'unset'}', "
                                 "not by thermal spokes", measured=float(holes)))
            # thermal spokes by default, so the joint solders; solid where a spoke would be a neck in a current's path
            # (owner, 2026-12-18: "по умолчанию они должны быть везде, но в некоторых случаях - нет"; this replaces
            # 2026-12-16's solid joints for every capacitor and diode)
            necked, solid_by_default = [], []
            for pad in board.pads:
                if (pad.net != item.net or not pad.part or pad.through or not pad.on(layer)
                        or not point_in_polygon(pad.at, item.outline)):
                    continue
                joint = pad.pour_joints.get(layer, pad.pour_joints.get(-1)) or item.smd_spoke
                if joint == "none":
                    continue
                key = (pad.owner, pad.number)
                if key in solid and "spoke" in joint.casefold():
                    necked.append(pad)
                elif key not in solid and key not in exposed and "spoke" not in joint.casefold():
                    solid_by_default.append(pad)
            for pad in necked:
                gate.add(Finding(board.layer_name(layer), (pad.label, item.net or ""),
                                 f"joins the pour by spokes ('{pad.pour_joints.get(layer, pad.pour_joints.get(-1)) or item.smd_spoke}'):"
                                 f" join it solid (DipTrace: the pad's own thermal setting, Connect Yes, Direct), "
                                 f"{solid[(pad.owner, pad.number)]}", pad.at))
            if solid_by_default:
                names = sorted({f"{p.owner}.{p.number}" for p in solid_by_default})
                gate.add(Finding(board.layer_name(layer), (item.net or "",),
                                 f"{len(names)} surface-mount pad(s) ({', '.join(names[:5])}{', ...' if len(names) > 5 else ''})"
                                 " join the pour solid: thermal spokes are the default; a pad its data sheet or a large "
                                 "current (from 1 A) asks to join solid goes in the rules file's solid_pour_joints, "
                                 "with why", measured=float(len(names))))
    if stale is None:
        stale = stale_fill(board)
    for where, count in sorted(stale.items()):
        gate.add(Finding(where, (), f"{count} trace(s), via(s) or pad(s) of other nets lie in the "
                         f"poured copper: it was poured before them. {REFILL}",
                         measured=float(count), limit=0.0))
    gate.numbers.update(outer_layers=len(outer), pours=len(board.pours), poured_gnd_pours=poured,
                        through_hole_gnd_pads=holes, copper_in_stale_fill=sum(stale.values()),
                        pour_fill=_fill_used(board))
    return gate.close()


# --------------------------------------------------------------------------- PCB-STITCH


def stitch(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-STITCH", "GND vias tie the two planes together across the board",
                      limits={"cm2_per_via": STITCH_CM2_PER_VIA, "reach_mm": STITCH_REACH_MM,
                              "sample_mm": STITCH_SAMPLE_MM})
    if len(board.layers) < 2 or len(board.outline) < 3:
        return not_run(gate.id, gate.title, "needs two copper layers and a board outline")
    area = polygon_area(board.outline) / 100.0
    ties = [pad.at for pad in board.pads if pad.via and pad.drilled and is_ground(pad.net)]
    anchors = ties + [pad.at for pad in board.pads
                      if pad.through and not pad.via and is_ground(pad.net)]
    need = math.ceil(area / STITCH_CM2_PER_VIA - 1e-9)
    if len(ties) < need:
        gate.add(Finding("board", ("GND",), f"{len(ties)} GND via(s) on {area:.1f} cm2, at least "
                         f"one per {STITCH_CM2_PER_VIA:g} cm2 is required",
                         measured=float(len(ties)), limit=float(need)))
    cells: dict[tuple[int, int], list[Point]] = defaultdict(list)
    for at in anchors:
        cells[(math.floor(at[0] / STITCH_REACH_MM), math.floor(at[1] / STITCH_REACH_MM))].append(at)
    x0, y0, x1, y1 = box_of(board.outline)
    worst: tuple[float, Point] = (0.0, (x0, y0))
    samples = far = 0
    for i in range(int((x1 - x0) / STITCH_SAMPLE_MM) + 1):
        for j in range(int((y1 - y0) / STITCH_SAMPLE_MM) + 1):
            p = (x0 + (i + 0.5) * STITCH_SAMPLE_MM, y0 + (j + 0.5) * STITCH_SAMPLE_MM)
            if not point_in_polygon(p, board.outline):
                continue
            samples += 1
            cx, cy = math.floor(p[0] / STITCH_REACH_MM), math.floor(p[1] / STITCH_REACH_MM)
            near = min((math.dist(p, at) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                        for at in cells.get((cx + dx, cy + dy), ())), default=math.inf)
            if near > STITCH_REACH_MM:
                far += 1
                near = min((math.dist(p, at) for at in anchors), default=math.inf)
            if near > worst[0]:
                worst = (near, p)
    if far:
        gate.add(Finding("board", ("GND",), f"{100.0 * far / samples:.0f} % of the board is "
                         "farther from a GND via or through-hole GND pad than allowed",
                         at=worst[1], measured=worst[0] if math.isfinite(worst[0]) else None,
                         limit=STITCH_REACH_MM))
    gate.numbers.update(gnd_vias=len(ties), required_vias=need, board_cm2=round(area, 1),
                        farthest_mm=round(worst[0], 1) if math.isfinite(worst[0]) else "no anchor")
    return gate.close()


# --------------------------------------------------------------------------- PCB-SILK


def _on_board(shape: Shape, outline: tuple[Point, ...]) -> bool:
    edges = list(Shape(outline, filled=True).edges())
    return all(point_in_polygon(p, outline) for p in shape.points) and all(
        distance(Shape((a, b), shape.radius), Shape((c, d))) > 0.0
        for a, b in shape.edges() for c, d in edges)


def silk(layout: Layout) -> GateResult:
    board = layout.board
    margin = board.silk_clearance or 0.0
    gate = GateResult("PCB-SILK", "silk texts are readable; silk texts, lines and footprint marks "
                      "are clear of pads, vias, holes and texts, and on the board",
                      limits={"min_height_mm": SILK_MIN_HEIGHT_MM, "clearance_mm": margin,
                              "upside_down_tolerance_deg": SILK_UPSIDE_DOWN_TOLERANCE_DEG})
    texts = [t for t in board.texts if "Silk" in t.layer]
    unplaced = [t for t in texts if not t.placed]
    if unplaced:
        gate.add(Finding("board", tuple(sorted(t.label for t in unplaced)[:5]),
                         f"{len(unplaced)} marking(s) are placed by DipTrace (Align is not "
                         "Position); their place is not in the file and was not checked",
                         measured=float(len(unplaced))))
    for item in texts:
        if item.layer.startswith("Top") and item.mirrored:
            gate.add(Finding(item.layer, (item.label,), "text is mirrored on the top side",
                             at=item.shape.centre()))
        turn = math.degrees(item.angle) % 360.0
        if 90.0 + SILK_UPSIDE_DOWN_TOLERANCE_DEG < turn < 270.0 - SILK_UPSIDE_DOWN_TOLERANCE_DEG:
            gate.add(Finding(item.layer, (item.label,), "text reads upside down",
                             at=item.shape.centre(), measured=turn))
        if item.height is None:
            gate.add(Finding(item.layer, (item.label,), "text has no font size in the file"))
        elif item.height < SILK_MIN_HEIGHT_MM:
            gate.add(Finding(item.layer, (item.label,), "text is too small to read",
                             at=item.shape.centre(), measured=item.height,
                             limit=SILK_MIN_HEIGHT_MM))
    marks = [(t.layer, t.shape, t.label, True) for t in texts if t.placed]
    strokes = [(layer, shape, label, False) for layer, shape, label in board.strokes
               if "Silk" in layer]
    worst = _Worst()
    sides: dict[str, tuple[list[tuple[Shape, str, bool]], Grid]] = {}
    for layer, shape, label, is_text in marks + strokes:
        items, grid = sides.setdefault(layer, ([], Grid(2.0)))
        items.append((shape, label, is_text))
        grid.add(shape.box)
        if len(board.outline) > 2 and not _on_board(shape, board.outline):
            worst.add((layer, label, "outline"), Finding(
                layer, (label,), "silk is not inside the board outline", at=shape.centre()))
    for layer, (items, grid) in sides.items():
        copper = board.silk_layer(layer)
        obstacles = [(pad.shape, pad.label) for pad in board.pads
                     if copper is not None and pad.on(copper) and not pad.copper]
        obstacles += [(Shape((at,), size / 2.0), f"{owner} hole")
                      for at, size, owner in board.holes]
        for shape, label in obstacles:
            for i in grid.near(shape.box, margin):
                gap = distance(items[i][0], shape)
                if gap <= margin:
                    worst.add((layer, items[i][1], label), Finding(
                        layer, (items[i][1], label), "silk lies on a pad, via or hole",
                        at=nearest_point(items[i][0], shape), measured=gap, limit=margin))
        for i, (shape, label, is_text) in enumerate(items):
            for j in grid.near(shape.box, 0.0):
                if j > i and (is_text or items[j][2]) and distance(shape, items[j][0]) <= 0.0:
                    worst.add((layer, label, items[j][1]), Finding(
                        layer, (label, items[j][1]), "two silk texts overlap" if is_text and items[j][2]
                        else "a silk line or mark lies on a silk text",
                        at=nearest_point(shape, items[j][0]), measured=0.0))
    gate.findings.extend(worst.found.values())
    gate.numbers.update(silk_texts=len(texts), silk_strokes=len(strokes),
                        markings_without_position=len(unplaced))
    return gate.close()


# --------------------------------------------------------------------------- PCB-DIFFPAIR


def diffpair(layout: Layout) -> GateResult:
    board = layout.board
    gate = track_pairs(board.segments, {p.net for p in board.pads if p.net}, board.layer_name,
                       [(pos, neg) for pos, neg, _ in board.diff_pairs])
    worst: dict[str, float] = {}
    for pos, neg in dict.fromkeys((pos, neg) for pos, neg, _ in board.diff_pairs):
        found = max(pair_paths(board, pos, neg), default=None, key=lambda path: abs(path[2] - path[3]))
        if found is None:
            continue
        a, b, one, other = found
        worst[f"{pos} / {neg}"] = round(abs(one - other), 3)
        if abs(one - other) > DIFFPAIR_LENGTH_MM:
            gate.add(Finding("board", (pos, neg), f"path {a.label} - {b.label} is {one:.2f} mm, the other line's "
                             f"{other:.2f} mm", at=a.at, measured=abs(one - other), limit=DIFFPAIR_LENGTH_MM))
    # a pair by its names is a DipTrace differential pair in the file: else DipTrace's router and DRC lay and check its
    # two nets as two signals (owner, 2026-12-20: net classes left unused)
    declared = {frozenset((pos, neg)) for pos, neg, _ in board.diff_pairs}
    for pos, neg in named_pairs({p.net for p in board.pads if p.net} | {s.net for s in board.segments}):
        if frozenset((pos, neg)) not in declared:
            gate.add(Finding("board", (pos, neg), "a pair by its names is not a differential pair in the file: "
                             "declare it (DipTrace: Differential Pairs, with its own net class)"))
    bumps = _misplaced_bumps(board)
    for finding in bumps:
        gate.add(finding)
    from .pair_metric import pair_metric  # pair_metric imports this module
    crossings = 0
    for pos, neg in dict.fromkeys((pos, neg) for pos, neg, _ in board.diff_pairs):
        for at in pair_metric(board, pos, neg).crossings:
            crossings += 1
            gate.add(Finding("board", (pos, neg), "the two lines of the pair cross on one layer", at=at))
    named = named_pairs({p.net for p in board.pads if p.net} | {s.net for s in board.segments})
    gate.numbers.update(worst_path_skew_mm=worst, misplaced_bumps=len(bumps), crossings=crossings,
                        evaluated=gate.numbers["pairs"],
                        required=len({frozenset(p[:2]) for p in board.diff_pairs} | set(map(frozenset, named))))
    return gate.close()


def _bumps(segs: list[Segment]) -> list[tuple[Point, Point, float, Segment]]:
    """The length bumps of one trace: it leaves a straight line and comes back onto the same line, on one layer,
    within DIFFPAIR_BUMP_RUNS straight runs. Each as (where it leaves, where it is back, the length it adds, a
    segment of it); bumps are taken one after another, so a serpentine counts each of its loops once."""
    runs: list[tuple[float, Segment, Point, Point, float]] = []   # (direction, first segment, from, to, length)
    curved: list[float] = []      # per run: the length of the arcs between the run before it and it (a rounded bump)
    arcs = 0.0
    for s in segs:
        if s.length <= 0.0:
            continue
        if s.arc:
            arcs += s.length
            continue
        turn = math.degrees(math.atan2(s.b[1] - s.a[1], s.b[0] - s.a[0])) % 360.0
        if (runs and not arcs and runs[-1][1].layer == s.layer
                and min(abs(turn - runs[-1][0]), 360.0 - abs(turn - runs[-1][0])) < 1.0):
            d, first, a, _b, length = runs[-1]
            runs[-1] = (d, first, a, s.b, length + s.length)
        else:
            runs.append((turn, s, s.a, s.b, s.length))
            curved.append(arcs)
        arcs = 0.0
    out: list[tuple[Point, Point, float, Segment]] = []
    k = 0
    while k < len(runs):
        d, first, _a, leave, _ = runs[k]
        ux, uy = math.cos(math.radians(d)), math.sin(math.radians(d))
        found = None
        for m in range(k + 1, min(len(runs), k + DIFFPAIR_BUMP_RUNS + 1)):
            if m == k + 1 and not curved[m]:
                continue        # the next run with no arc before it: a bend, not a way back
            if any(r[1].layer != first.layer for r in runs[k:m + 1]):
                break
            dm, _s, back, _e, _len = runs[m]
            ahead = (back[0] - leave[0]) * ux + (back[1] - leave[1]) * uy
            if (min(abs(dm - d), 360.0 - abs(dm - d)) < 1.0 and ahead > 0.0
                    and abs((back[0] - leave[0]) * uy - (back[1] - leave[1]) * ux) < LAYER_CHANGE_TOLERANCE_MM):
                found = m, back, sum(r[4] for r in runs[k + 1:m]) + sum(curved[k + 1:m + 1]) - ahead
                break
        if found is None:
            k += 1
            continue
        m, back, added = found
        if added >= ANGLE_MIN_SEGMENT_MM:          # less is rounding, not a bump
            out.append((leave, back, added, runs[k + 1][1]))
        k = m
    return out


def _misplaced_bumps(board: Board) -> list[Finding]:
    """A length bump on a line of a declared pair belongs where the two lines differ. One on a stretch between two of
    the pair's parts (no part of the pair between them) whose lines would match within DIFFPAIR_BUMP_SKEW_MM without
    it, and differ by more with it, fails: it was set there for a difference somewhere else (owner 2026-12-08: a
    bump on MON_RX1_N where P and N were equal, set for the branch to the mux's other port). Once per bump."""
    out: list[Finding] = []
    by_trace: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        by_trace[s.trace].append(s)
    for pos, neg in dict.fromkeys((pos, neg) for pos, neg, _ in board.diff_pairs):
        ports, reach, starts = _pair_reach(board, pos, neg)
        stretches = []
        for i, (a, a_mate) in enumerate(ports):
            for b, b_mate in ports[i + 1:]:
                if a.owner == b.owner:
                    continue
                total = reach[id(a)].get(starts[id(b)])
                if total is None or reach[id(a_mate)].get(starts[id(b_mate)]) is None:
                    continue
                if any(c.owner not in (a.owner, b.owner)
                       and abs(reach[id(a)].get(starts[id(c)], math.inf) + reach[id(c)].get(starts[id(b)], math.inf)
                               - total) < 1e-3 for c, _ in ports):
                    continue                                   # another part of the pair lies on the way
                stretches.append((a, b, a_mate, b_mate))
        for segs in by_trace.values():
            net = segs[0].net
            if net not in (pos, neg):
                continue
            for leave, back, added, seg in _bumps(segs):
                worst: Finding | None = None
                for a, b, a_mate, b_mate in stretches:
                    one, two = (a, b) if net == pos else (a_mate, b_mate)
                    total = reach[id(one)][starts[id(two)]]
                    ends = (_node(leave), _node(back))
                    run = math.dist(leave, back) + added
                    if not any(abs(reach[id(one)].get(p, math.inf) + run + reach[id(two)].get(q, math.inf) - total)
                               < 1e-3 for p, q in (ends, ends[::-1])):
                        continue
                    skew = reach[id(a)][starts[id(b)]] - reach[id(a_mate)][starts[id(b_mate)]]
                    without = skew - added if net == pos else skew + added
                    if abs(without) <= DIFFPAIR_BUMP_SKEW_MM < abs(skew) and (worst is None
                                                                               or abs(skew) > (worst.measured or 0.0)):
                        worst = Finding(board.layer_name(seg.layer), (net, seg.label),
                                        f"length bump of {added:.2f} mm between {a.owner} and {b.owner}, whose lines "
                                        f"match without it ({abs(without):.2f} mm) and differ by {abs(skew):.2f} mm with "
                                        f"it: match the length on the stretch where the lines differ",
                                        at=((leave[0] + back[0]) / 2.0, (leave[1] + back[1]) / 2.0),
                                        measured=abs(skew), limit=DIFFPAIR_BUMP_SKEW_MM)
                if worst is not None:
                    out.append(worst)
    return out


def pair_paths(board: Board, pos: str, neg: str) -> list[tuple[Pad, Pad, float, float]]:
    """Every signal path of a pair between two of its parts (a connector pin and a mux port, an ESD array between
    them): the two pads of `pos`, the trace length between them, and the length between the pads of `neg` beside
    them. A net with two ports on one part (a mux both of whose inputs take the lane) has a path to each: the sum
    of a net's copper says nothing about either. A pad pairs with the nearest pad of the other net on its part."""
    ports, reach, starts = _pair_reach(board, pos, neg)
    paths = []
    for i, (a, a_mate) in enumerate(ports):
        for b, b_mate in ports[i + 1:]:
            if a.owner == b.owner:
                continue
            one, other = reach[id(a)].get(starts[id(b)]), reach[id(a_mate)].get(starts[id(b_mate)])
            if one is not None and other is not None:
                paths.append((a, b, one, other))
    return paths


def _node(at: Point) -> tuple[float, float]:
    return round(at[0], 3), round(at[1], 3)   # shortcut: layers are not told apart, same-net traces that cross
                                              # on two layers without a via would join; add the layer when one does


def _pair_reach(board: Board, pos: str, neg: str) -> tuple[list[tuple[Pad, Pad]], dict[int, dict[tuple[float, float], float]],
                                                           dict[int, tuple[float, float]]]:
    """The pair's ports (a pad of `pos` with the nearest pad of `neg` on its part), and for each pad the trace length
    from it to every point of its net, and the point its traces start from."""
    node = _node
    reach: dict[int, dict[tuple[float, float], float]] = {}   # by pad: trace length to every point of its net
    starts: dict[int, tuple[float, float]] = {}
    ends: dict[str, dict[str, list[Pad]]] = {}
    for net in (pos, neg):
        graph: dict[tuple[float, float], list[tuple[tuple[float, float], float]]] = defaultdict(list)
        for seg in board.segments:
            if seg.net == net:
                graph[node(seg.a)].append((node(seg.b), seg.length))
                graph[node(seg.b)].append((node(seg.a), seg.length))
        ends[net] = defaultdict(list)
        for pad in board.pads:
            if pad.net != net or pad.via or not pad.part:
                continue
            x0, y0, x1, y1 = pad.shape.box
            inside = [n for n in graph if x0 <= n[0] <= x1 and y0 <= n[1] <= y1]
            if not inside:
                continue
            start = min(inside, key=lambda n: math.dist(n, pad.at))
            far, heap = {start: 0.0}, [(0.0, start)]
            while heap:
                run, at = heapq.heappop(heap)
                if run > far.get(at, math.inf):
                    continue
                for other, length in graph[at]:
                    if run + length < far.get(other, math.inf):
                        far[other] = run + length
                        heapq.heappush(heap, (run + length, other))
            ends[net][pad.owner].append(pad)
            reach[id(pad)], starts[id(pad)] = far, start
    ports: list[tuple[Pad, Pad]] = []
    for part in sorted(ends[pos].keys() & ends[neg].keys()):
        free = list(ends[neg][part])
        for pad in ends[pos][part]:
            if free:
                mate = min(free, key=lambda other: math.dist(other.at, pad.at))
                free.remove(mate)
                ports.append((pad, mate))
    return ports, reach, starts


def track_pairs(segments: list[Segment], nets: set[str], layer_name: Callable[[int], str],
                declared: Iterable[tuple[str, str]] = ()) -> GateResult:
    """The pairs the file declares, and the nets named as a pair (USB_DP / USB_DM)."""
    gate = GateResult("PCB-DIFFPAIR", "the two nets of a differential pair match in length "
                      "and layers", limits={"length_mm": DIFFPAIR_LENGTH_MM})
    length: dict[str, float] = defaultdict(float)
    on: dict[str, set[int]] = defaultdict(set)
    for seg in segments:
        length[seg.net] += seg.length
        on[seg.net].add(seg.layer)
    names = nets | set(length)

    def shown(net: str) -> str:
        return "+".join(layer_name(i) for i in sorted(on[net])) or "none"

    pairs: dict[str, list[float]] = {}
    found = named_pairs(names)
    for name, mate in dict.fromkeys([*declared, *found]):
        pairs[f"{name} / {mate}"] = [round(length[name], 3), round(length[mate], 3)]
        delta = abs(length[name] - length[mate])
        if delta > DIFFPAIR_LENGTH_MM:
            gate.add(Finding("board", (name, mate), f"lengths {length[name]:.2f} and "
                             f"{length[mate]:.2f} mm differ", measured=delta,
                             limit=DIFFPAIR_LENGTH_MM))
        if on[name] != on[mate]:
            gate.add(Finding("board", (name, mate), f"layers differ: {shown(name)} against "
                             f"{shown(mate)}"))
    gate.numbers.update(pairs=len(pairs), lengths_mm=pairs)
    return gate.close()


# --------------------------------------------------------------------------- PCB-REFPLANE

REFPLANE_STEP_MM = 0.05
REFPLANE_VIA_MM = 0.5  # beside a via or hole of the pair the plane has its clearance hole


def _plane_gaps(lane: list[Segment], fills: list[Callable[[Point], bool]],
                holes: list[Point]) -> tuple[list[Segment], float]:
    """Return just the unsupported pieces and the edge-only length. Preserve endpoints exactly
    so a gap can continue through a corner or into a separate Trace on the same layer."""
    def on_plane(p: Point) -> bool:
        return any(f(p) for f in fills)

    def exposed(p: Point) -> bool | None:
        if any(math.dist(p, h) < REFPLANE_VIA_MM for h in holes):
            return None  # excluded: no centre or edge judgement here
        return not on_plane(p)

    gaps: list[Segment] = []
    edges = 0.0
    for s in _straight_runs(lane):
        dx, dy = s.b[0] - s.a[0], s.b[1] - s.a[1]
        length = s.length
        half = s.width / 2
        nx, ny = -dy * half / length, dx * half / length
        steps = max(1, math.ceil(length / REFPLANE_STEP_MM))

        def point(t: float) -> Point:
            if t == 0 or t == 1:
                return s.a if t == 0 else s.b
            return (s.a[0] + t * dx, s.a[1] + t * dy)

        start: float | None = None
        for k in range(steps + 1):
            p = point(k / steps)
            gap = exposed(p)
            if gap is False and not (on_plane((p[0] + nx, p[1] + ny))
                                     and on_plane((p[0] - nx, p[1] - ny))):
                edges += length / (steps + 1)
            if k and bool(gap) != (start is not None):
                # Refine observed transitions: the first and last missing sample alone
                # underestimate the unsupported length by as much as two full steps.
                lo, hi = (k - 1) / steps, k / steps
                for _ in range(24):
                    mid = (lo + hi) / 2
                    if bool(exposed(point(mid))) == bool(gap):
                        hi = mid
                    else:
                        lo = mid
                if start is None:
                    start = hi
                else:
                    gaps.append(Segment(s.net, s.layer, s.width, point(start), point(lo),
                                        s.trace, s.arc, length * (lo - start)))
                    start = None
            elif not k and gap:
                start = 0.0
        if start is not None:
            gaps.append(Segment(s.net, s.layer, s.width, point(start), s.b,
                                s.trace, s.arc, length * (1 - start)))
    return gaps, edges


def _gap_groups(gaps: list[Segment]) -> Iterator[list[Segment]]:
    """Each connected unsupported region of a lane, walking in either direction at joints."""
    ends: dict[Point, list[int]] = defaultdict(list)
    for i, piece in enumerate(gaps):
        ends[piece.a].append(i)
        ends[piece.b].append(i)
    seen: set[int] = set()
    for i in range(len(gaps)):
        if i in seen:
            continue
        group, todo = [], [i]
        while todo:
            j = todo.pop()
            if j not in seen:
                seen.add(j)
                piece = gaps[j]
                group.append(piece)
                todo.extend(ends.pop(piece.a, ()))
                todo.extend(ends.pop(piece.b, ()))
        yield group


def refplane(layout: Layout, rules: Path | None = None) -> GateResult:
    """Measure unsupported runs of declared outer pairs over the adjacent poured layer."""
    board = layout.board
    gate = GateResult("PCB-REFPLANE", "differential pairs on an outer layer run over unbroken "
                      "plane copper of the next layer in",
                      limits={"step_mm": REFPLANE_STEP_MM, "beside_pair_vias_mm": REFPLANE_VIA_MM})
    nets = {n for pos, neg, _ in board.diff_pairs for n in (pos, neg)}
    if not nets or len(board.layers) < 2:  # nothing to judge, as PCB-DIFFPAIR with no pair
        gate.numbers.update(pair_nets=len(nets))
        return gate.close()
    under = {board.layers[0]: board.layers[1], board.layers[-1]: board.layers[-2]}
    lanes: dict[tuple[str, int], list[Segment]] = defaultdict(list)
    for seg in board.segments:
        if seg.net in nets and seg.layer in under and seg.length > 0:
            lanes[seg.net, seg.layer].append(seg)

    try:
        data = json.loads(rules.read_text(encoding="utf-8")) if rules is not None else {}
        if not isinstance(data, dict):
            raise ValueError("expected a rules JSON object")
    except (OSError, ValueError) as error:
        gate.add(Finding("rules", (str(rules),), f"rules file cannot be used: {error}"))
        return gate.close()
    allowed = data.get("reference_planes")
    if "reference_planes" in data:
        names = {board.layer_name(i) for i in under.values()}
        required = {board.layer_name(under[layer]) for _, layer in lanes}
        if (not isinstance(allowed, dict) or not allowed or not required <= allowed.keys() <= names
                or len(names) != len(set(under.values()))
                or any(not isinstance(v, list) or not v or not all(isinstance(n, str) and n.strip() for n in v)
                       for v in allowed.values())):
            gate.add(Finding("rules", ("reference_planes",), "reference_planes must map adjacent layer "
                             f"names to nonempty lists of net names; required: {sorted(required)}"))
            return gate.close()
        gate.limits["reference_planes"] = allowed

    fills: dict[int, list[Callable[[Point], bool]]] = defaultdict(list)
    available = False
    for item in board.pours:
        if item.layer in under.values() and item.poured and item.fill is not None:
            available = True  # wrong net is evidence of missing support, not an unjudged board
            if allowed is None or item.net in allowed.get(board.layer_name(item.layer), ()):
                fills[item.layer].append(_poured_copper(item.fill))
    if not available:
        return not_run(gate.id, gate.title, "the file holds no poured copper on the layers next "
                       "to the outer ones: refill the pours and save")
    mate = {a: b for pos, neg, _ in board.diff_pairs for a, b in ((pos, neg), (neg, pos))}
    holes: dict[str, list[Point]] = defaultdict(list)
    for pad in board.pads:
        # Same-layer ViaStyle marks are not drilled, even though their Pad spans all layers.
        if pad.net in nets and pad.drilled and pad.hole > 0 and (pad.through or pad.via):
            holes[pad.net].append(pad.at)
            holes[mate[pad.net]].append(pad.at)
    over = gaps = edges = holes_mm = 0.0
    for (net, layer), lane in lanes.items():
        plane = under[layer]
        over += math.fsum(s.length for s in lane)
        pieces, edge = _plane_gaps(lane, fills[plane], holes[net])
        edges += edge
        for group in _gap_groups(pieces):
            # Sum lengths along the lane, not the chord across a bend. Conservative at a
            # branch or width change: judge all its unsupported arms by the narrowest width.
            length = round(math.fsum(s.length for s in group), 7)
            width = min(s.width for s in group)
            if length <= width + 1e-9:
                holes_mm += length
                continue
            first = min(group, key=lambda s: (min(s.a, s.b), s.trace))
            gate.add(Finding(board.layer_name(layer), (net, first.label),
                             f"runs {length:.2f} mm over a gap in the copper of "
                             f"{board.layer_name(plane)}", at=min(first.a, first.b),
                             measured=length, limit=width))
            gaps += length
    gate.numbers.update(pair_nets=len(nets), pour_fill=_fill_used(board),
                        evaluated=len({net for net, _ in lanes}), required=len(nets),
                        outer_length_mm=round(over, 1),
                        over_gaps_mm=round(gaps, 2), centre_over_holes_mm=round(holes_mm, 2),
                        edge_over_clearance_holes_mm=round(edges, 2))
    return gate.close()


def return_path(layout: Layout) -> GateResult:
    """return_path.py's findings other than plain gaps (PCB-REFPLANE's own), as remarks: its
    stitching distance is a house value with no source."""
    from .return_path import STITCH_MM, analyze  # return_path imports this module
    board = layout.board
    gate = GateResult("PCB-RETURNPATH", "pair return path on filled copper: slots, stitching vias, open islands",
                      limits={"stitch_mm": STITCH_MM}, blocks=False)
    pairs = bool(board.diff_pairs)
    if not pairs and not any(p.poured and p.fill is not None for p in board.pours):
        gate.status, gate.note = "NOT_RUN", "no declared differential pair and no filled pour"
        return gate.close()
    traces, islands = analyze(board)
    for trace in traces:
        for finding in trace.findings:
            if "over a gap in the filled copper" not in finding.message:
                gate.add(finding)
    for finding in islands:
        gate.add(finding)
    unjudged = [f"{t.net} #{t.trace}: {t.note}" for t in traces if t.status == "NOT_RUN"]
    gate.numbers.update(pair_traces=len(traces), traces_not_run=len(unjudged), open_islands=len(islands))
    gate.note = "; ".join(unjudged)
    return gate.close()


# --------------------------------------------------------------------------- PCB-CLEARANCE


def clearance(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-CLEARANCE", "traces and vias keep the document's DRC clearances")
    values = {layer: board.clearances.get(layer, board.clearances.get(None, {}))
              for layer in layout.layers}
    if not any(values.values()) and board.class_clearance is None:
        return not_run(gate.id, gate.title, "the file has no DRC or net-class clearance")

    partner = {frozenset((pos, neg)): gap for pos, neg, gap in board.diff_pairs if gap > 0.0}

    def need(layer: int, a: str, b: str, nets: frozenset[str | None] = frozenset()) -> float:
        if nets in partner:
            return partner[nets]
        table = values.get(layer) or {}
        key = CLEARANCE_KEYS.get((min(a, b), max(a, b)), "TraceToTrace")
        found = table.get(key, table.get("TraceToTrace", board.class_clearance))
        return found if found is not None else 0.0

    worst = _Worst()
    reach = max([v for table in values.values() for v in table.values()]
                + [board.class_clearance or 0.0, *partner.values()])
    pairs = 0
    kinds: dict[str, int] = defaultdict(int)
    edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
    for layer in sorted(layout.layers):
        where = board.layer_name(layer)
        for a, b in layout.pairs(layer, reach):
            if not {"trace", "via", "shape"} & {a.kind, b.kind}:
                continue  # pad to pad is the footprint's own geometry
            if a.net is not None and a.net == b.net:
                continue
            pairs += 1
            limit = need(layer, a.kind, b.kind, frozenset((a.net, b.net)))
            gap = distance(a.shape, b.shape)
            if gap == 0.0 or gap < limit - CLEARANCE_ROUNDING_MM:
                kinds["-".join(sorted((a.kind, b.kind)))] += 1
                worst.add((where, *sorted((a.label, b.label))), Finding(
                    where, (a.label, b.label, a.net or "no net", b.net or "no net"),
                    "copper of two nets touches" if gap <= 0.0 else
                    "the two nets of a differential pair are closer than the pair's gap"
                    if frozenset((a.net, b.net)) in partner else
                    "copper of two nets is closer than the DRC clearance",
                    at=nearest_point(a.shape, b.shape), measured=gap, limit=limit))
        limit = need(layer, "trace", "trace")
        for item in layout.layers[layer][0] if edges else []:
            if item.kind not in ("trace", "via"):
                continue
            inside = all(point_in_polygon(p, board.outline) for p in item.shape.points)
            gap = min(distance(item.shape, Shape((p, q))) for p, q in edges)
            if not inside or gap < limit - 1e-9:
                worst.add((where, item.label, "outline"), Finding(
                    where, (item.label, "board outline"),
                    "copper is off the board" if not inside else
                    "copper is closer to the board edge than the trace clearance",
                    at=item.shape.centre(), measured=gap if inside else 0.0, limit=limit))
    gate.findings.extend(worst.found.values())
    gate.limits.update(drc={str(k): v for k, v in board.clearances.items()},
                       net_class_clearance_mm=board.class_clearance,
                       differential_pair_gap_mm=sorted(set(partner.values())),
                       outline="TraceToTrace of the layer: the file holds no edge clearance")
    gate.numbers.update(pairs_measured=pairs,
                        shorts=sum((f.measured or 0.0) <= 0.0 for f in worst.found.values()),
                        violations_by_kind=dict(sorted(kinds.items())))
    _reader_limits(gate, board)
    return gate.close()


# --------------------------------------------------------------------------- PCB-NATIVE


NATIVE_EVIDENCE = ("result.json", "evidence.json", "*.native-evidence.json")


def native(board: Board, folder: Path | None) -> GateResult:
    """Reads what `python -m diptrace_mcp.pcb_native_acceptance run` writes as its evidence."""
    gate = GateResult("PCB-NATIVE", "DipTrace's own DRC after a pour refill reports nothing")
    if folder is None:
        return not_run(gate.id, gate.title, "no native acceptance folder given (--native)")

    def fail(message: str) -> None:
        gate.add(Finding("native run", (), message))

    found = [path for pattern in NATIVE_EVIDENCE for path in sorted(folder.glob(pattern))]
    try:
        result = json.loads(found[0].read_text(encoding="utf-8")) if found else None
    except (OSError, ValueError) as error:
        fail(f"{found[0].name} cannot be read: {error}")
        return gate.close()
    if not isinstance(result, dict):
        fail("the evidence of a native run cannot be read: the folder holds none of "
             + ", ".join(NATIVE_EVIDENCE))
        return gate.close()
    # the board judged is the file the run opened or the file DipTrace saved after its DRC
    digest = board.source_sha256
    if digest not in (result.get("source_sha256"), result.get("project_sha256_before"),
                      result.get("output_xml_sha256")):
        fail("the run was made on another file: its recorded SHA-256 does not match")
    if result.get("completed") is not True:
        fail("the run did not complete")
    records = result.get("native_steps", [])
    if not isinstance(records, list):
        fail("native_steps must be a list")
        return gate.close()
    # The run posts the refill to DipTrace's menu and records it as "posted": it cannot see
    # the result. The board DipTrace saved shows it: every pour poured, its copper in the file.
    refilled = (digest == result.get("output_xml_sha256") and bool(board.pours)
                and all(pour.poured and pour.fill is not None for pour in board.pours))
    done = {"completed", "posted"} if refilled else {"completed"}
    steps = [str(step.get("name") or step.get("step") or "")
             for step in records if isinstance(step, dict)
             and step.get("status", "completed") in done]
    if not any("refill" in step or "Update All Copper Pours" in step for step in steps):
        fail("the run has no copper pour refill step")
    # The run names its DRC "pass" when it can read DipTrace's message. That message is drawn,
    # not text, and is recognised at one screen scaling only; otherwise the run says
    # "review_required". The board DipTrace saved after the DRC carries the result itself.
    status = str(result.get("drc_status"))
    saved = digest == result.get("output_xml_sha256") and board.stats["drc_done"]
    listed = board.stats["design_errors"]
    if saved and listed:
        fail(f"DipTrace's DRC left {listed} error(s) in the board it saved")
    elif status != "pass" and not (status == "review_required" and saved):
        fail(f"DipTrace DRC is '{status}', required 'pass'")
    gate.numbers.update(drc=status, steps=len(records), evidence=found[0].name,
                        errors_in_the_saved_board=listed if saved else None)
    return gate.close()


def _ring(pad: Pad) -> float:
    """Copper between the hole and the nearest edge of the land around it."""
    land = pad.shape
    if land.filled:
        edge = min(point_segment_distance(pad.at, a, b) for a, b in land.edges())
        edge = edge if land.contains(pad.at) else -edge
    else:
        edge = land.radius - point_segment_distance(pad.at, land.points[0], land.points[-1])
    return edge - pad.hole / 2.0


def fab(board: Board) -> GateResult:
    """The board's own DRC/LaySizes: what its maker can etch and drill."""
    gate = GateResult("PCB-FAB", "traces, drills and annular rings are within the "
                      "manufacturing minimums the board holds")
    if not board.sizes:
        return not_run(gate.id, gate.title, "the file holds no DRC/LaySizes")

    def strictest(key: str) -> float | None:
        values = [item[key] for item in board.sizes.values() if key in item]
        return max(values) if values else None

    min_drill, min_ring = strictest("MinDrill"), strictest("MinRing")
    short: Counter[str] = Counter()
    judged = 0
    for seg in board.segments:
        limit = (board.sizes.get(seg.layer) or board.sizes.get(None) or {}).get("MinTrace")
        judged += limit is not None
        if limit is not None and seg.width < limit - CLEARANCE_ROUNDING_MM:
            short["trace"] += 1
            gate.add(Finding(board.layer_name(seg.layer), (seg.label,),
                             "trace is narrower than the board's MinTrace", at=seg.a,
                             measured=seg.width, limit=limit))
    drills = [(at, size, owner) for at, size, owner in board.holes]
    drills += [(pad.at, pad.hole, pad.label) for pad in board.pads if pad.via and pad.drilled and pad.hole > 0]
    for at, size, owner in drills:
        judged += min_drill is not None
        if min_drill is not None and size < min_drill - CLEARANCE_ROUNDING_MM:
            short["drill"] += 1
            gate.add(Finding("board", (owner,), "hole is smaller than the board's MinDrill",
                             at=at, measured=size, limit=min_drill))
    ringed = [pad for pad in board.pads if pad.hole > 0]
    for pad in ringed:
        ring = _ring(pad)
        judged += min_ring is not None
        if min_ring is not None and ring < min_ring - CLEARANCE_ROUNDING_MM:
            short["ring"] += 1
            gate.add(Finding("board", (pad.label,), "annular ring is below the board's MinRing",
                             at=pad.at, measured=ring, limit=min_ring))
    gate.limits.update(min_trace={str(k): v.get("MinTrace") for k, v in board.sizes.items()},
                       min_drill=min_drill, min_ring=min_ring)
    holes = len(board.holes) + sum(p.via and p.drilled and p.hole > 0 for p in board.pads)
    gate.numbers.update(evaluated=judged, required=len(board.segments) + holes + sum(p.hole > 0 for p in board.pads))
    gate.numbers.update(segments=len(board.segments), holes=len(drills), rings=len(ringed),
                        vias_without_style=sum(p.via and p.hole <= 0 for p in board.pads),
                        **dict(short))
    return gate.close()


# --------------------------------------------------------------------------- PCB-FABLIMITS

# The house standard: JLCPCB's published limits (jlcpcb.com/capabilities/pcb-capabilities, read
# 2026-12-01), 1 oz outer copper. A value given per layer count applies to boards of more than two
# layers ("multilayer") or of one or two; a missing one is not checked. A rules file names another
# fab with "fab": {...} (the same keys) or none with "fab": "none".
JLCPCB_LIMITS: dict[str, Any] = {
    "name": "JLCPCB",
    "source": "jlcpcb.com/capabilities/pcb-capabilities, read 2026-12-01, 1 oz outer copper",
    "trace_mm": {"multilayer": 0.09, "two_layer": 0.10},
    "space_mm": {"multilayer": 0.09, "two_layer": 0.10},
    "via_drill_mm": {"multilayer": 0.15},     # 1-2 layers: not recorded
    "via_pad_mm": {"multilayer": 0.25},
    "via_pad_over_drill_mm": 0.10,
    "via_hole_to_trace_mm": 0.20,
    "via_hole_to_hole_mm": 0.20,
    "pth_hole_to_hole_mm": 0.45,
    "pth_hole_to_trace_mm": 0.28,
    "npth_hole_to_trace_mm": 0.20,
    "pad_to_trace_mm": 0.10,
    "smd_pad_to_pad_mm": 0.15,
    "pth_ring_mm": {"multilayer": 0.15, "two_layer": 0.18},
    "copper_to_edge_mm": 0.20,
    # standard price: a via drill under 0.2 mm, or of 0.2-0.25 mm with a pad under 0.45 mm, costs extra
    "paid_via": {"drill_below_mm": 0.2, "small_drill_up_to_mm": 0.25, "pad_below_mm": 0.45},
    # Minimum spacing between SMD parts by package (PCB-SPACING takes it between body outlines, owner 2026-12-20; the
    # page does not say what it is measured between): "chip" in a row is a chip of any size; a pair not listed keeps
    # BODY_GAP_MM.
    "part_spacing_source": "jlcpcb.com/help/article/minimum-spacing-for-smd-components, read 2026-12-20",
    "part_spacing_mm": [
        ["chip 0201/0402", "chip 0201/0402", 0.15], ["chip 0201/0402", "chip 0603/0805", 0.18],
        ["chip 0603/0805", "chip 0603/0805", 0.18], ["chip 0201/0402", "chip 1206", 0.25],
        ["chip 0603/0805", "chip 1206", 0.25], ["chip 1206", "chip 1206", 0.35],
        ["chip", "SOT", 0.2], ["chip", "SOP/SOIC", 0.4], ["chip", "QFP", 0.5], ["chip", "QFN", 1.0],
        ["chip", "BGA", 1.0],
        ["SOT", "SOT", 0.4], ["SOP/SOIC", "SOT", 0.4], ["SOP/SOIC", "SOP/SOIC", 0.5], ["SOP/SOIC", "BGA", 1.0],
        ["SOT", "BGA", 1.0], ["QFN", "QFN", 1.0], ["QFN", "QFP", 1.0], ["QFN", "SOP/SOIC", 1.0], ["QFN", "SOT", 1.0],
        ["QFP", "SOT", 1.0], ["QFP", "QFP", 1.25], ["QFP", "SOP/SOIC", 1.25], ["QFN", "BGA", 1.5], ["QFP", "BGA", 1.5],
        ["BGA", "BGA", 2.0],
    ],
}


def _fab_value(spec: dict[str, Any], key: str, multi: bool) -> float | None:
    """One of a fab's limits for a board of more than two layers (multi) or of one or two."""
    value = spec.get(key)
    if isinstance(value, dict):
        value = value.get("multilayer" if multi else "two_layer")
    return float(value) if isinstance(value, (int, float)) else None


def fab_limits(layout: Layout, rules: Path | None = None) -> GateResult:
    """The board against its fab's published limits, JLCPCB unless the rules file says otherwise.
    The board's own DRC values (PCB-CLEARANCE, PCB-FAB) do not stand in for them: a board drawn
    to 0.09 mm everywhere still puts a trace 0.18 mm from a via's hole."""
    board = layout.board
    data = _rules_data(rules) if rules is not None else {}
    spec = data.get("fab", JLCPCB_LIMITS)
    gate = GateResult("PCB-FABLIMITS", "the board is within its fab's published limits")
    if spec == "none":
        return not_run(gate.id, gate.title, 'the rules file names no fab ("fab": "none")')
    if not isinstance(spec, dict):
        gate.add(Finding("rules", (str(rules),), 'rules file cannot be used: "fab" is "none" or '
                         "a set of limits"))
        return gate.close()
    multi = len(board.layers) > 2

    def limit(key: str) -> float | None:
        return _fab_value(spec, key, multi)

    worst = _Worst()
    rounding = CLEARANCE_ROUNDING_MM

    def flag(rule: str, where: str, objects: tuple[str, ...], message: str, at: Point,
             measured: float, value: float) -> None:
        worst.add((rule, *sorted(objects)), Finding(where, objects, message, at=at,
                                                     measured=measured, limit=value))

    trace_min = limit("trace_mm")
    for seg in board.segments:
        if trace_min is not None and seg.width < trace_min - rounding:
            flag("trace", board.layer_name(seg.layer), (seg.label,), "trace is narrower than the "
                 "fab makes", seg.a, seg.width, trace_min)
    space, pad_trace, smd_smd = limit("space_mm"), limit("pad_to_trace_mm"), limit("smd_pad_to_pad_mm")
    reach = max(v or 0.0 for v in (space, pad_trace, smd_smd))
    for layer in sorted(layout.layers):
        where = board.layer_name(layer)
        for a, b in layout.pairs(layer, reach):
            kinds = {"trace" if k == "shape" else k for k in (a.kind, b.kind)}   # drawn copper: a trace's rules
            # pads of two parts keep their gap whatever their nets: two pads of one net that touch
            # are two parts on one spot, which no copper rule sees (C59 on C4, KVM modem 2026-12-02)
            if kinds == {"smd"} and a.ref.owner != b.ref.owner:
                rule, value, text = "smd_smd", smd_smd, "pads of two parts are closer than the fab allows"
            elif a.net is not None and a.net == b.net:
                continue
            elif kinds <= {"trace", "via"}:
                rule, value, text = "space", space, "copper of two nets is closer than the fab spaces it"
            elif "trace" in kinds:
                rule, value, text = "pad_trace", pad_trace, "a trace is closer to a pad than the fab allows"
            else:
                continue                      # a part's own pads, and holes below
            if value is None:
                continue
            gap = distance(a.shape, b.shape)
            if gap < value - rounding:
                flag(rule, where, (a.label, b.label), text, nearest_point(a.shape, b.shape), gap, value)

    # holes: a via's, a through-hole pad's, a footprint's unplated one
    holes: list[tuple[Point, float, str, str, str | None, str]] = []
    spans: dict[int, list[int]] = {}   # the layers a hole reaches, where they are not all: its place in `holes` -> them
    paid = 0
    cost = spec.get("paid_via") if isinstance(spec.get("paid_via"), dict) else {}
    lands: dict[str, list[Pad]] = defaultdict(list)   # a part's pads without a hole
    for pad in board.pads:
        if not pad.via and pad.hole <= 0:
            lands[pad.owner].append(pad)
    spots: set[tuple[str | None, float, float]] = set()
    for pad in board.pads:
        if pad.hole <= 0 or (pad.via and not pad.drilled):
            continue
        if pad.via:   # DipTrace writes a via's mark on every trace point that is on it: one hole
            spot = (pad.net, round(pad.at[0], 3), round(pad.at[1], 3))
            if pad.trace is not None and spot in spots:
                continue
            spots.add(spot)
        # a plated hole inside another pad of its part is that pad's thermal via, not a pin
        via = pad.via or any(distance(land.shape, pad.shape) <= 0.0 for land in lands[pad.owner])
        reached = [i for i, layer in enumerate(board.layers) if layer in (pad.layers or ())] if pad.via else []
        if reached:   # a blind or buried via is a hole from its first layer to its last
            spans[len(holes)] = board.layers[reached[0]:reached[-1] + 1]
        holes.append((pad.at, pad.hole / 2.0, "via" if via else "pth", pad.owner, pad.net, pad.label))
        if via:
            size = 2.0 * pad.shape.radius
            for key, value, measured, text in (
                    ("via_drill_mm", limit("via_drill_mm"), pad.hole, "via drill is smaller than the fab drills"),
                    ("via_pad_mm", limit("via_pad_mm"), size, "via pad is smaller than the fab makes"),
                    ("via_pad_over_drill_mm", limit("via_pad_over_drill_mm"), size - pad.hole,
                     "via pad is not wide enough over its drill")):
                if value is not None and measured < value - rounding:
                    flag(key, "board", (pad.label,), text, pad.at, measured, value)
            if cost and (pad.hole < cost.get("drill_below_mm", 0.0) - rounding or (
                    pad.hole <= cost.get("small_drill_up_to_mm", 0.0) + rounding
                    and size < cost.get("pad_below_mm", 0.0) - rounding)):
                paid += 1
        else:
            ring, value = _ring(pad), limit("pth_ring_mm")
            if value is not None and ring < value - rounding:
                flag("pth_ring", "board", (pad.label,), "annular ring is below what the fab makes",
                     pad.at, ring, value)
    plated = [(at, owner) for at, _r, _k, owner, _n, _l in holes]
    holes += [(at, size / 2.0, "npth", owner, None, f"{owner} hole") for at, size, owner in board.holes
              if not any(o == owner and math.dist(at, q) < 1e-3 for q, o in plated)]   # a pad's own
    to_trace = {"via": limit("via_hole_to_trace_mm"), "pth": limit("pth_hole_to_trace_mm"),
                "npth": limit("npth_hole_to_trace_mm")}
    for k, (at, radius, kind, owner, net, label) in enumerate(holes):
        value = to_trace[kind]
        if value is None:
            continue
        hole = Shape((at,), radius)
        for layer, (items, grid) in layout.layers.items():
            for j in grid.near(hole.box, value) if layer in spans.get(k, (layer,)) else ():
                item = items[j]
                if item.kind not in ("trace", "shape") or (net is not None and item.net == net):
                    continue
                gap = distance(hole, item.shape)
                if gap < value - rounding:
                    flag(f"{kind}_hole_trace", board.layer_name(layer), (label, item.label),
                         f"a trace is closer to a {kind.upper() if kind != 'via' else 'via'} hole "
                         "than the fab allows", at, gap, value)
    via_hole, pth_hole = limit("via_hole_to_hole_mm"), limit("pth_hole_to_hole_mm")
    cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    for k, (at, *_rest) in enumerate(holes):
        cells[(math.floor(at[0]), math.floor(at[1]))].append(k)
    for k, (at, radius, kind, owner, _net, label) in enumerate(holes):
        cx, cy = math.floor(at[0]), math.floor(at[1])
        for m in (m for i in (cx - 1, cx, cx + 1) for j in (cy - 1, cy, cy + 1)
                  for m in cells.get((i, j), ()) if m > k):
            at2, radius2, kind2, owner2, _net2, label2 = holes[m]
            if "via" in (kind, kind2):
                value = via_hole
            elif owner == owner2:
                continue                      # a part's own holes: its footprint
            else:
                value = pth_hole
            if value is None:
                continue
            gap = math.dist(at, at2) - radius - radius2
            if gap < value - rounding:
                flag("hole_hole", "board", (label, label2), "two holes are closer than the fab "
                     "drills them", at, gap, value)
    edge_min = limit("copper_to_edge_mm")
    edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
    for layer, (items, _grid) in layout.layers.items():
        for item in items if edges and edge_min is not None else []:
            if item.kind not in ("trace", "via", "shape"):
                continue                      # a connector's pads may meet the edge by design
            gap = min(distance(item.shape, Shape((p, q))) for p, q in edges)
            if gap < edge_min - rounding and all(point_in_polygon(q, board.outline)
                                                for q in item.shape.points):
                flag("edge", board.layer_name(layer), (item.label,), "copper is closer to the "
                     "board edge than the fab allows", item.shape.centre(), gap, edge_min)
    gate.findings.extend(worst.found.values())
    by_rule = Counter(key[0] for key in worst.found)
    gate.limits.update({k: v for k, v in spec.items() if k != "paid_via" and not k.startswith("part_spacing")},
                       layer_count="multilayer" if multi else "one or two layers")
    gate.numbers.update(vias_at_extra_cost=paid, **{f"under_{k}": n for k, n in sorted(by_rule.items())})
    return gate.close()


# Two-pin parts whose ends are interchangeable: a resistor, inductor or ferrite bead placed
# end for end is the same circuit. Capacitors and diodes are left out: some are polarised.
UNPOLARIZED_PREFIXES = ("R", "L", "FB")


def _swap_unpolarized(sch_nets: dict[str, set[tuple[str, str]]],
                      board_nets: dict[str, set[tuple[str, str]]]) -> list[str]:
    """Renumber, on the board, the two pads of an unpolarised part placed end for end."""
    sch_of = {pad: net for net, pads in sch_nets.items() for pad in pads}
    board_of = {pad: net for net, pads in board_nets.items() for pad in pads}
    pads_of: dict[str, list[str]] = defaultdict(list)
    for refdes, number in board_of:
        pads_of[refdes].append(number)
    swapped = []
    for refdes, numbers in sorted(pads_of.items()):
        letters = refdes.rstrip("0123456789")
        if letters not in UNPOLARIZED_PREFIXES or len(numbers) != 2:
            continue
        a, b = sorted(numbers)
        sa, sb = sch_of.get((refdes, a)), sch_of.get((refdes, b))
        ba, bb = board_of[(refdes, a)], board_of[(refdes, b)]
        if sa and sb and sa != sb and (ba, bb) == (sb, sa):
            board_nets[ba].discard((refdes, a))
            board_nets[bb].discard((refdes, b))
            board_nets[ba].add((refdes, b))
            board_nets[bb].add((refdes, a))
            swapped.append(refdes)
    return swapped


def netlist(board: Board, schematic: Path | Schematic | None, rules: Path | None = None) -> GateResult:
    """The board against its schematic: parts, values, and which pads are joined.

    Nets are compared by the pads they join, never by name: a renamed net is the same
    circuit. A net that joins fewer than two pads joins nothing and is left out.
    """
    gate = GateResult("PCB-NETLIST", "the board has the schematic's parts, values and "
                      "connections")
    if schematic is None:
        return not_run(gate.id, gate.title, "no schematic given (--schematic)")
    sch = schematic if isinstance(schematic, Schematic) else read_schematic(schematic)
    drawn_only = {str(name) for name in _rules_data(rules).get("no_footprint") or []}
    drawn_only |= set(sch.stats.get("not_for_board", ()))  # the project itself keeps these off the board
    sch_values: dict[str, str] = {}
    sch_nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    root, _open = hierarchy_nets(sch)
    for part in sch.parts.values():
        if part.port or part.hierarchy or part.refdes in drawn_only:
            continue
        sch_values.setdefault(part.refdes, part.value)
        sections = [p for p in sch.parts.values() if p.refdes == part.refdes and not p.port]
        pattern = next((sch.patterns[p.pattern][1] for p in sections
                        if p.pattern in sch.patterns), {})
        for pin in part.pins:
            if pin.net:
                # "25@" is pad number 25 on several pads (a connector's shell tabs)
                sch_nets[root(pin.net)].add(
                    (part.refdes, (pattern.get(pin.pad) or pin.number).rstrip("@")))
    board_values = dict(board.parts)
    for refdes, count in sorted(Counter(r for r, _ in board.parts).items()):
        if count > 1:
            gate.add(Finding("board", (refdes,), f"{count} components carry this RefDes",
                             measured=float(count)))
    for refdes in sorted(set(sch_values) - set(board_values)):
        gate.add(Finding("board", (refdes,), "part of the schematic is missing on the board"))
    board_nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for pad in board.pads:
        if pad.part and pad.net:
            board_nets[pad.net].add((pad.owner, pad.number.rstrip("@")))
    swapped = _swap_unpolarized(sch_nets, board_nets)
    netted = {owner for pads in board_nets.values() for owner, _ in pads}
    board_only = sorted(set(board_values) - set(sch_values))
    for refdes in board_only:
        if refdes in netted:  # an unconnected fiducial or mounting hole is no circuit
            gate.add(Finding("board", (refdes,), "board part with connected pads is not in "
                             "the schematic"))
    for refdes in sorted(set(sch_values) & set(board_values)):
        if sch_values[refdes].strip() != board_values[refdes].strip():
            gate.add(Finding("board", (refdes,), f"value is {board_values[refdes]!r} on the "
                             f"board, {sch_values[refdes]!r} in the schematic"))
    both = set(sch_values) & set(board_values)

    # A board pad that no schematic pin stands for (the partner pad of a flow-through line,
    # which the part joins inside itself) takes its net from the part, not from the drawing.
    drawn = {pad for pads in sch_nets.values() for pad in pads}
    drawn |= {(part.refdes,
               (sch.patterns.get(part.pattern, ("", {}))[1].get(pin.pad) or pin.number).rstrip("@"))
              for part in sch.parts.values() if not part.port and not part.hierarchy
              for pin in part.pins}

    def groups(nets: dict[str, set[tuple[str, str]]]) -> dict[frozenset[tuple[str, str]], str]:
        kept = {name: frozenset(p for p in pads if p[0] in both and p in drawn)
                for name, pads in nets.items()}
        return {pads: name for name, pads in sorted(kept.items()) if len(pads) > 1}

    sch_groups, board_groups = groups(sch_nets), groups(board_nets)
    board_net_of = {pad: name for pads, name in board_groups.items() for pad in pads}
    sch_net_of = {pad: name for pads, name in sch_groups.items() for pad in pads}

    def show(pads: frozenset[tuple[str, str]], net_of: dict[tuple[str, str], str]) -> str:
        return "; ".join(f"{r}.{n}->{net_of.get((r, n), 'no net')}" for r, n in sorted(pads)[:8])

    for pads, name in sch_groups.items():
        if pads not in board_groups:
            gate.add(Finding("board", (name,), "the board joins these pads differently: "
                             + show(pads, board_net_of), measured=float(len(pads))))
    for pads, name in board_groups.items():
        if pads not in sch_groups and not any(pad in sch_net_of for pad in pads):
            gate.add(Finding("board", (name,), "the board joins pads the schematic leaves "
                             "unconnected: " + show(pads, sch_net_of),
                             measured=float(len(pads))))
    gate.numbers.update(
        schematic_parts=len(sch_values), board_parts=len(board_values),
        board_only_unconnected=sum(r not in netted for r in board_only),
        schematic_nets=len(sch_groups), board_nets=len(board_groups),
        renamed_nets=sum(board_groups[p] != n for p, n in sch_groups.items() if p in board_groups),
        swapped_unpolarized=swapped,
        schematic_only_by_decision=sorted(drawn_only))
    return gate.close()


def _numbers(spec: Any) -> list[str]:
    """Pad numbers of a land-pattern group: a list, or "1-17", "18-21,43"."""
    if isinstance(spec, list):
        return [str(n) for n in spec]
    found: list[str] = []
    for part in str(spec).split(","):
        first, _, last = part.strip().partition("-")
        found += [str(n) for n in range(int(first), int(last) + 1)] if last else [first]
    return found


@dataclass(frozen=True)
class _Land:
    """One pad of a data sheet's land pattern, in the data sheet's own axes."""

    centre: Point
    size: tuple[float, float]
    paste: Any  # None: not given; "pad": the pad itself; "none"; [[x, y, w, h], ...] windows
    vias: dict[str, Any] | None  # {"drill", "at": [[x, y], ...], "optional"}


def _lands(record: dict[str, Any]) -> dict[str, _Land]:
    lands: dict[str, _Land] = {}
    for group in record.get("pads") or []:
        (x, y), (dx, dy) = group["at"], group.get("pitch", (0.0, 0.0))
        for i, number in enumerate(_numbers(group["numbers"])):
            lands[number] = _Land((x + i * dx, y + i * dy), (float(group["size"][0]),
                                  float(group["size"][1])), group.get("paste"),
                                  group.get("thermal_vias"))
    return lands


def _fit(pairs: list[tuple[Point, Point]]) -> tuple[Callable[[Point], Point], float]:
    """The placement that best lays the data sheet's pads (a) on the part's (b): a turn by
    any angle, mirrored or not, and a shift. Returns the map from board axes back to the
    data sheet's, and the largest distance left between a pad and its place."""
    best: tuple[float, Callable[[Point], Point]] | None = None
    for mirror in (False, True):
        a = [((-p[0] if mirror else p[0]), p[1]) for p, _ in pairs]
        b = [q for _, q in pairs]
        ca = (sum(p[0] for p in a) / len(a), sum(p[1] for p in a) / len(a))
        cb = (sum(q[0] for q in b) / len(b), sum(q[1] for q in b) / len(b))
        dot = sum((p[0] - ca[0]) * (q[0] - cb[0]) + (p[1] - ca[1]) * (q[1] - cb[1])
                  for p, q in zip(a, b, strict=True))
        cross = sum((p[0] - ca[0]) * (q[1] - cb[1]) - (p[1] - ca[1]) * (q[0] - cb[0])
                    for p, q in zip(a, b, strict=True))
        turn = math.atan2(cross, dot) if len(a) > 1 else 0.0
        c, s = math.cos(turn), math.sin(turn)
        left = max(math.dist((cb[0] + (p[0] - ca[0]) * c - (p[1] - ca[1]) * s,
                              cb[1] + (p[0] - ca[0]) * s + (p[1] - ca[1]) * c), q)
                   for p, q in zip(a, b, strict=True))

        def back(q: Point, ca: Point = ca, cb: Point = cb, c: float = c, s: float = s,
                 mirror: bool = mirror) -> Point:
            dx, dy = q[0] - cb[0], q[1] - cb[1]
            x, y = ca[0] + dx * c + dy * s, ca[1] - dx * s + dy * c
            return (-x if mirror else x, y)

        if best is None or left < best[0]:
            best = (left, back)
    assert best is not None
    return best[1], best[0]


def _box_back(shape: Shape, back: Callable[[Point], Point]) -> tuple[Point, tuple[float, float]]:
    """Centre and size of a shape in the data sheet's axes."""
    x0, y0, x1, y1 = box_of([back(p) for p in shape.points], shape.radius)
    return ((x0 + x1) / 2.0, (y0 + y1) / 2.0), (x1 - x0, y1 - y0)


def _same(at: Point, size: tuple[float, float], want: Point, want_size: tuple[float, float],
          tol: float) -> bool:
    return (math.dist(at, want) <= tol and abs(size[0] - want_size[0]) <= tol
            and abs(size[1] - want_size[1]) <= tol)


def land_pattern(board: Board, rules: Path | None) -> GateResult:
    """Every part with LAND_MIN_PADS pads or more is built on its data sheet's land pattern."""
    gate = GateResult("PCB-LANDPATTERN", "every part sits on the land pattern its data sheet "
                      "recommends: pads, vias in its pads, stencil openings")
    data = _rules_data(rules)
    records = data.get("land_patterns") or {}
    exempt = data.get("land_pattern_exempt") or {}
    tol = LAND_TOLERANCE_MM + CLEARANCE_ROUNDING_MM
    gate.limits.update(tolerance_mm=LAND_TOLERANCE_MM, min_pads=LAND_MIN_PADS)
    by_part: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.part:
            by_part[pad.owner].append(pad)
    covered: set[str] = set()
    checked = 0
    for name, record in records.items():
        if not str(record.get("source") or "").strip():
            gate.add(Finding("rules", (name,), "the land pattern names no data sheet page as "
                             "its source"))
        lands = _lands(record)
        for refdes in record.get("parts") or []:
            covered.add(refdes)
            pads = {p.number: p for p in by_part.get(refdes, [])}
            if not pads:
                gate.add(Finding("board", (refdes, name), "the part is not on the board"))
                continue
            checked += 1
            for number in sorted(set(lands) ^ set(pads)):
                where = "the data sheet has no such pad" if number in pads else "pad is missing"
                gate.add(Finding("board", (refdes, name), f"pad {number}: {where}"))
            common = sorted(set(lands) & set(pads))
            if not common:
                continue
            back, left = _fit([(lands[n].centre, pads[n].at) for n in common])
            for number in common:
                land, pad = lands[number], pads[number]
                where = board.layer_name(next(iter(pad.layers))) if pad.layers else "board"
                at, size = _box_back(pad.shape, back)
                if not _same(at, size, land.centre, land.size, tol):
                    gate.add(Finding(where, (refdes, name), f"pad {number} is {size[0]:.3f} x "
                                     f"{size[1]:.3f} at ({at[0]:.3f}, {at[1]:.3f}); the data "
                                     f"sheet: {land.size[0]:g} x {land.size[1]:g} at "
                                     f"({land.centre[0]:g}, {land.centre[1]:g})", pad.at,
                                     math.dist(at, land.centre), LAND_TOLERANCE_MM))
                _land_paste(gate, where, refdes, name, number, land, pad, back, tol)
                _land_vias(gate, board, where, refdes, name, number, land, pad, back, tol)
            gate.numbers.setdefault("fit_mm", {})[refdes] = round(left, 4)
    for refdes, pads in sorted(by_part.items()):
        if len(pads) < LAND_MIN_PADS or refdes in covered:
            continue
        if str(exempt.get(refdes) or "").strip():
            continue
        gate.add(Finding("board", (refdes,), f"{len(pads)} pads, no land pattern taken from its "
                         "data sheet: record the data sheet's recommended land pattern in the "
                         "rules file ('land_patterns'), or the reason it has none "
                         "('land_pattern_exempt')"))
    gate.numbers.update(parts_checked=checked, exempt=len(exempt))
    return gate.close()


def _land_paste(gate: GateResult, where: str, refdes: str, name: str, number: str, land: _Land,
                pad: Pad, back: Callable[[Point], Point], tol: float) -> None:
    if land.paste is None:
        return
    if land.paste == "none":
        want: list[tuple[Point, tuple[float, float]]] = []
    elif land.paste == "pad":
        want = [(land.centre, land.size)]
    else:
        want = [((float(w[0]), float(w[1])), (float(w[2]), float(w[3]))) for w in land.paste]
    have = [_box_back(opening, back) for opening in pad.paste]
    unmatched = list(have)
    for at, size in want:
        hit = next((h for h in unmatched if _same(h[0], h[1], at, size, tol)), None)
        if hit is None:
            gate.add(Finding(where, (refdes, name), f"pad {number}: no stencil opening "
                             f"{size[0]:g} x {size[1]:g} at ({at[0]:g}, {at[1]:g}) as the data "
                             "sheet's stencil has", pad.at))
        else:
            unmatched.remove(hit)
    for at, size in unmatched:
        gate.add(Finding(where, (refdes, name), f"pad {number}: stencil opening {size[0]:.3f} x "
                         f"{size[1]:.3f} at ({at[0]:.3f}, {at[1]:.3f}) is not in the data "
                         "sheet's stencil", pad.at))


def _land_vias(gate: GateResult, board: Board, where: str, refdes: str, name: str, number: str,
               land: _Land, pad: Pad, back: Callable[[Point], Point], tol: float) -> None:
    """A via inside a pad sits where the data sheet puts one, with its drill."""
    x0, y0, x1, y1 = pad.shape.box
    inside = [v for v in board.pads
              if ((v.via and v.drilled) or (v.owner == refdes and v.hole > 0.0 and v is not pad))
              and x0 < v.at[0] < x1 and y0 < v.at[1] < y1
              and (pad.shape.radius > 0.0 or point_in_polygon(v.at, pad.shape.points))]
    spec = land.vias or {}
    places = [(float(p[0]), float(p[1])) for p in spec.get("at") or []]
    drill = float(spec.get("drill") or 0.0)
    free = list(places)
    for via in inside:
        at = back(via.at)
        hit = next((p for p in free if math.dist(p, at) <= tol), None)
        if hit is None:
            gate.add(Finding(where, (refdes, name, via.label), f"via in pad {number} at "
                             f"({at[0]:.3f}, {at[1]:.3f}): the data sheet puts no via there",
                             via.at))
            continue
        free.remove(hit)
        if abs(via.hole - drill) > tol:
            gate.add(Finding(where, (refdes, name, via.label), f"via in pad {number}: drill "
                             f"{via.hole:g}, the data sheet's {drill:g}", via.at, via.hole, drill))
    if free and not spec.get("optional") and inside:
        gate.add(Finding(where, (refdes, name), f"pad {number}: {len(free)} of the data sheet's "
                         f"{len(places)} vias are missing", pad.at))
    if free and not spec.get("optional") and not inside and places:
        gate.add(Finding(where, (refdes, name), f"pad {number}: none of the data sheet's "
                         f"{len(places)} vias", pad.at))


def _thermal_pads(board: Board, data: dict[str, Any]) -> list[tuple[str, Pad]]:
    """(land pattern name, pad) for every pad whose recorded land pattern gives thermal vias."""
    found = []
    for name, record in (data.get("land_patterns") or {}).items():
        numbers = {n for g in record.get("pads") or [] if g.get("thermal_vias")
                   for n in _numbers(g["numbers"])}
        found += [(name, p) for p in board.pads
                  if not p.via and p.owner in (record.get("parts") or []) and p.number in numbers]
    return found


def via_in_pad(board: Board, rules: Path | None) -> GateResult:
    """No via drilled in, or against, a pad that is soldered (has a stencil opening): solder
    runs down the drill and leaves the joint dry. A data sheet's thermal vias are
    PCB-LANDPATTERN's to judge."""
    gate = GateResult("PCB-VIAINPAD", "no via in or against a soldered pad, except where its "
                      "data sheet puts one")
    listed = {(p.owner, p.number) for _, p in _thermal_pads(board, _rules_data(rules))}
    pads = [p for p in board.pads if not p.via and not p.through and p.paste
            and (p.owner, p.number) not in listed]
    grid = Grid(2.0)
    for p in pads:
        grid.add(p.shape.box)
    drilled = [v for v in board.pads if v.via and v.drilled]
    looked = 0
    for v in drilled:
        looked += 1
        for i in grid.near(v.shape.box, VIA_PAD_WEB_MM):
            p = pads[i]
            gap = distance(v.shape, p.shape)
            if gap >= VIA_PAD_WEB_MM - CLEARANCE_ROUNDING_MM:
                continue
            where = board.layer_name(next(iter(p.layers))) if p.layers else "board"
            what = ("via in the pad: solder runs down its drill" if gap <= 0.0 else
                    "via against the pad: no solder-mask web between them")
            gate.add(Finding(where, (p.label, v.label), what, v.at, max(gap, 0.0), VIA_PAD_WEB_MM))
    # A test point (a part of one unsoldered pad) is where a probe lands: not on a hole.
    pads_of: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.part:
            pads_of[p.owner].append(p)
    probes = [ps[0] for ps in pads_of.values() if len(ps) == 1 and not ps[0].paste and ps[0].hole <= 0]
    for v in drilled:
        for p in probes:
            if distance(v.shape, p.shape) <= 0.0 and (p.layers is None or p.layers & set(board.layers)):
                where = board.layer_name(next(iter(p.layers))) if p.layers else "board"
                gate.add(Finding(where, (p.label, v.label), "via in a test point: the probe lands "
                                 "on its hole", v.at, 0.0, 0.0))
    gate.limits.update(web_mm=VIA_PAD_WEB_MM)
    gate.numbers.update(evaluated=looked, required=sum(p.via and p.drilled for p in board.pads))
    gate.numbers.update(vias=len(drilled), soldered_pads=len(pads), thermal_pads_left_out=len(listed),
                        test_points=len(probes))
    return gate.close()


def thermal(board: Board, rules: Path | None) -> GateResult:
    """Under a thermal pad (a pad whose data sheet gives it vias) every copper layer holds only
    copper of the pad's net, and every via of the pad finds that net's copper on every layer."""
    gate = GateResult("PCB-THERMAL", "under a thermal pad every layer is its net's copper, "
                      "stitched by its vias")
    pads = _thermal_pads(board, _rules_data(rules))
    for name, pad in pads:
        x0, y0, x1, y1 = pad.shape.box
        m = THERMAL_MARGIN_MM
        zone = Shape(((x0 - m, y0 - m), (x1 + m, y0 - m), (x1 + m, y1 + m), (x0 - m, y1 + m)), filled=True)
        objects = (pad.owner, f"pad {pad.number}", name)
        for layer in board.layers:
            lname = board.layer_name(layer)
            foreign = {s.net for s in board.segments if s.layer == layer and s.net != pad.net
                       and box_gap(s.shape.box, zone.box) <= 0.0 and distance(s.shape, zone) <= 0.0}
            foreign |= {p.net or "no net" for p in board.pads if p.on(layer) and p.net != pad.net
                        and p is not pad and box_gap(p.shape.box, zone.box) <= 0.0
                        and distance(p.shape, zone) <= 0.0}
            for net in sorted(foreign):
                gate.add(Finding(lname, objects + (net,), f"copper of {net} under the thermal pad",
                                 pad.at))
            samples = [(x, y) for x in _steps(x0, x1) for y in _steps(y0, y1)]
            for pour in board.pours:
                if pour.layer != layer or not pour.poured or pour.net == pad.net:
                    continue
                if pour.fill is not None:
                    covered = any(pour.fill.island_at(q) is not None for q in samples)
                else:
                    covered = len(pour.outline) > 2 and any(point_in_polygon(q, pour.outline)
                                                            for q in samples)
                if covered:
                    gate.add(Finding(lname, objects + (pour.net or "no net",),
                                     f"a pour of {pour.net} under the thermal pad", pad.at))
            vias = [v for v in board.pads if v.via and v.drilled and v.net == pad.net
                    and x0 < v.at[0] < x1 and y0 < v.at[1] < y1]
            own = [s.shape for s in board.segments if s.layer == layer and s.net == pad.net]
            own += [p.shape for p in board.pads if p.on(layer) and p.net == pad.net and not p.via]
            fills = [po.fill for po in board.pours
                     if po.layer == layer and po.poured and po.net == pad.net and po.fill is not None]
            for v in vias:
                if any(distance(v.shape, s) <= CONTACT_TOLERANCE_MM for s in own):
                    continue
                if any(f.islands_of(v.shape, CONTACT_TOLERANCE_MM) for f in fills):
                    continue
                if not fills and any(po.layer == layer and po.net == pad.net and po.poured
                                     and point_in_polygon(v.at, po.outline) for po in board.pours):
                    continue
                gate.add(Finding(lname, objects + (v.label,), f"the via stitches no {pad.net} "
                                 "copper on this layer", v.at))
        # the heat leaves through the far side's copper: bare under the pad, not under solder mask (owner,
        # 2026-12-16: "что бы там была открытая медь всегда")
        if pad.layers and len(board.layers) > 1:
            far = board.layers[-1] if board.layers[0] in pad.layers else board.layers[0]
            through = [v for v in board.pads if v.via and v.drilled and v.net == pad.net
                       and x0 < v.at[0] < x1 and y0 < v.at[1] < y1]
            masked = [v for v in through if not any(on == far and point_in_polygon(v.at, area.points)
                                                    for on, area in board.mask_openings)]
            if masked:
                gate.add(Finding(board.layer_name(far), objects, f"solder mask covers the copper under the thermal "
                                 f"pad: no mask opening over {len(masked)} of its {len(through)} via(s)", pad.at,
                                 float(len(masked)), 0.0))
    gate.limits.update(margin_mm=THERMAL_MARGIN_MM)
    gate.numbers.update(thermal_pads=len(pads), pour_fill=_fill_used(board))
    return gate.close()


def _steps(a: float, b: float, step: float = 0.1) -> list[float]:
    n = max(1, int((b - a) / step))
    return [a + (b - a) * (i + 0.5) / n for i in range(n)]


def stub(layout: Layout) -> GateResult:
    """Every end of a trace lands on copper of its net: a pad, a via, another trace, or the poured
    fill of its net's pour (a tap into the plane is a connection). An end on none of these is a
    tail left behind by a removed via or trace."""
    gate = GateResult("PCB-STUB", "no trace ends in the air")
    board = layout.board
    fills = defaultdict(list)
    for pour in board.pours:
        if pour.poured and pour.net:
            fills[(pour.net, pour.layer)].append(pour)
    traces: dict[int, list[Segment]] = defaultdict(list)
    for seg in board.segments:
        traces[seg.trace].append(seg)
    def via_meets(via: Pad, trace_id: int) -> bool:
        """Does copper of the via's net other than this trace meet the via on some layer?"""
        for layer, (items, grid) in layout.layers.items():
            for j in grid.near(via.shape.box, 0.05):
                c = items[j]
                if c.net != via.net or c.ref is via or (c.kind == "trace" and c.ref.trace == trace_id):
                    continue
                if c.kind == "via" and c.ref.trace == trace_id:
                    continue
                if distance(via.shape, c.shape) <= CONTACT_TOLERANCE_MM:
                    return True
            for pour in fills[(via.net, layer)]:
                if (pour.fill.islands_of(via.shape, CONTACT_TOLERANCE_MM) if pour.fill is not None
                        else len(pour.outline) > 2 and point_in_polygon(via.at, pour.outline)):
                    return True
        return False

    ends = 0
    for trace_id, segs in traces.items():
        for end, seg, chain in ((segs[0].a, segs[0], segs), (segs[-1].b, segs[-1], segs[::-1])):
            ends += 1
            tip = Shape((end,), seg.width / 2.0)
            # the trace's own copper within a width of the end is the end itself: a last segment shorter than
            # the trace is wide leaves the one before it under the tip
            own, run = [], 0.0
            for s in chain:
                own.append(s)
                run += math.dist(s.a, s.b)
                if run > seg.width:
                    break
            items, grid = layout.layers[seg.layer]
            landed = False
            for j in grid.near(tip.box, 0.05):
                c = items[j]
                if c.net != seg.net or c.ref is seg:
                    continue
                if c.kind == "trace" and c.ref.trace == trace_id:
                    if end in (c.ref.a, c.ref.b) or any(c.ref is s for s in own):
                        continue                    # its own neighbour segment
                if c.kind == "via" and c.ref.trace == trace_id and not via_meets(c.ref, trace_id):
                    continue                        # its own via, and nothing else meets it
                if distance(tip, c.shape) <= CONTACT_TOLERANCE_MM:   # the end's copper meets it
                    landed = True
                    break
            if not landed:
                for pour in fills[(seg.net, seg.layer)]:
                    if (pour.fill.islands_of(tip, CONTACT_TOLERANCE_MM) if pour.fill is not None
                            else len(pour.outline) > 2 and point_in_polygon(end, pour.outline)):
                        landed = True
                        break
            if not landed:
                gate.add(Finding(board.layer_name(seg.layer), (seg.label,),
                                 "trace end on nothing of its net: a stub", end))
    gate.numbers.update(trace_ends=ends, pour_fill=_fill_used(board),
                        evaluated=ends, required=2 * len({s.trace for s in board.segments}))
    return gate.close()


# --------------------------------------------------------------------------- PCB-APPENDIX

APPENDIX_OVERHANG_MM = 0.01  # a trace's tip past the pad it ends on; less is file rounding


def _cut_segments(touch: dict[int, set[int]], first: int, last: int,
                  is_pad: Callable[[int], bool]) -> set[int]:
    """Segment nodes (first <= node < last) whose removal splits the pads of their piece of
    copper apart: Tarjan's cut vertices, with the pads counted below each one."""
    disc: dict[int, int] = {}
    low: dict[int, int] = {}
    pads: dict[int, int] = {}
    needed: set[int] = set()
    for root in list(touch):
        if root in disc:
            continue
        cut_off: dict[int, list[int]] = defaultdict(list)  # node -> the children it cuts off
        disc[root] = low[root] = len(disc)
        pads[root] = is_pad(root)
        stack: list[tuple[int, int | None, Iterator[int]]] = [(root, None, iter(touch[root]))]
        while stack:
            node, parent, rest = stack[-1]
            for nxt in rest:
                if nxt == parent:
                    continue
                if nxt in disc:
                    low[node] = min(low[node], disc[nxt])
                    continue
                disc[nxt] = low[nxt] = len(disc)
                pads[nxt] = is_pad(nxt)
                stack.append((nxt, node, iter(touch.get(nxt, ()))))
                break
            else:
                stack.pop()
                if parent is not None:
                    low[parent] = min(low[parent], low[node])
                    pads[parent] += pads[node]
                    if low[node] >= disc[parent]:
                        cut_off[parent].append(node)
        for node, children in cut_off.items():
            if first <= node < last:
                below = [pads[c] for c in children]
                parts = sum(1 for n in below if n) + (pads[root] - sum(below) > 0)
                if parts >= 2:
                    needed.add(node)
    return needed


def _covered(seg: Segment, others: list[Shape]) -> bool:
    """The trace's copper lies wholly inside other copper: every point of its outline, 0.01 mm
    apart, is inside one of the shapes (the pad it runs into, the traces it turns between)."""
    r = max(seg.width / 2.0 - CONTACT_TOLERANCE_MM, 0.0)
    (ax, ay), (bx, by) = seg.a, seg.b
    length = math.dist(seg.a, seg.b)
    ux, uy = ((bx - ax) / length, (by - ay) / length) if length else (1.0, 0.0)
    rim = [(e[0] + r * math.cos(t), e[1] + r * math.sin(t)) for e in (seg.a, seg.b)
           for t in (2.0 * math.pi * k / 24 for k in range(24))]
    steps = max(1, math.ceil(length / 0.01))
    rim += [(ax + (bx - ax) * k / steps + side * -uy * r, ay + (by - ay) * k / steps + side * ux * r)
            for k in range(steps + 1) for side in (-1.0, 0.0, 1.0)]
    return all(any(distance(Shape((q,)), shape) <= 0.0 for shape in others) for q in rim)


def appendix(layout: Layout) -> GateResult:
    """Copper with no electrical job. (a) A trace, or a chain of traces, whose removal leaves every
    pad-to-pad connection of its net as it is and that taps no pour of its net (through the traces
    and vias it joins without passing a pad): dead ends, pieces from a pad back to it, second
    paths. (b) The tip of a
    trace past the pad or via it ends on, touching nothing else. (c) A via that at most one trace
    reaches and that joins no pour and no copper of its net on another layer. PCB-STUB passes these:
    their ends lie on copper of their own net."""
    board = layout.board
    gate = GateResult("PCB-APPENDIX", "no copper without a job: no trace that joins nothing new, "
                      "no overhang past a pad, no orphan via",
                      limits={"overhang_mm": APPENDIX_OVERHANG_MM,
                              "contact_tolerance_mm": CONTACT_TOLERANCE_MM})
    first, last = len(board.pads), layout.node_count
    nets = {s.net for s in board.segments} | {p.net for p in board.pads if p.via and p.net}
    touch = _net_copper(layout, nets)

    def is_pad(node: int) -> bool:
        return node < first and board.pads[node].part

    def is_via(node: int) -> bool:
        return node < first and board.pads[node].via

    def seg(node: int) -> Segment:
        return board.segments[node - first]

    # (a) Traces, whole or from one end, that can go without splitting any pads their net joins.
    # A trace joins a pad or via where its centre line reaches it: copper that only grazes one (a
    # trace that leaves a pad, turns and runs on along its edge) does not stand in for the trace
    # that enters it. A run of traces and vias that reaches a pour or plane of its net without
    # passing a pad taps it and is left alone. Pieces are taken one after another, each tested with
    # those before it gone, so that of two paths between the same pads only one is called spare.
    copper = touch
    touch = defaultdict(set)
    for n, near in copper.items():
        for m in near:
            a, b = (n, m) if n >= m else (m, n)   # a: the segment, if one is
            if first <= a < last and b < first and distance(
                    Shape(tuple(dict.fromkeys((seg(a).a, seg(a).b)))), board.pads[b].shape) > CONTACT_TOLERANCE_MM:
                continue
            touch[n].add(m)
    cut = _cut_segments(touch, first, last, is_pad)
    run = list(range(last))

    def root(n: int) -> int:
        while run[n] != n:
            run[n] = run[run[n]]
            n = run[n]
        return n

    for n in range(last):
        if n >= first or is_via(n):
            for m in touch.get(n, ()):
                if m < last and (m >= first or is_via(m)):
                    run[root(n)] = root(m)
    # a pour, or copper drawn on the layer (a shape of the net): either is a plane to tap
    tapping = {root(n) for n in range(last) if (n >= first or is_via(n))
               and any(m >= last or (m < first and board.pads[m].copper) for m in touch.get(n, ()))}
    piece_of: dict[int, int] = {}   # node -> its piece of copper, before anything is taken away
    for n in list(touch):
        if n not in piece_of:
            stack = [n]
            while stack:
                m = stack.pop()
                if m not in piece_of:
                    piece_of[m] = n
                    stack += touch.get(m, ())

    def splits(removed: set[int]) -> bool:
        seen, parts = set(removed), Counter()
        for begin in {m for n in removed for m in touch.get(n, ())} - removed:
            if begin in seen:
                continue
            found, stack = False, [begin]
            while stack:
                node = stack.pop()
                if node not in seen:
                    seen.add(node)
                    found = found or is_pad(node)
                    stack += touch.get(node, ())
            parts[piece_of[begin]] += found
        return any(n >= 2 for n in parts.values())

    by_trace: dict[int, list[int]] = defaultdict(list)
    for offset, item in enumerate(board.segments):
        by_trace[item.trace].append(first + offset)
    removed: dict[str, set[int]] = defaultdict(set)
    taps = hidden = 0
    for nodes in by_trace.values():
        net = seg(nodes[0]).net
        if {root(n) for n in nodes} & tapping:
            taps += 1
            continue
        if nodes[0] in cut and nodes[-1] in cut:
            continue
        gone = removed[net]
        if not splits(gone | set(nodes)):
            piece = list(nodes)
        else:
            ends = []
            for ordered in (nodes, nodes[::-1]):
                taken: list[int] = []
                for n in ordered:
                    if n in cut or splits(gone | set(taken) | {n}):
                        break
                    taken.append(n)
                ends.append(taken)
            piece = max(ends, key=lambda k: sum(seg(n).length for n in k))
        # a piece wholly inside the copper it touches (the end of a trace run in to a pad's middle)
        # adds no copper and is no appendix
        shown = [n for n in piece if not _covered(seg(n), [
            board.pads[m].shape if m < first else seg(m).shape
            for m in touch.get(n, ()) if m < last and m not in piece])]
        hidden += len(piece) - len(shown)
        if not shown:
            continue
        gone |= set(shown)
        segs = sorted((seg(n) for n in shown), key=lambda x: (-x.length, x.trace))
        lands = sorted({board.pads[m].label for n in shown for m in touch.get(n, ()) if m < first})
        said = ", ".join(lands[:3]) + (" ..." if len(lands) > 3 else "") or "nothing else"
        length = sum(x.length for x in segs)
        whole = "the whole trace" if len(shown) == len(nodes) else f"{len(shown)} segment(s) of the trace"
        gate.add(Finding(board.layer_name(segs[0].layer), (net, segs[0].label),
                         f"{whole}, {length:.2f} mm, join(s) nothing the net does not join without "
                         f"it: it touches {said}", at=_mid(segs[0]), measured=length, limit=0.0))
    spare = sum(len(v) for v in removed.values())

    # (b) the tip of a trace past the pad or via it ends on
    fills: dict[tuple[str, int], list[Any]] = defaultdict(list)
    for item in board.pours:
        if item.poured and item.net and item.fill is not None:
            fills[(item.net, item.layer)].append(item.fill)
    traces: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        traces[s.trace].append(s)
    overhangs = 0
    for trace_id, segs in traces.items():
        for s, end, back in ((segs[0], segs[0].a, segs[0].b), (segs[-1], segs[-1].b, segs[-1].a)):
            step = math.dist(end, back)
            if step <= 0.0:
                continue
            r = s.width / 2.0
            tip = Shape(((end[0] + (end[0] - back[0]) / step * r, end[1] + (end[1] - back[1]) / step * r),))
            items, grid = layout.layers[s.layer]
            spot = Shape((end,))
            under = [c for j in grid.near(spot.box, CONTACT_TOLERANCE_MM) if (c := items[j]).kind != "trace"
                     and c.net == s.net and distance(spot, c.shape) <= CONTACT_TOLERANCE_MM]
            if not under or any(c.net == s.net and not (c.kind == "trace" and c.ref.trace == trace_id)
                                and distance(tip, c.shape) <= CONTACT_TOLERANCE_MM
                                for j in grid.near(tip.box, CONTACT_TOLERANCE_MM) for c in [items[j]]):
                continue
            if any(f.island_at(tip.points[0]) is not None for f in fills[(s.net, s.layer)]):
                continue
            past = min(distance(tip, c.shape) for c in under)
            if past > APPENDIX_OVERHANG_MM:
                overhangs += 1
                gate.add(Finding(board.layer_name(s.layer), (s.net, s.label, under[0].label),
                                 f"trace runs {past:.3f} mm past the edge of {under[0].label} it "
                                 "ends on, into nothing", at=tip.points[0], measured=past,
                                 limit=APPENDIX_OVERHANG_MM))

    # (c) a via that at most one trace reaches and that joins no pour and no other layer
    orphans = 0
    for node, via in enumerate(board.pads):
        if not (via.via and via.drilled and via.net in nets):
            continue
        near = copper.get(node, set())
        if any(n >= last or (n < first and board.pads[n].copper) for n in near):
            continue
        reaching = {seg(n).trace for n in near if first <= n < last}
        layers = {seg(n).layer for n in near if first <= n < last}
        for n in near:
            if n < first:
                layers |= set(board.layers) if board.pads[n].layers is None else set(board.pads[n].layers)
        if len(reaching) <= 1 and len(layers) < 2:
            orphans += 1
            gate.add(Finding("board", (via.net or "no net", via.label),
                             f"via joins nothing: {len(reaching)} trace(s) reach it, on "
                             f"{'+'.join(board.layer_name(x) for x in sorted(layers)) or 'no layer'} "
                             "only, and it touches no pour", at=via.at, measured=float(len(reaching)),
                             limit=2.0))
    gate.numbers.update(segments=len(board.segments), pour_fill=_fill_used(board), spare_segments=spare,
                        spare_inside_other_copper=hidden, traces_that_tap_a_pour=taps,
                        overhangs=overhangs, orphan_vias=orphans)
    return gate.close()


# --------------------------------------------------------------------------- PCB-PADENTRY

PADENTRY_SQUARE_DEG = 10.0  # a trace enters a pad square to the edge it crosses, within this
PADENTRY_FIT_MM = 0.01      # the trace's copper fits inside that edge, within this


def _rect_frame(shape: Shape) -> tuple[Point, float, float, float] | None:
    """Centre, turn, half length and half width of a pad that is a rectangle (corners rounded or
    not), in its own axes; None for a round, oval or other pad."""
    pts = shape.points
    if not shape.filled or len(pts) < 4:
        return None
    a, b = max(zip(pts, (*pts[1:], pts[0]), strict=True), key=lambda e: math.dist(*e))
    turn = math.atan2(b[1] - a[1], b[0] - a[0])
    c, s = math.cos(turn), math.sin(turn)
    x0, y0, x1, y1 = box_of([(p[0] * c + p[1] * s, -p[0] * s + p[1] * c) for p in pts])
    if polygon_area(pts) < 0.85 * (x1 - x0) * (y1 - y0):
        return None
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    return (cx * c - cy * s, cx * s + cy * c), turn, (x1 - x0) / 2.0, (y1 - y0) / 2.0


def _off(u: Point, n: Point) -> float:
    """Angle between two unit directions, degrees."""
    return math.degrees(math.acos(max(-1.0, min(1.0, u[0] * n[0] + u[1] * n[1]))))


def _side_entry(u: Point, r: float, along: float, half: float,
                n: Point) -> list[tuple[str, float, float]]:
    """What is wrong with a trace of half width r crossing a straight edge of half length `half`
    at `along` from its middle, in direction u, the edge's inward normal n: (reason, measured, limit)."""
    off = _off(u, n)
    if off > 80.0:
        return [("runs along the pad's edge instead of into it", off, PADENTRY_SQUARE_DEG)]
    band = r / math.cos(math.radians(off))
    found = []
    if 2.0 * r > 2.0 * half + PADENTRY_FIT_MM:
        found.append((f"is {2 * r:.2f} mm wide, wider than the {2 * half:.2f} mm pad edge it enters",
                      2.0 * r, round(2.0 * half, 4)))
    elif abs(along) + band > half + PADENTRY_FIT_MM:
        found.append((f"enters across the pad's corner: its copper reaches "
                      f"{abs(along) + band - half:.3f} mm past the edge's end",
                      abs(along) + band - half, PADENTRY_FIT_MM))
    if off > PADENTRY_SQUARE_DEG:
        found.append((f"enters {off:.0f} degrees off square to the pad's edge", off,
                       PADENTRY_SQUARE_DEG))
    return found


def _entry_faults(pad: Pad, x: Point, u: Point, r: float) -> list[tuple[str, float, float]]:
    shape = pad.shape
    frame = _rect_frame(shape)
    if frame is not None:
        (cx, cy), turn, hx, hy = frame
        c, s = math.cos(turn), math.sin(turn)
        lx, ly = (x[0] - cx) * c + (x[1] - cy) * s, -(x[0] - cx) * s + (x[1] - cy) * c
        lu = (u[0] * c + u[1] * s, -u[0] * s + u[1] * c)
        # the edge it crosses: at a corner, the one it runs into most squarely
        sides = sorted([(_off(lu, (-math.copysign(1.0, lx), 0.0)), hx - abs(lx), ly, hy,
                         (-math.copysign(1.0, lx), 0.0)),
                        (_off(lu, (0.0, -math.copysign(1.0, ly))), hy - abs(ly), lx, hx,
                         (0.0, -math.copysign(1.0, ly)))], key=lambda e: (e[0], e[1]))
        near = min(e[1] for e in sides)
        _off_deg, _gap, along, half, normal = next(e for e in sides if e[1] <= near + r)
        return _side_entry(lu, r, along, half, normal)
    if shape.filled:   # another polygon: square to the edge it crosses
        a, b = min(shape.edges(), key=lambda e: point_segment_distance(x, *e))
        length = math.dist(a, b) or 1.0
        n = (-(b[1] - a[1]) / length, (b[0] - a[0]) / length)
        if (shape.centre()[0] - x[0]) * n[0] + (shape.centre()[1] - x[1]) * n[1] < 0:
            n = (-n[0], -n[1])
        off = _off(u, n)
        return [(f"enters {off:.0f} degrees off square to the pad's edge", off,
                 PADENTRY_SQUARE_DEG)] if off > PADENTRY_SQUARE_DEG else []
    p, q = shape.points[0], shape.points[-1]
    axis = math.dist(p, q)
    t = ((x[0] - p[0]) * (q[0] - p[0]) + (x[1] - p[1]) * (q[1] - p[1])) / axis ** 2 if axis else -1.0
    if 0.0 < t < 1.0:   # the straight side of an oval pad
        foot = (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
        d = math.dist(x, foot) or 1.0
        return _side_entry(u, r, (t - 0.5) * axis, axis / 2.0,
                           ((foot[0] - x[0]) / d, (foot[1] - x[1]) / d))
    centre = p if t <= 0.0 else q      # a round pad, or the round end of an oval one: radial
    d = math.dist(x, centre) or 1.0
    off = _off(u, ((centre[0] - x[0]) / d, (centre[1] - x[1]) / d))
    found = []
    if 2.0 * r > 2.0 * shape.radius + PADENTRY_FIT_MM:
        found.append((f"is {2 * r:.2f} mm wide, wider than the {2 * shape.radius:.2f} mm round pad",
                      2.0 * r, round(2.0 * shape.radius, 4)))
    if off > PADENTRY_SQUARE_DEG:
        found.append((f"enters {off:.0f} degrees off the round pad's radius", off, PADENTRY_SQUARE_DEG))
    return found


def pad_entry(layout: Layout) -> GateResult:
    """A trace that ends on a pad enters it through one edge, square to it, no wider than it and not
    across a corner; a round pad, and the round end of an oval one, along its radius. Judged where
    the trace's centre line crosses into the pad. A trace that never leaves the pad (between the
    thermal vias of an exposed pad) is not judged, nor are a pour's spokes. A soldered SMD pad (with a
    stencil opening) fails; a through-hole pad is a remark; an SMD pad without paste (a test point)
    is counted, not judged."""
    board = layout.board
    gate = GateResult("PCB-PADENTRY", "traces enter pads through one edge, square to it",
                      limits={"square_deg": PADENTRY_SQUARE_DEG, "fit_mm": PADENTRY_FIT_MM})
    by_trace: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        by_trace[s.trace].append(s)
    judged = soldered = through = skipped = 0
    for segs in by_trace.values():
        for path, s in ((_path(segs, True), segs[0]), (_path(segs, False), segs[-1])):
            items, grid = layout.layers[s.layer]
            end = Shape(tuple(path[:1]))
            pads = sorted(((distance(end, c.shape), c.label, c.ref) for j in grid.near(end.box, s.width)
                           if (c := items[j]).kind in ("smd", "pad") and c.net == s.net
                           and distance(end, c.shape) <= s.width / 2.0), key=lambda t: t[:2])
            if not pads:
                continue
            pad = pads[0][2]       # the pad the end lies on, else the one its copper touches
            if not (pad.through or pad.paste):
                skipped += 1      # an SMD pad without paste: a test point, not soldered
                continue
            run = math.dist(path[0], path[1])
            tip = (path[0][0] + (path[0][0] - path[1][0]) / run * s.width / 2.0,
                   path[0][1] + (path[0][1] - path[1][1]) / run * s.width / 2.0) if run else path[0]

            def inside(q: Point, pad: Pad = pad) -> bool:
                return distance(Shape((q,)), pad.shape) <= 0.0

            walk = [tip, *path] if inside(tip) else path
            k = next((i for i, q in enumerate(walk) if not inside(q)), None)
            if not k:
                continue          # never leaves the pad, or only touches it from outside
            out, into = walk[k], walk[k - 1]
            for _ in range(30):   # where the centre line crosses the pad's edge
                mid = ((out[0] + into[0]) / 2.0, (out[1] + into[1]) / 2.0)
                out, into = (out, mid) if inside(mid) else (mid, into)
            length = math.dist(walk[k], walk[k - 1])
            u = ((walk[k - 1][0] - walk[k][0]) / length, (walk[k - 1][1] - walk[k][1]) / length)
            judged += 1
            faults = _entry_faults(pad, into, u, s.width / 2.0)
            if not faults:
                continue
            soldered += not pad.through
            through += pad.through
            _reason, measured, limit = faults[0]
            text = "; ".join(f[0] for f in faults)
            gate.add(Finding(board.layer_name(s.layer), (pad.label, s.label, s.net),
                             f"trace {text}" + (" (through-hole pad: a remark)" if pad.through else ""),
                             at=into, measured=measured, limit=limit))
    gate.blocks = soldered > 0 or not through   # only through-hole pads found: a remark
    gate.numbers.update(entries=judged, soldered_pad_entries=soldered, through_hole_entries=through,
                        unsoldered_pads_skipped=skipped)
    return gate.close()


def _path(segs: list[Segment], start: bool) -> list[Point]:
    """The points of a trace from one end inward, on that end's layer."""
    ordered = segs if start else segs[::-1]
    layer = ordered[0].layer
    points = [ordered[0].a if start else ordered[0].b]
    for s in ordered:
        if s.layer != layer:
            break
        points.append(s.b if start else s.a)
    return points


# --------------------------------------------------------------------------- PCB-SLIVER

SLIVER_STEP_MM = 0.01       # the island outlines are measured at points this far apart
SLIVER_ISLAND_MM2 = 1.0     # house: an island smaller than an 0805 part's two pads is no plane


def _depths(rings: list[tuple[Point, ...]]) -> list[int]:
    """How many of an island's other rings each ring lies in: an even count outlines copper, an odd
    one a hole. DipTrace winds both either way. Rings of one island touch where the copper pinches,
    so one corner of a ring may sit on another's line: a ring lies in a larger one when most of up
    to nine of its corners do, and never in a smaller one (run 86's island 166 lost 2895 mm2 when
    its outline's first corner was taken to lie in a 7 mm2 hole it touched)."""
    areas = [polygon_area(r) for r in rings]
    boxes = [box_of(r) for r in rings]
    found = []
    for k, ring in enumerate(rings):
        probe = ring[::max(1, len(ring) // 9)][:9]
        found.append(sum(1 for j, other in enumerate(rings)
                         if j != k and areas[j] > areas[k] and box_inside(boxes[k], boxes[j])
                         and 2 * sum(point_in_polygon(q, other) for q in probe) > len(probe)))
    return found


_Edge = tuple[Point, Point, float, float, float, int, float, float]
EDGE_CELL_MM = 0.25


def _island_edges(rings: list[tuple[Point, ...]], pieces: list[tuple[Point, ...]], fill: Fill,
                  island: int) -> tuple[list[_Edge], dict[tuple[int, int], list[int]]]:
    """The edges of an island's outline, (a, b, inward normal x, y, length, ring, distance along the
    ring at a, the ring's length), and a grid of them, EDGE_CELL_MM cells. A closed ring takes the
    region's side from its winding and nesting; an open piece (a <P> whose ends do not meet: DipTrace
    breaks some outlines, run 89's top ground island into six) has no closing edge, and the side
    its hatch lines lie on is the region's."""
    edges: list[_Edge] = []
    for k, (ring, depth) in enumerate(zip(rings, _depths(rings), strict=True)):
        turn = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, (*ring[1:], ring[0]), strict=True))
        left = (turn > 0.0) == (depth % 2 == 0)   # the region lies left of the walking direction
        perimeter = sum(math.dist(a, b) for a, b in zip(ring, (*ring[1:], ring[0]), strict=True))
        along = 0.0
        for a, b in zip(ring, (*ring[1:], ring[0]), strict=True):
            length = math.dist(a, b)
            if length > 0.0:
                dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
                edges.append((a, b, -dy if left else dy, dx if left else -dx, length, k, along, perimeter))
            along += length
    for m, piece in enumerate(pieces):
        steps = list(zip(piece, piece[1:], strict=False))
        votes = 0
        for a, b in steps[::max(1, len(steps) // 24)]:
            length = math.dist(a, b) or 1.0
            mid, nx, ny = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0), -(b[1] - a[1]) / length, (b[0] - a[0]) / length
            votes += (fill.island_at((mid[0] + nx * fill.line_width, mid[1] + ny * fill.line_width)) == island) \
                - (fill.island_at((mid[0] - nx * fill.line_width, mid[1] - ny * fill.line_width)) == island)
        along = 0.0
        for a, b in steps:
            length = math.dist(a, b)
            if length > 0.0:
                dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
                edges.append((a, b, -dy if votes >= 0 else dy, dx if votes >= 0 else -dx, length,
                              len(rings) + m, along, math.inf))
            along += length
    cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, (a, b, *_rest) in enumerate(edges):
        for gx in range(math.floor(min(a[0], b[0]) / EDGE_CELL_MM), math.floor(max(a[0], b[0]) / EDGE_CELL_MM) + 1):
            for gy in range(math.floor(min(a[1], b[1]) / EDGE_CELL_MM), math.floor(max(a[1], b[1]) / EDGE_CELL_MM) + 1):
                cells[(gx, gy)].append(i)
    return edges, cells


def _near_edges(cells: dict[tuple[int, int], list[int]], x0: float, y0: float, x1: float,
                y1: float) -> set[int]:
    return {j for gx in range(math.floor(x0 / EDGE_CELL_MM), math.floor(x1 / EDGE_CELL_MM) + 1)
            for gy in range(math.floor(y0 / EDGE_CELL_MM), math.floor(y1 / EDGE_CELL_MM) + 1)
            for j in cells.get((gx, gy), ())}


def _thin_places(edges: list[_Edge], cells: dict[tuple[int, int], list[int]],
                 room: float) -> list[tuple[float, Point]]:
    """(width, place) at every point of an island's outline, SLIVER_STEP_MM apart, where the region
    the outline encloses is narrower than `room` along the inward normal."""
    found = []
    for i, (a, b, nx, ny, length, *_rest) in enumerate(edges):
        steps = max(1, math.ceil(length / SLIVER_STEP_MM))
        for k in range(steps):
            ox, oy = a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps
            ex, ey = ox + nx * room, oy + ny * room
            best = room
            for j in _near_edges(cells, min(ox, ex), min(oy, ey), max(ox, ex), max(oy, ey)):
                if j == i:
                    continue
                (px, py), (qx, qy) = edges[j][0], edges[j][1]
                sx, sy = qx - px, qy - py
                den = nx * sy - ny * sx
                if abs(den) < 1e-12:
                    continue
                wx, wy = px - ox, py - oy
                t = (wx * sy - wy * sx) / den
                if 1e-6 < t < best and -1e-9 <= (wx * ny - wy * nx) / den <= 1.0 + 1e-9:
                    best = t
            if best < room:
                found.append((best, (ox, oy)))
    return found


BRIDGE_STEP_MM = 0.001  # the cut across a neck the pour's lines make is walked in steps this long


def _bridges(fill: Fill, edges: list[_Edge], cells: dict[tuple[int, int], list[int]],
             half: float, spokes: list[Shape], limit: float) -> list[tuple[float, float, Point]]:
    """(copper width, gap, place) of every neck the pour's own lines make: where two parts of an
    island's outline face each other across no copper closer than the line is wide (a hole's
    waist between two clearances that nearly meet), the lines overlap and join across the gap in
    copper narrower than `limit`. Measured exactly: the cut through the middle of the gap, square
    to it, is copper while it lies within half a line of the outline or on a spoke, and ends where
    neither holds; a cut that reaches the island's own region is no line-made neck."""
    pairs: list[tuple[float, Point]] = []
    gap_of: dict[Point, tuple[float, Point, Point]] = {}
    reach = 2.0 * half
    for i, (a, b, nx, ny, length, ring, along, perimeter) in enumerate(edges):
        steps = max(1, math.ceil(length / SLIVER_STEP_MM))
        for k in range(steps):
            q = (a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
            for j in _near_edges(cells, q[0] - reach, q[1] - reach, q[0] + reach, q[1] + reach):
                c, d, mx, my, ln, ring_j, along_j, _per = edges[j]
                if j == i:
                    continue
                t = max(0.0, min(1.0, ((q[0] - c[0]) * (d[0] - c[0]) + (q[1] - c[1]) * (d[1] - c[1])) / ln ** 2))
                p = (c[0] + (d[0] - c[0]) * t, c[1] + (d[1] - c[1]) * t)
                gap = math.dist(p, q)
                # across no copper: each lies on the outer side of the other's edge
                if not 1e-6 < gap < reach or (p[0] - q[0]) * nx + (p[1] - q[1]) * ny >= -1e-9 \
                        or (q[0] - p[0]) * mx + (q[1] - p[1]) * my >= -1e-9:
                    continue
                if ring_j == ring:   # the same smooth line a little further on is no other side
                    apart = abs(along + length * k / steps - along_j - ln * t)
                    if min(apart, perimeter - apart) < 3.0 * gap:
                        continue
                mid = ((p[0] + q[0]) / 2.0, (p[1] + q[1]) / 2.0)
                pairs.append((gap, mid))
                gap_of[mid] = (gap, p, q)
    def copper(x: Point) -> bool | None:
        """True on the lines or a spoke, None in a pour's region (its hatch lines), else False."""
        near = _near_edges(cells, x[0] - half, x[1] - half, x[0] + half, x[1] + half)
        if any(point_segment_distance(x, edges[j][0], edges[j][1]) <= half + 1e-9 for j in near):
            return True
        if any(distance(Shape((x,)), s) <= 0.0 for s in spokes):
            return True
        return None if fill.island_at(x) is not None else False

    found = []
    for group in _stretches(pairs, 0.1):
        best: tuple[float, float, Point] | None = None
        for gap, mid in sorted(group)[:8]:
            _g, p, q = gap_of[mid]
            ex, ey = -(p[1] - q[1]) / gap, (p[0] - q[0]) / gap
            width = 0.0
            for sign in (1.0, -1.0):
                t = 0.0
                while width + t <= limit:
                    t += BRIDGE_STEP_MM
                    here = copper((mid[0] + sign * t * ex, mid[1] + sign * t * ey))
                    if here is None:
                        t = math.inf    # the cut reaches the region: no line-made neck
                    if not here:
                        break
                width += t - BRIDGE_STEP_MM / 2.0
            if width < limit and (best is None or width < best[0]):
                best = (width, gap, mid)
        if best is not None:
            found.append(best)
    return found


def _stretches(places: list[tuple[float, Point]], reach: float) -> list[list[tuple[float, Point]]]:
    """The thin places in groups: a needle's two sides, or a neck's, lie within `reach`."""
    cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, (_w, q) in enumerate(places):
        cells[(math.floor(q[0] / reach), math.floor(q[1] / reach))].append(i)
    seen: set[int] = set()
    groups = []
    for i in range(len(places)):
        if i in seen:
            continue
        group, edge = [], [i]
        seen.add(i)
        while edge:
            k = edge.pop()
            group.append(places[k])
            x, y = places[k][1]
            for gx in range(math.floor(x / reach) - 1, math.floor(x / reach) + 2):
                for gy in range(math.floor(y / reach) - 1, math.floor(y / reach) + 2):
                    for j in cells.get((gx, gy), ()):
                        if j not in seen and math.dist(places[j][1], (x, y)) <= reach:
                            seen.add(j)
                            edge.append(j)
        groups.append(group)
    return groups


def sliver(board: Board, rules: Path | None = None) -> GateResult:
    """Poured copper as DipTrace saved it (the fill): every hatch line and island outline is drawn
    with the pour's line width, spokes with theirs; none may be narrower than the fab etches. An
    island's copper is the region inside its outline (<P>) grown by half that line on every side,
    so where the region is narrower than the fab's finest trace the copper there is the pour's line
    alone, laid over a room the fab could not etch: a needle or a neck between two clearance zones.
    The region is measured exactly along its outline, from every point SLIVER_STEP_MM apart across
    to the opposite side. A thin stretch at least as long as the copper limit is a finding; a
    shorter one is a sharp corner narrowing to its point (counted). An island smaller than the pour's
    own MinimumArea, or than SLIVER_ISLAND_MM2, is a fleck. Always the board as saved: copper
    computed by makePCB carries no island outlines."""
    gate = GateResult("PCB-SLIVER", "poured copper has no needle, neck or fleck: no part narrower "
                      "or smaller than a sound pour")
    spec = _rules_data(rules).get("fab", JLCPCB_LIMITS) if rules is not None else JLCPCB_LIMITS
    multi = len(board.layers) > 2
    fab_min = (_fab_value(spec, "trace_mm", multi) if isinstance(spec, dict) else None) \
        or _fab_value(JLCPCB_LIMITS, "trace_mm", multi) or 0.0
    filled = [p for p in board.pours if p.poured and p.fill is not None]
    no_rings = corners = islands_seen = open_pieces = 0
    for item in filled:
        fill = item.fill
        assert fill is not None
        where, net, line = board.layer_name(item.layer), item.net or "no net", fill.line_width
        if line < fab_min - CLEARANCE_ROUNDING_MM:
            gate.add(Finding(where, (net,), "the pour's line is narrower than the fab etches: every "
                             "hatch line and island outline of the fill is this wide",
                             measured=line, limit=fab_min))
        thin = [shape for shape, _ in fill.spokes if 2.0 * shape.radius < fab_min - CLEARANCE_ROUNDING_MM]
        if thin:
            gate.add(Finding(where, (net,), f"{len(thin)} spoke(s) are narrower than the fab etches",
                             at=thin[0].centre(), measured=min(2.0 * t.radius for t in thin), limit=fab_min))
        if not fill.outlines:
            no_rings += 1
            continue
        rings: dict[int, list[tuple[Point, ...]]] = defaultdict(list)
        for ring, island in fill.outlines:
            rings[island].append(ring)
        limit = line + fab_min
        least = max(item.min_area, SLIVER_ISLAND_MM2)
        for island, everything in sorted(rings.items()):
            islands_seen += 1
            # a <P> whose ends meet within the line is a ring; one whose ends lie further apart is a
            # piece of an outline, drawn as a line and never closed
            outline = [r for r in everything if math.dist(r[0], r[-1]) <= line]
            pieces = [r for r in everything if math.dist(r[0], r[-1]) > line]
            open_pieces += len(pieces)
            edges, cells = _island_edges(outline, pieces, fill, island)
            for width, gap, at in _bridges(fill, edges, cells, line / 2.0,
                                           [s for s, i in fill.spokes if i == island], limit):
                gate.add(Finding(where, (net, f"island {island}"),
                                 f"neck of poured copper the pour's lines make: they close a gap of "
                                 f"{gap:.3f} mm and join across it in copper {width:.3f} mm wide",
                                 at=at, measured=width, limit=round(limit, 4)))
            for group in _stretches(_thin_places(edges, cells, fab_min), fab_min + 2.0 * SLIVER_STEP_MM):
                x0, y0, x1, y1 = box_of([q for _w, q in group])
                span = math.hypot(x1 - x0, y1 - y0)
                if span < limit:
                    corners += 1
                    continue
                width, at = min(group)
                if any(p.net == item.net and not p.via and p.on(item.layer) and p.shape.box[0] <= at[0] <= p.shape.box[2]
                       and p.shape.box[1] <= at[1] <= p.shape.box[3] for p in board.pads):
                    continue                               # on a land of the pour's net: the land is the copper there
                gate.add(Finding(where, (net, f"island {island}"),
                                 f"needle or neck of poured copper: {line + width:.3f} mm wide over "
                                 f"{span:.2f} mm (the pour's {line:g} mm line round a room of "
                                 f"{width:.3f} mm)", at=at, measured=line + width, limit=round(limit, 4)))
            if pieces:   # no closed outline to measure: the hatch lines' own area
                area = sum(x1 - x0 + line for spans in fill.rows.values()
                           for x0, x1, i in spans if i == island) * fill.pitch
            else:
                area = sum(polygon_area(r) * (1 if d % 2 == 0 else -1)
                           for r, d in zip(outline, _depths(outline), strict=True))
                area += line / 2.0 * sum(math.dist(a, b) for r in outline
                                         for a, b in zip(r, (*r[1:], r[0]), strict=True))
            if area < least:
                box = box_of([p for r in everything for p in r])
                gate.add(Finding(where, (net, f"island {island}"),
                                 f"pour island of {area:.3f} mm2 is smaller than a sound pour",
                                 at=((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0),
                                 measured=area, limit=least))
    gate.limits.update(fab_trace_mm=fab_min, step_mm=SLIVER_STEP_MM, island_mm2=SLIVER_ISLAND_MM2,
                       copper_mm="the pour's line width + fab_trace_mm")
    gate.numbers.update(pours_judged=len(filled), islands=islands_seen, sharp_corners=corners,
                        pours_without_their_fill_in_the_file=sum(
                            1 for p in board.pours if p.poured and p.fill is None),
                        fills_without_island_outlines=no_rings, open_outline_pieces=open_pieces)
    return gate.close()


def _fill_used(board: Board) -> str:
    return board.stats.get("pour_fill", "saved")


# --------------------------------------------------------------------------- PCB-PIN1

PIN1_REACH_MM = 1.0   # a pin-1 mark lies within this of pin 1's pad
PIN1_TWIN_MM = 0.1    # silk this near a mark turned by the part's symmetry is the mark's twin
PIN1_MARGIN_MM = 0.05  # a mark is this much nearer pin 1 than the pad pin 1 turns into
# a capacitor's land pattern named so is polarised: IPC-7351 CAPPR, CAPPA, CAPAE, CAPT, CAPMP
POLARISED_FOOTPRINT = re.compile(r"CAPPR|CAPPA|CAPAE|CAPT|CAPMP|ELEC|TANT|POLAR|RADIAL|(^|[^A-Z])CP[_-]",
                                 re.IGNORECASE)


def _orientation_matters(refdes: str, pads: list[Pad], footprint: str) -> bool | None:
    """True: a missing pin-1 mark fails (ICs, transistors, diodes, LEDs, crystals and oscillators
    of three pads or more, polarised capacitors); False: it is a remark (connectors, headers);
    None: the part is not judged."""
    prefix = (re.match(r"[A-Za-z]*", refdes) or re.match("", "")).group(0).upper()
    if prefix in ("U", "Q", "D", "LED") or (prefix == "Y" and len(pads) >= 3):
        return True
    if prefix == "C" and (any(p.number == "+" for p in pads) or POLARISED_FOOTPRINT.search(footprint)):
        return True
    return False if prefix == "J" else None


def pin_one(board: Board) -> GateResult:
    """Every part whose orientation matters carries a mark on its silk at pin 1 (a polarised
    capacitor's "+" pad, else pad 1, else its first pad; either pad of a two-pad diode, LED or
    capacitor, whose cathode or plus the board file does not name): a silk line, polyline segment, polygon,
    dot (obround) or a text "1" or "+", of the part's footprint or drawn on the board, that lies
    within PIN1_REACH_MM of pin 1, is clear of every pad, and tells pin 1 apart. It tells pin 1
    apart when, for the half turn and (for a pad layout that a quarter turn maps onto itself)
    the quarter turns, it lies nearer pin 1 than the pad pin 1 turns into, and the silk holds
    no twin of it turned so. A body outline as symmetric as the pads marks nothing; a chamfered
    or notched corner of it at pin 1 does."""
    gate = GateResult("PCB-PIN1", "every part whose orientation matters has a pin-1 or polarity "
                      "mark on the silk",
                      limits={"reach_mm": PIN1_REACH_MM, "twin_mm": PIN1_TWIN_MM,
                              "margin_mm": PIN1_MARGIN_MM})
    margin = board.silk_clearance or 0.0
    pads_of: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.part:
            pads_of[pad.owner].append(pad)
    judged = marked = 0
    severe = mild = 0
    for refdes, pads in sorted(pads_of.items()):
        footprint, bottom = board.footprints.get(refdes, ("", False))
        fails = _orientation_matters(refdes, pads, footprint)
        if fails is None or len(pads) < 2:
            continue
        judged += 1
        numbers = {p.number: p for p in pads}
        first = numbers.get("+") if fails and refdes[:1].upper() == "C" and "+" in numbers else \
            numbers.get("1") or min(pads, key=lambda p: (len(p.number), p.number))
        # a two-pad diode, LED or capacitor is marked at its cathode or plus, pad 1 or 2 as its
        # library numbers them (the fixture's LED6 has its cathode on pad 2): either end will do
        ends = pads if fails and len(pads) == 2 else [first]
        layer = f"{'Bottom' if bottom else 'Top'} Silk"
        copper = board.silk_layer(layer)
        centre = (sum(p.at[0] for p in pads) / len(pads), sum(p.at[1] for p in pads) / len(pads))
        area = box_of([q for p in pads for q in p.shape.points], PIN1_REACH_MM + max(p.shape.radius for p in pads))

        def turned(q: Point, angle: float, centre: Point = centre) -> Point:
            return transform((q[0] - centre[0], q[1] - centre[1]), at=centre, angle=angle)

        def maps_onto_itself(angle: float, pads: list[Pad] = pads) -> bool:
            return all(any(math.dist(turned(p.at, angle), o.at) <= PIN1_TWIN_MM for o in pads) for p in pads)

        turns = [math.pi] + ([math.pi / 2.0, 3.0 * math.pi / 2.0] if maps_onto_itself(math.pi / 2.0) else [])
        pieces: list[Shape] = []
        for lay, shape, label in board.strokes:
            if lay != layer or not (label.startswith(f"{refdes} ") or label.startswith(layer)) \
                    or box_gap(shape.box, area) > 0.0:
                continue
            if shape.filled or len(shape.points) < 2:
                pieces.append(shape)
            else:
                pieces += [Shape((a, b), shape.radius) for a, b in zip(shape.points, shape.points[1:], strict=False)]
        pieces += [t.shape for t in board.texts if t.layer == layer and t.placed
                   and t.text.strip() in ("1", "+") and box_gap(t.shape.box, area) <= 0.0]
        near = [p for p in board.pads if copper is not None and p.on(copper) and box_gap(p.shape.box, area) <= 0.0]

        def twin(piece: Shape, angle: float, pieces: list[Shape] = pieces) -> bool:
            other = Shape(tuple(turned(q, angle) for q in piece.points), piece.radius, piece.filled)
            return any(math.dist(other.centre(), q.centre()) <= PIN1_TWIN_MM
                       and abs((other.box[2] - other.box[0]) - (q.box[2] - q.box[0])) <= PIN1_TWIN_MM
                       and abs((other.box[3] - other.box[1]) - (q.box[3] - q.box[1])) <= PIN1_TWIN_MM
                       for q in pieces)

        def marks(piece: Shape, end: Pad, turns: list[float] = turns, near: list[Pad] = near,
                  pads: list[Pad] = pads) -> bool:
            reach = distance(piece, end.shape)
            images = [min(pads, key=lambda o, a=a: math.dist(o.at, turned(end.at, a))) for a in turns]
            return (reach <= PIN1_REACH_MM and all(distance(piece, p.shape) > margin for p in near)
                    and all(image is end or distance(piece, image.shape) > reach + PIN1_MARGIN_MM
                            for image in images)
                    and not any(twin(piece, a) for a in turns))

        if any(marks(piece, end) for end in ends for piece in pieces):
            marked += 1
            continue
        severe += fails
        mild += not fails
        kind = "a remark for a connector" if not fails else "its orientation matters"
        gate.add(Finding(layer, (refdes, first.label, footprint),
                         f"no pin-1 mark on the silk ({kind}): no dot, line or chamfer within "
                         f"{PIN1_REACH_MM:g} mm of {first.label}, clear of the pads, that tells it "
                         "from the pads it turns into", at=first.at))
    gate.blocks = severe > 0 or not mild   # only connectors without a mark: a remark
    gate.numbers.update(parts_judged=judged, marked=marked, unmarked_must=severe,
                        unmarked_connectors=mild)
    return gate.close()


# --------------------------------------------------------------------------- PCB-POUREDGE

POUREDGE_MARGIN_MM = 0.05   # a via inside its pour keeps its ring this far inside the copper's edge
POUREDGE_STEP_MM = 0.02     # stations along a trace
POUREDGE_RUN_WIDTHS = 2.0   # a trace partly out of its pour for longer than this many widths runs along the edge
KEEPOUT_DEPTH_MM = 0.001    # copper reaching less than this into a keep-out only touches it


def _poured_copper(fill: Fill) -> Callable[[Point], bool]:
    """Is the point on the copper of a saved fill: under a hatch line (with its round ends) or
    within half a line of an island outline."""
    half = fill.line_width / 2.0
    cells: dict[tuple[int, int], list[tuple[Point, Point]]] = defaultdict(list)
    for ring, _island in fill.outlines:
        for a, b in zip(ring, ring[1:], strict=False):
            for gx in range(math.floor((min(a[0], b[0]) - half) / EDGE_CELL_MM),
                            math.floor((max(a[0], b[0]) + half) / EDGE_CELL_MM) + 1):
                for gy in range(math.floor((min(a[1], b[1]) - half) / EDGE_CELL_MM),
                                math.floor((max(a[1], b[1]) + half) / EDGE_CELL_MM) + 1):
                    cells[(gx, gy)].append((a, b))
    reach = max(half, fill.half_line)

    def on(x: Point) -> bool:
        if fill.pitch > 0.0:
            row = round((fill.top - x[1]) / fill.pitch)
            for near in (row - 1, row, row + 1):
                y = fill.top - near * fill.pitch
                if abs(x[1] - y) <= reach and any(
                        point_segment_distance(x, (x0, y), (x1, y)) <= reach
                        for x0, x1, _i in fill.rows.get(near, ())):
                    return True
        return any(point_segment_distance(x, a, b) <= half
                   for a, b in cells.get((math.floor(x[0] / EDGE_CELL_MM), math.floor(x[1] / EDGE_CELL_MM)), ()))

    return on


def _reach_into(item: Shape, area: Shape) -> float:
    """How far a copper shape reaches into a keep-out area (0 when it stays out): the deepest corner
    of either inside the other (a drawn copper rectangle over a keep-out holds the keep-out's corners),
    else what the line's width carries across the area's edge."""
    deepest = 0.0
    for inner, outer in ((item, area), (area, item)):
        if outer.filled:
            for q in inner.points:
                if outer.contains(q):
                    deepest = max(deepest, inner.radius + min(point_segment_distance(q, a, b)
                                                              for a, b in outer.edges()))
    if deepest > 0.0:
        return deepest
    gap = min(segment_distance(p, q, a, b) for p, q in item.edges() for a, b in area.edges())
    if gap <= 0.0 and item.filled and area.filled:   # two areas crossing with no corner inside
        return item.radius + area.radius + 2.0 * KEEPOUT_DEPTH_MM
    return max(0.0, item.radius + area.radius - gap)


def pour_edge(layout: Layout) -> GateResult:
    """Copper of a pour's net stands wholly inside the pour's saved fill or wholly outside it, and
    no copper lies in a keep-out. (a) A drilled via of the pour's net that meets the fill keeps its
    ring POUREDGE_MARGIN_MM inside the copper's edge; one across the edge takes a bite out of it.
    (b) A trace of the pour's net whose centre line runs on the fill keeps all of its width on it:
    partly out over more than POUREDGE_RUN_WIDTHS widths it runs along the edge (crossing the edge
    to leave the pour takes about one width). (c) No trace, via or poured copper lies in a Route
    Keepout of its layer (LayId; every layer with AllLayers="Y"): DipTrace 5.3 writes no flags on
    a board's route keep-out, which keeps out traces, vias and pours alike."""
    board = layout.board
    gate = GateResult("PCB-POUREDGE", "stitching vias and traces stand wholly inside their pour or "
                      "wholly outside it; no copper in a keep-out",
                      limits={"via_margin_mm": POUREDGE_MARGIN_MM, "trace_run_widths": POUREDGE_RUN_WIDTHS,
                              "keepout_depth_mm": KEEPOUT_DEPTH_MM})
    vias_judged = traces_judged = 0
    for item in board.pours:
        fill = item.fill
        if not (item.poured and item.net and fill is not None and fill.outlines):
            continue
        on = _poured_copper(fill)
        where = board.layer_name(item.layer)
        # a via in a land of the pour's net stands in that land's copper, wherever the pour's own edge runs (an
        # exposed pad the pour joins solid: its thermal vias)
        lands = [p.shape.box for p in board.pads if not p.via and p.net == item.net and p.on(item.layer)]
        for via in board.pads:
            radius = via.shape.radius
            if not (via.via and via.drilled and via.net == item.net and radius > 0.0):
                continue
            if any(x0 <= via.at[0] <= x1 and y0 <= via.at[1] <= y1 for x0, y0, x1, y1 in lands):
                continue
            directions = [(math.cos(2 * math.pi * k / 48), math.sin(2 * math.pi * k / 48)) for k in range(48)]
            ring = [(via.at[0] + radius * c, via.at[1] + radius * s_) for c, s_ in directions]
            if not (on(via.at) or any(on(q) for q in ring)):
                continue                                   # wholly outside: joined by its trace
            vias_judged += 1
            grown = radius + POUREDGE_MARGIN_MM
            if all(on((via.at[0] + grown * c, via.at[1] + grown * s_)) for c, s_ in directions):
                continue
            reach = []                                     # the copper's extent in each direction
            for c, s_ in directions:
                t = 0.0
                while t < grown and on((via.at[0] + (t + 0.005) * c, via.at[1] + (t + 0.005) * s_)):
                    t += 0.005
                reach.append(t)
            past = radius - min(reach)
            said = (f"its ring reaches {past:.3f} mm past the copper's edge" if past > 0.0 else
                    f"its ring stays only {-past:.3f} mm inside the copper's edge")
            gate.add(Finding(where, (item.net, via.label), f"via stands on the edge of its pour: {said}; "
                             f"move it {POUREDGE_MARGIN_MM:g} mm inside, or wholly out and join it by a trace",
                             at=via.at, measured=round(past, 4), limit=-POUREDGE_MARGIN_MM))
        for seg in board.segments:
            if seg.net != item.net or seg.layer != item.layer or seg.length <= 0.0:
                continue
            if all(any(x0 - seg.width <= q[0] <= x1 + seg.width and y0 - seg.width <= q[1] <= y1 + seg.width
                       for x0, y0, x1, y1 in lands) for q in (seg.a, seg.b)):
                continue                                   # a link from one land of the net straight to another
            traces_judged += 1
            (ax, ay), (bx, by) = seg.a, seg.b
            ux, uy = (bx - ax) / seg.length, (by - ay) / seg.length
            r = seg.width / 2.0 - CONTACT_TOLERANCE_MM
            steps = max(1, math.ceil(seg.length / POUREDGE_STEP_MM))
            run: list[tuple[Point, int]] = []
            runs: list[list[tuple[Point, int]]] = []
            for k in range(steps + 1):
                c = (ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps)
                out = sum(not on((c[0] - uy * r * f, c[1] + ux * r * f)) for f in (-1.0, -0.5, 0.5, 1.0))
                # on a land of the net the land is the copper, whatever the pour draws round it
                if on(c) and out and not any(x0 <= c[0] <= x1 and y0 <= c[1] <= y1 for x0, y0, x1, y1 in lands):
                    run.append((c, out))
                else:
                    runs.append(run)
                    run = []
            runs.append(run)
            longest = max(runs, key=len)
            length = (len(longest) - 1) * seg.length / steps if longest else 0.0
            if length > POUREDGE_RUN_WIDTHS * seg.width:
                at = longest[len(longest) // 2][0]
                gate.add(Finding(where, (item.net, seg.label), f"trace runs {length:.2f} mm along the edge of "
                                 "its pour, partly outside it: move it in, or out of the pour",
                                 at=at, measured=length, limit=POUREDGE_RUN_WIDTHS * seg.width))
    # (c) copper in a keep-out of its layer
    entered = 0
    for layers, area in board.keepouts:
        for layer in sorted(layout.layers if layers is None else layers & set(layout.layers)):
            items, grid = layout.layers[layer]
            for j in grid.near(area.box, 0.0):
                c = items[j]
                if c.kind not in ("trace", "via", "shape"):
                    continue
                depth = _reach_into(c.shape, area)
                if depth > KEEPOUT_DEPTH_MM:
                    entered += 1
                    gate.add(Finding(board.layer_name(layer), (c.label, c.net or "no net"),
                                     f"{c.kind} lies {depth:.3f} mm in a keep-out of this layer",
                                     at=nearest_point(c.shape, area), measured=depth, limit=0.0))
            for item in board.pours:
                if item.layer != layer or not item.poured or item.fill is None:
                    continue
                deepest = max((_reach_into(Shape((a, b), item.fill.line_width / 2.0), area)
                               for ring, _i in item.fill.outlines for a, b in zip(ring, ring[1:], strict=False)
                               if box_gap(box_of([a, b]), area.box) <= item.fill.line_width), default=0.0)
                if deepest > KEEPOUT_DEPTH_MM:
                    entered += 1
                    gate.add(Finding(board.layer_name(layer), (item.net or "no net",),
                                     f"poured copper lies {deepest:.3f} mm in a keep-out of this layer",
                                     at=area.centre(), measured=deepest, limit=0.0))
    gate.numbers.update(vias_meeting_their_pour=vias_judged, trace_segments_in_pour_nets=traces_judged,
                        copper_in_keepouts=entered, keepouts=len(board.keepouts))
    return gate.close()


# --------------------------------------------------------------------------- PCB-VIAJOINT

VIA_JOINT_MM = 0.01   # a trace ends on a via's centre, and a via sits on a trace's centre line, within this


def via_joint(layout: Layout) -> GateResult:
    """A trace that ends on a via ends at its centre, and a via a trace runs over sits on the trace's
    centre line: an off-centre joint is lopsided copper (R62 of the fixture's run 94). Every point
    of a trace of the via's net that lies in the via's ring is judged, and a trace that runs over
    the via's centre without a point there; one that only grazes the ring is not. A tap from the
    centre whose copper stays inside the via's pad (what carries a plane via in DipTrace) is the via's own copper."""
    board = layout.board
    gate = GateResult("PCB-VIAJOINT", "traces end on a via's centre; vias sit on their traces' centre lines",
                      limits={"tolerance_mm": VIA_JOINT_MM})
    joints = 0
    seen: set[tuple[float, float, int]] = set()   # a via and a via mark on one spot are one via
    for via in board.pads:
        if not (via.via and via.drilled and via.net):
            continue
        spot_key = (round(via.at[0], 3), round(via.at[1], 3))
        spot = Shape((via.at,))
        for layer, (items, grid) in layout.layers.items():
            for j in grid.near(via.shape.box, 0.0):
                c = items[j]
                if c.kind != "trace" or c.net != via.net or (*spot_key, c.ref.trace) in seen:
                    continue
                seg = c.ref
                inside = [q for q in (seg.a, seg.b) if math.dist(q, via.at) <= via.shape.radius]
                if len(inside) == 2 and min(math.dist(q, via.at) for q in inside) <= VIA_JOINT_MM \
                        and max(math.dist(q, via.at) for q in inside) + seg.width / 2 <= via.shape.radius:
                    continue    # a tap from the centre that stays inside the via's pad adds no copper to it
                if inside:
                    off = max(math.dist(q, via.at) for q in inside)
                    what = "ends"
                elif distance(spot, seg.shape) <= 0.0:
                    off = point_segment_distance(via.at, seg.a, seg.b)
                    what = "runs over"
                else:
                    continue
                joints += 1
                if off > VIA_JOINT_MM:
                    seen.add((*spot_key, seg.trace))
                    gate.add(Finding(board.layer_name(layer), (via.label, seg.label, via.net),
                                     f"trace {what} the via {off:.3f} mm off its centre: an off-centre "
                                     "joint", at=via.at, measured=off, limit=VIA_JOINT_MM))
    gate.numbers.update(joints=joints)
    return gate.close()


# --------------------------------------------------------------------------- PCB-NARROWED

NARROWED_MM = 0.02   # a trace this much narrower than the reference board drew it at the same pad is narrowed


def pad_trace_widths(board: Board) -> dict[tuple[str, str], tuple[str, float, Pad]]:
    """(part, pad number) -> (net, width of the widest trace that ends in the pad, the pad); a pad no trace
    ends in (one a pour alone joins) is left out."""
    by_net: dict[str, list[Segment]] = defaultdict(list)
    for seg in board.segments:
        by_net[seg.net].append(seg)
    out: dict[tuple[str, str], tuple[str, float, Pad]] = {}
    for pad in board.pads:
        if pad.via or not pad.net:
            continue
        widths = [seg.width for seg in by_net[pad.net] if (pad.layers is None or seg.layer in pad.layers)
                  and any(distance(Shape((q,), 0.0), pad.shape) <= 0.0 for q in (seg.a, seg.b))]
        key = (pad.owner, str(pad.number))
        if widths and (key not in out or max(widths) > out[key][1]):
            out[key] = (pad.net, max(widths), pad)
    return out


def _run_via(board: Board, pad: Pad, width: float) -> float | None:
    """Diameter of the via the pad's trace of this width runs to without a branch, or None when it ends elsewhere."""
    segs = [s for s in board.segments if s.net == pad.net and (pad.layers is None or s.layer in pad.layers)]
    vias = [v for v in board.pads if v.via and v.net == pad.net]
    for first in segs:
        in_pad = [distance(Shape((q,), 0.0), pad.shape) <= 0.0 for q in (first.a, first.b)]
        if abs(first.width - width) > 1e-9 or not any(in_pad):
            continue
        seg, end, seen = first, first.b if in_pad[0] else first.a, {id(first)}
        for _ in range(len(segs)):
            via = next((v for v in vias if math.dist(v.at, end) <= VIA_JOINT_MM), None)
            if via is not None:
                return 2 * via.shape.radius
            on = [t for t in segs if t.layer == seg.layer and id(t) not in seen
                  and min(math.dist(t.a, end), math.dist(t.b, end)) < 1e-6]
            if len(on) != 1:
                break
            seg = on[0]
            seen.add(id(seg))
            end = seg.b if math.dist(seg.a, end) < 1e-6 else seg.a
    return None


def narrowed(board: Board, reference: Board) -> GateResult:
    """No pad's trace is narrower than the reference board drew it: a rework keeps the widths the designer chose
    (supply, shield and decoupling traces above all; the fixture's rework took 57 pads from 0.26..1.0 mm to
    0.2 mm unseen). A trace as wide as the pad it enters is wide enough whatever the reference drew (PCB-PADENTRY
    faults a wider one), and so is one as wide as the via it runs to without a branch (PCB-APPENDIX faults copper
    past a via's edge; a board on smaller vias than the reference cannot keep a wider feed). A pad whose net
    changed, or that a pour alone joins on either board, is not judged."""
    gate = GateResult("PCB-NARROWED", "no pad's trace is narrower than on the reference board",
                      limits={"tolerance_mm": NARROWED_MM})
    was, now = pad_trace_widths(reference), pad_trace_widths(board)
    judged = 0
    for key, (net, width, pad) in sorted(now.items()):
        if key not in was or was[key][0] != net:
            continue
        judged += 1
        x0, y0, x1, y1 = pad.shape.box
        wanted = min(was[key][1], x1 - x0, y1 - y0)   # a trace as wide as the pad it enters is as wide as it gets
        if width < wanted - NARROWED_MM:
            via = _run_via(board, pad, width)
            if via is not None and width >= min(wanted, via) - NARROWED_MM:
                continue
            gate.add(Finding("board", (pad.label, net),
                             f"trace is {width:.2f} mm wide where the reference board drew {was[key][1]:.2f} mm",
                             at=pad.at, measured=width, limit=wanted))
    gate.numbers.update(pads_judged=judged)
    return gate.close()


# --------------------------------------------------------------------------- PCB-JOGS

JOG_OFFSET_MM = 0.5     # two bends that cancel over a smaller offset are a needless jog
DETOUR_FACTOR = 2.0     # a trace this many times its ends' shortest 0/45/90 path ...
DETOUR_SLACK_MM = 2.0   # ... and this much longer is a detour (a remark: the board may force it)


def _pair_nets(board: Board) -> set[str]:
    nets = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
    named = {n for pair in named_pairs(nets) for n in pair}
    return named | {n for pos, neg, _ in board.diff_pairs for n in (pos, neg)}


HOOK_REACH_MM = 0.6     # copper within this of another net's via edge runs past the via ...
HOOK_ARC_DEG = 180.0    # ... and round more than this much of it, it is a hook round the via


def _hooks(board: Board, pairs: set[str]) -> list[Finding]:
    """One net's joined copper on a layer that runs round more than HOOK_ARC_DEG of another net's via, seen from
    the via and within HOOK_REACH_MM of its edge: a spur led round the via instead of past one side of it
    (the fixture's Net 155 at U18: a T off the trunk, three sides of the GND via, a via on the next pin's row)."""
    by_layer: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        if s.net not in pairs and not s.arc:
            by_layer[s.layer].append(s)

    def touch(s: Segment, t: Segment) -> bool:
        return any(distance(Shape((q,), 0.0), Shape((u.a, u.b), 0.0)) < 2e-3
                   for q, u in ((s.a, t), (s.b, t), (t.a, s), (t.b, s)))

    out: list[Finding] = []
    for via in board.pads:
        if not via.via or not via.net:
            continue
        reach = via.shape.radius + HOOK_REACH_MM
        cx, cy = via.at
        for layer, segs in by_layer.items():
            if via.layers is not None and layer not in via.layers:
                continue
            chains: list[list[Segment]] = []     # of one net, touching each other, near the via
            for s in segs:
                if (s.net == via.net or not (min(s.a[0], s.b[0]) - reach <= cx <= max(s.a[0], s.b[0]) + reach
                                             and min(s.a[1], s.b[1]) - reach <= cy <= max(s.a[1], s.b[1]) + reach)
                        or distance(Shape((s.a, s.b), 0.0), Shape((via.at,), 0.0)) >= reach):
                    continue
                joined = [k for k, c in enumerate(chains) if c[0].net == s.net and any(touch(s, t) for t in c)]
                chains = [c for k, c in enumerate(chains) if k not in joined] + \
                    [[s] + [t for k in joined for t in chains[k]]]
            for chain in chains:
                angles: list[float] = []
                for s in chain:
                    steps = max(1, math.ceil(s.length / 0.05))
                    for k in range(steps + 1):
                        x = s.a[0] + (s.b[0] - s.a[0]) * k / steps
                        y = s.a[1] + (s.b[1] - s.a[1]) * k / steps
                        if math.hypot(x - cx, y - cy) <= reach:
                            angles.append(math.degrees(math.atan2(y - cy, x - cx)) % 360.0)
                if not angles:       # the chain passes the rim of the reach between two sampled points
                    continue
                angles.sort()
                arc = 360.0 - max(b - a for a, b in zip(angles, [*angles[1:], angles[0] + 360.0], strict=True))
                if arc > HOOK_ARC_DEG:
                    out.append(Finding(board.layer_name(layer), (chain[0].net, chain[0].label),
                                       f"hook: the net's copper runs round {arc:.0f} degrees of a via of "
                                       f"{via.net}: lay it past one side of the via", at=via.at,
                                       measured=arc, limit=HOOK_ARC_DEG))
    return out


def jogs(layout: Layout) -> GateResult:
    """No needless bends. A zigzag, two consecutive bends of a trace that cancel (the runs before and
    after them parallel and on their way) over an offset under JOG_OFFSET_MM, fails. A trace more
    than DETOUR_FACTOR times, and DETOUR_SLACK_MM longer than, the shortest 0/45/90 path between its
    two ends is a remark: whether the board forces the detour is not in the file. A hook, one net's
    copper led round more than HOOK_ARC_DEG of another net's via, fails. Segments shorter
    than ANGLE_MIN_SEGMENT_MM are rounding; the nets of differential pairs, whose meanders match
    their lengths, are left out (PCB-DIFFPAIR)."""
    board = layout.board
    gate = GateResult("PCB-JOGS", "no needless bends: no zigzag, no detour",
                      limits={"zigzag_offset_mm": JOG_OFFSET_MM, "detour_factor": DETOUR_FACTOR,
                              "detour_slack_mm": DETOUR_SLACK_MM, "hook_arc_deg": HOOK_ARC_DEG})
    pairs = _pair_nets(board)
    by_trace: dict[int, list[Segment]] = defaultdict(list)
    for s in board.segments:
        by_trace[s.trace].append(s)
    zigzags = detours = skipped = 0
    for segs in by_trace.values():
        if segs[0].net in pairs:
            skipped += 1
            continue
        runs: list[tuple[float, Segment, Point, Point]] = []   # (direction, a segment, from, to), merged
        for s in segs:
            if s.length < ANGLE_MIN_SEGMENT_MM or s.arc:
                continue
            turn = math.degrees(math.atan2(s.b[1] - s.a[1], s.b[0] - s.a[0])) % 360.0
            if runs and runs[-1][1].layer == s.layer and min(abs(turn - runs[-1][0]), 360.0 - abs(turn - runs[-1][0])) < 1.0:
                runs[-1] = (runs[-1][0], runs[-1][1], runs[-1][2], s.b)
            else:
                runs.append((turn, s, s.a, s.b))
        for (d1, s1, a1, b1), (d2, s2, a2, b2), (d3, s3, a3, b3) in zip(runs, runs[1:], runs[2:], strict=False):
            if not (s1.layer == s2.layer == s3.layer) or min(abs(d1 - d3), 360.0 - abs(d1 - d3)) >= 1.0:
                continue
            ux, uy = math.cos(math.radians(d1)), math.sin(math.radians(d1))
            offset = abs((a3[0] - a1[0]) * uy - (a3[1] - a1[1]) * ux)
            if ANGLE_MIN_SEGMENT_MM <= offset < JOG_OFFSET_MM - CLEARANCE_ROUNDING_MM:
                zigzags += 1
                gate.add(Finding(board.layer_name(s2.layer), (s2.net, s2.label),
                                 f"zigzag: two bends that cancel over a {offset:.2f} mm offset "
                                 f"({math.dist(a2, b2):.2f} mm jog): run the trace straight",
                                 at=((a2[0] + b2[0]) / 2.0, (a2[1] + b2[1]) / 2.0), measured=offset,
                                 limit=JOG_OFFSET_MM))
        dx, dy = abs(segs[-1].b[0] - segs[0].a[0]), abs(segs[-1].b[1] - segs[0].a[1])
        shortest = max(dx, dy) + (math.sqrt(2.0) - 1.0) * min(dx, dy)
        routed = sum(s.length for s in segs)
        if shortest > 0.0 and routed > DETOUR_FACTOR * shortest and routed - shortest > DETOUR_SLACK_MM:
            detours += 1
            gate.add(Finding(board.layer_name(segs[0].layer), (segs[0].net, segs[0].label),
                             f"detour (a remark): {routed:.1f} mm routed where the shortest 0/45/90 path "
                             f"between its ends is {shortest:.1f} mm", at=segs[0].a,
                             measured=routed / shortest, limit=DETOUR_FACTOR))
    hooks = _hooks(board, pairs)
    for finding in hooks:
        gate.add(finding)
    gate.blocks = zigzags > 0 or bool(hooks) or not detours
    gate.numbers.update(traces=len(by_trace), zigzags=zigzags, hooks=len(hooks), detours=detours,
                        pair_traces_left_out=skipped)
    return gate.close()


# --------------------------------------------------------------------------- PCB-REFDES


DECOUPLING_MM = 2.0        # a surface-mount capacitor's supply pad to the pin it serves (RAG "pcb-layout": "Decoupling
                           # caps within 2 mm of IC power pins. Via to ground within 1 mm of cap ground pad.")
BULK_DECOUPLING_MM = 25.0  # a through-hole (electrolytic) one (RAG "adc-dac": "10-100uF electrolytic within 25mm")
DECOUPLING_VIA_MM = 1.0    # its ground pad to a ground via or ground through-hole pad
# Owner, 2026-12-18, on hand soldering with 1 mm between parts: the capacitor nearest the pin keeps DECOUPLING_MM; one
# that feeds it along the supply trace (the 10 uF behind the 100 nF) may stand up to CHAIN_DECOUPLING_MM off the pin
CHAIN_DECOUPLING_MM = 4.0
# Owner, 2026-12-18: on a trace carrying LARGE_CURRENT_A or more (the house threshold of solid pour joints) a capacitor
# is on the trace when its pad lies on the wide trace itself, no branch: a 0603 pad cannot take the trace in series
LARGE_CURRENT_A = 1.0
SUPPLY_NET = re.compile(r"^\+|^(VCC|VDD|VBUS|VIN|VBAT|AVDD|DVDD)", re.I)


def decoupling(board: Board, rules: Path | None = None) -> GateResult:
    """Every capacitor between a supply net and ground (RefDes C, two pads) stands at a pin it serves: its supply pad
    within DECOUPLING_MM (a through-hole one BULK_DECOUPLING_MM) of a pad of the same net of a part with three pads or
    more (an IC, a transistor, a connector) or of an inductor, and a ground via within DECOUPLING_VIA_MM of its ground pad. A supply net
    is one the rules file gives a current, or one named so (+..., VCC, VDD, VBUS, VIN, VBAT). The owner, 2026-12-16,
    on a 10 uF input capacitor 4.4 mm from its USB power switch on a 0.2 mm trace: "все вот такие конденсаторы хуй
    знает где"."""
    gate = GateResult("PCB-DECOUPLING", "supply capacitors stand at the pins they serve, on the supply trace to them, "
                      "with a ground via at hand",
                      limits={"smd_mm": DECOUPLING_MM, "through_hole_mm": BULK_DECOUPLING_MM,
                              "ground_via_mm": DECOUPLING_VIA_MM})
    named = list((_rules_data(rules).get("nets") or {}).keys())
    supply = lambda net: bool(SUPPLY_NET.match(net)) or any(fnmatch.fnmatchcase(net, n) for n in named)  # noqa: E731
    parts: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.owner and not pad.via:
            parts[pad.owner].append(pad)
    grounds = [p for p in board.pads if is_ground(p.net) and ((p.via and p.drilled) or (p.through and not p.via))]
    poured = {pour.net for pour in board.pours}
    nets: dict[str, list[Pad | Segment]] = defaultdict(list)
    for item in [*board.pads, *board.segments]:
        if item.net:
            nets[item.net].append(item)
    currents: dict[str, float] = {}
    copper_oz, rise = DEFAULT_COPPER_OZ, DEFAULT_TEMPERATURE_RISE_C
    if rules is not None and named:
        try:
            currents, copper_oz, rise, _feeds = _rules(rules)
        except ValueError:      # PCB-WIDTH fails a rules file it cannot trust; here it gives no currents
            pass

    def amperes(net: str) -> float:
        return max((a for n, a in currents.items() if n == net or fnmatch.fnmatchcase(net, n)), default=0.0)

    def on_wide_trace(cap: Pad) -> bool:
        """The pad lies on a trace of a net of LARGE_CURRENT_A or more, as wide as that current asks, that runs on
        past it: neither end of the trace's segment inside the pad (no branch into it)."""
        amps = amperes(cap.net or "")
        if amps < LARGE_CURRENT_A:
            return False
        wide = ipc2221_width_mm(amps, copper_oz, rise)
        return any(s.width >= wide - 1e-9 and distance(s.shape, cap.shape) <= 0.0
                   and not any(distance(Shape((end,), 0.0), cap.shape) <= 0.0 for end in (s.a, s.b))
                   for s in nets[cap.net or ""] if isinstance(s, Segment)
                   and (cap.layers is None or s.layer in cap.layers))

    judged = 0
    for ref, pads in sorted(parts.items()):
        if not re.fullmatch(r"C\d+", ref) or len(pads) != 2:
            continue
        gnd = [p for p in pads if is_ground(p.net)]
        hot = [p for p in pads if p.net and not is_ground(p.net)]
        if len(gnd) != 1 or len(hot) != 1 or not supply(hot[0].net):
            continue
        # an IC, a transistor or a connector; an inductor too: a regulator's output capacitor belongs at its coil
        pins = [q for owner, qs in parts.items() if owner != ref and (len(qs) >= 3 or re.fullmatch(r"L\d+", owner))
                for q in qs if q.net == hot[0].net]
        if not pins:
            continue
        judged += 1
        limit = BULK_DECOUPLING_MM if hot[0].through else DECOUPLING_MM
        gap, pin = min(((distance(hot[0].shape, q.shape), q) for q in pins), key=lambda found: found[0])
        where = board.layer_name(next(iter(hot[0].layers))) if hot[0].layers else "board"
        if gap > limit and not hot[0].through and gap <= CHAIN_DECOUPLING_MM:
            # behind a nearer capacitor at that pin on the supply trace: fed through it, its pad not reached from the
            # pin but through that capacitor's
            copper = nets[hot[0].net]
            nearer = [q for owner, qs in parts.items() if owner != ref and re.fullmatch(r"C\d+", owner) and len(qs) == 2
                      for q in qs if q.net == hot[0].net and distance(q.shape, pin.shape) <= DECOUPLING_MM]
            if any(_reaches(copper, pin, hot[0], None) and not _reaches(copper, pin, hot[0], q) for q in nearer):
                limit = CHAIN_DECOUPLING_MM
        if gap > limit:
            gate.add(Finding(where, (ref, hot[0].net, pin.label), f"{hot[0].net} pad {gap:.2f} mm from the nearest pin it "
                             f"can serve ({pin.label}): put the capacitor at that pin", hot[0].at, gap, limit))
        if hot[0].net not in poured and not _fed_through(board, nets[hot[0].net], hot[0], pin) \
                and not on_wide_trace(hot[0]):
            gate.add(Finding(where, (ref, hot[0].net, pin.label), f"{hot[0].net} reaches {pin.label} without passing "
                             f"{ref}'s pad: route the supply into the capacitor's pad and from there on to the pin, the "
                             "capacitor on the trace, not on a branch off it", hot[0].at))
        if not gnd[0].through:
            via = min((distance(gnd[0].shape, q.shape) for q in grounds if q is not gnd[0]), default=math.inf)
            if via > DECOUPLING_VIA_MM:
                gate.add(Finding(where, (ref, gnd[0].net or "GND"), f"no ground via within {DECOUPLING_VIA_MM:g} mm of "
                                 f"the ground pad (nearest {via:.2f} mm)", gnd[0].at, via, DECOUPLING_VIA_MM))
    gate.numbers.update(capacitors=judged)
    return gate.close()


def _reaches(copper: list[Pad | Segment], start: Pad, goal: Pad, avoid: Pad | None) -> bool:
    """Does the net's copper join start to goal without passing the avoided pad (two traces that meet inside it meet
    through it)?"""
    def layers(item: Pad | Segment) -> set[int] | None:
        return {item.layer} if isinstance(item, Segment) else (None if item.layers is None else set(item.layers))

    def touch(a: Pad | Segment, b: Pad | Segment) -> bool:
        la, lb = layers(a), layers(b)
        if la is not None and lb is not None and not la & lb:
            return False
        if avoid is not None and isinstance(a, Segment) and isinstance(b, Segment) \
                and distance(a.shape, avoid.shape) <= 0.0 and distance(b.shape, avoid.shape) <= 0.0:
            return False
        return distance(a.shape, b.shape) <= 0.0

    items = [q for q in copper if q is not avoid]
    seen, edge = {id(start)}, [start]
    while edge:
        here = edge.pop()
        if here is goal:
            return True
        for q in items:
            if id(q) not in seen and touch(here, q):
                seen.add(id(q))
                edge.append(q)
    return False


def _fed_through(board: Board, copper: list[Pad | Segment], cap: Pad, pin: Pad) -> bool:
    """Does every path of the net's copper from the pin to another part's pad (not the pin's own part's, not a
    capacitor's or a protection part's) pass the capacitor's pad? Two traces that meet inside that pad meet through it. True when the pin
    reaches no such pad at all. Reviewer, 2026-12-18: "а чо он не кладет конденсаторы прям на дорожки?"."""
    def layers(item: Pad | Segment) -> set[int] | None:
        return {item.layer} if isinstance(item, Segment) else (None if item.layers is None else set(item.layers))

    def touch(a: Pad | Segment, b: Pad | Segment) -> bool:
        la, lb = layers(a), layers(b)
        if la is not None and lb is not None and not la & lb:
            return False
        if isinstance(a, Segment) and isinstance(b, Segment) and distance(a.shape, cap.shape) <= 0.0 \
                and distance(b.shape, cap.shape) <= 0.0:
            return False
        return distance(a.shape, b.shape) <= 0.0

    guards = {ref for ref, value in board.parts if PROTECTION_PARTS.search(value)}      # a TVS stands before the capacitor (PCB-PROTECTION)
    target = lambda q: isinstance(q, Pad) and not q.via and q.owner not in (pin.owner, cap.owner, "copper shape", *guards) \
        and not re.fullmatch(r"C\d+", q.owner)  # noqa: E731
    items = [q for q in copper if q is not cap]
    seen, edge = {id(pin)}, [pin]
    while edge:
        here = edge.pop()
        if target(here):
            return False
        for q in items:
            if id(q) not in seen and touch(here, q):
                seen.add(id(q))
                edge.append(q)
    return True


# --------------------------------------------------------------------------- PCB-NOISE, PCB-PROTECTION


NOISE_MM = 2.0             # house: another net's trace or via to a converter's switching copper on its layer
BULK_CAP = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*[uµμ]", re.I)       # a capacitor of microfarads: what it joins to ground is a rail
RAIL_UF = 0.47
PROTECTION_STUB_MM = 1.0   # house: copper between a protection part's pad and the way the current takes past it
PROTECTION_REACH_MM = 20.0  # house: farther along the copper from every connector a protection part guards a rail, not a connector


def _supply_name(net: str) -> bool:
    return bool(SUPPLY_NAME.match(net.rsplit("/", 1)[-1]))


@dataclass
class Switching:
    """The switching nodes of the board's converters, and whose traces keep off them."""
    nets: dict[str, set[str]]                              # switched net -> the converters on it
    copper: list[tuple[int | None, Shape]]                 # their pads (None: every layer), traces and poured copper
    room: dict[str, float]                                 # net that keeps off -> how far, mm

    @property
    def meek(self) -> set[str]:
        """The nets the router keeps NOISE_MM off. shortcut: one with a pad nearer than that is not held, the gate judges it; hold it as
        far as its pad when boards show traces that come nearer."""
        return {n for n, far in self.room.items() if far >= NOISE_MM}


def switching(board: Board, supplies: Iterable[str] = ()) -> Switching:
    """A switching node joins an inductor (RefDes L, two nets) and an IC or a transistor; the inductor's other end is a rail: a supply by
    name or by the rules file, or a net with a capacitor of 0.47 uF or more to ground. A net with a capacitor
    straight to ground (a filter, an RF match) is none. Its copper swings by the whole input voltage in nanoseconds: every net keeps NOISE_MM off it, but ground, the rails, and
    the converter's own nets (on one of its pins, or behind a two-pin part on the node: a snubber). A net one of whose own pads stands
    nearer keeps as far as that pad: the rest is the placement's."""
    named = set(supplies)
    parts: dict[str, list[Pad]] = defaultdict(list)
    on: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.net and p.owner and p.part:
            parts[p.owner].append(p)
            on[p.net].append(p)
    values = dict(board.parts)
    bulk: set[str] = set()
    held: set[str] = set()                             # a capacitor straight to ground: a filter's or a supply's end, never the switched one
    for ref, ps in parts.items():
        nets = {p.net for p in ps}
        if not re.match(r"C\d", ref) or len(nets) != 2 or not any(is_ground(n) for n in nets):
            continue
        held |= nets
        found = BULK_CAP.search(values.get(ref, ""))
        if found and float(found[1].replace(",", ".")) >= RAIL_UF:
            bulk |= nets
    rail = lambda n: is_ground(n) or n in bulk or n in named or _supply_name(n)  # noqa: E731
    nodes: dict[str, set[str]] = {}
    for ref, ps in parts.items():
        ends = {p.net for p in ps}
        if not re.match(r"L\d", ref) or len(ends) != 2:
            continue
        for net in ends:
            other = next(n for n in ends if n != net)
            by = {p.owner for p in on[net] if len(parts[p.owner]) >= 3 and re.match(r"(U|IC|Q|T|VR|PS)\d", p.owner)}
            if net not in held and not is_ground(net) and not _supply_name(net) and rail(other) and not is_ground(other) and by:
                nodes.setdefault(net, set()).update(by)
    if not nodes:
        return Switching({}, [], {})
    own = {p.net for by in nodes.values() for ref in by for p in parts[ref]}
    own |= {p.net for n in nodes for q in on[n] if len(parts[q.owner]) == 2 for p in parts[q.owner]}
    copper: list[tuple[int | None, Shape]] = [(k, p.shape) for n in nodes for p in on[n] for k in ([None] if p.layers is None else sorted(p.layers))]
    copper += [(s.layer, s.shape) for s in board.segments if s.net in nodes]
    for n in nodes.keys() - {s.net for s in board.segments}:           # not laid yet: the straight way between its pads
        copper += [(k, Shape((p.at, q.at))) for i, p in enumerate(on[n]) for q in on[n][i + 1:] for k in sorted((p.layers or set()) & (q.layers or set()))]
    for pour in board.pours:
        if pour.net in nodes:
            rings = [ring for ring, _ in pour.fill.outlines if ring[0] == ring[-1]] if pour.fill is not None else [pour.outline]
            copper += [(pour.layer, Shape(tuple(ring), filled=True)) for ring in rings if len(ring) > 2]
    room = {}
    for net, ps in on.items():
        if net not in own and net not in nodes and not rail(net):
            near = min((distance(p.shape, c) for p in ps for k, c in copper if (k is None or p.on(k)) and box_gap(p.shape.box, c.box) < NOISE_MM), default=math.inf)
            room[net] = min(NOISE_MM, near)
    return Switching(nodes, copper, room)


def noise(board: Board, rules: Path | None = None) -> GateResult:
    """No signal beside a converter's switching node: see `switching`. A reviewer, 2026-12-23, on the enable of a USB switch laid between
    the pads of a buck converter's inductor, 0.2 mm off the switching one: "вот это - очень шумящий домен, а там сигнальная дорожка идет;
    его лучше окружить только питанием". The same layer only: an inner plane shields the others."""
    gate = GateResult("PCB-NOISE", "no signal beside a converter's switching node", limits={"distance_mm": NOISE_MM})
    data = _rules_data(rules)
    node = switching(board, [n for n in {p.net for p in board.pads if p.net} if any(fnmatch.fnmatchcase(n, w) for w in data.get("nets") or {})])
    grid = Grid(2.0)
    for _k, shape in node.copper:
        grid.add(shape.box)
    worst: dict[tuple[str, int], tuple[float, Point, str]] = {}
    items = [(s.net, s.layer, s.shape, s.label) for s in board.segments]
    items += [(p.net, k, p.shape, "via") for p in board.pads if p.via and p.drilled for k in (board.layers if p.layers is None else sorted(p.layers))]
    for net, layer, shape, label in items if node.copper else ():
        for j in grid.near(shape.box, node.room[net]) if net in node.room else ():
            k, copper = node.copper[j]
            gap = distance(shape, copper) if k is None or k == layer else math.inf
            if gap < node.room[net] - CLEARANCE_ROUNDING_MM and gap < worst.get((net, layer), (math.inf,))[0]:
                worst[net, layer] = gap, nearest_point(shape, copper), label
    for (net, layer), (gap, at, label) in worst.items():
        gate.add(Finding(board.layer_name(layer), (net, *sorted(node.nets)), f"{label} runs {gap:.2f} mm off the switching node "
                         f"{', '.join(sorted(node.nets))}: lead it round, or below a ground plane; only ground and the supplies stand there",
                         at, gap, node.room[net]))
    gate.numbers.update(switching_nets=len(node.nets), nets_judged=len(node.room))
    return gate.close()


def protection(board: Board, rules: Path | None = None) -> GateResult:
    """A protection part (PROTECTION_PARTS by its value) stands on the way from the connector to what it protects: on every contact's
    shortest copper to the nearest part of three pads or more, its pad no more than PROTECTION_STUB_MM of copper off that way. A surge takes
    the way past a stub: its inductance adds to the clamp's voltage. A part guards the connector nearest to it by copper, within
    PROTECTION_REACH_MM (farther off it is not judged); of several on one
    line the nearest to each contact's way counts. On a supply a finding fails; on other lines it is a remark (owner,
    2026-12-20: on a prototype the ESD parts are not worth the trouble). A net with a pour is not judged: a plane has no way of its own."""
    gate = GateResult("PCB-PROTECTION", "protection parts stand on the way from the connector, not on a stub",
                      limits={"stub_mm": PROTECTION_STUB_MM})
    named = list((_rules_data(rules).get("nets") or {}).keys())
    parts: dict[str, list[Pad]] = defaultdict(list)
    on: dict[str, list[Pad]] = defaultdict(list)
    for p in board.pads:
        if p.net and p.owner and p.part:
            parts[p.owner].append(p)
            on[p.net].append(p)
    guards = {ref for ref, value in board.parts if PROTECTION_PARTS.search(value)}
    lines = {ref: {p.net for p in parts[ref] if not is_ground(p.net)} for ref in guards}
    is_supply = lambda n: _supply_name(n) or any(fnmatch.fnmatchcase(n, w) for w in named)  # noqa: E731
    plug = lambda p: bool(re.match(r"(J|P|CN|CON|X|USB)\d", p.owner))  # noqa: E731
    poured = {pour.net for pour in board.pours}
    judged = 0
    blocks = False
    for net in sorted(set().union(*lines.values()) - poured):
        supply = is_supply(net)
        # an array's supply pin is its reference, not a line it protects
        diodes = [p for p in on[net] if p.owner in guards and (not supply or lines[p.owner] == {net})]
        loads = [p for p in on[net] if len(parts[p.owner]) >= 3 and p.owner not in guards and not plug(p)]
        if not diodes or not loads or not any(plug(p) for p in on[net]):
            continue
        graph = _copper_graph(board, net, on[net])
        far = {id(d): _lengths(graph, id(d))[0] for d in diodes}
        mine: dict[str, list[Pad]] = defaultdict(list)          # connector -> the diodes that guard it: it is the nearest by copper
        for d in diodes:
            contact = min((p for p in on[net] if plug(p)), key=lambda p: far[id(d)].get(id(p), math.inf))
            if far[id(d)].get(id(contact), math.inf) <= PROTECTION_REACH_MM:
                mine[contact.owner].append(d)
        for owner, own in mine.items():
            judged += len(own)
            worst: tuple[float, Pad, Pad, Pad] | None = None
            for c in (p for p in on[net] if p.owner == owner):
                reach, back = _lengths(graph, id(c))
                load = min(loads, key=lambda p: reach.get(id(p), math.inf))
                if id(load) not in reach:
                    continue
                way: list[Any] = [id(load)]
                while way[-1] in back:
                    way.append(back[way[-1]])
                off, d = min(((min(far[id(d)].get(q, math.inf) for q in way), d) for d in own), key=lambda found: found[0])
                if off < math.inf and (worst is None or off > worst[0]):
                    worst = off, d, c, load
            if worst is not None and worst[0] > PROTECTION_STUB_MM:
                off, d, c, load = worst
                blocks |= supply
                gate.add(Finding(board.layer_name(next(iter(d.layers))) if d.layers else "board", (d.owner, net, c.label),
                                 f"{off:.2f} mm of copper off the way {c.label} -> {load.label}: lead the line from the connector into "
                                 f"{d.label} and on from there" + ("" if supply else " (a remark)"), d.at, off, PROTECTION_STUB_MM))
    gate.blocks = blocks
    gate.numbers.update(pads_judged=judged)
    return gate.close()


def _copper_graph(board: Board, net: str, pads: list[Pad]) -> dict[Any, list[tuple[Any, float]]]:
    """The net's copper as a graph: a node for every place (rounded, by layer) where traces end or meet, one for each pad and via; an edge is
    as long as the trace between, and nothing inside a pad."""
    node = lambda p, k: (round(p[0], 2), round(p[1], 2), k)  # noqa: E731
    graph: dict[Any, list[tuple[Any, float]]] = defaultdict(list)

    def link(a: Any, b: Any, length: float) -> None:
        graph[a].append((b, length))
        graph[b].append((a, length))

    places: dict[int, set[Point]] = defaultdict(set)
    traces = [s for s in board.segments if s.net == net]
    vias = [p for p in board.pads if p.via and p.drilled and p.net == net]
    layers = sorted({s.layer for s in traces})
    for s in traces:
        places[s.layer] |= {s.a, s.b}
    for p in (*vias, *pads):
        for k in layers:
            if p.on(k):
                places[k].add(p.at)
    for s in traces:
        long = s.length
        stops = []
        for q in places[s.layer]:
            t = 0.0 if long < 1e-9 else max(0.0, min(1.0, ((q[0] - s.a[0]) * (s.b[0] - s.a[0]) + (q[1] - s.a[1]) * (s.b[1] - s.a[1])) / long ** 2))
            if math.dist(q, (s.a[0] + t * (s.b[0] - s.a[0]), s.a[1] + t * (s.b[1] - s.a[1]))) <= s.width / 2:
                stops.append((t, q))
        stops.sort()
        for (t, p), (u, q) in zip(stops, stops[1:]):
            link(node(p, s.layer), node(q, s.layer), (u - t) * long)
    for p in (*vias, *pads):
        for k in layers:
            if p.on(k):
                for q in places[k]:
                    if distance(Shape((q,)), p.shape) <= 1e-6:
                        link(id(p), node(q, k), 0.0)
    return graph


def _lengths(graph: dict[Any, list[tuple[Any, float]]], start: Any) -> tuple[dict[Any, float], dict[Any, Any]]:
    """Copper length from the start to every node it reaches, and the node before each on the shortest way."""
    far, back, heap, count = {start: 0.0}, {}, [(0.0, 0, start)], 0
    while heap:
        run, _, at = heapq.heappop(heap)
        if run > far[at]:
            continue
        for other, length in graph.get(at, ()):
            if run + length < far.get(other, math.inf) - 1e-9:
                far[other], back[other] = run + length, at
                count += 1
                heapq.heappush(heap, (run + length, count, other))
    return far, back


COURTYARD_MM = 0.25      # IPC-7351's courtyard excess round a land pattern, nominal density (as placement.COURTYARD)
# Hand soldering is the default (owner, 2026-12-18: "собирай изначально под неё, если не просят под автомонтаж
# отдельно"; R58, R59, R83 0.53 mm from the ESP32 module's pins: "паяльником не пройдешь, слишком близко"). The rules
# file's "assembly": "machine" asks for machine assembly: the courtyards alone then, a remark.
HAND_GAP_MM = 1.0        # pads of two parts apart, room for an iron's tip between them
HAND_GAP_WIDE_MM = 1.5   # beside a connector's or a module's pins, which take the iron longer
# A pad keeps this far off another part's body (its assembly drawing, a round body as its circle): IPC-7351's courtyard
# excess (owner, 2026-12-20: C50's pad 0.06 mm short of the USB-A socket J13's body, "пересечение")
BODY_GAP_MM = COURTYARD_MM
WIDE_PART = re.compile(r"^(J|P|X|CN|CON|USB)\d")
MODULE = re.compile(r"WROOM|WROVER|MODULE|MINI-\d|PICO", re.I)


def hand_assembly(data: dict[str, Any]) -> bool:
    """The board is for hand soldering unless the rules file says "assembly": "machine"."""
    return data.get("assembly", "hand") != "machine"


def hand_gap(board: Board, *refs: str) -> float:
    """The room an iron needs between the pads of these parts: more beside a connector or a module."""
    values = dict(board.parts)
    wide = any(WIDE_PART.match(r) or MODULE.search(board.footprints.get(r, ("",))[0] + " " + values.get(r, ""))
               for r in refs)
    return HAND_GAP_WIDE_MM if wide else HAND_GAP_MM


def body_strokes(board: Board) -> dict[str, list[Shape]]:
    """RefDes -> the strokes of the part's assembly drawing: its body's outline."""
    strokes: dict[str, list[Shape]] = defaultdict(list)
    for side, shape, label in board.strokes:
        if side.endswith(" Assy"):
            strokes[label.split(" ")[0]].append(shape)
    return strokes


def body_areas(board: Board) -> dict[str, list[Shape]]:
    """RefDes -> the outlines of its body; a closed one is the body's area, so what is drawn inside it overlaps it."""
    return {ref: [Shape(s.points, s.radius, filled=True) if len(s.points) > 3 and s.points[0] == s.points[-1] else s
                  for s in strokes] for ref, strokes in body_strokes(board).items()}


def bodies(board: Board) -> dict[str, tuple[str, tuple[float, float, float, float]]]:
    """RefDes -> (side, the box of the part's assembly drawing): the body it stands with on the board."""
    boxes: dict[str, tuple[str, list[Point]]] = {}
    for side, shape, label in board.strokes:
        if side.endswith(" Assy"):
            ref = label.split(" ")[0]
            boxes.setdefault(ref, (side.split(" ")[0], []))[1].extend(
                [shape.box[:2], shape.box[2:]])
    return {ref: (side, box_of(pts)) for ref, (side, pts) in boxes.items()}


def package_class(pads: list[Pad], body: tuple[float, float, float, float] | None) -> str | None:
    """The part's row in a fab's spacing table, from its pads and the box of its body outline alone (footprint and part
    names are free text): two SMD pads -> a chip by body length; pads in two facing rows -> SOT (up to 8 pads, body
    up to 3.6 mm) or SOP/SOIC (pitch up to 1.3 mm); pads on four sides at a pitch up to 0.8 mm, any under the body
    -> QFN when the pad centres lie inside the outline, QFP when outside; a full grid of equal square pads -> BGA.
    None (not told) for a through-hole part, a part without an outline, four pads in a square (a crystal, an LED),
    two rows with a pad under the body (a DFN, a module) and anything else."""
    tol = 0.05
    # shortcut: a part at an angle other than a multiple of 90 degrees is not classed; rotate into the part's frame if
    # such boards come
    if (body is None or len(pads) < 2 or any(p.through for p in pads)
            or any(abs(math.remainder(p.angle, math.pi / 2)) > 1e-3 for p in pads)):
        return None
    w, h = body[2] - body[0], body[3] - body[1]
    long, short = max(w, h), min(w, h)
    if len(pads) == 2:
        if short > 1.9:
            return None
        return ("chip 0201/0402" if long <= 1.3 else "chip 0603/0805" if long <= 2.4 else
                "chip 1206" if long <= 3.6 else None)
    xs, ys = [p.at[0] for p in pads], [p.at[1] for p in pads]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    on = lambda v, a, b: abs(v - a) < tol or abs(v - b) < tol  # noqa: E731

    def pitch(lines: list[list[float]]) -> float:
        """The least step between neighbouring pads along any of these lines of pad coordinates."""
        return min((b - a for line in lines for a, b in zip(sorted(line), sorted(line)[1:])), default=math.inf)

    cols, rows = all(on(x, x0, x1) for x in xs), all(on(y, y0, y1) for y in ys)
    if cols != rows:   # two facing rows; both true is four pads in a square
        if rows:
            lines = [[p.at[0] for p in pads if abs(p.at[1] - y) < tol] for y in (y0, y1)]
        else:
            lines = [[p.at[1] for p in pads if abs(p.at[0] - x) < tol] for x in (x0, x1)]
        if len(pads) <= 8 and long <= 3.6:
            return "SOT"
        return "SOP/SOIC" if pitch(lines) <= 1.3 else None
    sizes = {(round(p.shape.box[2] - p.shape.box[0], 2), round(p.shape.box[3] - p.shape.box[1], 2)) for p in pads}
    if (len(pads) >= 9 and len(sizes) == 1 and abs(next(iter(sizes))[0] - next(iter(sizes))[1]) < 0.01
            and len({round(x, 2) for x in xs}) >= 3 and len({round(y, 2) for y in ys}) >= 3
            and any(not on(p.at[0], x0, x1) and not on(p.at[1], y0, y1) for p in pads)):
        return "BGA"
    sides = [[p.at[1] for p in pads if abs(p.at[0] - x) < tol and not on(p.at[1], y0, y1)] for x in (x0, x1)] + \
            [[p.at[0] for p in pads if abs(p.at[1] - y) < tol and not on(p.at[0], x0, x1)] for y in (y0, y1)]
    if not all(sides) or pitch(sides) > 0.8:
        return None
    ring = [p for p in pads if on(p.at[0], x0, x1) or on(p.at[1], y0, y1)]
    inside = [body[0] < p.at[0] < body[2] and body[1] < p.at[1] < body[3] for p in ring]
    return "QFN" if all(inside) else "QFP" if not any(inside) else None


def part_gap(table: list[list[Any]], a: str | None, b: str | None) -> float | None:
    """The fab's least spacing between parts of these classes; None when its table does not name the pair."""
    match = lambda row, c: row == c or (row == "chip" and c is not None and c.startswith("chip"))  # noqa: E731
    return next((float(mm) for x, y, mm in table
                 if (match(x, a) and match(y, b)) or (match(x, b) and match(y, a))), None)


def spacing(board: Board, rules: Path | None = None) -> GateResult:
    """No part stands under another's body on its side (a pad of it inside the box of the other's assembly drawing;
    the owner, 2026-12-18: C46 and C50 under the USB-A sockets), and no pad comes within BODY_GAP_MM of another part's
    body outline (a round body as its circle; owner, 2026-12-20: C50 0.06 mm off J13's body), and no part's body
    outline comes nearer another's on its side than the fab's least spacing for the two packages (its
    "part_spacing_mm", classes by package_class; BODY_GAP_MM for a pair it does not name; owner, 2026-12-20: "норма
    зазора между контурами - делай по минималке разрешенной jlc") (owner, 2026-12-20: "keep the distance from the
    outlines, not from the lands"; a closed outline counts as the body's area, so a body inside another's outline
    overlaps it). Bodies are the parts' assembly drawings: a part without one, and a board-level assembly drawing, are
    not judged; a pair already reported by a pad is not reported again. For hand soldering (the default) the pads of
    two parts keep HAND_GAP_MM apart, HAND_GAP_WIDE_MM beside a connector or a module. For machine assembly two parts whose
    courtyards overlap (each the box round the part's pads grown by COURTYARD_MM) are a remark, with the gap between
    their nearest pads: a decoupling capacitor is put against its pin on purpose."""
    data = _rules_data(rules) if rules is not None else {}
    hand = hand_assembly(data)
    gate = GateResult("PCB-SPACING", "no part under another's body; parts far enough apart for "
                      + ("a soldering iron" if hand else "machine assembly"),
                      limits={"assembly": "hand" if hand else "machine"} | (
                          {"gap_mm": HAND_GAP_MM, "gap_beside_connector_or_module_mm": HAND_GAP_WIDE_MM} if hand
                          else {"courtyard_mm": COURTYARD_MM}))
    if data.get("assembly", "hand") not in ("hand", "machine"):
        gate.add(Finding("rules", ("assembly",), f'"assembly" is "hand" or "machine", not {data["assembly"]!r}'))
    known = {ref for ref, _ in board.parts}
    parts: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.owner in known and not pad.via:
            parts[pad.owner].append(pad)
    sides = {ref: set(board.layers) if any(p.layers is None for p in pads) else {k for p in pads for k in p.layers or ()}
             for ref, pads in parts.items()}
    side_of = {name: k for k, name in ((k, board.layer_name(k)) for k in board.layers)}
    outlines = body_strokes(board)
    for ref, (side, (x0, y0, x1, y1)) in sorted(bodies(board).items()):
        layer = side_of.get(side)
        for other, pads in sorted(parts.items()):
            under = [p for p in pads if other != ref and layer in sides[other]
                     and x0 < p.at[0] < x1 and y0 < p.at[1] < y1]
            if under:
                gate.add(Finding(side, (other, ref), f"{other} stands under {ref}'s body: move it out from under it",
                                 under[0].at))
                continue
            near = [(distance(p.shape, stroke), p) for p in pads if other != ref and layer in sides[other]
                    for stroke in outlines.get(ref, ())]
            gap, pad = min(near, key=lambda found: found[0], default=(math.inf, None))
            if pad is not None and gap < BODY_GAP_MM - CLEARANCE_ROUNDING_MM:
                gate.add(Finding(side, (other, ref), f"{pad.label} stands {max(gap, 0.0):.2f} mm off {ref}'s body: "
                                 f"a pad keeps {BODY_GAP_MM:g} mm off another part's body: move it away", pad.at,
                                 gap, BODY_GAP_MM))
    reported = {frozenset(f.objects) for f in gate.findings}
    areas = {ref: shapes for ref, shapes in body_areas(board).items() if ref in known}
    boxes = bodies(board)
    spec = data.get("fab", JLCPCB_LIMITS)
    table = (spec.get("part_spacing_mm") or []) if isinstance(spec, dict) else []
    fab = spec.get("name", "the fab") if isinstance(spec, dict) else ""
    classes = {ref: package_class(parts.get(ref, []), boxes[ref][1]) for ref in areas}
    named = sorted(areas)
    for i, a in enumerate(named):
        for c in named[i + 1:]:
            table_mm = part_gap(table, classes[a], classes[c]) if classes[a] and classes[c] else None
            need, why = ((table_mm, f"{fab} minimum for {classes[a]}–{classes[c]}") if table_mm is not None
                         else (BODY_GAP_MM, "courtyard excess"))
            if (boxes[a][0] != boxes[c][0] or frozenset((a, c)) in reported
                    or box_gap(boxes[a][1], boxes[c][1]) >= need - CLEARANCE_ROUNDING_MM):
                continue
            gap, p, q = min(((distance(p, q), p, q) for p in areas[a] for q in areas[c]), key=lambda found: found[0])
            if gap < need - CLEARANCE_ROUNDING_MM:
                gate.add(Finding(boxes[a][0], (a, c), (f"{a}'s body overlaps {c}'s body" if gap <= 0.0 else
                                                       f"{a}'s body stands {gap:.2f} mm off {c}'s body")
                                 + f": bodies keep {need:g} mm apart ({why}): move them apart", nearest_point(p, q),
                                 gap, need))
    grow = 0.0 if hand else COURTYARD_MM
    yards = {}
    for ref, pads in parts.items():
        x0, y0, x1, y1 = box_of([q for p in pads for q in (p.shape.box[:2], p.shape.box[2:])])
        yards[ref] = (x0 - grow, y0 - grow, x1 + grow, y1 + grow)
    refs = sorted(yards)
    for i, a in enumerate(refs):
        ax0, ay0, ax1, ay1 = yards[a]
        for c in refs[i + 1:]:
            cx0, cy0, cx1, cy1 = yards[c]
            need = hand_gap(board, a, c) if hand else 0.0
            if (not sides[a] & sides[c] or min(ax1, cx1) - max(ax0, cx0) <= -need + 1e-6
                    or min(ay1, cy1) - max(ay0, cy0) <= -need + 1e-6):
                continue
            gap, p, _q = min(((distance(p.shape, q.shape), p, q) for p in parts[a] for q in parts[c]
                              if p.layers is None or q.layers is None or set(p.layers) & set(q.layers)),
                             key=lambda found: found[0], default=(math.inf, None, None))
            where = board.layer_name(min(sides[a] & sides[c]))
            if hand and gap < need - CLEARANCE_ROUNDING_MM:
                gate.add(Finding(where, (a, c), f"pads {gap:.2f} mm apart: a soldering iron needs {need:g} mm "
                                 "between them: move the parts apart (machine assembly: the rules file's "
                                 '"assembly": "machine")', p.at, gap, need))
            elif not hand and p is not None:
                gate.add(Finding(where, (a, c), f"courtyards overlap (a remark): pads {gap:.2f} mm apart",
                                 p.at, gap, 2 * COURTYARD_MM))
    gate.blocks = hand or any("body" in f.message or f.where == "rules" for f in gate.findings)
    gate.numbers.update(parts=len(refs), parts_without_body=len(set(refs) - set(areas)))
    return gate.close()


NAME_MARGIN_MM = 0.06       # a text's box stands this far round its letters (text.py)


def _letters(box: Shape) -> Shape:
    """The letters of a one-line text, without the empty margin of its box."""
    if len(box.points) != 4:
        return box
    (ax, ay), (bx, by), _c, (dx, dy) = box.points
    w, h = math.dist((ax, ay), (bx, by)), math.dist((ax, ay), (dx, dy))
    if min(w, h) <= 2 * NAME_MARGIN_MM:
        return box
    ux, uy, vx, vy = (bx - ax) / w, (by - ay) / w, (dx - ax) / h, (dy - ay) / h
    m = NAME_MARGIN_MM
    return Shape(tuple((ax + ux * p + vx * q, ay + uy * p + vy * q) for p, q in ((m, m), (w - m, m), (w - m, h - m), (m, h - m))), filled=True)


def refdes(board: Board) -> GateResult:
    """Every part with pads shows its RefDes on the silk of its side (not only on the assembly
    layer, whose text prints over the pads in a review PDF), placed in the file, readable (as
    PCB-SILK: high enough, not upside down, not mirrored on the top side) and clear of every pad
    and hole, on the board, and its letters on no part's body, its own too: a fitted part covers
    them (the owner's word on run-m42k, 2026-12-23). A body is the part's assembly drawing: a part
    without one covers nothing here."""
    gate = GateResult("PCB-REFDES", "every part's RefDes is on the silk of its side, readable and "
                      "clear of pads and bodies", limits={"min_height_mm": SILK_MIN_HEIGHT_MM})
    margin = board.silk_clearance or 0.0
    pads_of: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.part:
            pads_of[pad.owner].append(pad)
    sides, areas = bodies(board), body_areas(board)
    shown = 0
    for ref, (_footprint, bottom) in sorted(board.footprints.items()):
        if not pads_of.get(ref):
            continue                                       # a mounting hole, a logo
        side = f"{'Bottom' if bottom else 'Top'} Silk"
        texts = [t for t in board.texts if t.owner == ref and t.text == ref]
        silk = [t for t in texts if t.layer == side]
        if not silk:
            elsewhere = sorted({t.layer for t in texts})
            gate.add(Finding(side, (ref,), "RefDes is not on the silk of its side"
                             + (f": only on {', '.join(elsewhere)}" if elsewhere else ""), at=pads_of[ref][0].at))
            continue
        text = silk[0]
        if not text.placed:
            gate.add(Finding(side, (ref,), "RefDes is placed by DipTrace (Align is not Position): its "
                             "place is not in the file", at=pads_of[ref][0].at))
            continue
        shown += 1
        turn = math.degrees(text.angle) % 360.0
        faults = []
        if text.height is None or text.height < SILK_MIN_HEIGHT_MM:
            faults.append(f"{text.height or 0:.2f} mm high, under {SILK_MIN_HEIGHT_MM:g} mm")
        if 90.0 + SILK_UPSIDE_DOWN_TOLERANCE_DEG < turn < 270.0 - SILK_UPSIDE_DOWN_TOLERANCE_DEG:
            faults.append("upside down")
        if side.startswith("Top") and text.mirrored:
            faults.append("mirrored")
        copper = board.silk_layer(side)
        hit = sorted({p.label for p in board.pads if copper is not None and p.on(copper)
                      and distance(text.shape, p.shape) <= margin}
                     | {f"{owner} hole" for at, size, owner in board.holes
                        if distance(text.shape, Shape((at,), size / 2.0)) <= margin})
        if hit:
            faults.append("on " + ", ".join(hit[:3]) + (" ..." if len(hit) > 3 else ""))
        ink = _letters(text.shape)
        under = [r for r, (face, box) in sorted(sides.items()) if r in board.footprints and side.startswith(face)
                 and box_gap(ink.box, box) <= 0.0 and any(distance(ink, a) <= 0.0 for a in areas[r])]
        if under:
            faults.append("under " + ", ".join("its own body" if r == ref else f"{r}'s body" for r in under[:3]))
        if len(board.outline) > 2 and not _on_board(text.shape, board.outline):
            faults.append("not inside the board outline")
        if faults:
            gate.add(Finding(side, (ref,), "RefDes is " + "; ".join(faults), at=text.shape.centre()))
    gate.numbers.update(parts=sum(1 for r in board.footprints if pads_of.get(r)), on_their_silk=shown)
    return gate.close()


# --------------------------------------------------------------------------- PCB-PAIRFANOUT

# TI SPRAAR7J (High-Speed Interface Layout Guidelines, 2023) 3.3: a pair runs together, symmetric and
# parallel; deviations "must be as short as possible" (a package break-out within 0.25 in); 3.10: parts
# on a pair are placed symmetrically; 3.11: a bend keeps more than 135 degrees (a turn of 45 at most).
PAIR_UNCOUPLED_MM = 6.35    # SPRAAR7J 3.3: the break-out within 0.25 in, the one length TI gives
# (a three-pin in-pair ESD part, SOT-723: pins 0.8 mm apart on a 0.5 mm pair, its ground pad between
# the lines needing a via, takes about 2.2-2.5 mm per line with square pad entries)
PAIR_SKEW_MM = 0.1          # house, for SPRAAR7J 3.3 and 3.10 "symmetric": the two lines alike to this
PAIR_TURN_DEG = 45.0        # SPRAAR7J 3.11
PAIR_COUPLED_TOL_MM = 0.05  # a run this near the pair's own pitch is coupled


def pair_fanout(layout: Layout) -> GateResult:
    """Where a differential pair passes through a part (an ESD array, a series resistor: each of its
    two pads joined by traces on two sides that lead on to the pair's coupled run or to another
    part), each line's copper from the last coupled run before the
    part to the first after it, less the pad, is its uncoupled stretch: at most PAIR_UNCOUPLED_MM, the
    two lines' within PAIR_SKEW_MM of each other, every bend in it a turn of PAIR_TURN_DEG at most, and
    one oblique run per side (one 45 degree jog toward the pad). Coupled: a segment parallel to one of
    the other line, at the pair's pitch (the spacing of the most of their parallel length) within
    PAIR_COUPLED_TOL_MM, or closer than that down to a declared pair's own gap rule. Pairs as PCB-DIFFPAIR finds them: declared, or named _DP/_DM, D+/D-."""
    board = layout.board
    gate = GateResult("PCB-PAIRFANOUT", "a pair's fan-out at a part in it is short, symmetric and "
                      "gently bent", limits={"uncoupled_mm": PAIR_UNCOUPLED_MM, "skew_mm": PAIR_SKEW_MM,
                                             "turn_deg": PAIR_TURN_DEG, "source": "TI SPRAAR7J 3.3, 3.10, 3.11"})
    nets = {s.net for s in board.segments} | {p.net for p in board.pads if p.net}
    pairs = [(pos, neg) for pos, neg, _ in board.diff_pairs]
    pairs += named_pairs(nets)
    first, last = len(board.pads), layout.node_count
    touch = _net_copper(layout, {n for pair in pairs for n in pair})
    judged = 0
    declared = {(pos, neg): gap for pos, neg, gap in board.diff_pairs}
    for pos, neg in dict.fromkeys(pairs):
        ruled = declared.get((pos, neg), 0.0)
        segs = {net: [(first + i, s) for i, s in enumerate(board.segments) if s.net == net] for net in (pos, neg)}

        def parallel(a: Segment, b: Segment) -> tuple[float, float, float] | None:
            """(centre-line distance, overlap along them, where on `a` from a.a the overlap begins) of two
            parallel segments on one layer."""
            if a.layer != b.layer or a.length <= 0.0 or b.length <= 0.0:
                return None
            ux, uy = (a.b[0] - a.a[0]) / a.length, (a.b[1] - a.a[1]) / a.length
            vx, vy = (b.b[0] - b.a[0]) / b.length, (b.b[1] - b.a[1]) / b.length
            if abs(ux * vy - uy * vx) > math.sin(math.radians(1.0)):
                return None
            gap = abs((b.a[0] - a.a[0]) * uy - (b.a[1] - a.a[1]) * ux)
            t = sorted(((q[0] - a.a[0]) * ux + (q[1] - a.a[1]) * uy) for q in (b.a, b.b))
            return gap, max(0.0, min(a.length, t[1]) - max(0.0, t[0])), max(0.0, t[0])

        spans: Counter[float] = Counter()
        for _n, a in segs[pos]:
            for _m, b in segs[neg]:
                found = parallel(a, b)
                if found and found[1] > 0.0 and found[0] < 2.0:
                    spans[round(found[0], 2)] += found[1]
        if not spans:
            continue
        # the widest spacing that holds a fifth of the parallel length: a pair necks down between the holes of a
        # connector, sometimes for most of a short run, and never spreads for long
        pitch = max(d for d, mm in spans.items() if mm >= 0.2 * sum(spans.values()))

        def closest(a: Segment, b: Segment) -> float:
            """The least centre distance at which two lines still count as the pair's coupled run: the pitch less
            the tolerance, or, for a declared pair, as close as its own gap rule lets them (between two
            through-hole pads of a connector row a pair has to run closer than its pitch)."""
            floor = pitch - PAIR_COUPLED_TOL_MM
            return min(floor, (a.width + b.width) / 2.0 + ruled) if ruled > 0.0 else floor

        def lead_in(seg: Segment, net: str, came: Point) -> float | None:
            """How far `seg`, entered at its end nearer `came`, runs before the pair's other line is beside it at
            the pitch; None when it never is. What the segment does past that run (the longer outer line of a
            bend, a via set further on) is not this part's fan-out."""
            other = neg if net == pos else pos
            from_a = math.dist(seg.a, came) <= math.dist(seg.b, came)
            leads = [found[2] if from_a else seg.length - found[2] - found[1] for _m, b in segs[other]
                     if (found := parallel(seg, b)) and found[1] > 0.0
                     and closest(seg, b) - 1e-6 <= found[0] <= pitch + PAIR_COUPLED_TOL_MM + 1e-6]
            return max(0.0, min(leads)) if leads else None

        owners: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        for node, pad in enumerate(board.pads):
            if pad.part and pad.net in (pos, neg):
                owners[pad.owner][pad.net].append(node)
        for part, by_net in sorted(owners.items()):
            if set(by_net) != {pos, neg}:
                continue
            stretch: dict[str, tuple[float, list[str]]] = {}
            for net, pad_nodes in by_net.items():
                pad = board.pads[pad_nodes[0]]
                starts = [m for m in touch.get(pad_nodes[0], ()) if first <= m < last
                          and distance(Shape((board.segments[m - first].a, board.segments[m - first].b)),
                                       pad.shape) <= 0.0]
                if len(starts) < 2:
                    break                              # the pair ends at this part: its pads are its ends
                length, faults, reached = 0.0, [], set()
                runs: dict[int, list[float]] = defaultdict(list)   # directions of each side's uncoupled segments
                along: dict[int, float] = {}                       # direction of the pair where the side joins it
                walked: set[int] = set()
                queue = deque((start, side, pad.at) for side, start in enumerate(starts))   # each side from its start
                while queue:
                        node, side, came = queue.popleft()
                        if node in walked:
                            continue
                        walked.add(node)
                        if node < first:               # a via: the line goes on from it on another layer
                            queue.extend((m, side, board.pads[node].at) for m in touch.get(node, ())
                                         if first <= m < last and m not in walked)
                            continue
                        seg = board.segments[node - first]
                        lead = lead_in(seg, net, came)
                        heading = math.degrees(math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0]))
                        if lead is not None:
                            length += lead
                            reached.add(side)
                            along.setdefault(side, heading)
                            continue                   # back in the pair
                        length += seg.length
                        runs[side].append(heading)
                        far = seg.b if math.dist(seg.a, came) <= math.dist(seg.b, came) else seg.a
                        queue.extend((m, side, far) for m in touch.get(node, ()) if m not in walked and
                                     (first <= m < last or board.pads[m].via) and m not in pad_nodes)
                        if any(m < first and board.pads[m].part and board.pads[m].owner != part
                               for m in touch.get(node, ())):
                            reached.add(side)          # on to the next part (a connector's pin)
                        for m in touch.get(node, ()):
                            if first <= m < last and m not in walked:
                                other = board.segments[m - first]
                                turn = abs((math.degrees(math.atan2(other.b[1] - other.a[1], other.b[0] - other.a[0]))
                                            - math.degrees(math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0])) + 180.0)
                                           % 360.0 - 180.0)
                                turn = min(turn, 180.0 - turn) if turn > 90.0 else turn
                                if turn > PAIR_TURN_DEG + ANGLE_TOLERANCE_DEG:
                                    faults.append(f"a {turn:.0f} degree turn")
                if len(reached) < 2:
                    break                              # one side leads nowhere: the pair ends here (a connector, an IC)
                # oblique to the pair as it runs there: a part set at 45 degrees has its pair, pads and straps at 45
                oblique = [sum(abs((h - along.get(side, 0.0)) % 90.0 - 45.0) < 1.0 for h in found)
                           for side, found in runs.items()]
                if any(n > 1 for n in oblique):
                    faults.append(f"{max(oblique)} oblique runs on one side")
                stretch[net] = (length, faults)
            if len(stretch) < 2:
                continue
            judged += 1
            for net, (length, faults) in sorted(stretch.items()):
                said = list(dict.fromkeys(faults))
                if length > PAIR_UNCOUPLED_MM:
                    said.insert(0, f"{length:.2f} mm uncoupled")
                if said:
                    gate.add(Finding("board", (part, net), f"the pair's fan-out at {part}: " + "; ".join(said),
                                     at=board.pads[by_net[net][0]].at, measured=length, limit=PAIR_UNCOUPLED_MM))
            skew = abs(stretch[pos][0] - stretch[neg][0])
            if skew > PAIR_SKEW_MM:
                gate.add(Finding("board", (part, pos, neg), f"the pair's fan-out at {part} is not symmetric: "
                                 f"{stretch[pos][0]:.2f} and {stretch[neg][0]:.2f} mm uncoupled",
                                 at=board.pads[by_net[pos][0]].at, measured=skew, limit=PAIR_SKEW_MM))
    gate.numbers.update(pairs=len(dict.fromkeys(pairs)), in_pair_parts=judged)
    return gate.close()


# --------------------------------------------------------------------------- PCB-3DMODEL


def model_files(board: Board) -> list[GateResult]:
    """The files the parts' <Model3D Type="File"> name, found beside the board as mcad_bridge finds them.
    No gate when no part names one: nothing judged is not a PASS. A remark for now: whether a missing
    model file blocks is the owner's call (the reference board names a .stp it does not ship)."""
    from easyeda_conv.easyeda_pro import is_project   # here, not above: easyeda_pro may import the gates
    if is_project(board.path):   # its 3D models are not read
        return []
    named: dict[str, list[str]] = defaultdict(list)
    found: dict[str, bool] = {}
    for ref, part in sorted(read_parts(board.path).items()):
        if part.model is not None and part.model.file is not None:
            named[part.model.file].append(ref)
            found[part.model.file] = part.model.found
    if not named:
        return []
    gate = GateResult("PCB-3DMODEL", "every 3D model file a part names is a STEP file beside the board",
                      blocks=False)
    for name, refs in sorted(named.items()):
        if not found[name]:
            gate.add(Finding("board", (*refs, name), f"3D model {name!r} of {', '.join(refs)} not found "
                             "beside the board (a .step or .stp file)"))
    gate.numbers.update(evaluated=len(named), required=len(named), missing=len(gate.findings))
    return [gate.close()]


# --------------------------------------------------------------------------- PCB-IR-DROP

IR_SOLVE = ("current_a", "resistivity_ohm_m", "alpha_per_c", "reference_c", "temperature_c", "cell_mm", "plating_um")
IR_LAYERED = ("copper_um", "layer_depth_mm")


def ir_drop(board: Board, rules: Path | None) -> list[GateResult]:
    """The rules file's "ir" cases through copper_solver.solve: the DC drop from one pad to another at the
    stated current against max_drop_v. No gate without cases. A case the solver cannot judge (an input
    missing) makes the gate NOT_RUN with the solver's note, unless another case already fails it."""
    cases = _rules_data(rules).get("ir")
    if not cases:
        return []
    gate = GateResult("PCB-IR-DROP", "DC drop between declared pads at their current within max_drop_v")
    if not isinstance(cases, list) or not all(isinstance(case, dict) for case in cases):
        gate.add(Finding("rules", ("ir",), '"ir" is a list of cases {"from": "J1.1", "to": "U2.1", ...}'))
        return [gate.close()]
    layers = {board.layer_name(k): k for k in board.layers}
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    for k, case in enumerate(cases):
        wrong = [f"unknown key {key}" for key in case if key not in ("from", "to", "max_drop_v", *IR_SOLVE, *IR_LAYERED)]
        wrong += [f"{key} is not a pad name" for key in ("from", "to") if not isinstance(case.get(key), str)]
        wrong += [f"{key} is not a number" for key in ("max_drop_v", *IR_SOLVE) if key in case and not number(case[key])]
        wrong += [f"{key} is not a map of the board's layer names to numbers" for key in IR_LAYERED if key in case
                  and not (isinstance(case[key], dict) and all(n in layers and number(v) for n, v in case[key].items()))]
        if wrong:
            gate.add(Finding("rules", ("ir", f"#{k + 1}"), f"ir case #{k + 1}: " + "; ".join(wrong)))
    if gate.findings:
        return [gate.close()]
    try:
        import numpy  # noqa: F401  copper_solver imports it lazily
    except ImportError:
        gate.status, gate.note = "NOT_RUN", "numpy is not installed: copper_solver needs it"
        return [gate.close()]
    from .copper_solver import solve
    rows, unjudged = [], []
    for k, case in enumerate(cases):
        ends = (case["from"], case["to"])
        name = f"ir case #{k + 1} {ends[0]} to {ends[1]}"
        if "max_drop_v" not in case:
            unjudged.append(f"{name}: missing max_drop_v")
            continue
        nets = {p.net for p in board.pads if p.part and p.net and f"{p.owner}.{p.number}" in ends}
        copper = {layers[n]: v for n, v in case.get("copper_um", {}).items()}
        depth = {layers[n]: v for n, v in case["layer_depth_mm"].items()} if "layer_depth_mm" in case else None
        solved = solve(refill_pours(board, nets), *ends, copper_um=copper, layer_depth_mm=depth,
                       **{key: case.get(key) for key in IR_SOLVE})
        rows.append({"from": ends[0], "to": ends[1], "status": solved.status, "note": solved.note,
                     "voltage_drop_v": solved.voltage_drop_v, "resistance_ohm": solved.resistance_ohm,
                     "max_drop_v": case["max_drop_v"], "evaluated": solved.evaluated, "required": solved.required})
        if solved.status == "FAIL":
            gate.add(Finding("board", ends, solved.note))
        elif solved.status == "INCOMPLETE":
            unjudged.append(f"{name}: {solved.note}")
        elif solved.voltage_drop_v > case["max_drop_v"]:  # type: ignore[operator]
            gate.add(Finding("board", ends, f"{solved.voltage_drop_v:.4g} V drop at {case['current_a']} A over "
                             f"{case['max_drop_v']} V", measured=solved.voltage_drop_v, limit=case["max_drop_v"]))
    gate.numbers.update(cases=len(cases), not_judged=len(unjudged), ir=rows)
    gate.note = "; ".join(unjudged)
    if unjudged and not gate.findings:
        gate.status = "NOT_RUN"
    return [gate.close()]


def run_board_gates(
    path: Path | Board, native_folder: Path | None = None, rules: Path | None = None,
    schematic: Path | Schematic | None = None, refill: bool = False,
) -> list[GateResult]:
    """`refill`: judge the copper of every pour computed here (pour_fill.py), not the fill saved
    in the file. It is computed anyway when a poured pour has no fill in the file or the fill is
    stale; PCB-POUR still reports a stale fill, as the file would go to the fab with it."""
    saved = path if isinstance(path, Board) else read_board(path)
    wrong = None
    try:
        saved = mark(saved, rules)
    except ValueError as error:
        wrong = GateResult("PCB-MAINS", "the mains side keeps its gap from the rest of the board", findings=[Finding("rules", ("mains",), str(error))]).close()
    stale = stale_fill(saved)
    missing = any(p.poured and p.fill is None for p in saved.pours)
    why = ("computed: asked for" if refill else "computed: the file holds no poured copper" if missing
           else "computed: the saved fill is stale" if stale else "")
    board = refill_pours(saved) if why else saved
    board.stats["pour_fill"] = why or "saved"
    layout = Layout(board)
    return [unrouted(layout, rules), angles(layout), width(layout, rules), vias(layout), pour(layout, stale, rules),
            stitch(layout), silk(layout), diffpair(layout), refplane(layout, rules), return_path(layout),
            clearance(layout),
            fab(board), fab_limits(layout, rules),
            land_pattern(board, rules), via_in_pad(board, rules), thermal(board, rules),
            stub(layout), appendix(layout), pad_entry(layout), sliver(saved, rules), pin_one(board),
            pour_edge(layout if board is saved else Layout(saved)), via_joint(layout),
            jogs(layout), refdes(board), pair_fanout(layout), spacing(board, rules), decoupling(board, rules),
            noise(board, rules), protection(board, rules), *([wrong] if wrong else [mains(board)] if of(board) else []), *model_files(saved), *ir_drop(board, rules),
            netlist(board, schematic, rules), native(saved, native_folder)]
