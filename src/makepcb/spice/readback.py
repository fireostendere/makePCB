"""S6b: read a routed candidate board back and judge its real copper against an approved net-class proposal.

Per proposed net: is every load reached from the source through traces and vias (a layer change without a via
does not connect), how wide is the copper where which current flows, does a narrow run stay cool (short neck) or
not, can the via barrels carry it, and what is the voltage drop at each load from the extracted resistance.
The requirements (drop budgets) come from their own file, never from the proposal. Copper through a poured
plane, several sources on one net, unknown via plating or an unknown layer are not_evaluated, not passed.
This is geometry read from a file: it is not native DRC and not a measurement on hardware.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import math
from pathlib import Path

from ..board_gates import (COPPER_RESISTIVITY_OHM_M, MIL_PER_OZ, MM_PER_MIL, Layout, ipc2221_width_mm, neck_rise_c)
from ..geom import distance
from ..board_reader import Board, read_board

READBACK_SCHEMA = "makepcb.route-readback.v1"
RANK = {"FAIL": 2, "not_evaluated": 1, "PASS": 0}


def _key(p: tuple[float, float], layer: int) -> tuple[float, float, int]:
    return (round(p[0], 3), round(p[1], 3), layer)


def _graph(board: Board, net: str, thickness: dict[int, float], barrel_ohm: float | None):
    """node -> [(other, ohms, edge)] for one net's traces and vias, and pad id -> node."""
    edges: dict[object, list] = {}

    def join(a: object, b: object, ohms: float, info: dict) -> None:
        edges.setdefault(a, []).append((b, ohms, info))
        edges.setdefault(b, []).append((a, ohms, info))

    # shortcut: a trace that ends on the middle of another trace's segment is not joined (reported as not routed,
    # never as connected); split segments at such points when a real board needs it
    for s in board.segments:
        if s.net != net:
            continue
        length = s.arc_length if s.arc and s.arc_length else math.dist(s.a, s.b)
        t = thickness.get(s.layer)
        # an unknown layer still connects; its nets are then reported not_evaluated, never given a resistance
        ohms = 0.0 if t is None else COPPER_RESISTIVITY_OHM_M * length * 1e-3 / (s.width * 1e-3 * t)
        join(_key(s.a, s.layer), _key(s.b, s.layer),
             ohms, {"kind": "trace", "layer": s.layer, "width": s.width, "length": length})
    pads = {}
    for i, pad in enumerate(p for p in board.pads if p.net == net):
        hub = ("pad", i)
        x0, y0, x1, y1 = pad.shape.box
        for node in [n for n in edges if isinstance(n[0], float)]:
            if x0 - 1e-3 <= node[0] <= x1 + 1e-3 and y0 - 1e-3 <= node[1] <= y1 + 1e-3 \
                    and (pad.layers is None or node[2] in pad.layers):
                via = pad.via and pad.drilled
                join(hub, node, (barrel_ohm or 0.0) / 2 if via else 0.0,
                     {"kind": "via" if via else "pad", "hole": pad.hole, "at": pad.at})
        if not pad.via:
            pads[f"{pad.owner}.{pad.number}"] = hub
    return edges, pads


def _tree(edges: dict, root: object) -> tuple[dict, dict]:
    """Least-resistance distance and predecessor edge of every node reachable from root."""
    dist, back, heap, n = {root: 0.0}, {}, [(0.0, 0, root)], 0
    while heap:
        d, _n, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        for other, ohms, info in edges.get(node, []):
            if d + ohms < dist.get(other, math.inf):
                dist[other], back[other] = d + ohms, (node, ohms, info)
                n += 1
                heapq.heappush(heap, (d + ohms, n, other))
    return dist, back


