"""Schematic graph + reviewed model manifest + scenario boundary -> a throwaway .bsc and a reversible node map.

The manifest is the independently reviewed pin contract: each model terminal names its CAD pin number, pad and net,
and every row must match the schematic exactly. A part with no entry, an unknown model or an unresolved endpoint
blocks the scenario (NOT_RUN); a row that contradicts the schematic is a mapping ERROR. No part is replaced by an
ideal one, and the only sources are the ones the scenario states.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .graph import Graph

MODELS_SCHEMA = "makepcb.spice-models.v1"
# model -> (bsc part type, SPICE element letter, terminals in model order)
BUILTIN = {"builtin:R": ("res", "R", ("1", "2")), "builtin:C": ("cap", "C", ("1", "2")),
           "builtin:D": ("diode", "D", ("anode", "cathode")), "builtin:port": (None, "", ()),
           "builtin:L": ("ind", "L", ("1", "2")),
           # level 1 transistor (vto, kp, lambda); bspice's own pin order, read from its exported deck
           "builtin:PMOS": ("pmos", "M", ("drain", "gate", "source")),
           "builtin:NMOS": ("nmos", "M", ("drain", "gate", "source"))}
_ENDPOINT = re.compile(r"(/.+)\.([^.]+)\Z")


def _si(text: str) -> float:
    return float(text[:-1]) * {"m": 1e-3, "u": 1e-6, "n": 1e-9}[text[-1]] if text[-1] in "mun" else float(text)


class Blocked(Exception):
    def __init__(self, verdict: str, reason: str) -> None:
        super().__init__(reason)
        self.verdict, self.reason = verdict, reason


@dataclass
class Compiled:
    bsc: str  # the circuit file text
    sidecar: str  # its .verify.json
    node_map: dict  # canonical net <-> solver node, element terminal <-> instance pad
    solver: dict[str, str]  # scenario probe -> signal name in the circuit file
    incidence: dict[str, frozenset[tuple[str, int]]]  # solver node -> {(element, ordinal)}, from the SOURCE relation


def load_models(text: str, root: Path | None = None) -> dict:
    """`root`: the manifest's own folder; a model file must lie inside it."""
    doc = json.loads(text)
    if doc.get("schema") != MODELS_SCHEMA or not isinstance(doc.get("instances"), dict):
        raise ValueError(f"model manifest: schema is not {MODELS_SCHEMA}")
    doc["_root"] = str(root) if root else None
    return doc


def _subckt(key: str, entry: dict, root: str | None) -> tuple[str, str]:
    """(subcircuit name, model text) of an external model file, or the reason it may not be used."""
    name = entry["model"].split(":", 1)[1]
    if not entry.get("origin") or not entry.get("license"):
        raise Blocked("NOT_RUN", f"model_without_provenance:{key}")
    if root is None or not entry.get("file"):
        raise Blocked("NOT_RUN", f"model_file_missing:{key}")
    path = (Path(root) / entry["file"]).resolve()
    if Path(root).resolve() not in path.parents:
        raise Blocked("ERROR", f"model_path_outside_root:{key}")
    if not path.is_file():
        raise Blocked("NOT_RUN", f"model_file_missing:{key}")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
        raise Blocked("ERROR", f"model_digest_mismatch:{key}")
    text = raw.decode("utf-8", errors="replace")
    listed = {i["file"]: i.get("sha256") for i in entry.get("includes") or []}
    include = re.compile(r"(?im)^\s*\.(?:include|inc)\s+(.+)$")

    def inline(m: re.Match, depth: int = 1) -> str:
        """A listed, hashed file of the same folder in place of its .include line, files it includes too."""
        name = m.group(1).strip().strip("\"'")
        inner = (path.parent / name).resolve()
        if name not in listed or inner.parent != path.parent or not inner.is_file() or depth > 8:
            raise Blocked("NOT_RUN", f"model_has_includes:{key}")
        data = inner.read_bytes()
        if hashlib.sha256(data).hexdigest() != listed[name]:
            raise Blocked("ERROR", f"model_digest_mismatch:{key}:{name}")
        return include.sub(lambda n: inline(n, depth + 1), data.decode("utf-8", errors="replace"))
    section = re.compile(r"(?im)^\s*\.lib\s+(\S+)\s+(\S+)\s*$")

    def part(m: re.Match) -> str:
        """`.lib file name`: the lines of a listed, hashed file between its `.lib name` and `.endl`."""
        body = inline(m)
        found = re.search(rf"(?ims)^\s*\.lib\s+{re.escape(m.group(2))}\s*$(.*?)^\s*\.endl\b[^\n]*$", body)
        if not found:
            raise Blocked("ERROR", f"lib_section_not_in_file:{key}:{m.group(2)}")
        return found.group(1)
    text = section.sub(part, include.sub(inline, text))
    if re.search(r"(?im)^\s*\.(lib|endl)\b", text):
        raise Blocked("NOT_RUN", f"model_has_includes:{key}")  # a section inside a section is not followed
    head = re.search(rf"(?im)^\s*\.subckt\s+{re.escape(name)}\s+(.*)$", text)
    if not head:
        raise Blocked("ERROR", f"subckt_not_in_file:{key}:{name}")
    if len([t for t in head.group(1).split() if "=" not in t]) != len({r.get("terminal", r.get("ordinal")) for r in entry.get("terminals") or []}):
        raise Blocked("ERROR", f"subckt_pin_count:{key}")
    return name, text


