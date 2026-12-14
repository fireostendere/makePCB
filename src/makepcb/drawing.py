"""Non-destructive schematic stages: compare actual symbol primitives, not bounding boxes.

A drawing delta is independent of electrical acceptance. In particular an existing
free end is protected as a free end here, and still fails SCH-WIRE-FORM.
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from xml.etree.ElementTree import Element

from .model import Finding, GateResult
from .xml_load import Export, load_export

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


def _project(export: Export) -> tuple[dict[str, Counter], dict]:
    root = export.root
    _require(root.get("Type") == "DipTrace-Schematic" and root.get("Units", "").lower() == "mm",
             "expected a DipTrace schematic in explicit mm units")
    library, sch = _one(root, "Library"), _one(root, "Schematic")
    _require(library.get("Type") == "DipTrace-ComponentLibrary", "missing embedded component library")
    _require(not sch.findall("Buses/Bus") and not sch.findall("BusConnectors/BusConnector"),
             "bus drawings are not supported")
    _require(not any(n.get("Enabled") == "N" for n in root.iter()), "disabled objects are not supported")
    _shapes(sch)  # validate, but do not pin documentary frames, notes and overview arrows
    sheets = {}
    for sheet in sch.findall("SheetSettings/Sheets/Sheet"):
        sid, name = sheet.findtext("Id"), sheet.findtext("Name")
        _require(sheet.findtext("Type", "Normal") == "Normal" and sheet.find("BlockId") is None,
                 "hierarchical sheets are not supported")
        _require(sid == str(len(sheets)) and name and name not in sheets.values(),
                 "expected numbered sheets with unique names")
        sheets[sid] = name
    styles = {}
    for component in _one(library, "Components").findall("Component"):
        style = component.get("ComponentStyle")
        _require(style and style not in styles, "missing or duplicate component style")
        styles[style] = component.findall("Part")

    records = {k: Counter() for k in ("symbols", "ports", "wires", "segments", "junctions")}
    records["settings"] = Counter()
    for tag in ("PinNumbers", "LineWidth"):
        records["settings"]["project", tag, tuple(map(_graphic, sch.findall("Settings/" + tag)))] += 1
    parts, refs = {}, set()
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
        _require(role in ("Normal", "Net Port", "Power") and "BlockId" not in part.attrib,
                 f"{ref}: unsupported or hierarchical symbol {role!r}")
        shapes = _shapes(symbol)
        pins = symbol.findall("Pins/Pin")
        _require(pins and len(pins) == len(part.findall("Pins/Pin")), f"{ref}: missing or extra pins")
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
        category = "ports" if role == "Net Port" else "symbols"
        records[category][sheets[sid], ref, section, pose, geometry] += 1

    names = set()
    for net in _one(sch, "Nets").findall("Net"):
        name = net.findtext("Name")
        _require(name and name not in names, f"missing or duplicate net {name!r}")
        names.add(name)
        wires = net.findall("Wires/Wire")
        paths = []
        for i, wire in enumerate(wires):
            path = tuple(_xy(point) for point in wire.findall("Points/Point"))
            _require(wire.get("Id") == str(i) and wire.get("Sheet") in sheets and len(path) >= 2,
                     f"{name}: invalid wire Id, sheet or geometry at #{i}")
            _require(any(pt != path[0] for pt in path), f"{name}: collapsed wire #{i}")
            paths.append(path)
        for i, (wire, path) in enumerate(zip(wires, paths, strict=True)):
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
                elif kind == "Wire":
                    j = int(obj or "-1")
                    _require(0 <= j < len(paths) and j != i and
                             wires[j].get("Sheet") == sid and 0 <= index < len(paths[j]),
                             f"{name}: invalid wire junction #{i}")
                    target = (kind, paths[j], index)
                    ends.append(target)
                    at = path[0] if side == "1" else path[-1]
                    records["junctions"][page, name, at, path, side, target] += 1
                elif kind == "Free":
                    free_ends += 1
                    ends.append((kind,))
                else:
                    raise ValueError(f"{name}: unsupported wire endpoint {kind!r}")
            visible = wire.get("HiddenPower", "N")
            records["wires"][page, name, path, *ends, visible] += 1
            for a, b in zip(path, path[1:]):
                if a != b:
                    records["segments"][page, name, *sorted((a, b)), visible] += 1
    _require(records["symbols"] and any(key[-1] == "N" for key in records["segments"]),
             "no physical symbols or visible conductors to protect")
    return records, dict(sha256=export.sha256, sheets=len(sheets), primitives=primitives,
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