def _sha(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _copper(board: Board, net: str) -> list:
    """Everything of one net that this check reads, in a canonical order: its hash is the net's geometry identity."""
    return [sorted((s.layer, s.width, *sorted((s.a, s.b)), s.arc, s.arc_length) for s in board.segments if s.net == net),
            sorted((p.owner, p.number, sorted(p.layers) if p.layers else None, p.shape.box, p.via, p.drilled, p.hole)
                   for p in board.pads if p.net == net),
            sorted((p.layer, p.poured, p.outline) for p in board.pours if p.net == net),
            sorted((i, n) for i, n in board.layer_names.items()), board.net_classes.get(net)]


def _near(layout: Layout, net: str, reach: float) -> list:
    """Copper of other nets within `reach` of this net's traces and vias: (gap, layer, mine, other, other's net).
    shortcut: poured copper is not in this index, so a pour of another net is not measured; add it with the planes."""
    found = []
    for layer in sorted(layout.layers):
        for a, b in layout.pairs(layer, reach):
            if (a.net == net) == (b.net == net) or None in (a.net, b.net) or not {"trace", "via", "shape"} & {a.kind, b.kind}:
                continue
            gap = distance(a.shape, b.shape)
            if gap < reach:
                mine, other = (a, b) if a.net == net else (b, a)
                found.append((round(gap, 6), layout.board.layer_name(layer), mine.label, other.label, other.net))
    return sorted(found)


def verify_route(proposal: dict, approved_id: str, board_path: Path, stack: dict,
                 requirements: dict | None = None, baseline: dict | None = None) -> dict:
    """`baseline`: an earlier report. A net whose proposal entry, copper, stack profile and requirement are all
    unchanged by content is not judged again: its entry is carried over and says so."""
    if proposal.get("proposal_id") != approved_id or proposal.get("status") != "proposed":
        raise ValueError("the proposal is not the approved one (id or status differs): nothing is verified")
    board = read_board(board_path)
    requirements = requirements or {}
    oz = {layer["name"]: layer for layer in stack["layers"]}
    thickness = {i: oz[name]["copper_oz_min"] * MIL_PER_OZ * MM_PER_MIL * 1e-3
                 for i, name in board.layer_names.items() if name in oz}
    via = stack.get("via")
    margin, rise = stack["current_margin"], stack["temperature_rise_c"]
    nets = {}
    old = (baseline or {}).get("nets", {}) if (baseline or {}).get("schema") == READBACK_SCHEMA else {}
    report_id = _sha([approved_id, hashlib.sha256(board_path.read_bytes()).hexdigest(), stack, requirements])[:16]

    def one(net: str, entry: dict) -> dict:
        counts = {"paths_required": 0, "paths_checked": 0, "vias_on_paths": 0, "vias_checked": 0}
        checks: list[dict] = []
        report = {"checks": checks, "paths": [], "network": None, "class_readback": board.net_classes.get(net),
                  "differences": [], "counts": counts}
        barrel = None

        def say(check: str, verdict: str, detail: str = "", checks=checks) -> None:
            checks.append({"check": check, "verdict": verdict, "detail": detail})

        froms, tos = entry["from"], list(entry["to"])
        if len(froms) == 1:
            root, leaves, side = froms[0], tos, "to"
        elif len(tos) == 1:
            root, leaves, side = tos[0], froms, "from"
        else:
            say("routed", "not_evaluated", "several sources and several loads: needs a validated network model")
            return report
        counts["paths_required"] += len(leaves)
        if via:
            barrel = COPPER_RESISTIVITY_OHM_M * via["board_thickness_mm"] * 1e-3 / (
                math.pi * 1e-6 * ((via["finished_drill_mm"] / 2 + via["plating_um_min"] * 1e-3) ** 2 - (via["finished_drill_mm"] / 2) ** 2))
        edges, pads = _graph(board, net, thickness, barrel)
        missing = [p for p in [root, *leaves] if p not in pads]
        if missing:
            say("routed", "FAIL", "no such pad on this net of the board: " + ", ".join(missing))
            return report
        dist, back = _tree(edges, pads[root])
        lost = [p for p in leaves if pads[p] not in dist]
        if lost:
            poured = any(p.net == net and p.poured for p in board.pours)
            say("routed", "not_evaluated" if poured else "FAIL",
                ("the path may run through a poured plane, which this check does not model: " if poured else
                 "no trace-and-via path from " + root + " to ") + ", ".join(lost))
            return report
        say("routed", "PASS", f"{len(leaves)} of {len(leaves)} paths from {root}")
        paths = {}
        for leaf in leaves:
            node, steps = pads[leaf], []
            while node in back:
                prev, ohms, info = back[node]
                steps.append((frozenset((node, prev)), ohms, info))
                node = prev
            paths[leaf] = steps
        worst: dict[frozenset, float] = {}
        drop = dict.fromkeys(leaves, 0.0)
        for per in entry["per_scenario"].values():  # currents that flow at the same time add on a shared edge
            flow: dict[frozenset, float] = {}
            for leaf in leaves:
                for edge, _ohms, _info in paths[leaf]:
                    flow[edge] = flow.get(edge, 0.0) + per[side].get(leaf, 0.0)
            for edge, amps in flow.items():
                worst[edge] = max(worst.get(edge, 0.0), amps)
            for leaf in leaves:
                drop[leaf] = max(drop[leaf], sum(flow[e] * ohms for e, ohms, _i in paths[leaf]))
        info_of = {edge: info for steps in paths.values() for edge, _o, info in steps}
        if any(i["kind"] == "trace" and i["layer"] not in thickness for i in info_of.values()):
            say("width", "not_evaluated", "a layer of this path is not in the stack profile")
            return report
        narrow = []
        for edge, info in info_of.items():
            if info["kind"] != "trace":
                continue
            layer = oz[board.layer_names[info["layer"]]]
            need = ipc2221_width_mm(worst[edge] * margin, layer["copper_oz_min"], rise, layer["outer"]) if worst[edge] > 0 else 0.0
            if info["width"] + 1e-9 < need:
                narrow.append((info, worst[edge], need, layer))
        if narrow:
            length = sum(i["length"] for i, *_r in narrow)
            info, amps, need, layer = min(narrow, key=lambda n: n[0]["width"])
            hot = neck_rise_c(max(a for _i, a, *_r in narrow) * margin, info["width"], length, layer["copper_oz_min"], 2)
            text = (f"{length:.2f} mm at {info['width']} mm on {board.layer_names[info['layer']]} carries {amps:.3f} A, "
                    f"which asks {need:.2f} mm; as a neck it runs {hot:.1f} C hotter")
            say("width", "PASS" if hot <= rise else "FAIL", ("short neck accepted: " if hot <= rise else "undersized: ") + text)
        else:
            say("width", "PASS", "every trace on the paths is at least as wide as its own current asks")
        barrels = [(e, i) for e, i in info_of.items() if i["kind"] == "via"]
        holes = {i["at"] for _e, i in barrels}
        counts["vias_on_paths"] += len(holes)
        if holes and not via:
            say("via", "not_evaluated", f"{len(holes)} via(s) on the paths; the stack profile has no plating and drill data")
        elif holes:
            area = math.pi * ((via["finished_drill_mm"] / 2 + via["plating_um_min"] * 1e-3) ** 2 - (via["finished_drill_mm"] / 2) ** 2)
            amps = max(worst[e] for e, _i in barrels)
            need = ipc2221_width_mm(amps * margin, 1.0, rise, False) * MIL_PER_OZ * MM_PER_MIL
            counts["vias_checked"] += len(holes)
            say("via", "PASS" if area >= need else "FAIL",
                f"barrel copper {area:.4f} mm2, {amps:.3f} A asks {need:.4f} mm2 (IPC-2221, inner)")
        else:
            say("via", "PASS", "no via on the paths")
        budget = (requirements.get(net) or {}).get("max_drop_v")
        most = max(drop.values())
        if budget is None:
            say("drop", "not_evaluated", f"{most * 1e3:.2f} mV at the worst load; no drop budget was given for this net")
        else:
            say("drop", "PASS" if most <= budget else "FAIL", f"{most * 1e3:.2f} mV at the worst load, budget {budget * 1e3:.2f} mV")
        counts["paths_checked"] += len(leaves)
        for leaf in leaves:
            traces = [i for _e, _o, i in paths[leaf] if i["kind"] == "trace"]
            report["paths"].append({"from": root, "to": leaf, "ohms": dist[pads[leaf]], "drop_v": drop[leaf],
                                    "length_mm": round(sum(i["length"] for i in traces), 4),
                                    "min_width_mm": min((i["width"] for i in traces), default=None),
                                    "layers": sorted({board.layer_names[i["layer"]] for i in traces}),
                                    "vias": len({i["at"] for _e, _o, i in paths[leaf] if i["kind"] == "via"})})
        names: dict[object, str] = {pads[root]: "root"}
        resistors = []
        for edge, info in info_of.items():
            a, b = tuple(edge)
            for n in (a, b):
                names.setdefault(n, f"k{len(names)}")
            ohms = next(o for steps in paths.values() for e, o, _i in steps if e == edge)
            resistors.append([names[a], names[b], ohms])
        report["network"] = {"root": root, "pads": {p: names[pads[p]] for p in [root, *leaves]}, "resistors": sorted(resistors)}
        if entry.get("clearance_mm") is not None:
            need = entry["clearance_mm"]
            close = [c for c in near[net] if c[0] < need - 1e-6]
            say("clearance", "FAIL" if close else "PASS",
                f"{close[0][2]} is {close[0][0]} mm from {close[0][3]} ({close[0][4]}) on {close[0][1]}, {need} mm asked; {len(close)} such place(s)"
                if close else f"no trace, via or pad of another net within {need} mm; pours are not measured")
        if report["class_readback"] is None:
            report["differences"].append("the board file holds no net class for this net")
        elif report["class_readback"][1] + 1e-9 < max(entry["widths_mm"].values()):
            report["differences"].append(f"class {report['class_readback'][0]} is {report['class_readback'][1]} mm, "
                                         f"the proposal asks up to {max(entry['widths_mm'].values())} mm")
        return report

    layout = Layout(board)
    near = {net: _near(layout, net, entry["clearance_mm"]) if entry.get("clearance_mm") is not None else []
            for net, entry in proposal["nets"].items()}  # a neighbour that comes close changes the net's fingerprint
    for net, entry in sorted(proposal["nets"].items()):
        fingerprint = _sha([{k: v for k, v in entry.items() if k != "fingerprint"}, _copper(board, net), stack,
                            requirements.get(net), near[net]])
        was = old.get(net) or {}
        if was.get("fingerprint") == fingerprint and was.get("first_report"):
            nets[net] = was | {"execution": "cached"}
        else:
            nets[net] = one(net, entry) | {"fingerprint": fingerprint, "execution": "executed", "first_report": report_id}
    counts = {k: sum(r["counts"][k] for r in nets.values()) for k in ("paths_required", "paths_checked", "vias_on_paths", "vias_checked")}
    counts |= {"nets_executed": sum(r["execution"] == "executed" for r in nets.values()),
               "nets_reused": sum(r["execution"] == "cached" for r in nets.values())}
    for report in nets.values():
        report["status"] = max((c["verdict"] for c in report["checks"]), key=RANK.__getitem__)
    return {"schema": READBACK_SCHEMA, "report_id": report_id, "proposal_id": approved_id, "board_sha256": hashlib.sha256(board_path.read_bytes()).hexdigest(),
            "stack_sha256": hashlib.sha256(json.dumps(stack, sort_keys=True).encode()).hexdigest(),
            "note": "geometry read from the board file; not native DRC, not a bench measurement",
            "counts": counts, "nets": nets,
            "status": max((r["status"] for r in nets.values()), key=RANK.__getitem__, default="not_evaluated")}
