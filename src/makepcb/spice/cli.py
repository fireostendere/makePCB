"""makepcb-spice: measure a frozen schematic's scenarios with the user's local BetterSPICE.

  makepcb-spice run design.dchxml --scenarios scenarios.json --models models.json --out evidence/
  makepcb-spice run ... --baseline evidence/ --out next/     reuse unchanged scenarios (ECO)
  makepcb-spice impact before.dchxml after.dchxml --scenarios ... --models ... --baseline evidence/ --out next/
  makepcb-spice draft-models design.dchxml --out models.draft.json        a manifest to review; refused until reviewed
  makepcb-spice propose-classes evidence/ --stack stack.json --out proposal.json     a proposal, nothing is changed
  makepcb-spice verify-route proposal.json routed.dipxml --approve <proposal_id> --stack stack.json --out readback.json
  makepcb-spice run ... --interconnect readback.json --out routed-evidence/      the same scenarios on the real copper

The design is a DipTrace schematic, an EasyEDA Pro project or a KiCad .kicad_sch (read by way of an installed KiCad).

Exit 0 only when every scenario is PASS; 1 otherwise (FAIL, NOT_RUN and ERROR are told apart in evidence.json);
2 on a usage error. Nothing is written outside --out; the schematic is only read. A release run has no --baseline.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from . import backend, runner
from .graph import read as read_graph, sha256 as design_sha256


_VALUE = re.compile(r"(\d+(?:\.\d+)?)([pnuµmRkKM]?)(\d*)(?:F|Ω|ohm)?\Z")
_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "R": 1.0, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6}


def plain_value(text: str, kind: str) -> float | None:
    """A resistance or capacitance written as one plain token (4k7, 100n, 0R); anything with more in it is None."""
    m = _VALUE.match(text.strip())
    if not m or (kind == "R" and m.group(2) in ("p", "n", "u", "µ", "m")) or (kind == "C" and m.group(2) in ("R", "k", "K", "M", "")):
        return None
    return float(f"{m.group(1)}.{m.group(3)}" if m.group(3) else m.group(1)) * _SCALE[m.group(2)]


def draft_models(design: Path) -> dict:
    """A manifest to REVIEW, never to run as is: every instance with its pins as the schematic has them, a builtin R
    or C only where the refdes and a plain value say so, everything else left without a model."""
    graph = read_graph(design)
    instances = {}
    for key, inst in sorted(graph.instances.items()):
        rows = [{"ordinal": i + 1, "cad_pin_number": p.number, "pad": p.pad, "net": p.net} for i, p in enumerate(inst.pins)]
        letter = key.rsplit("/", 1)[1][:1]
        value = plain_value(inst.value, letter) if letter in "RC" and len(rows) == 2 and key.rsplit("/", 1)[1][1:].isdigit() else None
        if value is None:
            instances[key] = {"model": None, "value": inst.value, "terminals": rows,
                              "note": "choose: a builtin model, a subckt file, builtin:port with stated loads, or fitted false"}
        else:
            instances[key] = {"model": f"builtin:{letter}", "params": {letter.lower(): value}, "terminals": rows,
                              "origin": f"drafted from the schematic value '{inst.value}': review it"}
    return {"schema": "makepcb.spice-models.v1", "reviewed_by": "", "schematic_sha256": graph.sha256,
            "problems": graph.problems, "instances": instances}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-spice", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "impact"):
        p = sub.add_parser(name)
        if name == "impact":
            p.add_argument("before", type=Path)
        p.add_argument("design", type=Path)
        p.add_argument("--scenarios", type=Path, required=True)
        p.add_argument("--models", type=Path, required=True)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--baseline", type=Path, required=name == "impact", help="folder of an earlier run")
        p.add_argument("--full", action="store_true", help="simulate everything, ignore the baseline")
        p.add_argument("--interconnect", type=Path, help="a verify-route report: its extracted copper resistance "
                       "replaces the ideal nets")
    p = sub.add_parser("draft-models", help="a model manifest to review, from the schematic; not usable until reviewed")
    p.add_argument("design", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("verify-route", help="judge a routed candidate against an approved proposal; changes nothing")
    p.add_argument("proposal", type=Path)
    p.add_argument("board", type=Path)
    p.add_argument("--approve", required=True, help="the proposal_id you approved; another id is refused")
    p.add_argument("--stack", type=Path, required=True)
    p.add_argument("--requirements", type=Path, help='{"<net>": {"max_drop_v": ..}}, frozen apart from the proposal')
    p.add_argument("--baseline", type=Path, help="an earlier report: nets unchanged by content are carried over")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("propose-classes", help="net-class proposal from evidence; changes nothing")
    p.add_argument("evidence", type=Path)
    p.add_argument("--stack", type=Path, help="reviewed makepcb.stack-profile.v1; without it no width is given")
    p.add_argument("--rules", type=Path, help="existing currents rules: a floor, never lowered")
    p.add_argument("--constraints", type=Path, help='{"<net>": {"width_max_mm": .., "why": ".."}}')
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "draft-models":
        if args.out.exists():
            parser.error(f"{args.out} exists")
        draft = draft_models(args.design)
        args.out.write_text(json.dumps(draft, indent=1), encoding="utf-8")
        open_ = sum(e["model"] is None for e in draft["instances"].values())
        print(json.dumps({"instances": len(draft["instances"]), "without_model": open_, "problems": draft["problems"],
                          "next": "review every row, fill the open models, then set reviewed_by"}))
        return 0
    if args.command == "verify-route":
        from . import readback
        if args.out.exists():
            parser.error(f"{args.out} exists")
        try:
            report = readback.verify_route(
                json.loads(args.proposal.read_text(encoding="utf-8")), args.approve, args.board,
                json.loads(args.stack.read_text(encoding="utf-8")),
                json.loads(args.requirements.read_text(encoding="utf-8")) if args.requirements else None,
                json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None)
        except (OSError, ValueError, KeyError) as e:
            parser.error(str(e))
        args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
        print(json.dumps({"status": report["status"], "counts": report["counts"],
                          "nets": {n: {c["check"]: c["verdict"] for c in r["checks"]} for n, r in report["nets"].items()}}))
        return 0 if report["status"] == "PASS" else 1
    if args.command == "propose-classes":
        from . import classes
        if args.out.exists():
            parser.error(f"{args.out} exists")
        try:
            proposal = classes.propose(args.evidence, args.stack, args.rules, args.constraints)
        except (OSError, ValueError, KeyError) as e:
            parser.error(str(e))
        args.out.write_text(json.dumps(proposal, indent=1), encoding="utf-8")
        print(json.dumps({"status": proposal["status"], "proposal_id": proposal["proposal_id"], "problems": proposal["problems"],
                          "nets": {n: [e["status"], e["widths_mm"]] for n, e in proposal["nets"].items()}}))
        return 0 if proposal["status"] == "proposed" else 1
    if args.out.exists() and any(args.out.iterdir()):
        parser.error(f"{args.out} is not empty")
    baseline = None if args.full else args.baseline
    note = ""
    if args.command == "impact" and baseline is not None:
        try:
            was = json.loads((baseline / "evidence.json").read_text(encoding="utf-8"))["inputs"]["schematic_sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            was = None
        if was != design_sha256(args.before):
            baseline, note = None, "baseline is not evidence of the `before` design: full run"
    try:
        wires = None
        if args.interconnect:
            wires = {n: r["network"] for n, r in json.loads(args.interconnect.read_text(encoding="utf-8"))["nets"].items()
                     if r.get("network")}
        evidence = runner.run(args.design, args.scenarios, args.models, args.out, baseline=baseline, exe=backend.find(),
                              interconnect=wires)
    except (OSError, ValueError, KeyError) as e:
        parser.error(str(e))
    print(json.dumps({"ok": evidence["ok"], "mode": evidence["mode"], "note": note, "counts": evidence["counts"],
                      "scenarios": {s["id"]: [s["verdict"], s["execution"]] for s in evidence["scenarios"]}}))
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
