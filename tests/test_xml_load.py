from __future__ import annotations

from pathlib import Path

import pytest

from makepcb.xml_load import load_root


def test_reads_utf16_export(tmp_path: Path) -> None:
    path = tmp_path / "a.dchxml"
    path.write_bytes('<?xml version="1.0" encoding="UTF-16"?><Source Type="DipTrace-Schematic"/>'
                     .encode("utf-16"))
    assert load_root(path).get("Type") == "DipTrace-Schematic"


@pytest.mark.parametrize("text", [
    '<!DOCTYPE Source [<!ENTITY a "x">]><Source Type="DipTrace-PCB">&a;</Source>',
    '<Library Type="DipTrace-ComponentLibrary"/>',
    "<Source",
])
def test_rejects(tmp_path: Path, text: str) -> None:
    path = tmp_path / "a.dipxml"
    path.write_text(text)
    with pytest.raises(ValueError):
        load_root(path)


def test_rejects_oversize(tmp_path: Path) -> None:
    path = tmp_path / "a.dipxml"
    path.write_text('<Source Type="DipTrace-PCB"/>')
    with pytest.raises(ValueError):
        load_root(path, max_bytes=10)
