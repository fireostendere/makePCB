"""Read one DipTrace XML export safely: bounded size, no DTD or entity declarations."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers import expat

MAX_XML_BYTES = 128 * 1024 * 1024


def _reject(*_args: object) -> None:
    raise ValueError("DTD and entity declarations are not allowed in a DipTrace export")


def load_root(path: Path, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    """The <Source> root of a DipTrace export; ValueError when the file is not one."""
    if path.stat().st_size > max_bytes:
        raise ValueError(f"{path} is larger than {max_bytes} bytes")
    data = path.read_bytes()
    # Expat finds the encoding itself (BOM, UTF-16 byte order, declaration) on both passes.
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _reject
    guard.EntityDeclHandler = _reject
    try:
        guard.Parse(data, True)
        root = ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as error:
        raise ValueError(f"{path}: invalid XML: {error}") from error
    kind = root.get("Type", "")
    if root.tag != "Source" or not kind.startswith("DipTrace-"):
        raise ValueError(f"{path}: expected a DipTrace <Source> export, got <{root.tag}> {kind!r}")
    return root
