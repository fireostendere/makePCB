"""A frozen DipTrace schematic as endpoints: sheet instance, CAD pin number, package pad, net. Read-only.

Nothing is inferred: a net comes from the file's net list and must agree with the placed pins (the cross-check of
makepcb.wire), a pad from the library pin's PadId. What cannot be resolved to exactly one answer is a problem, and a
graph with problems is not compiled.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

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


def read(path: Path) -> Graph:
    sch = read_schematic(path)
    graph = Graph(hashlib.sha256(path.read_bytes()).hexdigest())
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
    nets: dict[str, set[tuple[str, str]]] = {}
    for key, inst in graph.instances.items():
        for p in inst.pins:
            if p.net is not None:
                nets.setdefault(p.net, set()).add((key, p.pad))
    graph.nets = {name: frozenset(ends) for name, ends in nets.items()}
    return graph
