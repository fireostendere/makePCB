"""Portable connectivity checks for CAD exports and MCP producers."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from .model import Finding, GateResult, not_run
from easyeda_conv.xml_load import parse_xml

SCHEMA = "makepcb.netlist.v1"


@dataclass
class Netlist:
    parts: list[str]
    nets: list[tuple[str, list[tuple[str, str]]]]


def _name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty string for each component, net and pin")
    return value.strip()


def from_json(data: object) -> Netlist:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"expected schema {SCHEMA}")
    parts, nets = data.get("components"), data.get("nets")
    if not isinstance(parts, list) or not isinstance(nets, list):
        raise ValueError("components and nets must be arrays")
    result = Netlist([_name(ref) for ref in parts], [])
    for net in nets:
        if not isinstance(net, dict) or not isinstance(net.get("pins"), list):
            raise ValueError("each net needs a name and pins array")
        pins = []
        for pin in net["pins"]:
            if not isinstance(pin, dict):
                raise ValueError("each pin needs ref and pin strings")
            pins.append((_name(pin.get("ref")), _name(pin.get("pin"))))
        result.nets.append((_name(net.get("name")), pins))
    return result


def from_kicad(root: Element) -> Netlist:
    if root.tag != "export" or root.find("components") is None or root.find("nets") is None:
        raise ValueError("expected a KiCad XML netlist with components and nets")
    return Netlist([_name(c.get("ref")) for c in root.findall("components/comp")], [
        (_name(n.get("name")), [(_name(p.get("ref")), _name(p.get("pin"))) for p in n.findall("node")])
        for n in root.findall("nets/net")
    ])


def from_protel(text: str) -> Netlist:
    result = Netlist([], [])
    lines = iter(line.strip() for line in text.splitlines())
    for opener in lines:
        if not opener:
            continue
        if opener not in ("[", "("):
            raise ValueError(f"unexpected Protel record: {opener!r}")
        closer = "]" if opener == "[" else ")"
        fields = []
        for line in lines:
            if line == closer:
                break
            fields.append(line)
        else:
            raise ValueError(f"unterminated Protel record {opener}")
        name = _name(fields[0] if fields else "")
        if opener == "[":
            result.parts.append(name)
        else:
            pins = []
            for node in filter(None, fields[1:]):
                ref, _, pin = node.rpartition("-")
                pins.append((_name(ref), _name(pin)))
            result.nets.append((name, pins))
    return result


def from_pads(text: str) -> Netlist:
    lines = iter(line.strip() for line in text.splitlines() if line.strip())
    if next(lines, "") not in ("*PADS-PCB*", "*PADS2000*"):
        raise ValueError("expected PADS ASCII netlist header")
    result = Netlist([], [])
    section = ""
    for line in lines:
        if line == "*END*":
            return result
        if line in ("*PART*", "*NET*"):
            section = line
        elif section == "*NET*" and line.startswith("*SIGNAL* "):
            result.nets.append((_name(line[len("*SIGNAL* "):]), []))
        elif line.startswith("*"):
            raise ValueError(f"unsupported PADS record {line!r}")
        elif section == "*PART*":
            result.parts.append(line.split()[0])
        elif section == "*NET*" and result.nets:
            for node in line.split():
                ref, _, pin = node.rpartition(".")
                result.nets[-1][1].append((_name(ref), _name(pin)))
        else:
            raise ValueError("unexpected PADS record")
    raise ValueError("missing PADS *END*")


def decode(data: bytes) -> Netlist:
    if data.lstrip().startswith(b"<") or data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return from_kicad(parse_xml(data))
    text = data.decode("utf-8-sig").lstrip()
    if text.startswith("<"):
        return from_kicad(parse_xml(data))
    if text.startswith("{"):
        return from_json(json.loads(text))
    if text.startswith("*"):
        return from_pads(text)
    return from_protel(text)


def integrity(netlist: Netlist) -> GateResult:
    gate = GateResult("NET-INTEGRITY", "components and pin assignments in the exported netlist")
    parts = Counter(netlist.parts)
    if not parts:
        gate.add(Finding("netlist", (), "export contains no components"))
    for ref, count in parts.items():
        if count > 1:
            gate.add(Finding("netlist", (ref,), "duplicate component reference"))
    for name, count in Counter(name for name, _ in netlist.nets).items():
        if count > 1:
            gate.add(Finding("netlist", (name,), "duplicate net name"))
    seen = {}
    for name, pins in netlist.nets:
        for ref, pin in pins:
            if ref not in parts:
                gate.add(Finding("netlist", (name, ref, pin), "pin references an unknown component"))
            if (ref, pin) in seen:
                gate.add(Finding("netlist", (ref, pin, seen[ref, pin], name), "pin assigned twice"))
            seen[ref, pin] = name
    gate.numbers.update(components=len(parts), nets=len(netlist.nets), assigned_pins=len(seen))
    return gate.close()


def parity(netlist: Netlist, reference: Netlist) -> GateResult:
    gate = integrity(reference)
    gate.id, gate.title = "NET-PARITY", "components and pin connectivity match the reference"
    for ref in sorted(set(reference.parts) ^ set(netlist.parts)):
        gate.add(Finding("netlist", (ref,), "component occurs in only one design"))

    def groups(design: Netlist) -> set[frozenset]:
        return {frozenset(pins) for _, pins in design.nets if len(set(pins)) > 1}

    for group in groups(reference) ^ groups(netlist):
        gate.add(Finding("netlist", tuple(f"{r}.{p}" for r, p in sorted(group)),
                         "connected pin group occurs in only one design"))
    return gate.close()


def check(netlist: Netlist, reference: Netlist | None = None) -> list[GateResult]:
    results = [integrity(netlist)]
    if reference is not None:
        results.append(parity(netlist, reference))
    results.append(not_run("CAD-NATIVE", "native design checks",
                           "netlist input contains no layout geometry or native ERC/DRC evidence"))
    return results
