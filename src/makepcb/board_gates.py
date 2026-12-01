"""Board gates. Limits live here, at the top; docs/QUALITY_GATES.md gives their source."""

from __future__ import annotations

import fnmatch
import heapq
import json
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .board_reader import Board, Pad, Segment, read_board
from .electrical_gates import _rules_data
from .geom import (
    Grid,
    Point,
    Shape,
    box_of,
    distance,
    nearest_point,
    point_in_polygon,
    point_segment_distance,
    polygon_area,
)
from .model import Finding, GateResult, not_run
from .schematic_reader import read_schematic
from .text import GROUND_NAME, SUPPLY_NAME

# PCB-UNROUTED
CONTACT_TOLERANCE_MM = 0.001  # copper nearer than this is joined
# DipTrace's router sets copper at exactly the clearance and the file keeps four decimals:
# its own traces measure 0.19997 mm against a 0.2 mm rule. Half a micrometre is rounding.
CLEARANCE_ROUNDING_MM = 0.0005
# PCB-ANGLES
ANGLE_TOLERANCE_DEG = 0.5
ANGLE_MIN_SEGMENT_MM = 0.01  # a shorter segment is coordinate rounding, not a direction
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
        self.pours_by_outline = 0
        self.layers: dict[int, tuple[list[Copper], Grid]] = {}
        for layer in sorted(set(board.layers) | {s.layer for s in board.segments}):
            items: list[Copper] = []
            for node, pad in enumerate(board.pads):
                if pad.on(layer) and (pad.drilled or not pad.via):   # a mark DipTrace does not drill is no copper
                    kind = "via" if pad.via else "pad" if pad.through else "smd"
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
                    node += 1
                    continue
                islands: dict[int, int] = {}
                for c in coppers:
                    for island in item.fill.islands_of(c.shape, CONTACT_TOLERANCE_MM):
                        target = islands.setdefault(island, node + len(islands))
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


def _pieces(layout: Layout, with_pours: bool) -> list[int]:
    """For every pad and segment (the nodes of the layout) the piece of copper it is part of."""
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
    # pads a part joins inside itself (a flow-through ESD array's two pins of one line)
    inside: dict[tuple[str, int], int] = {}
    for node, pad in enumerate(layout.board.pads):
        if not pad.via and pad.internal >= 0:
            first = inside.setdefault((pad.owner, pad.internal), node)
            parent[find(node)] = find(first)
    return [find(node) for node in range(layout.node_count)]


def _islands(layout: Layout, pieces: list[int]) -> dict[str, list[list[Pad]]]:
    """Net -> groups of component pads that copper joins, largest first."""
    groups: dict[str, dict[int, list[Pad]]] = defaultdict(lambda: defaultdict(list))
    for node, pad in enumerate(layout.board.pads):
        if pad.net and not pad.via:
            groups[pad.net][pieces[node]].append(pad)
    return {net: sorted(found.values(), key=lambda g: (-len(g), g[0].label))
            for net, found in groups.items()}


def unrouted(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-UNROUTED", "every net is joined by copper, no ratlines",
                      limits={"contact_tolerance_mm": CONTACT_TOLERANCE_MM})
    pieces = _pieces(layout, True)
    bare, full = _islands(layout, _pieces(layout, False)), _islands(layout, pieces)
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
            gate.add(Finding("board", (net, *loose[:6]),
                             f"net is in {len(groups)} pieces: {len(loose)} pad(s) are not joined "
                             "to the largest piece by traces, vias or a poured pour",
                             at=groups[1][0].at, measured=float(len(groups)), limit=1.0))
    # A via or trace that joins none of its net's pads: DipTrace's Check Net Connectivity counts
    # it as an area of its own ("GND is broken (3 areas)" for two stitching vias in pockets the
    # pour did not reach, run 14 of the fixture's Rev I board).
    with_pads: dict[str, set[int]] = defaultdict(set)
    for node, pad in enumerate(board.pads):
        if pad.net and not pad.via:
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
                        pours_without_their_fill_in_the_file=layout.pours_by_outline)
    _reader_limits(gate, board)
    return gate.close()


# --------------------------------------------------------------------------- PCB-ANGLES


def angles(layout: Layout) -> GateResult:
    return track_angles(layout.board.segments, layout.board.layer_name)


