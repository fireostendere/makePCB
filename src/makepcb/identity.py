"""Compare flat DipTrace schematics before and after a presentation-only edit."""

from __future__ import annotations

from collections import Counter, defaultdict

from .model import Finding, GateResult
from easyeda_conv.schematic_reader import Part, Schematic


def _records(sch: Schematic, side: str, gate: GateResult) -> dict[tuple[str, ...], dict]:
    """Resolve each file's local identifiers *before* comparing the records."""
    def invalid(message: str, *objects: str) -> None:
        gate.add(Finding(side, objects, message))

    if any(part.hierarchy for part in sch.parts.values()):
        invalid("hierarchy links are not supported; compare flat exports")
    for issue in sch.stats["ambiguous_records"]:
        invalid(issue)
    for ref in sch.stats["parts_without_symbol"]:
        invalid("missing library symbol", ref)

    # Physical pins must agree in both directions. Native DipTrace 5.3 also
    # emits net-port memberships with no matching placed-pin NetId (including
    # repeated and multi-net entries). Keep checking their references, but do
    # not treat these graphical ports as physical pins in the comparison.
    named: set[str] = set()
    ids: set[str] = set()
    listed = Counter()
    for net in sch.nets:
        if not net.name.strip() or net.name in named or not net.id or net.id in ids:
            invalid("missing or duplicate net name or Id", net.name, net.id)
        ids.add(net.id)
        named.add(net.name)
        for pid, index in net.pins:
            part = sch.parts.get(pid)
            if part is not None and part.port:
                if not 0 <= index < len(part.pins):
                    invalid("net port pin index is out of range", part.refdes, str(index), net.name)
                continue
            listed[pid, index, net.name] += 1
    assigned = Counter((part.id, pin.index, pin.net) for part in sch.parts.values()
                       if not part.port for pin in part.pins if pin.net)
    for key in sorted((listed - assigned) + (assigned - listed)):
        pid, index, net_name = key
        ref = sch.parts[pid].refdes if pid in sch.parts else f"part Id {pid}"
        invalid("pin and net records disagree", ref, f"pin index {index}", net_name)

    records: dict[tuple[str, ...], dict] = {("net", name): {} for name in named}
    components: dict[str, list[Part]] = defaultdict(list)
    for part in sch.parts.values():
        if not part.port and not part.hierarchy:
            components[part.refdes].append(part)
    pins = 0
    for ref, sections in components.items():
        # A multi-section symbol can declare its footprint on just one section.
        styles = {p.pattern for p in sections if p.pattern}
        if len(styles) > 1 or styles - sch.patterns.keys():
            invalid("ambiguous or unresolved footprint", ref)
        footprint, pads = sch.patterns.get(min(styles), ("", {})) if styles else (None, {})
        for part in sections:
            section = f"section {part.section}"
            key = (ref, section, "component")
            if key in records or not ref.strip() or ref == "?":
                invalid("missing or duplicate part identity", *key)
            records[key] = dict(name=part.name, value=part.value, footprint=footprint,
                                pad_numbers=sorted(pads.values()))
            for pin in part.pins:
                pins += 1
                if styles and pin.pad not in pads:
                    invalid("unresolved footprint pad", *key, pin.label)
                records[(ref, section, f"pin index {pin.index}")] = dict(
                    name=pin.name, kind=pin.kind, number=pin.number, pad=pads.get(pin.pad),
                    net=pin.net, NC=pin.not_connected)
    if not pins:
        invalid("no physical pins to compare")
    gate.numbers[side] = dict(sha256=sch.source_sha256, parts=len(components),
                              sections=sum(map(len, components.values())), pins=pins, nets=len(named))
    return records


def identity(sch: Schematic, reference: Schematic) -> GateResult:
    gate = GateResult("SCH-IDENTITY", "parts and pin assignments match the reference schematic")
    before = _records(reference, "reference", gate)
    after = _records(sch, "candidate", gate)
    for key in before.keys() | after.keys():
        if key not in after or key not in before:
            message = "missing from candidate" if key not in after else "added in candidate"
            gate.add(Finding("schematic", key, message))
            continue
        for field, old in before[key].items():
            new = after[key][field]
            if old != new:
                gate.add(Finding("schematic", key, f"{field}: {old!r} -> {new!r}"))
    return gate.close()
