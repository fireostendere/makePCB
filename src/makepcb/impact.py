"""Read-only scope report for a pair of DipTrace board exports.

Scope is not a gate verdict. A pour can unjoin a remote pad; a local window must
not be used to crop its fill or to prove that the entire net is still joined.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
from typing import Any

from .board_gates import DIFFPAIR_SUFFIXES, Layout, _islands, _pieces
from .electrical_gates import _rules_data
from .board_reader import Board, Pour, read_board
from .geom import Box, Grid, Shape, box_gap, box_of, box_union
from .iteration import parse_box
from .pour_fill import refill
from .xml_load import load_export


@dataclass(frozen=True)
class Copper:
    kind: str
    net: str | None
    layers: tuple[int, ...]
    shape: Shape
    identity: tuple = ()


def _layer_set(board: Board, layers: frozenset[int] | None) -> tuple[int, ...]:
    return tuple(board.layers if layers is None else sorted(layers))


def _copper(board: Board) -> Counter[Copper]:
    result = Counter(Copper("arc" if s.arc else "trace", s.net, (s.layer,),
                            Shape(tuple(sorted((s.a, s.b))), s.width / 2.0), (s.arc_length,))
                     for s in board.segments)
    for p in board.pads:
        if p.via and not p.drilled:
            continue
        kind = "via" if p.via else "land" if p.part else "shape"
        # A library's serialization indices and trace IDs are not physical identity.
        identity = (p.owner, p.number, p.internal, p.paste, p.angle) if p.part else ()
        result[Copper(kind, p.net, _layer_set(board, p.layers), p.shape,
                      (*identity, p.at, p.hole))] += 1
        if p.hole > 0:
            result[Copper("hole", p.net, tuple(board.layers), Shape((p.at,), p.hole / 2),
                          identity[:2])] += 1
    for p, diameter, owner in board.holes:
        result[Copper("hole", None, tuple(board.layers), Shape((p,), diameter / 2), (owner,))] += 1
    for layers, shape in board.keepouts:
        result[Copper("keepout", None, _layer_set(board, layers), shape)] += 1
    return result


def _node(obj: ET.Element) -> tuple:
    return (obj.tag, tuple(sorted(obj.attrib.items())), (obj.text or "").strip(),
            tuple(_node(child) for child in obj))


def _policy(xml: ET.Element) -> tuple:
    # The XML reader's global class fallback does not model every net-class assignment,
    # stackup field or routing setting. Compare the actual exported policy groups too.
    groups = ("BoardOutline", "CopperLayers", "LayerStackName", "LayerStackItems", "ViaStyles",
              "NetClasses", "ClassToClass", "DRC", "ConnectivityCheck", "DifferentialPairs",
              "MainLengthRule", "Settings/Routing", "Settings/JumperLayer", "Settings/StackLength")
    settings = tuple((group, tuple(_node(x) for x in xml.findall(group))) for group in groups)
    nets = {n.findtext("Name"): (tuple(sorted((k, v) for k, v in n.attrib.items()
                                             if k not in {"Id", "HiddenId", "Selected"})),
                                 tuple(_node(x) for x in n if x.tag not in
                                       {"Name", "Pads", "Traces", "Vias"}))
            for n in xml.findall("Nets/Net")}
    return settings, nets


def _pour_key(p: Pour) -> tuple:
    return (p.net, p.layer, p.poured, p.spoke, p.outline, p.priority, p.clearance, p.line_width,
            p.spoke_width, p.smd_spoke, p.smd_spoke_width, p.via_direct, p.min_area,
            p.drop_small, p.drop_unconnected)


def _fill_key(p: Pour) -> tuple | None:
    f = p.fill
    if f is None:
        return None
    return (f.top, f.pitch, f.half_line, f.line_width,
            tuple((row, tuple(sorted(spans))) for row, spans in sorted(f.rows.items())),
            tuple(f.spokes), tuple(f.outlines))


def _inferred_pairs(board: Board) -> set[tuple[str, str]]:
    names = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
    return {(p, n) for p, n, _ in board.diff_pairs} | {
        (p, p[:-len(pos)] + neg) for p in names for pos, neg in DIFFPAIR_SUFFIXES
        if p.endswith(pos) and p[:-len(pos)] + neg in names
    }


def _rules_sha(path: Path | None) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path is not None else None


@dataclass
class Impact:
    report: dict[str, Any]
    old: Counter[Copper]
    new: Counter[Copper]
    removed: Counter[Copper]
    added: Counter[Copper]
    before: Board
    after: Board


def impact(before_path: Path, after_path: Path, *, before_rules: Path | None = None,
           after_rules: Path | None = None) -> Impact:
    a, b = load_export(before_path), load_export(after_path)
    before, after = read_board(before_path, export=a), read_board(after_path, export=b)
    board_a, board_b = a.root.find("Board"), b.root.find("Board")
    assert board_a is not None and board_b is not None  # validated by read_board
    old, new = _copper(before), _copper(after)
    removed, added = old - new, new - old
    changed = removed + added
    layers = sorted(set(before.layers) | set(after.layers))
    old_cfg, old_nets = _policy(board_a)
    new_cfg, new_nets = _policy(board_b)
    before_sha, after_sha = _rules_sha(before_rules), _rules_sha(after_rules)

    fallback = []
    if old_cfg != new_cfg or before.outline != after.outline:
        fallback.append("outline, layer stack or exported board policy changed")
    if any(old_nets[n] != new_nets[n] for n in old_nets.keys() & new_nets.keys()):
        fallback.append("net assignment or routing policy changed")
    if before_sha != after_sha:
        fallback.append("external rules changed")
    # Changes to unmodelled CAD-wide controls cannot be scoped safely.
    dynamic = {"Components", "Nets", "Ratlines", "CopperPours", "Shapes", "DesignErrors",
               "CopperPourFills", "CopperPourFillsZ"}
    if tuple(_node(x) for x in board_a if x.tag not in dynamic) != tuple(
            _node(x) for x in board_b if x.tag not in dynamic):
        if "outline, layer stack or exported board policy changed" not in fallback:
            fallback.append("other global board metadata changed")
    if old_nets.keys() != new_nets.keys() or before.parts != after.parts or before.footprints != after.footprints:
        fallback.append("net list, part inventory or footprint assignment changed")
    if before.stats.get("pad_shapes_as_rectangle") or after.stats.get("pad_shapes_as_rectangle"):
        fallback.append("a pad's exact shape is not supported")
    net_binding = lambda board: Counter((p.owner, p.number, p.net) for p in board.pads if p.part)
    if net_binding(before) != net_binding(after):
        fallback.append("schematic-to-pad membership changed")
    if any(x.kind == "keepout" for x in changed):
        fallback.append("routing keepout changed")

    pours: dict[tuple, list[Pour]] = defaultdict(list)
    fill_sets: list[dict[tuple, Counter]] = []
    for board in (before, after):
        fill: dict[tuple, Counter] = defaultdict(Counter)
        for p in board.pours:
            if len(p.outline) > 2:
                key = _pour_key(p)
                fill[key][_fill_key(p)] += 1
                pours[key].append(p)
        fill_sets.append(fill)
    k0, k1 = fill_sets
    changed_pours = {key for key in pours if k0.get(key) != k1.get(key)}
    def raw_pours(node: ET.Element) -> Counter:
        return Counter(_node(p) for p in node.findall("CopperPours/CopperPour"))

    if raw_pours(board_a) != raw_pours(board_b) or k0.keys() != k1.keys():
        fallback.append("pour definitions changed")
    if before.mask_openings != after.mask_openings:
        fallback.append("solder-mask geometry changed")
    if not changed and not changed_pours and before.source_sha256 != after.source_sha256 and not fallback:
        fallback.append("export changed without a recognized copper delta")

    clearance = max(0.5, before.class_clearance or 0, after.class_clearance or 0,
                    *(v for board in (before, after) for row in board.clearances.values()
                      for name, v in row.items() if not name.startswith("Same")),
                    *(gap for board in (before, after) for _, _, gap in board.diff_pairs))
    # A bbox hit over-includes (diagonals, corners); it never proves geometry is clear.
    all_copper = list((old | new).keys())
    indices = {layer: Grid(3.0) for layer in layers}
    members: dict[int, list[Copper]] = defaultdict(list)
    for obj in all_copper:
        for layer in obj.layers:
            members[layer].append(obj)
            indices[layer].add(obj.shape.box)
    reasons: dict[str, set[str]] = defaultdict(set)
    boxes: dict[int, list[Box]] = defaultdict(list)

    def mark(net: str | None, reason: str) -> None:
        if net:
            reasons[net].add(reason)

    refs = set()
    for obj in changed:
        mark(obj.net, "copper or pad geometry changed")
        if obj.kind == "land":
            refs.add(obj.identity[0])
        for layer in obj.layers:
            boxes[layer].append(obj.shape.box)
            for i in indices[layer].near(obj.shape.box, clearance):
                mark(members[layer][i].net, "near old or new copper on the same layer")

    pairs = _inferred_pairs(before) | _inferred_pairs(after)
    paired = {n for pair in pairs for n in pair}
    pour_rows = []
    for key, versions in pours.items():
        p = versions[0]
        bbox = box_of(p.outline)
        if key not in changed_pours and not any(
                box_gap(bbox, x) <= max(clearance, p.clearance) + p.line_width
                for x in boxes.get(p.layer, ())):
            continue
        mark(p.net, "check entire touched pour and its pad connectivity after refill")
        board = after if p.layer in after.layers else before
        adjacent = set()
        if p.layer in board.layers:
            ix = board.layers.index(p.layer)
            adjacent = set(board.layers[max(0, ix - 1):ix + 2]) - {p.layer}
        for layer in adjacent:
            for i in indices[layer].near(bbox, 0):
                obj = members[layer][i]
                if obj.kind in {"trace", "arc"} and obj.net in paired:
                    mark(obj.net, "check reference plane over the entire touched pour")
        pour_rows.append({"layer": board.layer_name(p.layer), "net": p.net, "box_mm": list(bbox),
                          "saved_fill_changed": key in changed_pours, "whole_pour": True})

    for x, y in pairs:
        if x in reasons or y in reasons:
            mark(x, "read both members of the differential pair")
            mark(y, "read both members of the differential pair")

    dirty_box = {after.layer_name(layer): list(box_union(windows)) for layer, windows in sorted(boxes.items())}

    def totals(items: Counter[Copper]) -> dict[str, dict]:
        spans = defaultdict(list)
        vias: Counter[str] = Counter()
        for obj, copies in items.items():
            if not obj.net:
                continue
            if obj.kind == "via":
                vias[obj.net] += copies
            elif obj.kind in {"trace", "arc"}:
                length = obj.identity[0]
                if length is None:
                    length = math.dist(*obj.shape.points)
                spans[obj.net].append(length * copies)
        return {n: {"trace_mm": round(math.fsum(spans[n]), 4), "vias": vias[n]}
                for n in sorted(spans.keys() | vias.keys())}

    report = {
        "schema": "makepcb.impact.v1", "mode": "full" if fallback else
        ("targeted-review" if changed or changed_pours else "unchanged"),
        "acceptance": False, "native_drc": "NOT_RUN",
        "before_sha256": before.source_sha256, "after_sha256": after.source_sha256,
        "before_rules_sha256": before_sha, "after_rules_sha256": after_sha,
        "fallback_reasons": fallback,
        "changed_nets": sorted({x.net for x in changed if x.net}),
        "changed_parts": sorted(refs), "dirty_box_by_layer_mm": dirty_box,
        "check_nets": {net: sorted(why) for net, why in sorted(reasons.items())},
        "pours": sorted(pour_rows, key=lambda row: (row["layer"], row["net"] or "", row["box_mm"])),
        "added": dict(Counter(x.kind for x in added.elements())),
        "removed": dict(Counter(x.kind for x in removed.elements())),
        "copper_delta": {"added": totals(added), "removed": totals(removed)},
        "limitations": ["read-only scope; not an incremental DRC or permission to edit these nets",
                        "scope alone does not refill pours or grade them",
                        "optional connectivity compares pad components only, not full DRC",
                        "final acceptance requires full makePCB gates and native CAD DRC"],
    }
    return Impact(report, old, new, removed, added, before, after)


def _partitions(board: Board, names: set[str] | None, rules: Path | None) -> dict:
    # Refill against ALL copper first. Cutting the window or filtering foreign
    # tracks before refill would hide a blocked spoke or a split copper island.
    poured = refill(board, names)
    if names is not None:
        poured = replace(poured, segments=[s for s in poured.segments if s.net in names],
                         pads=[p for p in poured.pads if p.net in names],
                         pours=[p for p in poured.pours if p.net in names])
    layout = Layout(poured)
    joined = frozenset(str(n) for n in _rules_data(rules).get("joined_inside") or [])
    islands = _islands(layout, _pieces(layout, True, joined))
    labels = Counter(p.label for p in poured.pads if p.part)
    ordinal: Counter[str] = Counter()
    identity = {}
    for p in poured.pads:
        if p.part:
            ordinal[p.label] += 1
            identity[id(p)] = p.label if labels[p.label] == 1 else f"{p.label} [{ordinal[p.label]}]"
    return {n: tuple(sorted(tuple(sorted(identity[id(p)] for p in group)) for group in groups))
            for n, groups in islands.items()}


def _partition_diff(a: dict, b: dict) -> dict:
    return {n: {"before": a.get(n, ()), "after": b.get(n, ())}
            for n in sorted(a.keys() | b.keys()) if a.get(n) != b.get(n)}


def check_connectivity(result: Impact, before_rules: Path | None = None, after_rules: Path | None = None,
                       *, parity: bool = False) -> dict:
    """Compare complete component-pad partitions, not merely open-count totals."""
    expected = result.report["before_rules_sha256"], result.report["after_rules_sha256"]
    if (_rules_sha(before_rules), _rules_sha(after_rules)) != expected:
        raise ValueError("rules changed after the impact scan")
    names = None if result.report["mode"] == "full" else set(result.report["check_nets"])
    a = _partitions(result.before, names, before_rules)
    b = _partitions(result.after, names, after_rules)
    delta = _partition_diff(a, b)
    answer = {"scope": "all nets" if names is None else "affected nets",
              "tested_nets": sorted(a.keys() | b.keys()),
              "changed_partitions": delta, "full_parity": "NOT_RUN",
              "fill": "makePCB model, not native DipTrace"}
    if parity:
        full_a, full_b = ((a, b) if names is None else
                          (_partitions(result.before, None, before_rules),
                           _partitions(result.after, None, after_rules)))
        full_delta = _partition_diff(full_a, full_b)
        matched = delta == full_delta and a == {n: v for n, v in full_a.items() if names is None or n in names} \
            and b == {n: v for n, v in full_b.items() if names is None or n in names}
        answer["full_parity"] = "PASS" if matched else "FAIL"
        if not matched:
            answer["full_changed_partitions"] = full_delta
    if (_rules_sha(before_rules), _rules_sha(after_rules)) != expected:
        raise ValueError("rules changed during the connectivity check")
    return answer


def review_svg(result: Impact, layer: int, box: Box) -> str:
    """Same board coordinates, overlay: unchanged copper dim, before red, after cyan."""
    x, y, x1, y1 = box
    w, h = x1 - x, y1 - y
    scale = min(1200 / w, 800 / h)

    def shapes(items: Counter[Copper], colour: str) -> list[str]:
        drawings = []
        for obj in sorted(items, key=lambda p: (p.kind, p.net or "", p.shape.points, p.shape.radius)):
            if layer not in obj.layers or box_gap(obj.shape.box, box) > 0:
                continue
            s = obj.shape
            label = escape(f"{obj.kind} {obj.net or ''}")
            if len(s.points) == 1:
                px, py = s.points[0]
                elt = f'<circle cx="{px}" cy="{py}" r="{max(s.radius, 0.025)}" fill="{colour}"'
            else:
                points = " ".join(f"{px},{py}" for px, py in s.points)
                tag = "polygon" if s.filled else "polyline"
                fill = colour if s.filled else "none"
                elt = (f'<{tag} points="{points}" fill="{fill}" stroke="{colour}" '
                       f'stroke-width="{max(s.radius * 2, 0.04)}" stroke-linecap="round" stroke-linejoin="round"')
            tag = elt.split(" ", 1)[0][1:]
            drawings.append(f"{elt}><title>{label}</title></{tag}>")
        return drawings

    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{round(w * scale)}" height="{round(h * scale)}" '
        f'viewBox="{x} {y} {w} {h}" overflow="hidden">',
        '<title>Copper delta: red before, cyan after; pours are not rendered</title>',
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="#141820"/>',
        *shapes(result.old & result.new, "#737b8a"),
        '<g opacity="0.85">', *shapes(result.removed, "#ff626b"), '</g>',
        '<g opacity="0.78">', *shapes(result.added, "#3edbe7"), '</g>', '</svg>', ''
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--before-rules", type=Path)
    parser.add_argument("--after-rules", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--check-connectivity", action="store_true",
                        help="refill selected nets and check their complete component-pad partitions")
    parser.add_argument("--parity", action="store_true",
                        help="also compare against complete full-board connectivity on both versions")
    parser.add_argument("--svg", type=Path, help="optional review overlay (without pours)")
    parser.add_argument("--svg-layer", type=int, help="DipTrace copper layer id")
    parser.add_argument("--svg-box", type=parse_box, help="x0,y0,x1,y1 in mm")
    args = parser.parse_args(argv)
    if bool(args.before_rules) != bool(args.after_rules):
        parser.error("supply both before and after rules, or neither")
    if args.svg and (args.svg_layer is None or args.svg_box is None):
        parser.error("--svg requires --svg-layer and --svg-box")
    if args.svg is None and (args.svg_layer is not None or args.svg_box is not None):
        parser.error("--svg-layer and --svg-box require --svg")
    try:
        result = impact(args.before, args.after, before_rules=args.before_rules, after_rules=args.after_rules)
        if args.svg_layer is not None and args.svg_layer not in set(result.before.layers) | set(result.after.layers):
            raise ValueError("SVG copper layer ID is not present in either export")
        if args.check_connectivity or args.parity:
            result.report["connectivity"] = check_connectivity(result, args.before_rules, args.after_rules,
                                                               parity=args.parity)
        svg = review_svg(result, args.svg_layer, args.svg_box) if args.svg else None
        # Do not overwrite even an alias of a source or allow either output to replace the other.
        for path in (args.out, args.svg):
            if path and path.exists():
                raise FileExistsError(f"output already exists: {path}")
        if args.svg and args.svg.resolve() == args.out.resolve():
            raise ValueError("report and SVG must be separate files")
        with args.out.open("x", encoding="utf-8") as file:
            json.dump(result.report, file, indent=2)
            file.write("\n")
        if args.svg and svg is not None:
            with args.svg.open("x", encoding="utf-8") as file:
                file.write(svg)
    except (OSError, ValueError, ET.ParseError) as exc:
        parser.exit(2, f"makepcb-impact: {exc}\n")
    return int(result.report.get("connectivity", {}).get("full_parity") == "FAIL")


if __name__ == "__main__":
    raise SystemExit(main())