def _elements(graph: Graph, models: dict, keys: set[str]) -> list[tuple[str, str, dict, list[list[str]], list[tuple[str, str]]]]:
    """(instance key, model, params, [further pads of each terminal], [(pad, net) in model terminal order]) for every
    fitted, modelled part of `keys`. A row may name its model terminal ("terminal": n) so that several pads of a power
    part share one; they must then be on one net."""
    entries = models["instances"]
    if not models.get("reviewed_by"):
        raise Blocked("NOT_RUN", "manifest_not_reviewed")  # a draft made from the schematic proves nothing about it
    missing = sorted(k for k in keys if entries.get(k) is None or (entries[k].get("fitted") is not False and not entries[k].get("model")))
    if missing:
        raise Blocked("NOT_RUN", "missing_model:" + ",".join(missing))
    out = []
    for key in sorted(keys):
        entry = entries[key]
        if entry.get("fitted") is False:
            continue  # declared not fitted: no element, and no ideal stand-in
        model = entry.get("model")
        if str(model).startswith("subckt:"):
            name, text = _subckt(key, entry, models.get("_root"))
            entry = entry | {"params": {"model": name, "pinmap": list(range(len({r.get("terminal", r.get("ordinal")) for r in entry["terminals"]}))),
                                       "modelText": text}}
        elif model not in BUILTIN:
            raise Blocked("NOT_RUN", f"unsupported_model:{key}:{model}")
        rows = entry.get("terminals") or []
        if [r.get("ordinal") for r in rows] != list(range(1, len(rows) + 1)):
            raise Blocked("ERROR", f"terminal_order:{key}")
        kind = "subckt" if str(model).startswith("subckt:") else BUILTIN[model][0]
        which = [r.get("terminal", r.get("ordinal")) for r in rows]
        if model in BUILTIN and kind and sorted(set(which)) != list(range(1, len(BUILTIN[model][2]) + 1)):
            raise Blocked("ERROR", f"terminal_count:{key}")
        if len(rows) != len(graph.instances[key].pins):
            raise Blocked("NOT_RUN", f"unmapped_pins:{key}")  # a dropped pin is a dropped connection
        ends = []
        for row in rows:
            found = [p for p in graph.instances[key].pins if p.number == row.get("cad_pin_number")]
            if len(found) == 1 and found[0].net is None and not kind and row.get("net") is None:
                continue  # an unconnected pin of a boundary part (a connector's SBU) carries nothing
            if len(found) != 1 or not found[0].pad or found[0].net is None:
                raise Blocked("NOT_RUN", f"unresolved_pin:{key}.{row.get('cad_pin_number')}")
            if (found[0].pad, found[0].net) != (row.get("pad"), row.get("net")):
                raise Blocked("ERROR", f"terminal_mismatch:{key}.{row['ordinal']}")
            ends.append((found[0].pad, found[0].net))
        more: list[list[str]] = []
        if kind and any("terminal" in r for r in rows):  # the manifest's own order; paralleled pads share a terminal
            grouped = []
            for t in sorted(set(which)):
                group = [e for e, w in zip(ends, which) if w == t]
                if len({net for _pad, net in group}) != 1:
                    raise Blocked("ERROR", f"terminal_split:{key}.{t}")
                grouped.append(group[0])
                more.append([pad for pad, _net in group[1:]])
            ends = grouped
        if len(set(ends)) != len(ends) and kind:
            raise Blocked("ERROR", f"terminal_repeated:{key}")
        out.append((key, model, entry.get("params") or {}, more or [[] for _ in ends], ends))
    return out


