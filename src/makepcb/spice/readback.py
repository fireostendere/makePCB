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

from ..board_gates import (COPPER_CONDUCTIVITY_W_MK, COPPER_RESISTIVITY_OHM_M, MIL_PER_OZ, MM_PER_MIL, Layout,
                           ipc2221_width_mm)
from easyeda_conv.geom import Shape, distance
from easyeda_conv.board_reader import Board, read_board

READBACK_SCHEMA = "makepcb.route-readback.v1"
RANK = {"FAIL": 2, "not_evaluated": 1, "PASS": 0}


def _key(p: tuple[float, float], layer: int) -> tuple[float, float, int]:
    return (round(p[0], 3), round(p[1], 3), layer)


def _runs(narrow, joints) -> list[list[frozenset]]:
    """The narrow edges in groups that touch, directly or through a joint (pad, via)."""
    top: dict[object, object] = {}

    def find(a: object) -> object:
        while top.setdefault(a, a) != a:
            a = top[a]
        return a

    for edge in (*narrow, *joints):
        ends = [find(n) for n in edge]
        top[ends[0]] = ends[-1]
    out: dict[object, list[frozenset]] = {}
    for edge in narrow:
        out.setdefault(find(next(iter(edge))), []).append(edge)
    return list(out.values())


def _run_rise_c(volts: float) -> float:
    """How much hotter a run gets than the wide copper at its two ends: for a conductor heated by its own current and
    cooled at its ends this depends on its voltage drop alone, whatever its widths (Kohlrausch); neck_rise_c is the
    same for one width."""
    return volts ** 2 / (8.0 * COPPER_CONDUCTIVITY_W_MK * COPPER_RESISTIVITY_OHM_M)


