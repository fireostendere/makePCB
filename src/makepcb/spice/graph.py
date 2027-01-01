"""A frozen schematic (DipTrace, EasyEDA Pro, KiCad) as endpoints: sheet instance, CAD pin number, package pad, net. Read-only.

Nothing is inferred: a net comes from the file's net list and must agree with the placed pins (the cross-check of
makepcb.wire), a pad from the library pin's PadId; of a KiCad schematic both come from KiCad's own netlist. What
cannot be resolved to exactly one answer is a problem, and a graph with problems is not compiled.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import Element

from easyeda_conv.schematic_reader import hierarchy_nets, read_schematic


@dataclass(frozen=True)
class Pin:
    number: str  # the CAD pin number shown on the symbol
    pad: str  # the footprint pad Id the pin lands on; "" when the library names none
    net: str | None
    board: str = ""  # the pad's name on the board, as the netlist gate reads it: the pattern's pad number, else the pin's


@dataclass(frozen=True)
class Instance:
    key: str  # "/<sheet name>/<refdes>": the same refdes on two sheets is two instances
    value: str
    pins: tuple[Pin, ...]


@dataclass
class Graph:
    sha256: str  # of the raw file: provenance, not electrical identity
    instances: dict[str, Instance] = field(default_factory=dict)
    nets: dict[str, frozenset[tuple[str, str]]] = field(default_factory=dict)  # net -> {(instance key, pad)}
    problems: list[str] = field(default_factory=list)

    def identity(self) -> str:
        """Hash of what is connected to what, the same for a file whose XML Ids or part order were shuffled."""
        lines = sorted(f"{k}|{i.value}|" + ",".join(sorted(f"{p.number}:{p.pad}:{p.net}" for p in i.pins))
                       for k, i in self.instances.items())
        return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def sha256(path: Path) -> str:
    """Of the design's raw file; of a KiCad schematic with sheets in files of their own, of them all."""
    files = [path.resolve()]
    if path.suffix.lower() == ".kicad_sch":
        for file in files:  # grows while it is read
            for name in re.findall(r'\(property\s+"Sheet ?file"\s+"([^"]+)"', file.read_text(encoding="utf-8", errors="replace")):
                sheet = (file.parent / name.replace("\\", "/")).resolve()
                if sheet.is_file() and sheet not in files:
                    files.append(sheet)
    digests = [hashlib.sha256(f.read_bytes()).hexdigest() for f in files]
    return digests[0] if len(digests) == 1 else hashlib.sha256("\n".join(digests).encode()).hexdigest()


def read(path: Path) -> Graph:
    if path.suffix.lower() == ".kicad_sch":
        from easyeda_conv import kicad_easyeda, kicad_program  # here: only this kind of file needs KiCad
        return from_kicad(kicad_easyeda.netlist(path.resolve(), kicad_program.find()), sha256(path), path.stem)
    sch = read_schematic(path)
    graph = Graph(sha256(path))
    graph.problems += [f"reader:{k}" for k in ("ambiguous_records", "parts_without_symbol") if sch.stats.get(k)]
    names = [n.name for n in sch.nets]
    graph.problems += sorted(f"duplicate_net_name:{n}" for n in set(names) if names.count(n) > 1)
    for net in sch.nets:  # the net list and the placed pins must tell the same story
        listed = set(net.pins)
        placed = {(p.id, pin.index) for p in sch.parts.values() for pin in p.pins if pin.net == net.name}
        if listed != placed:
            graph.problems.append(f"net_membership:{net.name}")
    root, unlinked = hierarchy_nets(sch)
    graph.problems += [f"open_hierarchy_pin:{x}" for x in sorted(unlinked)]
    pins: dict[str, list[Pin]] = {}
    sections: dict[str, set[str]] = {}
    values: dict[str, str] = {}
    for part in sch.parts.values():
        if part.port:
            continue
        if part.hierarchy:
            continue  # a block or its connector is wiring, not a part: its nets are joined below
        key = f"/{sch.sheets[part.sheet].name}/{part.refdes}"
        if part.section in sections.setdefault(key, set()):
            graph.problems.append(f"duplicate_instance:{key}")
        sections[key].add(part.section)
        values[key] = part.value
        names = next((sch.patterns[q.pattern][1] for q in sch.parts.values()
                      if q.refdes == part.refdes and not q.port and q.pattern in sch.patterns), {})
        pins.setdefault(key, []).extend(Pin(p.number, p.pad, root(p.net) if p.net else None,
                                            (names.get(p.pad) or p.number).rstrip("@")) for p in part.pins)
    for key, mine in pins.items():
        for what, seen in (("pin", [p.number for p in mine]), ("pad", [p.pad for p in mine if p.pad])):
            graph.problems += sorted(f"ambiguous_{what}:{key}.{x}" for x in set(seen) if seen.count(x) > 1)
        graph.instances[key] = Instance(key, values[key], tuple(mine))
    return _joined(graph)


def from_kicad(root: Element, digest: str, title: str) -> Graph:
    """KiCad's XML netlist. A part's sheet is its path of sheets by name, the top one's the file's own (`title`); a pin's
    number is its pad's. What KiCad calls "unconnected-(...)" is a pin with no net."""
    graph = Graph(digest)
    library = {(part.get("lib"), part.get("part")): [pin.get("num") or "" for pin in part.findall("pins/pin")] for part in root.findall("libparts/libpart")}
    on: dict[str, dict[str, str | None]] = {}
    for net in root.findall("nets/net"):
        name = net.get("name") or ""
        for node in net.findall("node"):
            mine, pin = on.setdefault(node.get("ref") or "", {}), node.get("pin") or ""
            if pin in mine:
                graph.problems.append(f"ambiguous_pin:{node.get('ref')}.{pin}")
            mine[pin] = None if name.startswith("unconnected-(") else name
    seen: set[str] = set()
    for part in root.findall("components/comp"):
        ref, source, sheet = part.get("ref") or "", part.find("libsource"), part.find("sheetpath")
        key = "/".join(["", *((sheet.get("names") if sheet is not None else "") or "").strip("/").split("/"), ref]).replace("//", f"/{title}/")
        if ref in seen or not ref or ref.endswith("?"):
            graph.problems.append(f"duplicate_instance:{key}")
        seen.add(ref)
        pins = on.pop(ref, {})
        for number in library.get((source.get("lib"), source.get("part")), []) if source is not None else []:
            pins.setdefault(number, None)
        graph.instances[key] = Instance(key, part.findtext("value") or "", tuple(Pin(n, n, pins[n], n) for n in sorted(pins, key=_by_number)))
    graph.problems += sorted(f"unknown_instance:{ref}" for ref in on)
    return _joined(graph)


def _by_number(pin: str) -> list[tuple[int, str]]:
    """2 before 10, A2 before A10: KiCad lists a part's pins by net."""
    return [(int(digits or 0), other) for digits, other in re.findall(r"(\d+)|(\D+)", pin)]


def _joined(graph: Graph) -> Graph:
    nets: dict[str, set[tuple[str, str]]] = {}
    for key, inst in graph.instances.items():
        for p in inst.pins:
            if p.net is not None:
                nets.setdefault(p.net, set()).add((key, p.pad))
    graph.nets = {name: frozenset(ends) for name, ends in nets.items()}
    return graph