def _net_of(graph: Graph, endpoint: str) -> str:
    """The net of a boundary endpoint "/<sheet>/<refdes>.<pad>": exactly one pad of one instance, on a net."""
    m = _ENDPOINT.match(endpoint)
    nets = [p.net for p in graph.instances[m.group(1)].pins if p.pad == m.group(2)] if m and m.group(1) in graph.instances else []
    if len(nets) != 1 or nets[0] is None:
        raise Blocked("NOT_RUN", f"unresolved_boundary:{endpoint}")
    return nets[0]


def _probe_net(probe: str, graph: Graph | None = None) -> str | None:
    """The net a probe reads: V(<net>), or V(/<sheet>/<refdes>.<pad>) for the voltage at one pad."""
    m = re.match(r"V\(([^(),]+)\)\Z", probe)
    if m and graph is not None and _ENDPOINT.match(m.group(1)):
        return _net_of(graph, m.group(1))
    return m.group(1) if m else None


def component(graph: Graph, models: dict, scenario: dict) -> set[str]:
    """The instances the scenario depends on: everything joined to its sources, loads and probes through parts,
    not counting the ground net. A part declared not fitted or a connector does not join its nets; a part with no
    manifest entry is assumed to, so it lands in the component and blocks the scenario there."""
    if graph.problems:
        raise Blocked("NOT_RUN", "schematic:" + ";".join(sorted(graph.problems)))
    entries = models["instances"]
    for key in sorted(set(entries) - set(graph.instances)):
        raise Blocked("ERROR", f"unknown_instance:{key}")
    ground = _net_of(graph, scenario["ground"])
    todo = {_net_of(graph, e[side]) for e in scenario.get("sources", []) + scenario.get("loads", [])
            for side in ("positive", "negative")}
    todo |= {n for n in (_probe_net(r["probe"], graph) for r in scenario["required"]) if n in graph.nets}
    todo.discard(ground)
    sheets = set(scenario.get("sheets") or [])
    nets: set[str] = set()
    keys: set[str] = set()
    while todo:
        net = todo.pop()
        nets.add(net)
        for key in {k for n, ends in graph.nets.items() if n == net for k, _pad in ends} | {
                k for k, i in graph.instances.items() if any(p.net == net for p in i.pins)}:
            if sheets and key.split("/")[1] not in sheets:
                continue  # outside the block: a boundary, reported in the node map, never modelled as absent silently
            keys.add(key)
            entry = entries.get(key) or {}
            if entry.get("fitted") is False or entry.get("model") == "builtin:port":
                continue
            todo |= {p.net for p in graph.instances[key].pins if p.net not in (None, ground)} - nets
    return keys


