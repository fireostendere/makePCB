"""Scenario-bound ngspice screening of a schematic: physics evidence, not a certificate.

Nothing is guessed. Every part needs a model the user supplied, every source and load is
declared by a scenario between two named nets, and no rail gets a source for its name.

Models file (JSON), one entry per RefDes; ``pins`` are the part's pin numbers in the
element's node order (a diode: anode, cathode), ``library`` is relative to the file::

    {"R1": {"element": "R", "pins": ["1", "2"], "value": "10k"},
     "D1": {"element": "D", "pins": ["1", "2"], "value": "D1N4148", "library": "d.lib"},
     "U1": {"element": "X", "pins": ["1", "2", "3"], "value": "LDO", "library": "ldo.lib"},
     "J1": {"element": "none", "why": "connector: the scenario's source stands for it"}}

Scenarios file (JSON); ``ground`` is SPICE node 0, ``required`` the scenarios that must all
be evaluated before the evidence can PASS::

    {"ground": "GND", "required": ["usb"],
     "scenarios": [{"name": "usb",
                    "sources": [{"net": "VUSB", "ref": "GND", "volts": 5}],
                    "loads": [{"net": "VOUT", "ref": "GND", "ohms": 100}],
                    "probes": [{"net": "VOUT", "min": 4.0, "max": 4.6}]}]}

A load is ``ohms`` or ``amps``. ngspice is used from PATH, else from the docker image
``makepcb-ngspice``; without either a scenario is NOT_RUN, never PASS.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, NamedTuple

from easyeda_conv.schematic_reader import Schematic, read_schematic

IMAGE = "makepcb-ngspice"
SCREENING = "screening: ngspice simulation of declared scenarios with supplied models, not a measurement"
# Predeclared: a diode's orientation is exercised when reversing it moves a probe by more than this.
ORIENTATION_TOL_V = 1e-3
NOT_EXERCISED = "orientation not exercised by this scenario"
TWO_PIN = frozenset("RCLD")
LIBRARY_COMMANDS = frozenset({".model", ".subckt", ".ends", ".param"})
# Everything copied into a deck line is one of these tokens: no newline, no second statement.
TOKEN = re.compile(r"[A-Za-z0-9_.+\-]+")
# ngspice folds node names to lower case, so only these characters pass through unescaped.
PLAIN = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")


class Incomplete(ValueError):
    """The scenario cannot be simulated as declared; no stand-in is invented."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


@dataclass(frozen=True)
class Model:
    element: str  # R, C, L, D, X, or "none": deliberately left out of the deck
    pins: tuple[str, ...] = ()
    value: str = ""  # R/C/L value, D model name, X subcircuit name
    library: str = ""  # text of the library file that defines a D model or X subcircuit
    why: str = ""


@dataclass(frozen=True)
class Scenario:
    name: str
    ground: str
    sources: tuple[tuple[str, str, float], ...]  # net, ref net, volts
    loads: tuple[tuple[str, str, str, float], ...]  # net, ref net, "ohms" | "amps", value
    probes: tuple[tuple[str, float, float], ...]  # net, min volts, max volts


class Engine(NamedTuple):
    argv: list[str]  # "{dir}" is the folder that holds deck.cir
    deck: str
    version: str


def node(net: str) -> str:
    """Injective and reversible, also after ngspice folds case: "AUX+" and "AUX-" stay apart."""
    return "n_" + "".join(c if c in PLAIN else "".join(f"_{b:02x}" for b in c.encode())
                          for c in net)


def net_of(name: str) -> str:
    raw, out, i = name.removeprefix("n_"), bytearray(), 0
    while i < len(raw):
        if raw[i] == "_":
            out.append(int(raw[i + 1:i + 3], 16))
            i += 3
        else:
            out += raw[i].encode()
            i += 1
    return out.decode()


def _token(value: Any, what: str) -> str:
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError(f"{what}: {value!r} is not a plain name or value")
    return value


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{what}: {value!r} is not a finite number")
    return float(value)


