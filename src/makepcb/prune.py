"""One opt-in, atomic cleanup pass on explicitly nominated ordinary signal nets.

Only two shapes are eligible: an unreferenced static via touching no copper,
and a separate, single-segment dead branch on a continuing trace. Neither an
alternative path nor a transition is a deletion candidate.
"""

from __future__ import annotations

import fnmatch
import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

from . import board_gates as gates
from easyeda_conv.board_reader import Board, read_board
from easyeda_conv.geom import Shape, box_inside, collinear_overlap, distance, point_segment_distance
from .iteration import Box, Plan, Snapshot
from easyeda_conv.text import SUPPLY_NAME
from easyeda_conv.xml_load import load_export

# Conservatively reserve rail names beyond the usual supply and ground gates.
_RAIL = re.compile(r"(?:^|[_/.-])(?:[ADP]?GND|VSS|VBUS|VIN|VCC|VDD|VBAT|PWR|POWER|\d+V\d*)(?:$|[_/.-])", re.I)


def _signals(board: Board, nets: list[str], rules: Path | None, xml: ET.Element) -> set[str]:
    if not nets or not all(isinstance(n, str) and n.strip() for n in nets):
        raise ValueError("pruning needs explicit signal names")
    data = json.loads(rules.read_text(encoding="utf-8")) if rules else {}
    if not isinstance(data, dict) or not isinstance(data.get("impedance", {}), dict):
        raise ValueError("invalid pruning rules")
    patterns = []
    for group in (data.get("nets", {}), data.get("impedance", {}).get("nets", {}),
                  data.get("route_guides", {}), data.get("protected_nets", [])):
        if not isinstance(group, (dict, list)) or not all(isinstance(name, str) for name in group):
            raise ValueError("invalid protected-net patterns")
        patterns.extend(group)
    blocked = gates._pair_nets(board) | {p.net for p in board.pours}
    blocked.update(p.net for _, p in gates._thermal_pads(board, data))
    known = Counter(n.findtext("Name") for n in xml.findall("Nets/Net"))
    pads = Counter(p.net for p in board.pads if p.part)
    for name in nets:
        if known[name] != 1:
            raise ValueError(f"unknown or ambiguous net for pruning: {name!r}")
    for n in xml.findall("Nets/Net"):
        if n.get("Locked", "N") != "N" or any(
                word in key.lower() for key in (*n.attrib, *(c.tag for c in n))
                for word in ("length", "tuning", "match")):
            blocked.add(n.findtext("Name"))
    # A path-length group or a non-default board-wide tuning rule may constrain
    # a net without tagging the trace. Do not guess at its membership.
    if any(node.tag.lower().startswith(("lengthrule", "lengthmatch", "tuning"))
           or node.tag == "MainLengthRule" and (node.get("NetClass", "-1") != "-1"
                                                or node.get("Delta", "0") != "0"
                                                or any(child.tag != "Name" for child in node))
           for node in xml):
        return set()
    return {name for name in nets if name not in blocked and pads[name] >= 2
            and not (gates.is_ground(name) or SUPPLY_NAME.match(name) or _RAIL.search(name))
            and not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)}


def _partition(snapshot: Snapshot) -> list[int]:
    """Canonical physical pad partition, independent of component IDs and via indices."""
    layout = snapshot.layout
    pieces = gates._pieces(layout, True)
    if layout.pours_by_outline:
        raise ValueError("cannot prove pad connectivity from pour outlines alone")
    group: dict[int, int] = {}
    # A removal never reorders or replaces a part pad. Include duplicates and NC pads.
    return [group.setdefault(pieces[i], len(group)) for i, p in enumerate(layout.board.pads) if p.part]


def _static_vias(before: Snapshot, xml: ET.Element, allowed: set[str],
                 box: Box | None, frozen: Board | None) -> list[dict[str, Any]]:
    # A via component with any surviving reference must not be removed by coordinate.
    referenced = {value for item in xml.iter() for key, value in item.attrib.items()
                  if key in {"Comp", "Comp1", "Comp2", "Object1", "Object2"}}
    statics = [c for c in xml.findall("Components/Component") if c.get("Type") == "Via"]
    board = before.board
    edits = []
    for via, raw in zip((p for p in board.pads if p.via and p.trace is None), statics, strict=True):
        if via.net not in allowed or not via.drilled or via.hole <= 0 or via.shape.radius <= 0:
            continue
        if (raw.get("Locked", "N") != "N" or raw.get("Id") in referenced
                or raw.get("Group", "-1") != "-1" or len(raw.findall("Pads/Pad")) != 1):
            continue
        if any((raw.findtext(tag) or "").strip() for tag in ("Name", "RefDes", "Value")):
            continue  # labelled stitching vias, test points, etc., even if presently isolated
        if box and not box_inside(via.shape.box, box):
            continue
        if frozen and any(p.via and distance(p.shape, via.shape) < 0.001 for p in frozen.pads):
            continue
        # The adapter targets *all* static vias within 0.001 mm, not a via ID.
        # Exclude ambiguous matches including undrilled trace marks and any copper contact.
        if any(p is not via and (distance(p.shape, via.shape) <= 0.001
                                 or (p.via and math.dist(p.at, via.at) <= 0.001))
               for p in board.pads) or any(distance(s.shape, via.shape) <= 0.001 for s in board.segments):
            continue
        edits.append({"op": "remove", "net": via.net, "vias": [list(via.at)]})
    return edits