def compile_scenario(graph: Graph, models: dict, scenario: dict, interconnect: dict | None = None) -> Compiled:
    """`interconnect`: net -> the resistor network a routed board's readback extracted for it. A terminal whose
    pad is in the network then stands on that pad's own node instead of on the ideal net."""
    interconnect = interconnect or {}
    analysis = scenario["analysis"]
    keys = component(graph, models, scenario)
    elements = _elements(graph, models, keys)
    corner = scenario.get("overrides") or {}  # a tolerance or temperature corner: stated parameter values of named parts
    if set(corner) - {key for key, *_x in elements}:
        raise Blocked("ERROR", "override_of_unknown_part:" + ",".join(sorted(set(corner) - {key for key, *_x in elements})))
    elements = [(key, model, params | corner.get(key, {}), more, ends) for key, model, params, more, ends in elements]
    ground = _net_of(graph, scenario["ground"])
    used = sorted({net for *_x, ends in elements for _pad, net in ends} | {
        _net_of(graph, e[side]) for e in scenario.get("sources", []) + scenario.get("loads", [])
        for side in ("positive", "negative")})
    node = {net: f"n{i}" for i, net in enumerate([ground] + [n for n in used if n != ground])}
    parts, labels, terminals = [], [], []
    aliases: dict[str, str] = {}

    def at(net: str, pad_id: str) -> str:
        """The node of one pad of a net: the net's own node, or the pad's node of the extracted network."""
        local = (interconnect.get(net) or {}).get("pads", {}).get(pad_id, "root")
        if local == "root":
            return node[net]
        aliases[f"{node[net]}{local}"] = net
        return f"{node[net]}{local}"

    def pad_id(key_or_endpoint: str, pad: str | None = None) -> str:
        """ "RefDes.pad" as the board names it."""
        if pad is None:
            key_or_endpoint, pad = _ENDPOINT.match(key_or_endpoint).groups()
        named = [p.board for p in graph.instances[key_or_endpoint].pins if p.pad == pad and p.board]
        return f"{key_or_endpoint.rsplit('/', 1)[1]}.{named[0] if named else pad}"
    incidence: dict[str, set[tuple[str, int]]] = {}
    count: dict[str, int] = {}

    def emit(kind: str, letter: str, params: dict, nodes: list[str], owner: str, pads: list[str],
             endpoints: tuple[str | None, ...] = (None, None, None), more: list[list[str]] | None = None) -> None:
        count[letter] = count.get(letter, 0) + 1
        name, x = f"{letter}{count[letter]}", 10 * len(parts)
        parts.append({"id": name, "type": kind, "pins": [[x, 4 * k] for k in range(len(nodes))], "p": params})
        for k, n in enumerate(nodes):
            labels.append({"name": n, "at": [x, 4 * k]})
            incidence.setdefault(n, set()).add((name, k + 1))
            terminals.append({"element": name, "ordinal": k + 1, "node": n, "owner": owner, "pad": pads[k],
                              "also": (more or [[]] * len(nodes))[k], "endpoint": endpoints[k] if k < len(endpoints) else None,
                              "board": pad_id(endpoints[k]) if k < len(endpoints) and endpoints[k] else
                              pad_id(owner, pads[k]) if not owner.startswith("@") else None})  # the board pad a boundary element stands at

    used_models = {}
    for key, model, params, more, ends in elements:
        kind, letter, _order = BUILTIN.get(model, ("subckt", "X", ()))
        if kind == "subckt":
            entry = models["instances"][key]
            used_models[key] = {k: entry.get(k) for k in ("model", "file", "sha256", "origin", "license")}
        if kind:
            emit(kind, letter, params, [at(net, pad_id(key, pad)) for pad, net in ends], key, [pad for pad, _net in ends],
                 more=more)
    source_element = {}
    for i, src in enumerate(scenario.get("sources", [])):
        source_element[src["id"]] = f"V{count.get('V', 0) + 1}"
        plus, minus = (at(_net_of(graph, src[side]), pad_id(src[side])) for side in ("positive", "negative"))
        if not src["series_ohm"] > 0:
            raise Blocked("ERROR", f"source_without_impedance:{src['id']}")
        inner = f"s{i}"  # between the ideal source and its series resistance
        if "step" in src:  # 0 -> 1 style edge; the level before it is what the operating point sees
            e, long = src["step"], 1e3
            kind, params = "vpulse", {"v1": e["from"], "v2": e["to"], "delay": e["delay_s"], "rise": e["rise_s"],
                                      "fall": e["rise_s"], "width": long, "period": 2 * long}
        else:
            kind, params = "vdc", {"v": src["volts_dc"]}
        emit(kind, "V", params, [inner, minus], f"@{src['id']}", ["+", "-"], (None, src["negative"]))
        emit("res", "R", {"r": src["series_ohm"]}, [inner, plus], f"@{src['id']}", ["series", "out"], (None, src["positive"]))
    for load in scenario.get("loads", []):
        plus, minus = (at(_net_of(graph, load[side]), pad_id(load[side])) for side in ("positive", "negative"))
        emit("res", "R", {"r": load["ohms"]}, [plus, minus], f"@{load['id']}", ["+", "-"], (load["positive"], load["negative"]))
    for net in sorted(set(interconnect) & set(node)):
        for a_node, b_node, ohms in interconnect[net]["resistors"]:
            ends = []
            for local in (a_node, b_node):
                ends.append(node[net] if local == "root" else f"{node[net]}{local}")
                if local != "root":
                    aliases[ends[-1]] = net
            emit("res", "R", {"r": max(ohms, 1e-9)}, ends, f"@interconnect:{net}", ["a", "b"])
    x = 10 * len(parts)
    parts.append({"id": "GND", "type": "gnd", "pins": [[x, 0]]})
    labels.append({"name": node[ground], "at": [x, 0]})
    solver = {}
    for r in scenario["required"]:
        net = _probe_net(r["probe"], graph)
        name = re.match(r"V\((.+)\)\Z", r["probe"])
        if net in node and net != ground:
            pad = pad_id(name.group(1)) if name and _ENDPOINT.match(name.group(1)) else None
            solver[r["probe"]] = f"V({at(net, pad) if pad else node[net]})"
    bsc = json.dumps({"bsc": 1, "name": f"makePCB scratch: {scenario['id']}", "parts": parts, "wires": [],
                      "labels": labels}, indent=1)
    if analysis["kind"] in ("dc", "ac"):  # the scenario names its own source; the solver knows the element
        if analysis["source"] not in source_element:
            raise Blocked("ERROR", f"analysis_source_unknown:{analysis['source']}")
        analysis = analysis | {"source": source_element[analysis["source"]]}
    sidecar = json.dumps({"note": "generated by makepcb.spice", "reference": "ngspice", "analyses": [
        {"type": "op"} if analysis["kind"] == "op" else
        {"type": "tran", "stop": _si(analysis["stop"]), "maxStep": _si(analysis["max_step"])} if analysis["kind"] == "tran" else
        {k: v for k, v in analysis.items() if k != "kind"} | {"type": analysis["kind"]}],
        "signals": sorted(set(solver.values()))})
    node_map = {"schematic_sha256": graph.sha256, "electrical_identity": graph.identity(), "ground": ground,
                "nets": node, "aliases": aliases, "terminals": terminals,
                "external_models": used_models, "analysis": analysis,
                "outside": sorted({k for net in node for k, _pad in graph.nets.get(net, ()) if k not in keys}
                                  if scenario.get("sheets") else ()),
                "instances": {k: graph.instances[k].value for k in sorted(keys)}}
    return Compiled(bsc, sidecar, node_map, solver, {n: frozenset(e) for n, e in incidence.items()})