def _read(path: Path, role: str, inputs: list[dict[str, str]]) -> bytes:
    data = path.read_bytes()
    inputs.append({"role": role, "path": str(path.resolve()), "sha256": hashlib.sha256(data).hexdigest()})
    return data


def load_models(path: Path) -> tuple[dict[str, Model], list[dict[str, str]]]:
    """The models and the files they came from, hashed from the very bytes that were read."""
    inputs: list[dict[str, str]] = []
    data = json.loads(_read(path, "models", inputs))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected an object of RefDes -> model")
    models: dict[str, Model] = {}
    for refdes, entry in sorted(data.items()):
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: {refdes}: expected an object")
        element = entry.get("element")
        if element == "none":
            if not str(entry.get("why") or "").strip():
                raise ValueError(f"{path}: {refdes}: a part left out needs its why")
            models[refdes] = Model("none", why=str(entry["why"]))
            continue
        if element not in ("R", "C", "L", "D", "X"):
            raise ValueError(f"{path}: {refdes}: element {element!r} is not R, C, L, D, X or none")
        pins = entry.get("pins")
        if not isinstance(pins, list) or not pins or len(pins) != len(set(pins)) \
                or (element in TWO_PIN and len(pins) != 2):
            raise ValueError(f"{path}: {refdes}: pins must list distinct pin numbers, two for {element}")
        library = ""
        if element in "DX":
            if not entry.get("library"):
                raise ValueError(f"{path}: {refdes}: a {element} needs the library that defines it")
            lib_path = path.parent / str(entry["library"])
            library = _read(lib_path, "library", inputs).decode()
            for line in library.splitlines():
                word = line.split()[0].lower() if line.split() else ""
                # an .include would be an input nobody hashed; .control could run shell commands
                if word.startswith(".") and word not in LIBRARY_COMMANDS:
                    raise ValueError(f"{lib_path}: {word} is not allowed in a model library")
        models[refdes] = Model(element, tuple(_token(p, f"{refdes} pin") for p in pins),
                               _token(entry.get("value"), f"{refdes} value"), library)
    # one file read twice by two parts is one input
    unique = {(i["role"], i["path"]): i for i in inputs}
    return models, list(unique.values())


def load_scenarios(path: Path) -> tuple[list[str], list[Scenario], list[dict[str, str]]]:
    """Required scenario names, the scenarios, and the file they came from."""
    inputs: list[dict[str, str]] = []
    data = json.loads(_read(path, "scenarios", inputs))
    ground = data.get("ground") if isinstance(data, dict) else None
    if not isinstance(ground, str) or not ground:
        raise ValueError(f"{path}: needs the ground net")
    required = data.get("required")
    if not isinstance(required, list) or not required:
        raise ValueError(f"{path}: needs a non-empty list of required scenarios")
    scenarios: list[Scenario] = []
    for item in data.get("scenarios") or []:
        if not isinstance(item, dict):
            raise ValueError(f"{path}: a scenario must be an object")
        name = _token(item.get("name"), "scenario name")

        def nets(entry: dict[str, Any], name: str = name) -> tuple[str, str]:
            net, ref = entry.get("net"), entry.get("ref")
            if not (isinstance(net, str) and isinstance(ref, str) and net and ref and net != ref):
                raise ValueError(f"{path}: {name}: a source or load needs two distinct nets")
            return net, ref

        sources = tuple(sorted((*nets(s), _number(s.get("volts"), f"{name} volts"))
                               for s in item.get("sources") or []))
        loads = []
        for load in item.get("loads") or []:
            if ("ohms" in load) == ("amps" in load):
                raise ValueError(f"{path}: {name}: a load is either ohms or amps")
            kind = "ohms" if "ohms" in load else "amps"
            value = _number(load.get(kind), f"{name} load {kind}")
            if kind == "ohms" and value <= 0:
                raise ValueError(f"{path}: {name}: a load resistance must be positive")
            loads.append((*nets(load), kind, value))
        probes = []
        for probe in item.get("probes") or []:
            net, low, high = probe.get("net"), probe.get("min"), probe.get("max")
            if not isinstance(net, str) or not net or net == ground:
                raise ValueError(f"{path}: {name}: a probe needs a net other than ground")
            if _number(low, f"{name} min") > _number(high, f"{name} max"):
                raise ValueError(f"{path}: {name}: probe {net} min above max")
            probes.append((net, float(low), float(high)))
        scenarios.append(Scenario(name, ground, sources, tuple(sorted(loads)), tuple(sorted(probes))))
    names = [s.name for s in scenarios]
    if len(names) != len(set(names)):
        raise ValueError(f"{path}: scenario names repeat")
    return [_token(r, "required scenario") for r in required], scenarios, inputs


