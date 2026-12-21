"""makepcb-spice: measure a frozen schematic's scenarios with the user's local BetterSPICE.

  makepcb-spice run design.dchxml --scenarios scenarios.json --models models.json --out evidence/
  makepcb-spice run ... --baseline evidence/ --out next/     reuse unchanged scenarios (ECO)
  makepcb-spice impact before.dchxml after.dchxml --scenarios ... --models ... --baseline evidence/ --out next/
  makepcb-spice propose-classes evidence/ --stack stack.json --out proposal.json     a proposal, nothing is changed

Exit 0 only when every scenario is PASS; 1 otherwise (FAIL, NOT_RUN and ERROR are told apart in evidence.json);
2 on a usage error. Nothing is written outside --out; the schematic is only read. A release run has no --baseline.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import backend, evaluate, runner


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
    p = sub.add_parser("propose-classes", help="net-class proposal from evidence; changes nothing")
    p.add_argument("evidence", type=Path)
    p.add_argument("--stack", type=Path, help="reviewed makepcb.stack-profile.v1; without it no width is given")
    p.add_argument("--rules", type=Path, help="existing currents rules: a floor, never lowered")
    p.add_argument("--constraints", type=Path, help='{"<net>": {"width_max_mm": .., "why": ".."}}')
    p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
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
        if was != evaluate.sha256(args.before):
            baseline, note = None, "baseline is not evidence of the `before` design: full run"
    try:
        evidence = runner.run(args.design, args.scenarios, args.models, args.out, baseline=baseline, exe=backend.find())
    except (OSError, ValueError, KeyError) as e:
        parser.error(str(e))
    print(json.dumps({"ok": evidence["ok"], "mode": evidence["mode"], "note": note, "counts": evidence["counts"],
                      "scenarios": {s["id"]: [s["verdict"], s["execution"]] for s in evidence["scenarios"]}}))
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
