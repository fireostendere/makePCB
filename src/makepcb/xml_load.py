"""Read one DipTrace XML export safely: bounded size, no DTD or entity declarations."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from xml.parsers import expat

MAX_XML_BYTES = 128 * 1024 * 1024


def _reject(*_args: object) -> None:
    raise ValueError("DTD and entity declarations are not allowed in a DipTrace export")


@dataclass(frozen=True)
class Export:
    root: ET.Element
    sha256: str


def read_bytes(path: Path, max_bytes: int = MAX_XML_BYTES) -> bytes:
    if path.stat().st_size > max_bytes:
        raise ValueError(f"{path} is larger than {max_bytes} bytes")
    with path.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{path} is larger than {max_bytes} bytes")
    return data


def parse_xml(data: bytes) -> ET.Element:
    # Expat finds the encoding itself (BOM, UTF-16 byte order, declaration) on both passes.
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _reject
    guard.EntityDeclHandler = _reject
    try:
        guard.Parse(data, True)
        root = ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as error:
        raise ValueError(f"invalid XML: {error}") from error
    return root


def load_export(path: Path, max_bytes: int = MAX_XML_BYTES) -> Export:
    data = read_bytes(path, max_bytes)
    root = parse_xml(data)
    return diptrace_export(path, data, root)


def diptrace_export(path: Path, data: bytes, root: ET.Element) -> Export:
    kind = root.get("Type", "")
    if root.tag != "Source" or not kind.startswith("DipTrace-"):
        raise ValueError(f"{path}: expected a DipTrace <Source> export, got <{root.tag}> {kind!r}")
    if root.get("Units", "mm").lower() != "mm":
        raise ValueError(f"{path}: unsupported Units={root.get('Units')!r}; expected mm")
    return Export(root, hashlib.sha256(data).hexdigest())


def load_root(path: Path, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    return load_export(path, max_bytes).root