def _real_parts(sch: Schematic) -> dict[str, dict[str, str | None]]:
    """RefDes -> pin number -> net, all sections of a part together."""
    duplicates = sorted(name for name, count in Counter(n.name for n in sch.nets).items()
                        if name and count > 1)
    if duplicates:
        raise ValueError(f"net names name more than one net: {', '.join(duplicates)}")
    parts: dict[str, dict[str, str | None]] = defaultdict(dict)
    for part in sch.parts.values():
        if part.hierarchy:
            # shortcut: hierarchy blocks are refused, not joined to their sheets; join them as
            # board_gates.netlist does when a hierarchical design needs screening
            raise ValueError(f"{part.refdes}: hierarchy blocks are not joined to their sheets here")
        if part.port:
            continue
        for pin in part.pins:
            number = pin.number or str(pin.index + 1)
            if parts[part.refdes].get(number, pin.net) != pin.net:
                raise ValueError(f"{part.refdes} pin {number} is on two nets")
            parts[part.refdes][number] = pin.net
    return parts


def required_models(sch: Schematic) -> list[str]:
    return sorted(_real_parts(sch))


def build_deck(sch: Schematic, models: dict[str, Model], scenario: Scenario) -> str:
    """The ngspice deck; the same bytes whatever order the parts, nets and models came in."""
    parts = _real_parts(sch)
    on_pins = {net for pins in parts.values() for net in pins.values() if net}
    nodes = {net: node(net) for net in sorted(on_pins)}
    nodes[scenario.ground] = "0"
    if len(set(nodes.values())) != len(nodes):
        raise ValueError("two nets map to one SPICE node")
    reasons = [f"model for {r}, which the schematic does not have" for r in sorted(set(models) - set(parts))]
    lines, libraries = [], set()
    for refdes, pins in sorted(parts.items()):
        model = models.get(refdes)
        if model is None:
            reasons.append(f"{refdes} has no model")
            continue
        if model.element == "none":
            continue
        for number, net in sorted(pins.items()):
            if net and number not in model.pins:
                reasons.append(f"{refdes} pin {number} is on {net} but not in its model")
        for number in model.pins:
            if number not in pins:
                reasons.append(f"{refdes} model pin {number}: the part has no such pin")
            elif pins[number] is None:
                reasons.append(f"{refdes} pin {number} is in its model but on no net")
        if model.element in "DX":
            kind = ".model" if model.element == "D" else ".subckt"
            if not re.search(rf"^\s*\{kind}\s+{re.escape(model.value)}\b", model.library, re.I | re.M):
                reasons.append(f"{refdes}: {kind} {model.value} is not in its library")
            libraries.add(model.library)
        ends = " ".join(nodes.get(pins.get(p) or "", "?") for p in model.pins)
        lines.append(f"{model.element}_{node(refdes)[2:]} {ends} {model.value}")
    named = {net for net, *_ in scenario.sources} | {ref for _, ref, *_ in scenario.sources} \
        | {net for net, *_ in scenario.loads} | {ref for _, ref, *_ in scenario.loads} \
        | {net for net, *_ in scenario.probes} | {scenario.ground}
    reasons += [f"scenario {scenario.name} names {net}, which no part pin is on"
                for net in sorted(named - on_pins)]
    if not scenario.sources:
        reasons.append(f"scenario {scenario.name} declares no source")
    if not scenario.probes:
        reasons.append(f"scenario {scenario.name} probes nothing")
    if reasons:
        raise Incomplete(reasons)
    for i, (net, ref, volts) in enumerate(scenario.sources, 1):
        lines.append(f"Vscn{i} {nodes[net]} {nodes[ref]} DC {volts:.12g}")
    for i, (net, ref, kind, value) in enumerate(scenario.loads, 1):
        lines.append(f"Rscn{i} {nodes[net]} {nodes[ref]} {value:.12g}" if kind == "ohms"
                     else f"Iscn{i} {nodes[net]} {nodes[ref]} DC {value:.12g}")
    probes = " ".join(f"v({nodes[net]})" for net, *_ in scenario.probes)
    return "\n".join([f"* makepcb {SCREENING}; scenario {scenario.name}",
                      *(text.strip() for text in sorted(libraries)), *lines,
                      ".control", "op", f"print {probes}", ".endc", ".end", ""])


