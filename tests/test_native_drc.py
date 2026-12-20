import json
import shutil
import subprocess

import pytest

from makepcb import native_drc


def _docker_image() -> str | None:
    if shutil.which("kicad-cli"):
        return None
    if not shutil.which("docker"):
        return "neither kicad-cli nor docker installed"
    probe = subprocess.run(["docker", "image", "inspect", native_drc.IMAGE], capture_output=True)
    return None if probe.returncode == 0 else f"docker image {native_drc.IMAGE} not present"


native = pytest.mark.skipif(bool(reason := _docker_image()), reason=reason or "")


def _pads(ref: str, net: int, name: str, a: str, b: str, u: int) -> str:
    return (f'(footprint "t:P" (layer "F.Cu") (uuid "00000000-0000-0000-0000-0000000000f{u}") (at 0 0)'
            f' (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab")'
            f' (uuid "00000000-0000-0000-0000-0000000000a{u}") (effects (font (size 1 1) (thickness 0.15))))'
            f' (pad "1" smd rect (at {a}) (size 1 1) (layers "F.Cu") (net {net} "{name}")'
            f' (uuid "00000000-0000-0000-0000-0000000000b{u}"))'
            f' (pad "2" smd rect (at {b}) (size 1 1) (layers "F.Cu") (net {net} "{name}")'
            f' (uuid "00000000-0000-0000-0000-0000000000c{u}")))')


def _segment(net: int, a: str, b: str, width: float, u: int) -> str:
    return (f'(segment (start {a}) (end {b}) (width {width}) (layer "F.Cu") (net {net})'
            f' (uuid "00000000-0000-0000-0000-00000000000{u}"))')


def _board(*items: str) -> str:
    # Each track ends on pads of its own net, so KiCad cannot re-assign nets of a floating cluster.
    return "\n".join(['(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "9.0")',
                      '(general (thickness 1.6)) (paper "A4")',
                      '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (35 "F.Fab" user))',
                      '(setup (pad_to_mask_clearance 0)) (net 0 "") (net 1 "A") (net 2 "B")',
                      '(gr_rect (start 0 0) (end 30 30) (stroke (width 0.1) (type solid)) (fill no)'
                      ' (layer "Edge.Cuts") (uuid "00000000-0000-0000-0000-0000000000e0"))',
                      *items, ")"])


def _deck(path, width: float):
    path.write_text(json.dumps({"board": {"design_settings": {"rules": {"min_track_width": width}}},
                                "meta": {"filename": path.name, "version": 3}}))
    return path


@pytest.fixture
def author(tmp_path):
    (tmp_path / "author").mkdir()
    (tmp_path / "work").mkdir()
    return _deck(tmp_path / "author" / "design.kicad_pro", 0.35)


THIN = _board(_pads("J1", 1, "A", "5 10", "25 10", 1), _segment(1, "5 10", "25 10", 0.2, 1))


def test_candidate_carrying_a_weakened_deck_is_refused(tmp_path, author):
    candidate = tmp_path / "work" / "cand.kicad_pcb"
    candidate.write_text(THIN)
    _deck(candidate.with_suffix(".kicad_pro"), 0.127)
    with pytest.raises(ValueError, match="refused"):
        native_drc.run(candidate, author)
    (tmp_path / "work" / "cand.kicad_dru").write_text("(version 1)")
    candidate.with_suffix(".kicad_pro").write_bytes(author.read_bytes())
    with pytest.raises(ValueError, match="kicad_dru"):
        native_drc.run(candidate, author)


def test_no_kicad_cli_is_not_run_never_pass(tmp_path, author, monkeypatch):
    candidate = tmp_path / "work" / "cand.kicad_pcb"
    candidate.write_text(THIN)
    monkeypatch.setattr(native_drc.shutil, "which", lambda name: None)
    result = native_drc.run(candidate, author)
    assert result.status == "NOT_RUN" and "kicad-cli" in result.note
    assert result.numbers["rules_sha256"][".kicad_pro"] == native_drc._sha(author)


@native
def test_thin_trace_fails_under_author_deck_and_passes_only_under_the_weakened_one(tmp_path, author):
    candidate = tmp_path / "work" / "cand.kicad_pcb"
    candidate.write_text(THIN)
    result = native_drc.run(candidate, author)
    assert result.status == "FAIL" and result.numbers["violations"] == {"track_width": 1}
    assert result.numbers["kicad_version"]
    weak = _deck(tmp_path / "weak.kicad_pro", 0.127)
    assert native_drc.run(candidate, weak).status == "PASS"  # what the refused deck would have reported
    candidate.with_suffix(".kicad_pro").write_bytes(weak.read_bytes())
    with pytest.raises(ValueError, match="refused"):
        native_drc.run(candidate, author)


@native
def test_author_custom_rules_beside_the_project_are_applied(tmp_path, author):
    _deck(author, 0.1)
    author.with_suffix(".kicad_dru").write_text('(version 1)\n(rule w (constraint track_width (min 0.35mm)))\n')
    candidate = tmp_path / "work" / "cand.kicad_pcb"
    candidate.write_text(THIN)
    result = native_drc.run(candidate, author)
    assert result.status == "FAIL" and result.numbers["violations"] == {"track_width": 1}
    assert set(result.numbers["rules_sha256"]) == {".kicad_pro", ".kicad_dru"}


@native
def test_same_layer_crossing_of_two_nets_fails(tmp_path, author):
    candidate = tmp_path / "work" / "cross.kicad_pcb"
    candidate.write_text(_board(_pads("J1", 1, "A", "5 10", "25 10", 1), _pads("J2", 2, "B", "15 5", "15 25", 2),
                                _segment(1, "5 10", "25 10", 0.4, 1), _segment(2, "15 5", "15 25", 0.4, 2)))
    result = native_drc.run(candidate, author)
    assert result.status == "FAIL" and result.numbers["violations"].get("tracks_crossing") == 1
    assert result.numbers["unconnected"] == {}