def _stubs(before: Snapshot, xml: ET.Element, allowed: set[str],
           box: Box | None, frozen: Board | None) -> list[dict[str, Any]]:
    raw = xml.findall("Nets/Net/Traces/Trace")
    attached = {t.get("Object" + end) for t in raw for end in ("1", "2")
                if t.get("Connected" + end) == "Trace"}
    free = {(f.objects[0], f.at) for f in gates.stub(before.layout).findings}
    edits = []
    for s in before.board.segments:
        if s.net not in allowed or s.arc or s.width <= 0 or s.length <= 0.001:
            continue
        if (s.label, s.a) not in free and (s.label, s.b) not in free:
            continue
        if s.layer in before.board.plane_layers or (box and not box_inside(s.shape.box, box)):
            continue
        t = raw[s.trace]
        pts = t.findall("Points/Point")
        if (len(pts) != 2 or t.get("Id") in attached or t.get("Locked", "N") != "N"
                or t.get("Group", "-1") != "-1" or t.get("PairSeparateTrace", "-1") != "-1"
                or any(t.get("Connected" + end, "Free") != "Free" for end in ("1", "2"))
                or any(p.get(k, "-1") != "-1" for p in pts for k in ("ViaStyle", "PairPoint", "PairSubPoint"))
                or any(p.get("Jumper", "0") != "0" or p.get("Locked", "N") != "N" for p in pts)):
            continue
        if frozen and any(other.layer == s.layer and collinear_overlap(
                s.a, s.b, other.a, other.b, 0.001) > 0 for other in frozen.segments):
            continue
        items, grid = before.layout.layers[s.layer]
        neighbours = [c for i in grid.near(s.shape.box, 0.001) if (c := items[i]).ref is not s
                      and distance(c.shape, s.shape) <= 0.001]
        if len(neighbours) != 1 or neighbours[0].kind != "trace" or neighbours[0].net != s.net:
            continue
        # Require a T into the middle of a continuing trace. Never prune a series
        # connection, second path, pad/via fanout, or both ends of a dangling chain.
        host = neighbours[0].ref
        tip = s.b if (s.label, s.a) in free else s.a
        if (point_segment_distance(tip, host.a, host.b) > 0.001 or host.arc
                or min(math.dist(tip, q) for q in (host.a, host.b)) <= s.width
                or collinear_overlap(s.a, s.b, host.a, host.b, 0.001) > 0):
            continue
        edits.append({"op": "remove", "net": s.net, "layer": before.board.layer_name(s.layer),
                      "points": [list(s.a), list(s.b)]})
    return edits


def plan_prune(board: Board, nets: list[str], *, frozen: Board | None = None, box: Box | None = None,
               rules: Path | None = None) -> Plan:
    """Propose only removals, never a general rip-up or unrelated trace replacement."""
    from .cleanup import apply

    export = load_export(board.path)
    if export.sha256 != board.source_sha256 or read_board(board.path, export=export) != board:
        raise ValueError("pruning requires the unchanged saved board")
    xml = export.root.find("Board")
    assert xml is not None
    before = Snapshot(board, rules)
    allowed = _signals(board, nets, rules, xml)
    if not allowed:
        return Plan(before, before, [])
    edits = _static_vias(before, xml, allowed, box, frozen) + _stubs(before, xml, allowed, box, frozen)
    if not edits:
        return Plan(before, before, [])
    after = Snapshot(apply(board, edits), rules)
    # No rationing by total count. Loss of a single connection, even on a
    # different pour, vetoes the whole pass. Every trial is poured afresh.
    if (_partition(before) != _partition(after) or after.blockers - before.blockers
            or Counter(gates.width(after.layout, rules).findings) - Counter(gates.width(before.layout, rules).findings)
            or Counter(gates.fab(after.board).findings) - Counter(gates.fab(before.board).findings)
            or after.score >= before.score
            or any(after.workmanship[k][1] > v[1] for k, v in before.workmanship.items())):
        return Plan(before, before, [])
    return Plan(before, after, edits)
