from __future__ import annotations

from pathlib import Path

import pytest

from easyeda_conv.xml_load import load_root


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


@pytest.mark.parametrize("value", ["NaN", "Inf", "-Inf"])
def test_a_non_finite_drc_rule_stops_the_read(tmp_path: Path, value: str) -> None:
    from makepcb import run_gates
    from makepcb.synthetic import base_board

    path = base_board().write(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert 'TraceToTrace="' in text
    head, _, tail = text.partition('TraceToTrace="')
    path.write_text(head + f'TraceToTrace="{value}' + tail[tail.index('"'):], encoding="utf-8")
    with pytest.raises(ValueError, match="not a finite number"):
        run_gates(path)


def test_non_mm_exports_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "board.dipxml"
    path.write_text('<Source Type="DipTrace-PCB" Units="mil"><Board/></Source>')
    with pytest.raises(ValueError, match="expected mm"):
        load_root(path)