def track_angles(segments: list[Segment], layer_name: Callable[[int], str]) -> GateResult:
    gate = GateResult("PCB-ANGLES", "trace segments run at 0, 45 or 90 degrees",
                      limits={"tolerance_deg": ANGLE_TOLERANCE_DEG,
                              "min_segment_mm": ANGLE_MIN_SEGMENT_MM})
    measured = 0
    total = odd = 0.0
    for seg in segments:
        if seg.arc or seg.length < ANGLE_MIN_SEGMENT_MM:
            continue
        measured += 1
        total += seg.length
        turn = math.degrees(math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0])) % 45.0
        off = min(turn, 45.0 - turn)
        if off > ANGLE_TOLERANCE_DEG:
            odd += seg.length
            gate.add(Finding(layer_name(seg.layer), (seg.label,),
                             f"segment of {seg.length:.2f} mm is off the 0/45/90 directions",
                             at=_mid(seg), measured=off, limit=ANGLE_TOLERANCE_DEG))
    gate.numbers.update(segments=measured, off_grid_mm=round(odd, 1),
                        off_grid_percent=round(100.0 * odd / total, 1) if total else 0.0,
                        arc_segments_skipped=sum(seg.arc for seg in segments))
    return gate.close()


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
             if pad.net == net and not pad.via}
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


def width(layout: Layout, rules: Path | None) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-WIDTH", "power traces are wide enough for their current",
                      limits={"default_supply_width_mm": DEFAULT_SUPPLY_WIDTH_MM})
    currents: dict[str, float] = {}
    feeds: dict[str, _Feed] = {}
    copper, rise = DEFAULT_COPPER_OZ, DEFAULT_TEMPERATURE_RISE_C
    # a readable rules file with nothing on currents (only land patterns, say) leaves the defaults
    data = _rules_data(rules) if rules is not None else {}
    if rules is not None and (not data or {"nets", "copper_oz", "temperature_rise_c"} & set(data)):
        try:
            currents, copper, rise, feeds = _rules(rules)
        except (OSError, ValueError, TypeError) as error:
            gate.add(Finding("rules", (str(rules),), f"rules file cannot be used: {error}"))
            return gate.close()
        gate.limits.update(copper_oz=copper, temperature_rise_c=rise, source="IPC-2221")
    first = len(board.pads)
    by_net: dict[str, list[int]] = defaultdict(list)
    for offset, seg in enumerate(board.segments):
        if seg.length >= ANGLE_MIN_SEGMENT_MM:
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
    for name in names:
        match = ruled[name]
        if match is None and (is_ground(name) or not SUPPLY_NAME.match(name)):
            continue
        nodes = by_net.get(name, [])
        if not nodes:
            continue
        narrowest[name] = min(board.segments[n - first].width for n in nodes)
        if match is None:  # a supply net by its name, current unknown
            short = [board.segments[n - first] for n in nodes
                     if board.segments[n - first].width < DEFAULT_SUPPLY_WIDTH_MM - 1e-9]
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
            hotter = neck_rise_c(amperes, segs[0].width, length, copper, len(cooled)) if cooled \
                else math.inf
            if hotter <= rise:
                continue
            said = f"{hotter:.0f} K hotter than the wider copper at {min(len(cooled), 2)} end(s)" \
                if cooled else "no wider copper at either end"
            gate.add(Finding(board.layer_name(segs[0].layer), (name, segs[0].label),
                             f"{len(segs)} segment(s), {length:.1f} mm, are narrower than "
                             f"{wanted:.2f} mm (IPC-2221 for {amperes:g} A): {said}",
                             at=_mid(segs[0]), measured=segs[0].width, limit=round(wanted, 3)))
    gate.numbers.update(power_nets=len(narrowest), rules_file=rules is not None,
                        narrowest_mm=narrowest,
                        required_mm={k: round(v, 3) for k, v in required.items()},
                        narrowest_on_the_path_mm=on_path)
    return gate.close()


# --------------------------------------------------------------------------- PCB-VIAS


