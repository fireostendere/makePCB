"""Non-destructive schematic stages: compare actual symbol primitives, not bounding boxes.

A drawing delta is independent of electrical acceptance. In particular an existing
free end is protected as a free end here, and still fails SCH-WIRE-FORM.
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from xml.etree.ElementTree import Element

from easyeda_conv.geom import point_segment_distance
from .model import Finding, GateResult
from easyeda_conv.xml_load import Export, load_export

# DipTrace Component Editor XML §14 and Schematic XML §§14–18.
# Only explicit vector graphics can be attested. Never reduce unknown glyphs to boxes.
_VERTICES = {"Line": 2, "Rectangle": 2, "FillRect": 2, "Obround": 2,
             "FillObround": 2, "Arc": 3, "Arrow": 2, "Text": 1}
_IGNORED = {"Id", "Selected", "Locked", "Group", "PadId", "PadIndex"}


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _number(node: Element, name: str) -> float:
    value = float(node.get(name, "nan"))
    _require(math.isfinite(value), f"invalid or missing {node.tag}.{name}")
    return value


def _xy(node: Element) -> tuple[float, float]:
    return _number(node, "X"), _number(node, "Y")


def _graphic(node: Element) -> tuple:
    """Keep exact vertex, stroke, fill, text, font and pin data, not editor IDs."""
    attrs = tuple(sorted((k, v) for k, v in node.items() if k not in _IGNORED))
    return node.tag, attrs, node.text if not len(node) else None, tuple(map(_graphic, node))


def _shapes(owner: Element) -> list[Element]:
    containers = owner.findall("Shapes")
    _require(len(containers) <= 1 and all(s.tag == "Shape" for c in containers for s in c),
             "ambiguous or unsupported graphics container")
    shapes = owner.findall("Shapes/Shape")
    for item in shapes:
        kind = item.get("Type", "")
        vertices = [_xy(p) for p in item.findall("Points/Point")]
        n = len(vertices)
        enough = n >= 2 if kind == "Polyline" else n >= 3 if kind == "Polygon" else n == _VERTICES.get(kind)
        _require(enough and (kind == "Text" or len(set(vertices)) > 1),
                 f"unsupported or malformed {kind!r} shape ({n} points)")
    return shapes


def _one(node: Element, tag: str) -> Element:
    matches = node.findall(tag)
    _require(len(matches) == 1, f"expected one {tag} in {node.tag}")
    return matches[0]


def _items(node: Element, container: str, item: str) -> list[Element]:
    groups = node.findall(container)
    _require(len(groups) <= 1 and all(n.tag == item for g in groups for n in g),
             f"ambiguous or unsupported {container} in {node.tag}")
    return list(groups[0]) if groups else []


def _hierarchy(sheets, children, blocks, connectors, records):
    """Only explicit, one-instance-per-sheet links. Never infer links by name."""
    parents, linked = {}, set()
    for part, pins in blocks:
        bid, ref, sid = part.get("BlockId"), part.findtext("RefDes"), part.get("Sheet")
        _require(bid in children, f"{ref}: unresolved BlockId {bid!r}")
        child = children[bid]
        _require(child not in parents, f"{ref}: repeated hierarchy instance")
        parents[child] = sid
        records["blocks"][sheets[sid], ref, part.findtext("Name"), bid, sheets[child]] += 1
        for index, pin in enumerate(pins):
            pid = pin.get("PadId", pin.get("PadIndex"))
            _require(pid in connectors and pid not in linked and
                     connectors[pid].get("Sheet") == child, f"{ref}: unresolved connector {pid}")
            conn = connectors[pid]
            linked.add(pid)
            records["hierarchy_links"][sheets[sid], ref, index, bid, sheets[child],
                                        conn.findtext("RefDes"), conn.findtext("Name")] += 1
    _require(len(parents) == len(children) and len(linked) == len(connectors),
             "orphan hierarchy sheet or connector")
    done = set()
    for child in parents:
        path = set()
        while child in parents and child not in done:
            _require(child not in path, "cyclic hierarchy")
            path.add(child)
            child = parents[child]
        done.update(path)


def _paths(owner: Element, sheets: dict) -> list[tuple]:
    paths, seen = [], set()
    name = owner.findtext("Name")
    for i, wire in enumerate(_items(owner, "Wires", "Wire")):
        path = tuple(_xy(point) for point in _items(wire, "Points", "Point"))
        _require(wire.get("Id") == str(i) and wire.get("Sheet") in sheets and len(path) >= 2,
                 f"{name}: invalid wire Id, sheet or geometry at #{i}")
        key = wire.get("Sheet"), path
        _require(key not in seen, f"{name}: ambiguous identical paths on the same sheet")
        seen.add(key)
        if len(set(path)) == 1:
            ends = wire.get("Connected1"), wire.get("Connected2")
            anchored = (ends == ("Free", "Bus Wire") if owner.tag == "Bus"
                        else ends in (("Pin", "Pin"), ("Pin", "Wire")))
            _require(len(path) == 2 and anchored, f"{name}: unanchored collapsed wire #{i}")
        paths.append((wire, path))
    return paths


def _target(paths, sid, obj, index, at, name, exclude=None):
    """A joint can be *inside* the segment ending at SubObject, not just at its vertex."""
    j = int(obj or "-1")
    _require(0 <= j < len(paths) and j != exclude, f"{name}: invalid target wire #{j}")
    wire, path = paths[j]
    _require(wire.get("Sheet") == sid and 0 <= index < len(path),
             f"{name}: invalid wire junction #{j}")
    _require(len(set(path)) > 1, f"{name}: collapsed junction target #{j}")
    _require(point_segment_distance(at, path[max(0, index - 1)], path[index]) < 1e-7,
             f"{name}: junction off target segment #{j}.{index}")
    return path


def _buses(sch, sheets, net_names, records):
    """Schematic XML §17: keep ordinal membership, bus geometry and branches."""
    buses, names = {}, set()
    _require(not _items(sch, "BusConnectors", "BusConnector"), "bus connectors are not supported")
    for bus in _items(sch, "Buses", "Bus"):
        bid, name = bus.get("Id", ""), bus.findtext("Name")
        _require(bid.isdecimal() and bid not in buses and name and name not in names,
                 "missing or duplicate bus name or Id")
        names.add(name)
        members, ordinals = set(), set()
        for item in _items(bus, "Nets", "Net"):
            nid = item.get("NetId")
            ordinal = int(item.get("ConnectionNumber", "-1"))
            _require(nid in net_names and nid not in members and
                     ordinal >= 0 and ordinal not in ordinals, f"{name}: invalid bus member")
            members.add(nid)
            ordinals.add(ordinal)
            records["bus_members"]["project", name, net_names[nid], ordinal] += 1
        paths = _paths(bus, sheets)
        _require(members and any(len(set(path)) > 1 for _, path in paths), f"{name}: empty bus")
        buses[bid] = name, members, paths
        for i, (wire, path) in enumerate(paths):
            sid = wire.get("Sheet")
            ends = []
            for side, at in (("1", path[0]), ("2", path[-1])):
                kind = wire.get("Connected" + side)
                if kind == "Free":
                    ends.append((kind,))
                    continue
                _require(kind == "Bus Wire" and wire.get("Bus" + side) in (bid, "-1"),
                         f"{name}: unsupported bus endpoint {kind!r}")
                index = int(wire.get("SubObject" + side, "-1"))
                target = _target(paths, sid, wire.get("Object" + side), index, at, name, i)
                ends.append((kind, target, index))
                records["bus_junctions"][sheets[sid], name, path, side, target, index] += 1
            dirs = tuple(p.get("Dir") for p in wire.findall("Points/Point"))
            _require(all(v in (None, "-1", "0", "1") for v in dirs), "invalid bus wire direction")
            key = sheets[sid], name, path, dirs, *ends
            records["bus_wires"][key] += 1
            if len(set(path)) == 1:
                records["collapsed_bus_wires"][key] += 1
    return buses


def _signals(sch, nets, net_names, records):
    """Schematic XML §§11, 15, 16: classes are positional, pair polarity is ordered."""
    classes = {}
    for index, item in enumerate(_items(sch, "NetClasses", "NetClass")):
        cid, kind = item.get("Id"), item.get("Type")
        name = _one(item, "Name").text
        _require(cid == str(index) and name and kind in ("Normal", "Differential Pair"),
                 f"invalid net class at position {index}")
        classes[cid] = kind
        records["net_classes"]["project", name, index, _graphic(item)] += 1

    assigned = {}
    for net in nets:
        nid, cid = net.get("Id"), net.get("NetClass")
        _require((not classes and cid is None) or cid in classes,
                 f"{net_names[nid]}: unresolved net class {cid!r}")
        assigned[nid] = cid
        flags = tuple(net.get(k) for k in ("Global", "UniteByName", "ConnectPinByName",
                                           "CustomColor", "WireColor"))
        records["net_properties"]["project", net_names[nid], cid, flags] += 1

    seen = set()
    for index, pair in enumerate(_items(sch, "DifferentialPairs", "DifferentialPair")):
        name = _one(pair, "Name").text
        pos, neg, cid = pair.get("PosNet"), pair.get("NegNet"), pair.get("NetClass")
        _require(pair.get("Id") == str(index) and name and pos != neg and
                 pos in net_names and neg in net_names and not seen.intersection((pos, neg)),
                 f"invalid or overlapping differential pair at position {index}")
        _require(classes.get(cid) == "Differential Pair" and assigned[pos] == assigned[neg] == cid,
                 f"{name}: unresolved or inconsistent pair class")
        seen.update((pos, neg))
        records["differential_pairs"]["project", name, index, net_names[pos], net_names[neg],
                                       _graphic(pair)] += 1


def _project(export: Export) -> tuple[dict[str, Counter], dict]:
    root = export.root
    _require(root.get("Type") == "DipTrace-Schematic" and root.get("Units", "").lower() == "mm",
             "expected a DipTrace schematic in explicit mm units")
    library, sch = _one(root, "Library"), _one(root, "Schematic")
    _require(library.get("Type") == "DipTrace-ComponentLibrary", "missing embedded component library")
    _require(not any(n.get("Enabled") == "N" for n in root.iter()), "disabled objects are not supported")
    sheets, children = {}, {}
    for sheet in sch.findall("SheetSettings/Sheets/Sheet"):
        sid, name = sheet.findtext("Id"), sheet.findtext("Name")
        if sheet.findtext("Type") == "Hierarchy Block":
            bid = _one(sheet, "BlockId").text or ""
            _require(bid.isdecimal() and bid not in children, "missing or duplicate sheet BlockId")
            children[bid] = sid
        else:
            _require(sheet.findtext("Type", "Normal") == "Normal" and sheet.find("BlockId") is None,
                     "unsupported sheet type or stray BlockId")
        _require(sid == str(len(sheets)) and name and name not in sheets.values(),
                 "expected numbered sheets with unique names")
        sheets[sid] = name
    styles = {}
    for component in _one(library, "Components").findall("Component"):
        style = component.get("ComponentStyle")
        _require(style and style not in styles, "missing or duplicate component style")
        styles[style] = component.findall("Part")

    records = {k: Counter() for k in (
        "symbols", "ports", "wires", "segments", "junctions", "settings", "blocks",
        "hierarchy_links", "bus_members", "bus_wires", "bus_junctions", "bus_taps",
        "unlisted_bus_taps", "bound_labels", "collapsed_wires", "collapsed_bus_wires",
        "net_classes", "net_properties", "differential_pairs",
    )}
    for tag in ("PinNumbers", "LineWidth", "BusConnections"):
        records["settings"]["project", tag, tuple(map(_graphic, sch.findall("Settings/" + tag)))] += 1
    parts, refs = {}, set()
    blocks, connectors = [], {}
    primitives = free_ends = 0
    for part in _one(sch, "Components").findall("Part"):
        pid, ref = part.get("Id", ""), part.findtext("RefDes")
        section = int(part.get("ComponentPart", "0"))
        symbols = styles.get(part.get("ComponentStyle"), [])
        _require(pid.isdecimal() and pid not in parts and ref and ref.strip(),
                 f"missing or ambiguous part {ref!r}, Id {pid!r}")
        _require(0 <= section < len(symbols), f"{ref}: unresolved symbol section {section}")
        symbol = symbols[section]
        role = symbol.get("PartType")
        _require(role in ("Normal", "Net Port", "Power", "Hierarchy Block", "Hierarchy Connector")
                 and (role == "Hierarchy Block") == ("BlockId" in part.attrib),
                 f"{ref}: unsupported symbol {role!r} or inconsistent BlockId")
        shapes = _shapes(symbol)
        pins = symbol.findall("Pins/Pin")
        _require(pins and len(pins) == len(part.findall("Pins/Pin")), f"{ref}: missing or extra pins")
        if role == "Hierarchy Block":
            blocks.append((part, pins))
        elif role == "Hierarchy Connector":
            _require(len(pins) == 1, f"{ref}: expected a single connector pin")
            connectors[pid] = part
        for pin in pins:
            _xy(pin)
            _number(pin, "Length")
            _number(pin, "Orientation")
        if role != "Net Port":
            _require(any(s.get("Type") != "Text" for s in shapes), f"{ref}: no vector body")
        primitives += len(shapes)
        sid = part.get("Sheet")
        _require(sid in sheets, f"{ref}: unknown sheet {sid!r}")
        # Net ports may share a generic RefDes. Their electrical page and location
        # distinguish instances. Physical RefDes/section pairs must remain unique.
        key = (ref, section, role, (sid, _xy(part)) if role == "Net Port" else None)
        _require(key not in refs, f"ambiguous reference {ref!r} section {section}")
        refs.add(key)
        address = (ref, section, role, _xy(part) if role == "Net Port" else None)
        parts[pid] = (address, len(pins), sid)
        pose = (_xy(part), part.get("Angle", "0"), part.get("HorzFlip", "N"),
                part.get("VertFlip", "N"), part.get("ShowNumbers", "Common"))
        geometry = (role, symbol.get("Type"), symbol.get("ShowNumbers"),
                    tuple(map(_graphic, symbol.findall("Origin"))),
                    tuple(map(_graphic, pins)), tuple(map(_graphic, shapes)))
        category = "symbols" if role in ("Normal", "Power") else "ports"
        records[category][sheets[sid], ref, section, pose, geometry] += 1

    _hierarchy(sheets, children, blocks, connectors, records)
    nets, names, net_names = _items(sch, "Nets", "Net"), set(), {}
    for net in nets:
        name, nid = net.findtext("Name"), net.get("Id", "")
        _require(name and name not in names and nid.isdecimal() and nid not in net_names,
                 f"missing or duplicate net name or Id {name!r}")
        names.add(name)
        net_names[nid] = name
    _signals(sch, nets, net_names, records)
    buses = _buses(sch, sheets, net_names, records)
    for shape in _shapes(sch):
        # Only unbound documentary shapes are exempt.
        nid, bid = shape.get("NetId", "-1"), shape.get("BusId", "-1")
        if nid == bid == "-1":
            continue
        sid = shape.get("Sheet")
        _require(shape.get("Type") == "Text" and sid in sheets and
                 (nid == "-1" or nid in net_names) and (bid == "-1" or bid in buses),
                 "invalid or unsupported bound label")
        obj = net_names[nid] if nid != "-1" else buses[bid][0]
        tag, attrs, text, body = _graphic(shape)
        # Page numbers can shift when an overview precedes the electrical sheets.
        attrs = tuple((k, v) for k, v in attrs if k != "Sheet")
        records["bound_labels"][sheets[sid], obj, tag, attrs, text, body] += 1
    for net in nets:
        name = net.findtext("Name")
        paths = _paths(net, sheets)
        for i, (wire, path) in enumerate(paths):
            sid = wire.get("Sheet")
            page = sheets[sid]
            ends = []
            for side in ("1", "2"):
                kind = wire.get("Connected" + side)
                obj, index = wire.get("Object" + side), int(wire.get("SubObject" + side, "-1"))
                if kind == "Pin":
                    _require(obj in parts, f"{name}: unknown part Id {obj}")
                    address, count, owner = parts[obj]
                    _require(owner == sid and 0 <= index < count, f"{name}: invalid pin on {address[0]}")
                    ends.append((kind, address, index))
                elif kind in ("Wire", "Bus"):
                    at = path[0] if side == "1" else path[-1]
                    if kind == "Wire":
                        target = (kind, _target(paths, sid, obj, index, at, name, i), index)
                        records["junctions"][page, name, at, path, side, target] += 1
                    else:
                        bid = wire.get("Bus" + side)
                        _require(bid in buses, f"{name}: missing bus {bid}")
                        bus, members, bus_paths = buses[bid]
                        target = (kind, bus, _target(bus_paths, sid, obj, index, at, name), index)
                        tap = page, name, at, path, side, target
                        records["bus_taps"][tap] += 1
                        # Preserve both facts; never synthesize membership from a physical tap.
                        # SCH-WIRE-FORM blocks unlisted taps even if this delta shows no change.
                        if net.get("Id") not in members:
                            records["unlisted_bus_taps"][tap] += 1
                    ends.append(target)
                elif kind == "Free":
                    free_ends += 1
                    ends.append((kind,))
                else:
                    raise ValueError(f"{name}: unsupported wire endpoint {kind!r}")
            visible = wire.get("HiddenPower", "N")
            dirs = tuple(p.get("Dir") for p in wire.findall("Points/Point"))
            _require(all(v in (None, "-1", "0", "1") for v in dirs), "invalid wire direction")
            key = page, name, path, dirs, *ends, visible, wire.get("Arrows", "None")
            records["wires"][key] += 1
            if len(set(path)) == 1:
                _require(ends[0] != ends[1], f"{name}: collapsed self-loop #{i}")
                records["collapsed_wires"][key] += 1
            for a, b in zip(path, path[1:]):
                if a != b:
                    records["segments"][page, name, *sorted((a, b)), visible] += 1
    _require(records["symbols"] and any(key[-1] == "N" for key in records["segments"]),
             "no physical symbols or visible conductors to protect")
    return records, dict(sha256=export.sha256, sheets=len(sheets), primitives=primitives,
                         nets=len(nets), pins=sum(v[1] for v in parts.values()), buses=len(buses),
                         wire_points=sum(len(k[2]) * n for k, n in records["wires"].items()),
                         bus_points=sum(len(k[2]) * n for k, n in records["bus_wires"].items()),
                         nonpositional_part_ids=sum(k != str(i) for i, k in enumerate(parts)),
                         free_ends=free_ends, **{key: c.total() for key, c in records.items()})


def preserve(candidate: Export, original: Path, copies: list[Path] | None = None) -> GateResult:
    """Additions are allowed. Every protected record must survive with its multiplicity."""
    gate = GateResult("SCH-DRAWING", "original symbols, conductors and wire junctions are retained")
    source = load_export(original)
    def compare(before, after, step):
        for category, records in before.items():
            by_object = Counter()
            for (page, obj, *_), count in (records - after[category]).items():
                by_object[page, obj] += count
            for (page, obj), count in by_object.items():
                gate.add(Finding(page, (obj,), f"{step}: {category}: {count} removed or changed"))

    gate.numbers.update(original_sha256=source.sha256, candidate_sha256=candidate.sha256)
    step = "original"
    try:
        before, gate.numbers[step] = _project(source)
        step = "candidate"
        after, gate.numbers[step] = _project(candidate)
        compare(before, after, step)
        for copy in copies or []:
            # Even additions made after the original must survive the CAD save.
            step = copy.name
            saved, gate.numbers[step] = _project(load_export(copy))
            compare(after, saved, step)
    except (ValueError, OSError) as error:
        gate.add(Finding(step, (), f"cannot attest drawing: {error}"))
    return gate.close()
