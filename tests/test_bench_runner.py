"""Benchmark runner: immutable inputs, bounded trials, resumable append-only results, honest doctor."""

from __future__ import annotations

import copy
import json
import multiprocessing
from pathlib import Path

import pytest

from makepcb import bench_runner as bench
from easyeda_conv.board_reader import read_board
from makepcb.synthetic import Pcb

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "bench" / "manifest.schema.json"


def _board(tmp_path: Path) -> Path:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 12), {1: "SIG", 2: "B"}, silk=None)
    return pcb.write(tmp_path)


def _manifest(tmp_path: Path, **budgets) -> tuple[Path, dict]:
    board = _board(tmp_path)
    doc = {"schema": bench.SCHEMA, "split_version": "test-1", "seeds": [1, 2], "arms": ["A", "F"],
           "budgets": {"timeout_s": 120, "memory_mb": 2048, "attempts": 8, "workers": 2, **budgets},
           "boards": [{"id": "two-pads", "family_id": "synthetic-two-pads", "split": "test", "path": board.name,
                       "sha256": bench.file_sha256(board), "semantic_sha256": bench.semantic_sha256(read_board(board)),
                       "rules": None, "locks": ["A"]}]}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(doc))
    return path, doc


def _schema_validator(part: str | None = None):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_FILE.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    if part:
        schema = {**schema["$defs"][part], "$defs": schema["$defs"]}
    return jsonschema.Draft202012Validator(schema)


def test_manifest_validation_accepts_good_and_rejects_bad(tmp_path):
    _, good = _manifest(tmp_path)
    assert bench.validate(good) == []
    schema = _schema_validator()
    assert schema.is_valid(good)

    def broken(change) -> dict:
        doc = copy.deepcopy(good)
        change(doc)
        return doc

    second = dict(good["boards"][0], id="other", split="train")  # same family, other split
    bad = {
        "wrong schema": broken(lambda d: d.update(schema="makepcb.bench.manifest.v0")),
        "extra key": broken(lambda d: d.update(note="x")),
        "missing budget": broken(lambda d: d["budgets"].pop("workers")),
        "zero timeout": broken(lambda d: d["budgets"].update(timeout_s=0)),
        "bool attempts": broken(lambda d: d["budgets"].update(attempts=True)),
        "repeated seed": broken(lambda d: d.update(seeds=[1, 1])),
        "negative seed": broken(lambda d: d.update(seeds=[-1])),
        "unknown arm": broken(lambda d: d.update(arms=["A", "X"])),
        "short sha": broken(lambda d: d["boards"][0].update(sha256="abc")),
        "rules without sha": broken(lambda d: d["boards"][0].update(rules={"path": "r.json"})),
        "id with slash": broken(lambda d: d["boards"][0].update(id="a/b")),
        "no boards": broken(lambda d: d.update(boards=[])),
    }
    for name, doc in bad.items():
        assert bench.validate(doc), name
        assert not schema.is_valid(doc), name
    # Not expressible in JSON Schema: the hand validation is the stricter one.
    assert bench.validate(broken(lambda d: d["boards"].append(second)))  # family leaks across splits
    assert bench.validate(broken(lambda d: d["boards"].append(dict(d["boards"][0]))))  # repeated id
    assert bench.validate("not an object") and bench.validate({"boards": [[]]})


def test_semantic_hash_ignores_whitespace_but_not_copper(tmp_path):
    path = _board(tmp_path)
    before = bench.semantic_sha256(read_board(path))
    text = path.read_text(encoding="utf-8")
    spaced = tmp_path / "spaced.dipxml"
    spaced.write_text(text.replace("><", ">\n  <"), encoding="utf-8")
    assert bench.file_sha256(spaced) != bench.file_sha256(path)
    assert bench.semantic_sha256(read_board(spaced)) == before
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "SIG"}, silk=None)
    pcb.comp("R2", "Chip", (13, 13), {1: "SIG", 2: "B"}, silk=None)  # one part moved 1 mm
    (tmp_path / "moved").mkdir()
    assert bench.semantic_sha256(read_board(pcb.write(tmp_path / "moved"))) != before


def test_hash_mismatch_refuses_to_run(tmp_path):
    manifest, doc = _manifest(tmp_path)
    board = tmp_path / doc["boards"][0]["path"]
    board.write_bytes(board.read_bytes() + b"\n")
    results = tmp_path / "trials.jsonl"
    with pytest.raises(ValueError, match="bytes do not match"):
        bench.run(manifest, results, log=lambda _: None)
    assert not results.exists()
    # Same bytes recorded, but a semantic hash makePCB does not reproduce: refused too.
    doc["boards"][0].update(sha256=bench.file_sha256(board), semantic_sha256="0" * 64)
    manifest.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="semantic_sha256"):
        bench.run(manifest, results, log=lambda _: None)
    assert not results.exists()


def test_timeout_is_recorded_as_timeout(tmp_path):
    manifest, doc = _manifest(tmp_path, timeout_s=0.01)
    doc.update(arms=["A"], seeds=[7])
    manifest.write_text(json.dumps(doc))
    results = tmp_path / "trials.jsonl"
    [row] = bench.run(manifest, results, log=lambda _: None)
    assert row["status"] == "timeout" and row["reasons"] and row["wall_s"] is not None
    assert row["nets_left"] is None and row["edits"] is None and row["max_rss_mb"] is None  # unknown, not zero
    assert [json.loads(line)["status"] for line in results.read_text().splitlines()] == ["timeout"]


