"""Check a presentation-only edit of a DipTrace schematic, read from the saved files on disk.

``identity`` is hard: the same circuit (identity.py), the same symbols and their own drawing,
the same hierarchy, and every connection drawn as a wire still drawn as one. ``review`` lists the
frames and descriptions of the reopened file with remarks for a human; how a page reads cannot
be proven by a machine, so a review remark never fails the check.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from itertools import combinations
from pathlib import Path
from typing import NamedTuple

from .drawing import _project
from easyeda_conv.geom import Shape, box_gap, box_inside, distance, rectangle
from .identity import identity
from .model import Finding, GateResult
from .schematic_gates import _net_trees, _where
from easyeda_conv.schematic_reader import Schematic, WireEnd, read_schematic
from easyeda_conv.xml_load import Export, load_export

ALLOWED = ("part positions", "part rotations (pins stay on their nets)", "wire routes", "frames",
           "texts and descriptions", "group boxes")
READABLE = ("readability is not machine-provable: a human reviews the reopened file at page fit and "
            "detail zoom; these remarks fail nothing and an empty list is not proof")
# identity.py refuses hierarchy outright; here the hierarchy is compared by its own records.
_FLAT_ONLY = "hierarchy links are not supported; compare flat exports"
_FREE = WireEnd("Free", None, None, None)


class Presentation(NamedTuple):
    identity: GateResult
    review: GateResult


def _digest(value: object) -> object:
    if isinstance(value, (str, int, float)) or value is None:
        return value
    return hashlib.sha256(repr(value).encode()).hexdigest()[:12]


def _electrical(sch: Schematic, export: Export) -> Counter:
    """Placement-free records: symbols and their own drawing, hierarchy, net attributes."""
    records, _ = _project(export)  # raises ValueError, e.g. on a block whose sheet is missing
    kept: Counter = Counter()
    for category in ("symbols", "ports"):
        for (_, ref, section, _pose, geometry), n in records[category].items():
            if geometry[0] != "Net Port":
                kept["symbol", ref, f"section {section}", _digest(geometry)] += n
    for category in ("blocks", "hierarchy_links", "net_classes", "differential_pairs", "bus_members"):
        for key, n in records[category].items():
            kept[(category, *map(_digest, key))] += n
    for (_, name, cid, flags), n in records["net_properties"].items():
        kept["net_properties", name, cid, flags[:3]] += n  # the last two flags are wire colours
    for part in sch.parts.values():
        if part.hierarchy:  # identity.py leaves block and connector pins out of its records
            kept["hierarchy pins", part.refdes, part.section, tuple(p.net or "" for p in part.pins)] += 1
    return kept


def _drawn(sch: Schematic, export: Export) -> dict[tuple[str, str, int], tuple[str, frozenset]]:
    """Physical pin -> (net, the physical pins its visible wires reach); ports do not count."""
    hidden = {(net.get("Id"), i) for net in export.root.iterfind("Schematic/Nets/Net")
              for i, wire in enumerate(net.iterfind("Wires/Wire")) if wire.get("HiddenPower") == "Y"}
    trees: dict[tuple[str, int], set[tuple[str, int]]] = {}
    for net in sch.nets:
        wires = [replace(w, ends=(_FREE, _FREE)) if (net.id, w.index) in hidden else w for w in net.wires]
        for _, pins in _net_trees(replace(net, wires=wires)):
            trees.update(dict.fromkeys(pins, pins))
    physical = {pid: p for pid, p in sch.parts.items() if not p.port}
    groups = {}
    for part in physical.values():
        for pin in part.pins:
            if pin.net:
                reached = trees.get((part.id, pin.index), {(part.id, pin.index)})
                groups[part.refdes, part.section, pin.index] = (pin.net, frozenset(
                    (physical[pid].refdes, physical[pid].section, i) for pid, i in reached if pid in physical))
    return groups


def _read(path: Path) -> tuple[Schematic, Export]:
    export = load_export(path)
    return read_schematic(path, export=export), export


def _identity(before: tuple[Schematic, Export], after: tuple[Schematic, Export],
              form_may_change: set[str]) -> GateResult:
    gate = GateResult("SCH-PRESENTATION", "a presentation edit keeps the circuit, symbols and real wires")
    flat = identity(after[0], before[0])
    gate.findings += [f for f in flat.findings if f.message != _FLAT_ONLY]
    gate.numbers.update(original_sha256=before[0].source_sha256, edited_sha256=after[0].source_sha256,
                        allowed=list(ALLOWED), form_may_change=sorted(form_may_change))
    step = "original"
    try:
        old = _electrical(*before)
        step = "edited"
        new = _electrical(*after)
    except ValueError as error:
        gate.add(Finding(step, (), f"cannot attest: {error}"))
        return gate.close()
    for records, message in ((old - new, "missing in the edited file"), (new - old, "added in the edited file")):
        for key in records:
            gate.add(Finding("schematic", tuple(map(str, key)), message))
    old_drawn, new_drawn = _drawn(*before), _drawn(*after)
    for pin in old_drawn.keys() & new_drawn.keys():
        (net, was), (now_net, now) = old_drawn[pin], new_drawn[pin]
        if net == now_net and was != now and net not in form_may_change:
            gate.add(Finding("schematic", (*map(str, pin), net),
                             f"drawn wires reach {sorted(was)}, now {sorted(now)}"))
    return gate.close()


def _review(sch: Schematic, export: Export) -> GateResult:
    gate = GateResult("SCH-PRESENTATION-REVIEW", "frames, descriptions and groups for a human review",
                      blocks=False, note=READABLE)
    # The reader keeps net- and bus-bound labels among its notes, in shape order; drop them.
    texts = [s for s in export.root.iterfind("Schematic/Shapes/Shape") if s.get("Type") == "Text"
             and s.find("Points/Point") is not None and any(t.text for t in s.iterfind("TextLines/TextLine"))]
    notes = [n for n, s in zip(sch.notes, texts, strict=True)
             if s.get("NetId", "-1") == s.get("BusId", "-1") == "-1"]
    parts = [p for p in sch.parts.values() if p.box is not None]
    frames = []
    for sheet, shape, label in sch.frames:
        inside = [p for p in parts if not p.port and p.sheet == sheet and box_inside(p.box, shape.box)]
        titles = [n for n in notes if n.sheet == sheet and box_inside(n.box, shape.box)]
        frames.append((sheet, shape.box, label, inside))
        gate.numbers.setdefault("frames", []).append(dict(
            sheet=sheet, label=label, box=[round(v, 3) for v in shape.box],
            parts=sorted(p.refdes for p in inside), texts=[n.text for n in titles]))
        if not inside:
            gate.add(Finding(_where(sheet), (label,), "frame or group encloses no part"))
        if not titles:
            gate.add(Finding(_where(sheet), (label,), "frame or group has no title"))
    for a, b in combinations(frames, 2):
        nested = box_inside(a[1], b[1]) or box_inside(b[1], a[1])
        for part in [] if nested else [p for p in a[3] if p in b[3]]:
            gate.add(Finding(_where(part.sheet), (part.refdes, a[2], b[2]), "part sits in two groups"))
    for note in notes:
        gate.numbers.setdefault("descriptions", []).append(dict(
            sheet=note.sheet, text=note.text, box=[round(v, 3) for v in note.box]))
        over = [p.refdes for p in parts if p.sheet == note.sheet and box_gap(note.box, p.box) == 0]
        over += [w.label for w in sch.wires() if w.sheet == note.sheet and w.points
                 and distance(rectangle(note.box), Shape(w.points)) == 0]
        if over:
            gate.add(Finding(_where(note.sheet), (note.label, *over), "description overlaps a part or wire"))
    return gate.close()


def check_presentation(original: Path, edited: Path, form_may_change: Iterable[str] = ()) -> Presentation:
    """Both files as saved; ``form_may_change``: nets whose wires may become ports or labels."""
    before, after = _read(original), _read(edited)
    return Presentation(_identity(before, after, set(form_may_change)), _review(*after))