def deck_incidence(deck: str, ground: str) -> dict[str, frozenset[tuple[str, int]]]:
    """solver node -> {(element, ordinal)} as bspice's exported SPICE deck has it; node 0 is the ground node."""
    seen: dict[str, set[tuple[str, int]]] = {}
    inside = False  # the body of a vendor .subckt is the model's own business
    for line in deck.splitlines():
        tokens = line.split()
        if not tokens or tokens[0][0] == "*":
            continue
        word = tokens[0].lower()
        if word in (".subckt", ".ends"):
            inside = word == ".subckt"
            continue
        if inside or word[0] == ".":
            continue
        letter = word[0].upper()
        if letter == "X" and len(tokens) >= 3:
            name, nodes = tokens[0][1:], tokens[1:-1]  # bspice writes X<part id> <nodes> <subckt>
        elif letter in "RCDVL" and len(tokens) >= 3:
            name, nodes = tokens[0], tokens[1:3]
        elif letter == "M" and len(tokens) >= 6:
            name, nodes = tokens[0], tokens[1:4]  # drain gate source; the bulk is tied inside the part
        else:
            raise Blocked("ERROR", f"deck_line_not_understood:{tokens[0]}")
        for k, n in enumerate(nodes):
            seen.setdefault(ground if n == "0" else n, set()).add((name, k + 1))
    return {n: frozenset(e) for n, e in seen.items()}


def source_relation(graph: Graph, models: dict, keys: set[str] | None = None) -> dict[str, frozenset[tuple[str, str]]]:
    """net -> {(instance, pad)} straight from the schematic, for the parts (of `keys`) that become circuit elements."""
    live = {k for k, e in models["instances"].items() if (keys is None or k in keys) and e.get("fitted") is not False
            and (str(e.get("model")).startswith("subckt:") or BUILTIN.get(e.get("model"), (None,))[0])}
    # shortcut: with paralleled pads the unconnected-pad case of a transistor is not separately checked
    kept = {net: frozenset(e for e in ends if e[0] in live) for net, ends in graph.nets.items()}
    return {net: ends for net, ends in kept.items() if ends}


def deck_relation(seen: dict[str, frozenset[tuple[str, int]]], node_map: dict) -> dict[str, frozenset[tuple[str, str]]]:
    """The exported deck read back through the node map into net -> {(instance, pad)}; boundary elements left out."""
    net_of = {node: net for net, node in node_map["nets"].items()} | node_map.get("aliases", {})
    owner = {(t["element"], t["ordinal"]): (t["owner"], t["pad"]) for t in node_map["terminals"]}
    also = {(t["element"], t["ordinal"]): t.get("also") or [] for t in node_map["terminals"]}
    out: dict[str, set[tuple[str, str]]] = {}
    for node, ends in seen.items():
        for end in ends:
            if end not in owner:
                raise Blocked("ERROR", f"deck_element_not_in_map:{end[0]}")
            if node in net_of and not owner[end][0].startswith("@"):
                out.setdefault(net_of[node], set()).update({owner[end], *((owner[end][0], p) for p in also[end])})
    return {net: frozenset(ends) for net, ends in out.items()}