def vias(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-VIAS", "a trace changes layer only at a via",
                      limits={"layer_change_tolerance_mm": LAYER_CHANGE_TOLERANCE_MM})
    barrels: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.net and pad.through:
            barrels[pad.net].append(pad)

    def plated(net: str, at: Point) -> bool:
        spot = Shape((at,))
        return any(distance(spot, pad.shape) <= LAYER_CHANGE_TOLERANCE_MM for pad in barrels[net])

    changes = 0
    seen: set[tuple[str, int, int]] = set()
    for turn in board.turns:
        changes += 1
        seen.add((turn.net, round(turn.at[0] * 10), round(turn.at[1] * 10)))
        if not (turn.has_via or plated(turn.net, turn.at)):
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
    count = board.stats["vias"]
    if len(board.layers) == 2 and len({seg.layer for seg in board.segments}) > 1 and count == 0:
        gate.add(Finding("board", (), "traces run on both layers and the board has no via"))
    gate.numbers.update(layer_changes=changes, vias=count,
                        vias_on_traces=board.stats["vias_on_traces"])
    return gate.close()


# --------------------------------------------------------------------------- PCB-POUR


def pour(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-POUR", "poured GND planes on both outer layers, thermals on "
                      "through-hole pads")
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
    # DipTrace keeps poured copper clear of every other net. Copper of another net inside the
    # saved fill was laid after the last refill: whatever the gates read from that fill (which
    # pads a pour joins, the plane under a lane) is about a board that no longer exists.
    stale: dict[str, int] = defaultdict(int)
    for item in board.pours:
        if not (item.poured and item.fill is not None) or item.layer not in layout.layers:
            continue
        for c in layout.layers[item.layer][0]:
            if c.net != item.net and item.fill.island_at(c.shape.centre()) is not None:
                stale[board.layer_name(item.layer)] += 1
    for where, count in sorted(stale.items()):
        gate.add(Finding(where, (), f"{count} trace(s), via(s) or pad(s) of other nets lie in the "
                         f"poured copper: it was poured before them. {REFILL}",
                         measured=float(count), limit=0.0))
    gate.numbers.update(outer_layers=len(outer), pours=len(board.pours), poured_gnd_pours=poured,
                        through_hole_gnd_pads=holes, copper_in_stale_fill=sum(stale.values()))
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
    gate = GateResult("PCB-SILK", "silk texts are readable, clear of pads, vias and holes, "
                      "and on the board",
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
                     if copper is not None and pad.on(copper)]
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
                if j > i and is_text and items[j][2] and distance(shape, items[j][0]) <= 0.0:
                    worst.add((layer, label, items[j][1]), Finding(
                        layer, (label, items[j][1]), "two silk texts overlap",
                        at=nearest_point(shape, items[j][0]), measured=0.0))
    gate.findings.extend(worst.found.values())
    gate.numbers.update(silk_texts=len(texts), silk_strokes=len(strokes),
                        markings_without_position=len(unplaced))
    return gate.close()


# --------------------------------------------------------------------------- PCB-DIFFPAIR


def diffpair(layout: Layout) -> GateResult:
    board = layout.board
    return track_pairs(board.segments, {p.net for p in board.pads if p.net}, board.layer_name,
                       [(pos, neg) for pos, neg, _ in board.diff_pairs])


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
    found = [(n, n[: -len(plus)] + minus) for n in sorted(names) for plus, minus in DIFFPAIR_SUFFIXES
             if n.endswith(plus) and n[: -len(plus)] + minus in names]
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


