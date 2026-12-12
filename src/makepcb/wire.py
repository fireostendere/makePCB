"""One schematic iteration: turn existing, unambiguous pin assignments into drawing requests.

The net list AND the component pins must agree. Never create a net, move a part,
infer a connection from proximity, or remove an existing drawing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import tempfile
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from . import schematic_gates as gates
from .schematic_reader import Pin, read_schematic
from .xml_load import load_export, read_bytes

MAX_REQUESTS = 32
MAX_ISSUES = 12


def _issue(plan: dict, net: str, action: str) -> None:
    plan["left_count"] += 1
    if len(plan["left"]) < MAX_ISSUES:
        plan["left"].append({"net": net, "action": action})


def _endpoint(pin: Pin) -> dict:
    return {"type": "Pin", "refdes": pin.part.refdes, "pin": pin.index}


def _net_ref(name: str) -> str:
    return "name:" + name if name.startswith(("xml-id:", "name:")) else name


def plan_schematic(path: Path, nets: list[str] | None = None) -> dict:
    """Return seeds for plan_add_wire; only CAD can turn a seed into an operation."""
    export = load_export(path)
    if export.root.get("Type") != "DipTrace-Schematic":
        raise ValueError("expected a DipTrace schematic export")
    sch = read_schematic(path, export=export)
    sheets = len(export.root.findall("Schematic/SheetSettings/Sheets/Sheet"))
    raw = export.root.findall("Schematic/Components/Part")
    if len(raw) != len(sch.parts) or any(not part.id.isdecimal() for part in sch.parts.values()):
        raise ValueError("expected unique numeric part IDs")
    names = Counter(n.name for n in sch.nets)
    counts = Counter(n.id for n in sch.nets)
    requested = set(nets) if nets is not None else set(names)
    if missing := requested - names.keys():
        raise ValueError(f"unknown schematic nets: {sorted(missing)}")
    references = Counter(p.refdes.casefold() for p in sch.parts.values())
    listed = Counter(key for n in sch.nets for key in n.pins)
    # Count even placed pins without a resolved library symbol. One extra pin on
    # a "two-pin" net is enough to make that assignment ambiguous.
    placed = defaultdict(set)
    for part in raw:
        for i, pin in enumerate(part.findall("Pins/Pin")):
            placed[pin.get("NetId")].add((part.get("Id"), i))
    attached = {(str(e.obj), e.sub) for w in sch.wires() for e in w.ends if e.kind == "Pin"}
    plan = {"schema": "makepcb.wiring.v1", "source_sha256": sch.source_sha256,
            "acceptance": False, "requests": [], "left_count": 0, "left": []}
    elements = export.root.findall("Schematic/Nets/Net")
    for n, element in zip(sch.nets, elements, strict=True):
        if n.name not in requested:
            continue
        keys = set(n.pins)
        if not n.name.strip() or not n.id.isdecimal() or names[n.name] != 1 or counts[n.id] != 1:
            _issue(plan, n.name, "give this net a unique name and numeric ID")
            continue
        conflicts = (keys ^ placed[n.id]) | {k for k in keys if listed[k] != 1}
        if conflicts or any(not item.get("Pin") for item in element.findall("Pins/Item")):
            affected = [f"{sch.parts[p].refdes if p in sch.parts else 'part ' + p} pin index {i}"
                        for p, i in sorted(conflicts)[:3]]
            _issue(plan, n.name, "reconcile Pins/Item and NetId: " +
                   (", ".join(affected) or "missing pin index"))
            continue
        if n.wires:
            drawn = {(str(e.obj), e.sub) for w in n.wires for e in w.ends if e.kind == "Pin"}
            if drawn != keys:
                _issue(plan, n.name, "inspect the existing branches; no wires were replaced")
            continue
        if len(keys) != 2 or keys & attached:
            _issue(plan, n.name, "review branches or pin attachments; need exactly two unwired pins")
            continue
        pins = [sch.parts[p].pins[i] for p, i in n.pins if 0 <= i < len(sch.parts[p].pins)]
        if len(pins) != 2 or any(p.not_connected or p.net != n.name or p.part.port or p.part.hierarchy
                                or p.part.refdes == "?" or references[p.part.refdes.casefold()] != 1
                                for p in pins):
            _issue(plan, n.name, "check symbols, unique references, ports and no-connect flags")
            continue
        a, b = pins
        sheet = a.part.sheet
        if sheet != b.part.sheet or not sheet.isdecimal() or int(sheet) >= sheets:
            _issue(plan, n.name, "use explicit inter-sheet connections")
            continue
        if a.part is b.part or math.dist(a.tip, b.tip) < gates.MIN_WIRE_MM:
            _issue(plan, n.name, "review part placement and pin separation")
            continue
        if len(plan["requests"]) >= MAX_REQUESTS:
            _issue(plan, n.name, "outside this batch; select with --nets")
            continue
        plan["requests"].append({
            "net": _net_ref(n.name), "sheet": int(sheet),
            "start": _endpoint(a), "end": _endpoint(b),
            "points": [{"x": p.tip[0], "y": p.tip[1]} for p in pins],
        })
    return plan


async def _call(session, tool: str, **args) -> dict:
    response = await session.call_tool(tool, args)
    if response.isError:
        raise ValueError(f"{tool} failed: {response.content[0].text[:400]}")
    data = response.structuredContent or json.loads(response.content[0].text)
    if data.get("ok") is not True:
        raise ValueError(f"{tool} refused: {str(data.get('error'))[:500]}")
    return data


async def _draw(session, work: Path, plan: dict, commit: bool) -> str | None:
    """Ask once per request; one validated transaction, no retry on rejection."""
    sha = plan["source_sha256"]
    operations = plan["operations"] = []
    for seed in plan["requests"]:
        reply = await _call(session, "plan_add_wire", path=str(work), **seed)
        if reply["document"]["sha256"] != sha or reply.get("written", False) is not False:
            raise ValueError("schematic changed during planning")
        result = reply["result"]
        if result.get("accept_route") is not True:
            feedback = result["placement_feedback"]
            _issue(plan, seed["net"], f"{feedback['kind']}: {'; '.join(feedback['reasons'])}"[:400])
            continue
        selected = result["selected"]["operation"]
        # CAD may propose geometry, not different pins or a different operation.
        if (selected["kind"] != "add_wire" or selected["net"] != seed["net"]
                or selected["sheet"] != seed["sheet"] or selected.get("hidden_power")
                or any({k: v for k, v in selected[s].items() if v is not None} != seed[s]
                       for s in ("start", "end"))):
            raise ValueError("unexpected operation or endpoints from plan_add_wire")
        points = selected["points"]
        if (not 2 <= len(points) <= 10_000 or any(
                set(p) != {"x", "y"} or not all(map(math.isfinite, p.values())) for p in points)):
            raise ValueError("invalid wire points from plan_add_wire")
        operations.append({"kind": "add_wire", **seed, "points": points})
    if not operations or not commit:
        return None
    begin = await _call(session, "begin_transaction", path=str(work), expected_sha256=sha)
    txid = begin["transaction"]["txid"]
    await _call(session, "stage_operations", txid=txid, operations=operations)
    preview = await _call(session, "preview_transaction", txid=txid)
    transaction = preview["transaction"]
    if (preview.get("written") is not False or transaction["status"] != "validated"
            or transaction["source_sha256"] != sha or transaction["operation_count"] != len(operations)):
        raise ValueError("DipTrace did not validate the requested wires")
    result = await _call(session, "commit_transaction", txid=txid, expected_sha256=sha)
    if result.get("written") is not True or result["transaction"]["status"] != "committed":
        raise ValueError("DipTrace did not commit the candidate")
    return result["transaction"]["committed_sha256"]


def _verify(source: Path, work: Path, plan: dict, sha: str) -> None:
    before, after = load_export(source), load_export(work)
    if before.sha256 != plan["source_sha256"] or after.sha256 != sha:
        raise ValueError("source or candidate changed; SHA-256 mismatch")
    old, new = read_schematic(source, export=before), read_schematic(work, export=after)
    originals = before.root.findall("Schematic/Nets/Net")
    updated = after.root.findall("Schematic/Nets/Net")
    expected = {op["net"]: op for op in plan["operations"]}
    for n, original, changed in zip(new.nets, originals, updated, strict=True):
        op = expected.pop(_net_ref(n.name), None)
        if op is None:
            continue
        wire, = n.wires
        points = [(p["x"], p["y"]) for p in op["points"]]
        ends = [_endpoint(new.parts[str(e.obj)].pins[e.sub]) for e in wire.ends
                if e.kind == "Pin" and e.sub is not None and e.sub >= 0]
        wires = changed.find("Wires")
        if (ends != [op["start"], op["end"]] or wire.sheet != str(op["sheet"])
                or len(points) != len(wire.points) or len(points) < 2
                or not all(math.dist(p, q) <= gates.END_TOLERANCE_MM
                           for p, q in zip(wire.points, points))
                or wires is None or wires[0].get("HiddenPower") != "N"):
            raise ValueError(f"unexpected wire geometry or endpoints on {n.name}")
        wires.remove(wires[0])
        if original.find("Wires") is None and not len(wires) and not wires.attrib:
            changed.remove(wires)
    # Subtract only the requested drawings. Pin lists, values, placement, library,
    # existing routes and all other XML must still match the source.
    if expected or ET.tostring(before.root) != ET.tostring(after.root):
        raise ValueError("candidate differs outside the requested wires")

    def issues(design):
        scene = gates.Scene(design)
        return Counter((gate.id, f) for gate in (
            gates.wire_form(scene), gates.contact(scene), gates.crossing(scene)) for f in gate.findings)

    prior, current = issues(old), issues(new)
    if added := current - prior:
        gate, finding = next(iter(added))
        raise ValueError(f"candidate introduces {gate}: {finding.line()}")
    plan["wires"] = {"before": len(old.wires()), "after": len(new.wires())}


async def _run(source: Path, plan: dict, command: list[str], candidate: Path | None) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with tempfile.TemporaryDirectory(dir=candidate.parent if candidate else None) as tmp:
        work = Path(tmp).resolve() / "drawing.dchxml"
        data = read_bytes(source)
        if sha256(data).hexdigest() != plan["source_sha256"]:
            raise ValueError("source changed before planning")
        work.write_bytes(data)
        # Keep policy and resource limits, never the user's workspace, extra
        # allowed roots, external programs, or persistent transaction store.
        env = {"DIPTRACE_MCP_WORKSPACE": str(work.parent),
               "DIPTRACE_MCP_STATE_DIR": str(work.parent / "state")}
        for key in ("DIPTRACE_MCP_POLICY", "DIPTRACE_MCP_MAX_DOCUMENT_BYTES",
                    "DIPTRACE_MCP_MAX_SCAN_FILES", "DIPTRACE_MCP_MODEL_CACHE_MAX_BYTES"):
            if key in os.environ:
                env[key] = os.environ[key]
        executable = Path(command[0])
        params = StdioServerParameters(
            command=str(executable.absolute()) if executable.is_file() else command[0],
            args=command[1:], env=env, cwd=str(work.parent))
        async with asyncio.timeout(180), stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            sha = await _draw(session, work, plan, candidate is not None)
        if candidate is not None and plan["operations"]:
            if not sha or work.is_symlink():
                raise ValueError("expected a regular file and a committed SHA-256")
            _verify(source, work, plan, sha)
            os.link(work, candidate)
            plan["candidate_sha256"] = sha


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-wire", description=__doc__)
    parser.add_argument("schematic", type=Path, help="DipTrace schematic XML in mm")
    parser.add_argument("--nets", nargs="+", help="exact net names; default: discover")
    parser.add_argument("--out", type=Path, required=True, help="new JSON plan")
    parser.add_argument("--candidate", type=Path, help="new schematic XML, never the original")
    parser.add_argument("--diptrace-stdio", nargs=argparse.REMAINDER, help="DipTrace MCP command, last")
    args = parser.parse_args(argv)
    if args.diptrace_stdio == [] or (args.candidate and not args.diptrace_stdio):
        parser.error("provide --diptrace-stdio COMMAND to draw a candidate")
    try:
        if args.candidate and args.out.resolve() == args.candidate.resolve():
            raise ValueError("plan and candidate must be different paths")
        for output in (args.out, args.candidate):
            if output and (output.exists() or output.is_symlink()):
                raise ValueError(f"output already exists: {output}")
        plan = plan_schematic(args.schematic, args.nets)
        if args.diptrace_stdio and plan["requests"]:
            asyncio.run(_run(args.schematic, plan, args.diptrace_stdio, args.candidate))
        with args.out.open("x", encoding="utf-8") as f:
            json.dump(plan, f, indent=2, allow_nan=False)
    except ImportError:
        parser.exit(2, "Install makepcb[mcp] to run DipTrace MCP\n")
    except Exception as exc:
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Drawing requests: {len(plan['requests'])}; need review: {plan['left_count']} -> {args.out}")
    for issue in plan["left"][:3]:
        print(f"  {issue['net']}: {issue['action']}")
    if "candidate_sha256" in plan:
        print(f"Wires added: {len(plan['operations'])} -> {args.candidate} (not sign-off)")
    elif args.candidate:
        print("No candidate written")
    return 0