def find_engine() -> Engine | str:
    """ngspice on PATH, else the docker image; the reason when neither is there."""
    if exe := shutil.which("ngspice"):
        argv, deck = [exe], "{dir}/deck.cir"
    elif (docker := shutil.which("docker")) and subprocess.run(
            [docker, "image", "inspect", IMAGE], capture_output=True, timeout=60).returncode == 0:
        argv, deck = [docker, "run", "--rm", "--network", "none", "-v", "{dir}:/w", IMAGE, "ngspice"], "/w/deck.cir"
    else:
        return f"ngspice is not on PATH and docker image {IMAGE} is not available"
    with TemporaryDirectory() as folder:
        proc = subprocess.run([a.replace("{dir}", folder) for a in argv] + ["-v"],
                              capture_output=True, text=True, timeout=120)
    found = re.search(r"ngspice-\S+", proc.stdout)
    return Engine(argv, deck, found.group(0) if found else "ngspice, version not reported")


def run_deck(deck: str, engine: Engine) -> tuple[str, dict[str, float], str]:
    """("OK" | "FAIL" | "NOT_RUN", probe volts by net, what went wrong)."""
    with TemporaryDirectory() as folder:
        (Path(folder) / "deck.cir").write_text(deck, encoding="utf-8")
        try:
            proc = subprocess.run([a.replace("{dir}", folder) for a in engine.argv]
                                  + ["-b", engine.deck.replace("{dir}", folder)],
                                  capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return "NOT_RUN", {}, "ngspice did not finish in 300 s"
    out = proc.stdout + proc.stderr
    volts = {net_of(m[1]): float(m[2])
             for m in re.finditer(r"^v\((n_[0-9a-z_]+)\) = (\S+)$", out, re.M)}
    # singular matrix: a node with no DC path; ngspice still prints a number for it
    if proc.returncode or re.search(r"error|singular matrix", out, re.I):
        return "FAIL", volts, f"ngspice exit {proc.returncode}: " + out.strip()[-1500:]
    return "OK", volts, ""


def _scenario_result(sch: Schematic, models: dict[str, Model], scenario: Scenario,
                     engine: Callable[[], Engine | str]) -> dict[str, Any]:
    result: dict[str, Any] = {"name": scenario.name, "volts": {}, "reasons": []}
    try:
        deck = build_deck(sch, models, scenario)
    except Incomplete as error:
        return {**result, "status": "INCOMPLETE", "reasons": error.reasons}
    result["deck_sha256"] = hashlib.sha256(deck.encode()).hexdigest()
    found = engine()
    if isinstance(found, str):
        return {**result, "status": "NOT_RUN", "reasons": [found]}
    status, volts, detail = run_deck(deck, found)
    result["volts"] = {net: volts[net] for net, *_ in scenario.probes if net in volts}
    reasons = [detail] if detail else []
    for net, low, high in scenario.probes:
        if net not in volts:
            reasons.append(f"ngspice gave no value for {net}")
        elif not low <= volts[net] <= high:
            reasons.append(f"{net} = {volts[net]:.6g} V, outside {low:g}..{high:g} V")
    if status == "NOT_RUN":
        return {**result, "status": "NOT_RUN", "reasons": reasons}
    return {**result, "status": "FAIL" if reasons else "PASS", "reasons": reasons}


def evaluate(schematic: Path, models_file: Path, scenarios_file: Path,
             names: list[str] | None = None) -> dict[str, Any]:
    """The evidence record; ``names``: run only these scenarios (the rest count as not evaluated)."""
    sch = read_schematic(schematic)
    models, model_inputs = load_models(models_file)
    required, scenarios, scenario_inputs = load_scenarios(scenarios_file)
    defined = {s.name for s in scenarios}
    if names is not None and set(names) - defined:
        raise ValueError(f"no such scenario: {', '.join(sorted(set(names) - defined))}")
    chosen = [s for s in scenarios if names is None or s.name in names]
    once = functools.cache(find_engine)  # looked for only when a deck is complete
    results = [_scenario_result(sch, models, s, once) for s in chosen]
    engine = once() if once.cache_info().currsize else "not looked for: no complete deck to run"
    evaluated = sorted(r["name"] for r in results if r["status"] in ("PASS", "FAIL"))
    undefined = sorted(set(required) - defined)
    statuses = {r["status"] for r in results}
    if "FAIL" in statuses:
        status = "FAIL"
    elif "INCOMPLETE" in statuses or undefined:
        status = "INCOMPLETE"
    elif "NOT_RUN" in statuses:
        status = "NOT_RUN"
    else:  # zero evaluated, or a required scenario left out, is never PASS
        status = "PASS" if evaluated and set(required) <= set(evaluated) else "INCOMPLETE"
    parts = required_models(sch)
    return {
        "kind": SCREENING,
        "status": status,
        "inputs": [{"role": "schematic", "path": str(schematic.resolve()), "sha256": sch.source_sha256},
                   *model_inputs, *scenario_inputs],
        "sheets_in_schematic": [sch.sheets[s].name for s in sch.sheet_ids()],
        "engine": engine if isinstance(engine, str) else engine.version,
        "models": {"required": parts, "supplied": sorted(set(parts) & set(models)),
                   "missing": sorted(set(parts) - set(models))},
        "scenarios": {"required": sorted(required), "undefined": undefined, "evaluated": evaluated,
                      "not_evaluated": sorted((set(required) | defined) - set(evaluated))},
        "results": results,
    }


def stale(record: dict[str, Any]) -> list[str]:
    """Why the evidence no longer holds: an input changed or is gone. Empty: still valid."""
    found = []
    for item in record["inputs"]:
        path = Path(item["path"])
        if not path.is_file():
            found.append(f"{item['role']} {path} is gone")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            found.append(f"{item['role']} {path} changed")
    return found


def orientation(sch: Schematic, models: dict[str, Model], scenario: Scenario,
                refdes: str) -> dict[str, Any]:
    """Run the scenario with the diode as drawn and reversed: does the result tell them apart?"""
    model = models.get(refdes)
    if model is None or model.element != "D":
        raise ValueError(f"{refdes} is not modelled as a diode")
    out: dict[str, Any] = {"part": refdes, "scenario": scenario.name, "tolerance_v": ORIENTATION_TOL_V}
    engine = find_engine()
    if isinstance(engine, str):
        return {**out, "status": "NOT_RUN", "note": engine}
    runs = []
    for variant in (models, {**models, refdes: replace(model, pins=model.pins[::-1])}):
        status, volts, detail = run_deck(build_deck(sch, variant, scenario), engine)
        if status != "OK" or any(net not in volts for net, *_ in scenario.probes):
            return {**out, "status": "NOT_RUN" if status == "NOT_RUN" else "FAIL",
                    "note": detail or "ngspice gave no value for a probe"}
        runs.append({net: volts[net] for net, *_ in scenario.probes})
    change = max(abs(runs[0][net] - runs[1][net]) for net in runs[0])
    exercised = change > ORIENTATION_TOL_V
    return {**out, "status": "EXERCISED" if exercised else "NOT_EXERCISED",
            "as_drawn": runs[0], "reversed": runs[1], "max_change_v": change,
            "note": "" if exercised else NOT_EXERCISED, "engine": engine.version}