def refplane(layout: Layout) -> GateResult:
    """A declared differential pair on an outer layer runs over poured copper of the next layer
    in: where the plane is missing under its centre line (a trace of another net, a split
    between two pours) the return current has to go round. Copper missing only under an edge
    (the clearance hole of a via beside the lane) is counted, not a finding. Read from the
    poured copper, so the board must be refilled and saved. A gap no longer than the lane is wide
    is a clearance hole the lane passes over, counted, not a finding; a longer one is a crossing."""
    board = layout.board
    gate = GateResult("PCB-REFPLANE", "differential pairs on an outer layer run over unbroken "
                      "plane copper of the next layer in",
                      limits={"step_mm": REFPLANE_STEP_MM, "beside_pair_vias_mm": REFPLANE_VIA_MM})
    nets = {n for pos, neg, _ in board.diff_pairs for n in (pos, neg)}
    if not nets or len(board.layers) < 2:  # nothing to judge, as PCB-DIFFPAIR with no pair
        gate.numbers.update(pair_nets=len(nets))
        return gate.close()
    under = {board.layers[0]: board.layers[1], board.layers[-1]: board.layers[-2]}
    fills: dict[int, list[Any]] = defaultdict(list)
    for item in board.pours:
        if item.poured and item.fill is not None:
            fills[item.layer].append(item.fill)
    if not any(fills.get(layer) for layer in under.values()):
        return not_run(gate.id, gate.title, "the file holds no poured copper on the layers next "
                       "to the outer ones: refill the pours and save")
    # where a pair changes layer the plane has the clearance holes of both its vias
    mate = {a: b for pos, neg, _ in board.diff_pairs for a, b in ((pos, neg), (neg, pos))}
    holes: dict[str, list[Point]] = defaultdict(list)
    for pad in board.pads:
        if pad.net in nets and (pad.through or (pad.via and pad.drilled)):
            holes[pad.net].append(pad.at)
            holes[mate[pad.net]].append(pad.at)
    over = gaps = edges = holes_mm = 0.0
    for seg in board.segments:
        if seg.net not in nets or seg.layer not in under or seg.length <= 0.0:
            continue
        plane = under[seg.layer]
        (ax, ay), (bx, by) = seg.a, seg.b
        ux, uy = (bx - ax) / seg.length, (by - ay) / seg.length
        half = seg.shape.radius
        steps = max(1, round(seg.length / REFPLANE_STEP_MM))
        over += seg.length
        run: list[Point] = []

        def close(run: list[Point], seg: Segment = seg, plane: int = plane) -> float:
            nonlocal holes_mm
            if len(run) < 2:
                return 0.0
            length = math.dist(run[0], run[-1])
            if length <= 2.0 * seg.shape.radius + 1e-9:
                holes_mm += length
                return 0.0
            gate.add(Finding(board.layer_name(seg.layer), (seg.net, seg.label),
                             f"runs {length:.2f} mm over a gap in the copper of "
                             f"{board.layer_name(plane)}", at=run[0], measured=length, limit=0.0))
            return length

        for k in range(steps + 1):
            p = (ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps)
            if any(math.dist(p, h) < REFPLANE_VIA_MM for h in holes[seg.net]):
                gaps += close(run)
                run = []
                continue
            def on_plane(q: Point, plane: int = plane) -> bool:
                return any(f.island_at(q) is not None for f in fills[plane])

            covered = on_plane(p)
            if covered and not (on_plane((p[0] - uy * half, p[1] + ux * half))
                                and on_plane((p[0] + uy * half, p[1] - ux * half))):
                edges += seg.length / (steps + 1)
            if covered:
                gaps += close(run)
                run = []
            else:
                run.append(p)
        gaps += close(run)
    gate.numbers.update(pair_nets=len(nets), outer_length_mm=round(over, 1),
                        over_gaps_mm=round(gaps, 2), centre_over_holes_mm=round(holes_mm, 2),
                        edge_over_clearance_holes_mm=round(edges, 2))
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
            if "trace" not in (a.kind, b.kind) and "via" not in (a.kind, b.kind):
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
    for seg in board.segments:
        limit = (board.sizes.get(seg.layer) or board.sizes.get(None) or {}).get("MinTrace")
        if limit is not None and seg.width < limit - CLEARANCE_ROUNDING_MM:
            short["trace"] += 1
            gate.add(Finding(board.layer_name(seg.layer), (seg.label,),
                             "trace is narrower than the board's MinTrace", at=seg.a,
                             measured=seg.width, limit=limit))
    drills = [(at, size, owner) for at, size, owner in board.holes]
    drills += [(pad.at, pad.hole, pad.label) for pad in board.pads if pad.via and pad.drilled and pad.hole > 0]
    for at, size, owner in drills:
        if min_drill is not None and size < min_drill - CLEARANCE_ROUNDING_MM:
            short["drill"] += 1
            gate.add(Finding("board", (owner,), "hole is smaller than the board's MinDrill",
                             at=at, measured=size, limit=min_drill))
    ringed = [pad for pad in board.pads if pad.hole > 0]
    for pad in ringed:
        ring = _ring(pad)
        if min_ring is not None and ring < min_ring - CLEARANCE_ROUNDING_MM:
            short["ring"] += 1
            gate.add(Finding("board", (pad.label,), "annular ring is below the board's MinRing",
                             at=pad.at, measured=ring, limit=min_ring))
    gate.limits.update(min_trace={str(k): v.get("MinTrace") for k, v in board.sizes.items()},
                       min_drill=min_drill, min_ring=min_ring)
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
}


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
        value = spec.get(key)
        if isinstance(value, dict):
            value = value.get("multilayer" if multi else "two_layer")
        return float(value) if isinstance(value, (int, float)) else None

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
            if a.net is not None and a.net == b.net:
                continue
            kinds = {a.kind, b.kind}
            if kinds <= {"trace", "via"}:
                rule, value, text = "space", space, "copper of two nets is closer than the fab spaces it"
            elif "trace" in kinds:
                rule, value, text = "pad_trace", pad_trace, "a trace is closer to a pad than the fab allows"
            elif kinds == {"smd"} and a.ref.owner != b.ref.owner:
                rule, value, text = "smd_smd", smd_smd, "pads of two parts are closer than the fab allows"
            else:
                continue                      # a part's own pads, and holes below
            if value is None:
                continue
            gap = distance(a.shape, b.shape)
            if gap < value - rounding:
                flag(rule, where, (a.label, b.label), text, nearest_point(a.shape, b.shape), gap, value)

    # holes: a via's, a through-hole pad's, a footprint's unplated one
    holes: list[tuple[Point, float, str, str, str | None, str]] = []
    paid = 0
    cost = spec.get("paid_via") if isinstance(spec.get("paid_via"), dict) else {}
    lands: dict[str, list[Pad]] = defaultdict(list)   # a part's pads without a hole
    for pad in board.pads:
        if not pad.via and pad.hole <= 0:
            lands[pad.owner].append(pad)
    for pad in board.pads:
        if pad.hole <= 0 or (pad.via and not pad.drilled):
            continue
        # a plated hole inside another pad of its part is that pad's thermal via, not a pin
        via = pad.via or any(distance(land.shape, pad.shape) <= 0.0 for land in lands[pad.owner])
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
    for at, radius, kind, owner, net, label in holes:
        value = to_trace[kind]
        if value is None:
            continue
        hole = Shape((at,), radius)
        for layer, (items, grid) in layout.layers.items():
            for j in grid.near(hole.box, value):
                item = items[j]
                if item.kind != "trace" or (net is not None and item.net == net):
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
            if item.kind not in ("trace", "via"):
                continue                      # a connector's pads may meet the edge by design
            gap = min(distance(item.shape, Shape((p, q))) for p, q in edges)
            if gap < edge_min - rounding and all(point_in_polygon(q, board.outline)
                                                for q in item.shape.points):
                flag("edge", board.layer_name(layer), (item.label,), "copper is closer to the "
                     "board edge than the fab allows", item.shape.centre(), gap, edge_min)
    gate.findings.extend(worst.found.values())
    by_rule = Counter(key[0] for key in worst.found)
    gate.limits.update({k: v for k, v in spec.items() if k != "paid_via"},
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


def netlist(board: Board, schematic: Path | None, rules: Path | None = None) -> GateResult:
    """The board against its schematic: parts, values, and which pads are joined.

    Nets are compared by the pads they join, never by name: a renamed net is the same
    circuit. A net that joins fewer than two pads joins nothing and is left out.
    """
    gate = GateResult("PCB-NETLIST", "the board has the schematic's parts, values and "
                      "connections")
    if schematic is None:
        return not_run(gate.id, gate.title, "no schematic given (--schematic)")
    sch = read_schematic(schematic)
    drawn_only = {str(name) for name in _rules_data(rules).get("no_footprint") or []}
    sch_values: dict[str, str] = {}
    sch_nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    # A hierarchy block's pin and its connector in the block's sheet are one net, whatever each
    # side calls it. DipTrace links them by the pin's PadId, the connector part's Id (a block may
    # have two pins of one name); without it, by the connector's name in the block's sheet.
    same: dict[str, str] = {}

    def root(net: str) -> str:
        while same.get(net, net) != net:
            net = same[net]
        return net

    connectors = defaultdict(list)
    for part in sch.parts.values():
        if part.hierarchy == "connector" and part.pins and part.pins[0].net:
            connectors[(part.sheet, part.name)].append(part.pins[0].net)
    for part in sch.parts.values():
        if part.hierarchy == "block":
            for pin in part.pins:
                linked = sch.parts.get(pin.pad)
                if linked is not None and linked.hierarchy == "connector":
                    inners = [linked.pins[0].net] if linked.pins and linked.pins[0].net else []
                else:
                    inners = connectors.get((part.subsheet, pin.name), [])
                for inner in inners if pin.net else []:
                    a, b = root(pin.net), root(inner)
                    if a != b:
                        same[b] = a
    for part in sch.parts.values():
        if part.port or part.hierarchy or part.refdes in drawn_only:
            continue
        sch_values.setdefault(part.refdes, part.value)
        sections = [p for p in sch.parts.values() if p.refdes == part.refdes and not p.port]
        pattern = next((sch.patterns[p.pattern][1] for p in sections
                        if p.pattern in sch.patterns), {})
        for pin in part.pins:
            if pin.net:
                sch_nets[root(pin.net)].add((part.refdes, pattern.get(pin.pad) or pin.number))
    board_values = dict(board.parts)
    for refdes, count in sorted(Counter(r for r, _ in board.parts).items()):
        if count > 1:
            gate.add(Finding("board", (refdes,), f"{count} components carry this RefDes",
                             measured=float(count)))
    for refdes in sorted(set(sch_values) - set(board_values)):
        gate.add(Finding("board", (refdes,), "part of the schematic is missing on the board"))
    board_nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for pad in board.pads:
        if not pad.via and pad.net:
            board_nets[pad.net].add((pad.owner, pad.number))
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
    drawn |= {(part.refdes, (sch.patterns.get(part.pattern, ("", {}))[1].get(pin.pad) or pin.number))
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
        if not pad.via:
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
    for v in drilled:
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
        if not p.via:
            pads_of[p.owner].append(p)
    probes = [ps[0] for ps in pads_of.values() if len(ps) == 1 and not ps[0].paste and ps[0].hole <= 0]
    for v in drilled:
        for p in probes:
            if distance(v.shape, p.shape) <= 0.0 and (p.layers is None or p.layers & set(board.layers)):
                where = board.layer_name(next(iter(p.layers))) if p.layers else "board"
                gate.add(Finding(where, (p.label, v.label), "via in a test point: the probe lands "
                                 "on its hole", v.at, 0.0, 0.0))
    gate.limits.update(web_mm=VIA_PAD_WEB_MM)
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
            foreign = {s.net for s in board.segments
                       if s.layer == layer and s.net != pad.net and distance(s.shape, zone) <= 0.0}
            foreign |= {p.net or "no net" for p in board.pads if p.on(layer) and p.net != pad.net
                        and p is not pad and distance(p.shape, zone) <= 0.0}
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
    gate.limits.update(margin_mm=THERMAL_MARGIN_MM)
    gate.numbers.update(thermal_pads=len(pads))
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
        for end, seg in ((segs[0].a, segs[0]), (segs[-1].b, segs[-1])):
            ends += 1
            tip = Shape((end,), seg.width / 2.0)
            items, grid = layout.layers[seg.layer]
            landed = False
            for j in grid.near(tip.box, 0.05):
                c = items[j]
                if c.net != seg.net or c.ref is seg:
                    continue
                if c.kind == "trace" and c.ref.trace == trace_id:
                    if end in (c.ref.a, c.ref.b):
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
    gate.numbers.update(trace_ends=ends)
    return gate.close()


def run_board_gates(
    path: Path | Board, native_folder: Path | None = None, rules: Path | None = None,
    schematic: Path | None = None,
) -> list[GateResult]:
    board = path if isinstance(path, Board) else read_board(path)
    layout = Layout(board)
    return [unrouted(layout), angles(layout), width(layout, rules), vias(layout), pour(layout),
            stitch(layout), silk(layout), diffpair(layout), refplane(layout), clearance(layout),
            fab(board), fab_limits(layout, rules),
            land_pattern(board, rules), via_in_pad(board, rules), thermal(board, rules),
            stub(layout), netlist(board, schematic, rules), native(board, native_folder)]