def _graph(board: Board, net: str, thickness: dict[int, float], barrel_ohm: float | None, cell: float = 0.5):
    """node -> [(other, ohms, edge)] for one net's traces, vias and poured copper, and pad id -> node.

    Poured copper the file holds becomes a mesh of `cell` mm squares, one sheet square of resistance per step. The
    least-resistance path through it is a strip one cell wide, so its resistance is an upper bound of the plane's:
    the current really spreads. A pad joins through one spoke, a via directly."""
    edges: dict[object, list] = {}

    def join(a: object, b: object, ohms: float, info: dict) -> None:
        edges.setdefault(a, []).append((b, ohms, info))
        edges.setdefault(b, []).append((a, ohms, info))

    mine = [s for s in board.segments if s.net == net]
    ends = {(s.layer, e, s.width) for s in mine for e in (s.a, s.b)}
    own = [p for p in board.pads if p.net == net]
    taps: dict[int, list] = {}  # pad -> points of traces whose copper lies on it without ending in it
    for s in mine:
        length = s.arc_length if s.arc and s.arc_length else math.dist(s.a, s.b)
        t = thickness.get(s.layer)
        # a trace that ends on the middle of this one is a junction: the segment is cut there (straight ones only)
        cuts = [0.0, 1.0]
        if not s.arc and length > 1e-6:
            for layer, e, wide in ends:
                at = ((e[0] - s.a[0]) * (s.b[0] - s.a[0]) + (e[1] - s.a[1]) * (s.b[1] - s.a[1])) / length ** 2
                foot = (s.a[0] + at * (s.b[0] - s.a[0]), s.a[1] + at * (s.b[1] - s.a[1]))
                # its round end reaches this trace's copper: the two half widths, as DipTrace joins them
                if layer == s.layer and 1e-6 < at < 1 - 1e-6 and math.dist(e, foot) <= (s.width + wide) / 2 + 1e-6:
                    cuts.append(at)
                    if math.dist(e, foot) > 1e-6:  # off the centre line
                        join(_key(e, s.layer), _key(foot, s.layer), 0.0, {"kind": "pad", "hole": None, "at": foot})
            for o in mine:  # two traces of the net that cross mid-run share that point
                if o is s or o.layer != s.layer or o.arc:
                    continue
                dx, dy, ex, ey = s.b[0] - s.a[0], s.b[1] - s.a[1], o.b[0] - o.a[0], o.b[1] - o.a[1]
                den = dx * ey - dy * ex
                if abs(den) < 1e-12:
                    continue
                at = ((o.a[0] - s.a[0]) * ey - (o.a[1] - s.a[1]) * ex) / den
                other = ((o.a[0] - s.a[0]) * dy - (o.a[1] - s.a[1]) * dx) / den
                if 1e-6 < at < 1 - 1e-6 and 1e-6 < other < 1 - 1e-6:
                    cuts.append(at)
            for i, pad in enumerate(own):
                x0, y0, x1, y1 = pad.shape.box
                if not pad.on(s.layer) or min(s.a[0], s.b[0]) - s.width > x1 or max(s.a[0], s.b[0]) + s.width < x0 \
                        or min(s.a[1], s.b[1]) - s.width > y1 or max(s.a[1], s.b[1]) + s.width < y0 \
                        or distance(pad.shape, s.shape) > 1e-3:
                    continue
                at = ((pad.at[0] - s.a[0]) * (s.b[0] - s.a[0]) + (pad.at[1] - s.a[1]) * (s.b[1] - s.a[1])) / length ** 2
                at = min(max(at, 0.0), 1.0)  # the trace passes over the pad: it is tapped where it is nearest the pad's centre
                cuts.append(at)
                taps.setdefault(i, []).append(_key(s.a if at == 0.0 else s.b if at == 1.0 else
                                                   (s.a[0] + at * (s.b[0] - s.a[0]), s.a[1] + at * (s.b[1] - s.a[1])), s.layer))
        cuts.sort()
        for a, b in zip(cuts, cuts[1:]):
            if b - a < 1e-9:
                continue
            part = length * (b - a)
            # an unknown layer still connects; its nets are then reported not_evaluated, never given a resistance
            ohms = 0.0 if t is None else COPPER_RESISTIVITY_OHM_M * part * 1e-3 / (s.width * 1e-3 * t)
            point = lambda f: s.a if f == 0.0 else s.b if f == 1.0 else (s.a[0] + f * (s.b[0] - s.a[0]), s.a[1] + f * (s.b[1] - s.a[1]))
            join(_key(point(a), s.layer), _key(point(b), s.layer),
                 ohms, {"kind": "trace", "layer": s.layer, "width": s.width, "length": part})
    pads = {}
    for i, pad in enumerate(p for p in board.pads if p.net == net):
        hub = ("pad", i)
        x0, y0, x1, y1 = pad.shape.box
        for node in [n for n in edges if isinstance(n[0], float)]:
            if node in taps.get(i, ()) or x0 - 1e-3 <= node[0] <= x1 + 1e-3 and y0 - 1e-3 <= node[1] <= y1 + 1e-3 \
                    and (pad.layers is None or node[2] in pad.layers):
                via = pad.via and pad.drilled
                join(hub, node, (barrel_ohm or 0.0) / 2 if via else 0.0,
                     {"kind": "via" if via else "pad", "hole": pad.hole, "at": pad.at})
        if not pad.via:
            pads[f"{pad.owner}.{pad.number}"] = hub
    mine_pads = [p for p in board.pads if p.net == net]
    for k, pour in enumerate(board.pours):
        t = thickness.get(pour.layer)
        if pour.net != net or not pour.poured or pour.fill is None or t is None:
            continue  # without the poured copper in the file nothing is assumed about where it is
        square = COPPER_RESISTIVITY_OHM_M / t
        xs, ys = [q[0] for q in pour.outline], [q[1] for q in pour.outline]
        cells: dict[tuple[int, int], int] = {}
        for i in range(int((max(xs) - min(xs)) / cell) + 1):
            for j in range(int((max(ys) - min(ys)) / cell) + 1):
                island = pour.fill.island_at((min(xs) + (i + 0.5) * cell, min(ys) + (j + 0.5) * cell))
                if island is not None:
                    cells[i, j] = island
        where = lambda i, j: (min(xs) + (i + 0.5) * cell, min(ys) + (j + 0.5) * cell)
        for (i, j), island in cells.items():
            for other in ((i + 1, j), (i, j + 1)):
                a, b = where(i, j), where(*other) if other in cells else (0.0, 0.0)
                if cells.get(other) == island and pour.fill.island_at(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)) == island:
                    join(("cell", k, i, j), ("cell", k, *other), square, {"kind": "plane", "layer": pour.layer})

        def enter(node: object, at: tuple[float, float], islands: set[int], ohms: float) -> None:
            near = [(math.dist(at, where(*c)), c) for c, island in cells.items() if island in islands]
            if near:
                join(node, ("cell", k, *min(near)[1]), ohms, {"kind": "plane", "layer": pour.layer})
        spoke = square * pour.clearance / max(pour.spoke_width, 1e-6)  # one spoke of the relief carries it all
        for i, pad in enumerate(mine_pads):
            if pad.on(pour.layer):
                enter(("pad", i), pad.at, pour.fill.islands_of(pad.shape, 1e-3),
                      square if pad.via and pour.via_direct else square + spoke)
        for node in [n for n in edges if isinstance(n[0], float) and n[2] == pour.layer]:
            island = pour.fill.island_at((node[0], node[1]))
            if island is not None:
                enter(node, (node[0], node[1]), {island}, square)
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


