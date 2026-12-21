"""S2 and S3: the makepcb-spice entry point, the evidence file, and reuse of unchanged scenarios (ECO) against a
forced full run. The runs that need the real bspice skip without it and fail in the required lane."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys

import pytest

import spice_design as d
from makepcb.spice import backend, cli, evaluate


def write(folder, *, parts=None, models=None, scenarios=None):
    folder.mkdir(parents=True, exist_ok=True)
    design = d.schematic(parts or d.PARTS + d.PARTS_B).write(folder)
    (folder / "scenarios.json").write_text(json.dumps({"schema": evaluate.SCHEMA, "scenarios": scenarios or [d.SCENARIO, d.SCENARIO_B]}))
    (folder / "models.json").write_text(json.dumps(models or d.models_ab()))
    return [str(design), "--scenarios", str(folder / "scenarios.json"), "--models", str(folder / "models.json")]


def run(args, out, *more):
    code = cli.main(["run", *args, "--out", str(out), *more])
    return code, json.loads((out / "evidence.json").read_text())


def real():
    if backend.find() is None:
        if os.environ.get("MAKEPCB_SPICE_REQUIRED") == "1":
            pytest.fail("required lane: no bspice")
        pytest.skip("optional lane: no local bspice")


def results(evidence):
    return {(s["id"], r["check"]): (r["verdict"], r["reason"], r.get("measured")) for s in evidence["scenarios"] for r in s["rows"]}


def test_without_a_backend_the_run_is_not_run_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backend, "find", lambda: None)
    args = write(tmp_path / "in")
    before = {p.name: evaluate.sha256(p) for p in (tmp_path / "in").iterdir()}
    code, evidence = run(args, tmp_path / "out")
    assert code == 1 and not evidence["ok"] and evidence["schema"] == "makepcb.spice-evidence.v1"
    assert evidence["counts"] == {"scenarios": 2, "executed": 0, "cached": 0, "required_checks": 8,
                                  "FAIL": 0, "ERROR": 0, "NOT_RUN": 8, "PASS": 0}
    assert {r["reason"] for s in evidence["scenarios"] for r in s["rows"]} == {"missing_bspice"}
    assert before == {p.name: evaluate.sha256(p) for p in (tmp_path / "in").iterdir()}
    for bad in (tmp_path / "in", tmp_path / "out"):  # an output that would hold an input, and one that is not empty
        with pytest.raises(SystemExit) as e:
            cli.main(["run", *args, "--out", str(bad)])
        assert e.value.code == 2


def test_the_default_commands_do_not_load_the_adapter():
    code = "import sys, makepcb.run, makepcb.handoff, makepcb.impact; print(any(m.startswith('makepcb.spice') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"


def test_real_full_run_through_the_installed_entry_point(tmp_path):
    real()
    args = write(tmp_path / "in")
    done = subprocess.run([sys.executable, "-m", "makepcb.spice.cli", "run", *args, "--out", str(tmp_path / "out")],
                          capture_output=True, text=True)
    evidence = json.loads((tmp_path / "out" / "evidence.json").read_text())
    assert done.returncode == 0 and json.loads(done.stdout)["ok"], done.stdout + done.stderr
    assert evidence["mode"] == "full" and evidence["inputs"]["unchanged_by_run"]
    assert evidence["counts"] == {"scenarios": 2, "executed": 2, "cached": 0, "required_checks": 8,
                                  "FAIL": 0, "ERROR": 0, "NOT_RUN": 0, "PASS": 8}
    assert evidence["backend"]["bspice_version"].startswith("bspice ") and evidence["backend"]["bspice_sha256"]
    for s in evidence["scenarios"]:
        assert s["first_run"]["run_id"] == evidence["run_id"] and "node-map.json" in s["artifacts"] and "circuit.cir" in s["artifacts"]
    again = run(args, tmp_path / "again")[1]  # the same inputs, the same answer, whatever ran before
    assert results(again) == results(evidence)
    swapped = write(tmp_path / "swapped", scenarios=[d.SCENARIO_B, d.SCENARIO])
    assert results(run(swapped, tmp_path / "out_swapped")[1]) == results(evidence)


def mutation(name):
    """(parts, models, scenarios, the scenarios that must be simulated again) for one change to the base design."""
    parts, models, a, b = d.PARTS + d.PARTS_B, d.models_ab(), copy.deepcopy(d.SCENARIO), copy.deepcopy(d.SCENARIO_B)
    order = [a, b]
    if name == "other_sheet_value":  # the 10k on sheet Aux becomes 20k in the drawing and in the reviewed manifest
        parts = [("R1", 1, "20k", p[3]) if p[:2] == ("R1", 1) else p for p in parts]
        models["instances"]["/Aux/R1"]["params"]["r"] = 20000
        rerun = {a["id"]}
    elif name == "model_parameter":
        models["instances"]["/Main/D1"]["params"]["n"] = 1.05
        rerun = {a["id"]}
    elif name == "load":
        a["loads"][0]["ohms"] = 1000.0
        rerun = {a["id"]}
    elif name == "case_order":
        order, rerun = [b, a], set()
    elif name == "threshold":  # judged again on the stored raw result, not simulated
        a["required"][0] |= {"min": 4.40, "max": 4.50}
        rerun = set()
    elif name == "unrelated_block":
        parts = [("R6", 1, "2k", p[3]) if p[0] == "R6" else p for p in parts]
        models["instances"]["/Aux/R6"]["params"]["r"] = 2000
        rerun = {b["id"]}
    elif name == "value_text_only":  # the drawing's value changed, the manifest did not: still a dependency
        parts = [("R3", 0, "1k0", p[3]) if p[0] == "R3" else p for p in parts]
        rerun = {a["id"]}
    elif name == "pin_remap":  # R2 turned round in the drawing and in the manifest
        parts = [("R2", 0, p[2], ("AUX-", "AUX+")) if p[0] == "R2" else p for p in parts]
        rows = models["instances"]["/Main/R2"]["terminals"]
        rows[0]["net"], rows[1]["net"] = "AUX-", "AUX+"
        rerun = {a["id"]}
    return parts, models, order, rerun


@pytest.mark.parametrize("name", ["other_sheet_value", "model_parameter", "load", "case_order", "threshold",
                                  "unrelated_block", "value_text_only", "pin_remap"])
def test_real_eco_equals_forced_full_on_every_mutation(tmp_path, name):
    real()
    base = tmp_path / "base"
    assert run(write(tmp_path / "in0"), base)[0] == 0
    parts, models, scenarios, rerun = mutation(name)
    args = write(tmp_path / "in1", parts=parts, models=models, scenarios=scenarios)
    eco = run(args, tmp_path / "eco", "--baseline", str(base))[1]
    full = run(args, tmp_path / "full", "--baseline", str(base), "--full")[1]
    assert eco["mode"] == "eco" and full["mode"] == "full" and full["counts"]["cached"] == 0
    assert {s["id"] for s in eco["scenarios"] if s["execution"] == "executed"} == rerun  # no affected scenario missed
    assert results(eco).keys() == results(full).keys() and len(results(eco)) == 8
    for key, (verdict, reason, measured) in results(full).items():
        got = results(eco)[key]
        assert got[:2] == (verdict, reason), (key, got, verdict, reason)
        assert (measured is None) == (got[2] is None) and (measured is None or got[2] == pytest.approx(measured, abs=1e-9))
    for s in eco["scenarios"]:
        if s["execution"] == "cached":  # a reused result says where it was first measured and is labelled as such
            assert s["first_run"]["run_id"] != eco["run_id"] and {r["execution"] for r in s["rows"]} == {"cached"}
    if name == "threshold":
        assert {s["id"]: s["verdict"] for s in eco["scenarios"]} == {d.SCENARIO["id"]: "FAIL", d.SCENARIO_B["id"]: "PASS"}
    if name == "unrelated_block":
        assert {s["id"]: s["verdict"] for s in eco["scenarios"]} == {d.SCENARIO["id"]: "PASS", d.SCENARIO_B["id"]: "FAIL"}


def test_real_baseline_that_cannot_be_proven_is_not_reused(tmp_path):
    real()
    args = write(tmp_path / "in")
    base = tmp_path / "base"
    assert run(args, base)[0] == 0
    assert run(args, tmp_path / "eco", "--baseline", str(base))[1]["counts"]["cached"] == 2
    assert run(args, tmp_path / "none", "--baseline", str(tmp_path / "absent"))[1]["counts"]["executed"] == 2
    stored = base / d.SCENARIO["id"] / f"{d.SCENARIO['id']}.stdout.txt"
    stored.write_text(stored.read_text().replace("4.3", "4.4"))  # a raw result edited after the run
    edited = run(args, tmp_path / "edited", "--baseline", str(base))[1]
    assert {s["id"]: s["execution"] for s in edited["scenarios"]} == {d.SCENARIO["id"]: "executed", d.SCENARIO_B["id"]: "cached"}
    doc = json.loads((base / "evidence.json").read_text())
    doc["backend"]["bspice_sha256"] = "0" * 64  # says nothing: the fingerprint holds the tool identity itself
    for s in doc["scenarios"]:
        s["physics_fingerprint"] = "0" * 64  # as if another tool or adapter version had made it
    (base / "evidence.json").write_text(json.dumps(doc))
    assert run(args, tmp_path / "tool", "--baseline", str(base))[1]["counts"]["executed"] == 2
    # impact: a baseline that is not evidence of the `before` file means a full run
    other = d.schematic(d.PARTS + d.PARTS_B, order=list(reversed(range(11)))).write(tmp_path, "other.dchxml")
    assert cli.main(["impact", str(other), *args, "--baseline", str(tmp_path / "eco"), "--out", str(tmp_path / "imp")]) == 0
    assert json.loads((tmp_path / "imp" / "evidence.json").read_text())["mode"] == "full"


def test_real_mcp_tools_give_the_evidence_the_cli_gives(tmp_path):
    real()
    mcp = pytest.importorskip("mcp")
    import asyncio

    from mcp.client.stdio import stdio_client
    args = write(tmp_path / "in")
    by_cli = run(args, tmp_path / "cli")[1]

    async def call():
        params = mcp.StdioServerParameters(command=sys.executable, args=["-c", "from makepcb.mcp_server import main; main()"],
                                           env=dict(os.environ))
        async with stdio_client(params) as streams, mcp.ClientSession(*streams) as client:
            await client.initialize()
            listed = await client.call_tool("spice_scenarios", {"scenarios": args[2]})
            ran = await client.call_tool("spice_run", {"design": args[0], "scenarios": args[2], "models": args[4],
                                                       "out": str(tmp_path / "mcp")})
            again = await client.call_tool("spice_run", {"design": args[0], "scenarios": args[2], "models": args[4],
                                                         "out": str(tmp_path / "mcp")})
            kept = await client.call_tool("spice_evidence", {"out": str(tmp_path / "mcp")})
            return listed, ran, again, kept

    listed, ran, again, kept = asyncio.run(call())
    assert not ran.isError and again.isError  # a second run may not write over the first
    by_mcp = json.loads(ran.content[0].text)
    assert results(by_mcp) == results(by_cli) and by_mcp["counts"] == by_cli["counts"] and by_mcp["ok"]
    assert [s["physics_fingerprint"] for s in by_mcp["scenarios"]] == [s["physics_fingerprint"] for s in by_cli["scenarios"]]
    assert json.loads(kept.content[0].text)["run_id"] == by_mcp["run_id"]
    assert [json.loads(c.text)["id"] for c in listed.content] == [d.SCENARIO["id"], d.SCENARIO_B["id"]]
