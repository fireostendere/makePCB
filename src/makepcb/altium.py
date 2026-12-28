"""Read component and designator records from an Altium schematic's FileHeader stream."""

import struct
from collections import defaultdict
from pathlib import Path

from .model import Finding, GateResult, not_run
from easyeda_conv.xml_load import MAX_XML_BYTES


def _records(data: bytes):
    offset = 0
    while offset < len(data):
        if offset + 4 > len(data):
            raise ValueError("truncated SchDoc record header")
        size, = struct.unpack_from("<I", data, offset)
        offset += 4
        if not size or offset + size > len(data):
            raise ValueError("invalid SchDoc record length")
        fields = {}
        utf8 = {}
        for raw in data[offset:offset+size].rstrip(b"\x00").split(b"|"):
            key, sep, value = raw.partition(b"=")
            if not sep:
                continue
            key = key.upper()
            if key.startswith(b"%UTF8%"):
                utf8[key[6:]] = value.decode("utf-8")
            else:
                fields[key] = value.decode("cp1252", errors="replace")
        fields.update(utf8)
        yield fields
        offset += size


def components(data: bytes) -> GateResult:
    rows = iter(_records(data))
    if "Protel" not in next(rows, {}).get(b"HEADER", ""):
        raise ValueError("expected Altium schematic FileHeader")
    parts, labels = {}, {}
    for idx, row in enumerate(rows):
        if row.get(b"RECORD") == "1":
            parts[idx] = row
        elif row.get(b"RECORD") == "34":
            labels[int(row.get(b"OWNERINDEX", "-1"))] = row.get(b"TEXT", "").strip()
    gate = GateResult("ALTIUM-SCH", "placed schematic sections have unique annotated references")
    sections = defaultdict(set)
    libraries = {}
    for idx, part in parts.items():
        ref = labels.get(idx, "")
        lib = part.get(b"LIBREFERENCE", "")
        unit = part.get(b"CURRENTPARTID", "1")
        if not ref or ref.endswith("?"):
            gate.add(Finding("schematic", (ref or f"record {idx}", lib), "unannotated component"))
        elif unit in sections[ref] or (ref in libraries and libraries[ref] != lib):
            gate.add(Finding("schematic", (ref, lib), "reference reused by another component or section"))
        sections[ref].add(unit)
        libraries[ref] = lib
    gate.numbers.update(placed_sections=len(parts), annotated_references=sum(bool(r) and not r.endswith("?") for r in sections))
    return gate.close()


def sheet(path: Path) -> list[GateResult]:
    try:
        import olefile
    except ImportError as exc:
        raise ValueError("install makepcb[altium] to read binary .SchDoc sheets") from exc
    with olefile.OleFileIO(path) as doc:
        if not doc.exists("FileHeader") or doc.get_size("FileHeader") > MAX_XML_BYTES:
            raise ValueError("missing or oversized SchDoc FileHeader")
        data = doc.openstream("FileHeader").read()
    return [components(data), not_run("ALTIUM-ERC", "compiled project ERC",
                                      "headless component checks on one sheet")]