def _solve(edges: dict, root: object, sinks: dict[object, float]) -> dict[object, float] | None:
    """Voltage of every node above the root when `sinks` draw their currents through the whole network, the current
    free to spread: nodal equations solved by conjugate gradients. None without numpy (the `route` extra)."""
    try:
        import numpy as np
    except ImportError:
        return None
    group: dict[object, object] = {}

    def find(n: object) -> object:
        while group.get(n, n) != n:
            group[n] = n = group.get(group[n], group[n])
        return n
    for a, links in edges.items():  # nodes joined without resistance are one node
        for b, ohms, _info in links:
            if ohms <= 0.0 and find(a) != find(b):
                group[find(b)] = find(a)
    index = {n: i for i, n in enumerate(sorted({find(n) for n in edges}, key=repr))}
    pairs = {(index[find(a)], index[find(b)], ohms) for a, links in edges.items() for b, ohms, _i in links
             if ohms > 0.0 and repr(a) < repr(b) and find(a) != find(b)}
    if not pairs:
        return {n: 0.0 for n in edges}
    ia, ib, g = (np.array(x) for x in zip(*[(a, b, 1.0 / o) for a, b, o in sorted(pairs)]))
    ground, size = index[find(root)], len(index)
    rhs = np.zeros(size)
    for node, amps in sinks.items():
        rhs[index[find(node)]] += amps

    def apply(v: "np.ndarray") -> "np.ndarray":
        out, flow = np.zeros(size), g * (v[ia] - v[ib])
        np.add.at(out, ia, flow)
        np.add.at(out, ib, -flow)
        out[ground] = v[ground]  # the root is held at zero
        return out
    rhs[ground] = 0.0
    v, r = np.zeros(size), rhs.copy()
    d, rr = r.copy(), float(r @ r)
    for _ in range(20 * size):
        if rr <= 1e-24 * float(rhs @ rhs) or rr == 0.0:
            break
        ad = apply(d)
        alpha = rr / float(d @ ad)
        v, r = v + alpha * d, r - alpha * ad
        rr, old = float(r @ r), rr
        d = r + (rr / old) * d
    else:
        return None  # not converged: the caller keeps its bound
    return {n: float(v[index[find(n)]]) for n in edges}