def test_resume_does_not_duplicate_rows(tmp_path):
    manifest, _ = _manifest(tmp_path)
    results = tmp_path / "trials.jsonl"
    first = bench.run(manifest, results, log=lambda _: None)
    by_arm = {(r["arm"], r["seed"]): r for r in first}
    assert len(first) == 4 and set(by_arm) == {("A", 1), ("A", 2), ("F", 1), ("F", 2)}
    for seed in (1, 2):
        a = by_arm["A", seed]
        assert (a["status"], a["nets_requested"], a["nets_left"], a["native_drc"]) == ("complete", 1, 0, None)
        edits = tmp_path / a["artifacts"]["edits"]["path"]
        assert bench.file_sha256(edits) == a["artifacts"]["edits"]["sha256"]
        assert by_arm["F", seed]["status"] == "not_run" and by_arm["F", seed]["reasons"]
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    trial = _schema_validator("trial")
    for row in rows:
        assert not list(trial.iter_errors(row)), row
    assert bench.run(manifest, results, log=lambda _: None) == []
    assert results.read_text().splitlines() == [json.dumps(r, separators=(",", ":")) for r in rows]
    # Another manifest must not mix into these results.
    manifest.write_text(manifest.read_text().replace('"test-1"', '"test-2"'))
    with pytest.raises(ValueError, match="another manifest"):
        bench.run(manifest, results, log=lambda _: None)


def test_router_seconds_is_optional_bounded_and_reaches_the_router(tmp_path, monkeypatch):
    manifest, doc = _manifest(tmp_path, router_seconds=60)
    schema = _schema_validator()
    assert bench.validate(doc) == [] and schema.is_valid(doc)
    for bad in (0, -1, True, None, "60", 120, 130):  # 120 and 130: no time left under the 120 s trial timeout
        assert bench.validate({**doc, "budgets": {**doc["budgets"], "router_seconds": bad}}), bad
    doc.update(arms=["A"], seeds=[1])
    manifest.write_text(json.dumps(doc))
    [row] = bench.run(manifest, tmp_path / "trials.jsonl", log=lambda _: None)  # the real child takes the limit
    assert row["status"] == "complete" and row["budgets"]["router_seconds"] == 60
    specs = []
    monkeypatch.setattr(bench, "_arm_a", lambda spec, seed, timeout: specs.append(spec) or {"status": "error",
                                                                                             "reasons": ["x"]})
    bench.run(manifest, tmp_path / "again.jsonl", log=lambda _: None)
    del doc["budgets"]["router_seconds"]
    manifest.write_text(json.dumps(doc))
    bench.run(manifest, tmp_path / "without.jsonl", log=lambda _: None)
    assert [s["router_seconds"] for s in specs] == [60, None]  # absent: the router has no deadline, as before


def test_board_with_nothing_to_route_is_not_complete(tmp_path):
    pcb = Pcb()
    pcb.comp("R1", "Chip", (4, 4), {1: "A", 2: "B"}, silk=None)  # every net on one pin: nothing in pieces
    board = pcb.write(tmp_path)
    doc = {"schema": bench.SCHEMA, "split_version": "test-1", "seeds": [1], "arms": ["A"],
           "budgets": {"timeout_s": 120, "memory_mb": 2048, "attempts": 8, "workers": 1},
           "boards": [{"id": "lone-pins", "family_id": "synthetic-lone-pins", "split": "test", "path": board.name,
                       "sha256": bench.file_sha256(board), "semantic_sha256": bench.semantic_sha256(read_board(board)),
                       "rules": None, "locks": []}]}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(doc))
    [row] = bench.run(manifest, tmp_path / "trials.jsonl", log=lambda _: None)
    assert (row["status"], row["reasons"], row["nets_requested"]) == ("unsupported", ["nothing to route"], 0)


def _writer(results: str, who: int) -> None:
    for i in range(100):
        # Both processes race to record the same 100 trials, in rows far above the pipe/page buffer sizes.
        bench.append_row(Path(results), {"manifest_sha256": "m", "board_id": "b", "arm": "A", "seed": i,
                                         "pad": str(who) * 20_000})


def test_concurrent_appends_do_not_interleave_or_duplicate(tmp_path):
    results = tmp_path / "trials.jsonl"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(results), who)) for who in (1, 2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
        assert p.exitcode == 0
    lines = results.read_bytes().split(b"\n")
    assert lines[-1] == b"" and len(lines) == 101  # without the lock, 150-170 rows: the check and the write race
    rows = [json.loads(line) for line in lines[:-1]]
    assert all(len(set(r["pad"])) == 1 for r in rows)  # every line is one writer's whole row
    assert sorted(r["seed"] for r in rows) == list(range(100))
    assert not bench.append_row(results, rows[0])  # already recorded: not appended again


def test_doctor_reports_every_tool_and_never_raises(monkeypatch):
    monkeypatch.setenv("PATH", "")  # nothing can be found: each tool must say so, not guess
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    report = bench.doctor()
    assert {"python", "numpy", "makepcb", "cpu", "kicad", "ngspice", "java", "freerouting", "diptrace_mcp",
            "torch", "gpu"} <= set(report)
    for name, info in report.items():
        assert isinstance(info["available"], bool), name
        if not info["available"]:
            assert info["version"] is None and info["reason"], name
    for name in ("makepcb", "kicad", "ngspice", "java", "freerouting", "diptrace_mcp"):
        assert not report[name]["available"], name
    assert report["python"]["available"] and report["cpu"]["cores"]