def _sha(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _copper(board: Board, net: str) -> list:
    """Everything of one net that this check reads, in a canonical order: its hash is the net's geometry identity."""
    return [sorted((s.layer, s.width, *sorted((s.a, s.b)), s.arc, s.arc_length) for s in board.segments if s.net == net),
            sorted((p.owner, p.number, sorted(p.layers) if p.layers else None, p.shape.box, p.via, p.drilled, p.hole)
                   for p in board.pads if p.net == net),
            sorted((p.layer, p.poured, p.outline, p.clearance, p.spoke_width, p.via_direct,
                    sorted(p.fill.rows.items()) if p.fill else None, len(p.fill.spokes) if p.fill else None)
                   for p in board.pours if p.net == net),
            sorted((i, n) for i, n in board.layer_names.items()), board.net_classes.get(net)]


def _near(layout: Layout, net: str, reach: float) -> list:
    """Copper of other nets within `reach` of this net's traces and vias: (gap, layer, mine, other, other's net).
    Poured copper of another net counts where the file holds it: sampled every quarter of `reach`."""
    found = []
    for pour in layout.board.pours:
        if pour.net in (None, net) or pour.fill is None or pour.layer not in layout.layers:
            continue
        for item in layout.layers[pour.layer][0]:
            if item.net != net or item.kind not in ("trace", "via", "shape"):
                continue
            # shortcut: the pour is sampled every reach/4 over the item's box; index the fill when a big board is slow
            x0, y0, x1, y1 = item.shape.box
            step, gaps = reach / 4, []
            for i in range(int((x1 - x0 + 2 * reach) / step) + 2):
                for j in range(int((y1 - y0 + 2 * reach) / step) + 2):
                    q = (x0 - reach + i * step, y0 - reach + j * step)
                    if pour.fill.island_at(q) is not None:
                        gaps.append(distance(item.shape, Shape((q, q))))
            if gaps and min(gaps) < reach:
                found.append((round(max(min(gaps), 0.0), 6), layout.board.layer_name(pour.layer), item.label, "pour", pour.net))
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
        edges, pads = _graph(board, net, thickness, barrel, stack.get("plane_cell_mm", 0.5))
        missing = [p for p in [root, *leaves] if p not in pads]
        if missing:
            say("routed", "FAIL", "no such pad on this net of the board: " + ", ".join(missing))
            return report
        dist, back = _tree(edges, pads[root])
        lost = [p for p in leaves if pads[p] not in dist]
        if lost:
            poured = any(p.net == net and p.poured for p in board.pours)
            say("routed", "not_evaluated" if poured else "FAIL",
                ("the path may run through a pour whose poured copper is not in the file: " if poured else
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
        ohms_of = {edge: ohms for steps in paths.values() for edge, ohms, _i in steps}
        if any(i["kind"] == "trace" and i["layer"] not in thickness for i in info_of.values()):
            say("width", "not_evaluated", "a layer of this path is not in the stack profile")
            return report
        narrow: dict[frozenset, tuple] = {}
        for edge, info in info_of.items():
            if info["kind"] != "trace":
                continue
            layer = oz[board.layer_names[info["layer"]]]
            need = ipc2221_width_mm(worst[edge] * margin, layer["copper_oz_min"], rise, layer["outer"]) if worst[edge] > 0 else 0.0
            if info["width"] + 1e-9 < need:
                narrow[edge] = (info, worst[edge], need)
        if narrow:
            # wide copper between two narrow runs cools both, so each is judged alone; a pad or a via between them does not part them
            hot, run = max(((_run_rise_c(sum(worst[e] * ohms_of[e] for e in r) * margin), sorted(r, key=lambda e: narrow[e][0]["width"]))
                            for r in _runs(narrow, [e for e, i in info_of.items() if i["kind"] in ("pad", "via")])), key=lambda n: n[0])
            length = sum(narrow[e][0]["length"] for e in run)
            info, amps, need = narrow[run[0]]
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
        planes, spread = any(i["kind"] == "plane" for i in info_of.values()), None
        if planes:  # through poured copper the current spreads: solve the mesh instead of charging one strip with it all
            solved = [_solve(edges, pads[root], {pads[leaf]: per[side].get(leaf, 0.0) for leaf in leaves})
                      for per in entry["per_scenario"].values()]
            if all(x is not None for x in solved):
                spread = {leaf: max(abs(x[pads[leaf]]) for x in solved) for leaf in leaves}
                report["drop_bound_v"], drop = dict(drop), spread
        most = max(drop.values())
        if budget is None:
            say("drop", "not_evaluated", f"{most * 1e3:.2f} mV at the worst load; no drop budget was given for this net")
        elif spread is not None:
            say("drop", "PASS" if most <= budget else "FAIL",
                f"{most * 1e3:.2f} mV at the worst load, solved on a {stack.get('plane_cell_mm', 0.5)} mm mesh of the poured copper, "
                f"budget {budget * 1e3:.2f} mV")
        elif planes:
            say("drop", "PASS" if most <= budget else "not_evaluated",  # a bound over the budget proves nothing
                f"at most {most * 1e3:.2f} mV at the worst load (upper bound through poured copper), budget {budget * 1e3:.2f} mV")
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
                if close else f"no trace, via, pad or poured copper of another net within {need} mm")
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
        if entry["status"] == "no_demand":
            continue  # nothing was proposed for it, nothing is read back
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
