"""The S1 fixture: a synthetic two-sheet power path, its reviewed model manifest and its hand-written pin truth.

J1 (VIN, GND) - D1 - VSYS - R1 1k - AUX+ - R2 100R - AUX- - R3 1k - GND on sheet Main, with R9 10R VSYS-GND not
fitted. Sheet Aux holds a second R1 (10k, AUX+ to GND) and the terminator connector J2 (AUX-, GND).
"""
from __future__ import annotations

from makepcb.synthetic import Sch

# refdes, sheet, value, (net of pin 1, net of pin 2)
PARTS = [("J1", 0, "CONN2", ("VIN", "GND")), ("D1", 0, "DIODE", ("VIN", "VSYS")),
         ("R1", 0, "1k", ("VSYS", "AUX+")), ("R2", 0, "100R", ("AUX+", "AUX-")),
         ("R3", 0, "1k", ("AUX-", "GND")), ("R9", 0, "10R DNP", ("VSYS", "GND")),
         ("R1", 1, "10k", ("AUX+", "GND")), ("J2", 1, "CONN2", ("AUX-", "GND"))]
SHEETS = ["Main", "Aux"]

# Written by hand from the description above, not derived from PARTS: net -> pads of the parts that become elements.
TRUTH = {
    "VIN": {("/Main/D1", "1")},
    "VSYS": {("/Main/D1", "2"), ("/Main/R1", "1")},
    "AUX+": {("/Main/R1", "2"), ("/Main/R2", "1"), ("/Aux/R1", "1")},
    "AUX-": {("/Main/R2", "2"), ("/Main/R3", "1")},
    "GND": {("/Main/R3", "2"), ("/Aux/R1", "2")},
}


def schematic(parts=PARTS, order=None) -> Sch:
    sch = Sch()
    sch.sheets = list(SHEETS)
    for i in (order or range(len(parts))):
        refdes, sheet, value, nets = parts[i]
        sch.part(refdes, "TwoPin", (20.0 * i, 0.0), list(nets), value=value, sheet=sheet)
    return sch


def _two(model: str, params: dict, nets: tuple[str, str]) -> dict:
    return {"model": model, "params": params, "origin": "self-authored for this fixture", "terminals": [
        {"ordinal": 1, "cad_pin_number": "1", "pad": "1", "net": nets[0]},
        {"ordinal": 2, "cad_pin_number": "2", "pad": "2", "net": nets[1]}]}


def models() -> dict:
    return {"schema": "makepcb.spice-models.v1", "reviewed_by": "written by hand for this fixture", "instances": {
        "/Main/J1": _two("builtin:port", {}, ("VIN", "GND")),
        "/Main/D1": _two("builtin:D", {"is": 1e-14, "n": 1}, ("VIN", "VSYS")),  # terminal 1 is the anode
        "/Main/R1": _two("builtin:R", {"r": 1000}, ("VSYS", "AUX+")),
        "/Main/R2": _two("builtin:R", {"r": 100}, ("AUX+", "AUX-")),
        "/Main/R3": _two("builtin:R", {"r": 1000}, ("AUX-", "GND")),
        "/Main/R9": {"fitted": False},
        "/Aux/R1": _two("builtin:R", {"r": 10000}, ("AUX+", "GND")),
        "/Aux/J2": _two("builtin:port", {}, ("AUX-", "GND")),
    }}


# Bands frozen from the Shockley closed form at 27 degC before any simulation (tests check them against it).
SCENARIO = {
    "id": "aux.powered_from_j1", "analysis": {"kind": "op"}, "ground": "/Main/J1.2",
    "sources": [{"id": "BENCH", "volts_dc": 5.0, "series_ohm": 1.0, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
    "loads": [{"id": "TERMINATOR", "ohms": 2000.0, "positive": "/Aux/J2.1", "negative": "/Aux/J2.2"}],
    "required": [{"probe": "V(VSYS)", "unit": "V", "measure": "dc", "min": 4.3084, "max": 4.3284},
                 {"probe": "V(AUX+)", "unit": "V", "measure": "dc", "min": 1.7911, "max": 1.8011},
                 {"probe": "V(AUX-)", "unit": "V", "measure": "dc", "min": 1.5568, "max": 1.5668}],
    "comparators": ["analytical", "ngspice"],
}


# A second, unrelated block for the incremental tests: J3 (VB, GND) - R5 1k - VB_MID - R6 1k - GND on sheet Aux.
PARTS_B = [("J3", 1, "CONN2", ("VB", "GND")), ("R5", 1, "1k", ("VB", "VB_MID")), ("R6", 1, "1k", ("VB_MID", "GND"))]
SCENARIO_B = {
    "id": "blockb.divider", "analysis": {"kind": "op"}, "ground": "/Aux/J3.2",
    "sources": [{"id": "BENCH_B", "volts_dc": 3.3, "series_ohm": 1.0, "positive": "/Aux/J3.1", "negative": "/Aux/J3.2"}],
    "loads": [],
    "required": [{"probe": "V(VB_MID)", "unit": "V", "measure": "dc", "min": 1.6482, "max": 1.6502}],  # 3.3 * 1000 / 2001
    "comparators": ["analytical", "ngspice"],
}


def models_ab() -> dict:
    both = models()
    both["instances"] |= {"/Aux/J3": _two("builtin:port", {}, ("VB", "GND")),
                          "/Aux/R5": _two("builtin:R", {"r": 1000}, ("VB", "VB_MID")),
                          "/Aux/R6": _two("builtin:R", {"r": 1000}, ("VB_MID", "GND"))}
    return both


# S6a fixture: J1 feeds VLOAD through F1 (10 mohm); the loads U1 (0.4 A) and U2 (0.7 A) stand at connectors J2, J3.
PARTS_T = [("J1", 0, "CONN2", ("VIN", "GND")), ("F1", 0, "10m", ("VIN", "VLOAD")),
           ("J2", 0, "CONN2", ("VLOAD", "GND")), ("J3", 0, "CONN2", ("VLOAD", "GND"))]
LOAD_U1 = {"id": "U1", "ohms": 12.5, "positive": "/Main/J2.1", "negative": "/Main/J2.2"}
LOAD_U2 = {"id": "U2", "ohms": 50 / 7, "positive": "/Main/J3.1", "negative": "/Main/J3.2"}


def models_t() -> dict:
    return {"schema": "makepcb.spice-models.v1", "reviewed_by": "written by hand for this fixture", "instances": {
        "/Main/J1": _two("builtin:port", {}, ("VIN", "GND")), "/Main/F1": _two("builtin:R", {"r": 0.01}, ("VIN", "VLOAD")),
        "/Main/J2": _two("builtin:port", {}, ("VLOAD", "GND")), "/Main/J3": _two("builtin:port", {}, ("VLOAD", "GND"))}}


def scenario_t(name: str, loads: list) -> dict:
    return {"id": name, "analysis": {"kind": "op"}, "ground": "/Main/J1.2",
            "sources": [{"id": "SUPPLY", "volts_dc": 5.0, "series_ohm": 0.001, "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
            "loads": loads, "required": [{"probe": "V(VLOAD)", "unit": "V", "measure": "dc", "min": 4.98, "max": 5.0}],
            "comparators": ["analytical", "ngspice"]}


STACK = {"schema": "makepcb.stack-profile.v1", "reviewed_by": "synthetic test profile, not a fabricator's",
         "temperature_rise_c": 10.0, "current_margin": 1.25, "min_width_mm": 0.15, "width_step_mm": 0.05,
         "layers": [{"name": "Top", "outer": True, "copper_oz_min": 1.0}, {"name": "In1", "outer": False, "copper_oz_min": 0.5},
                    {"name": "Bottom", "outer": True, "copper_oz_min": 1.0}]}


# Transient design fixture: J1 (VIN, GND) - R1 1k - OUT - C1 1u - GND, a 0 -> 1 V edge at 1 ms through 1 ohm.
PARTS_RC = [("J1", 0, "CONN2", ("VIN", "GND")), ("R1", 0, "1k", ("VIN", "OUT")), ("C1", 0, "1u", ("OUT", "GND"))]


def models_rc() -> dict:
    return {"schema": "makepcb.spice-models.v1", "reviewed_by": "written by hand for this fixture", "instances": {
        "/Main/J1": _two("builtin:port", {}, ("VIN", "GND")), "/Main/R1": _two("builtin:R", {"r": 1000}, ("VIN", "OUT")),
        "/Main/C1": _two("builtin:C", {"c": 1e-6, "ic": 0}, ("OUT", "GND"))}}


# tau = 1001 ohm * 1 uF; one millisecond after the edge 1 - exp(-1/1.001) = 0.63175
SCENARIO_RC = {
    "id": "rc.startup", "analysis": {"kind": "tran", "stop": "5m", "max_step": "10u"}, "ground": "/Main/J1.2",
    "sources": [{"id": "EDGE", "step": {"from": 0.0, "to": 1.0, "delay_s": 0.001, "rise_s": 1e-6}, "series_ohm": 1.0,
                 "positive": "/Main/J1.1", "negative": "/Main/J1.2"}],
    "loads": [],
    "required": [{"probe": "V(OUT)", "unit": "V", "measure": "at", "at_s": 0.0009, "min": -0.001, "max": 0.001},
                 {"probe": "V(OUT)", "unit": "V", "measure": "at", "at_s": 0.002, "min": 0.62675, "max": 0.63675}],
    "comparators": ["analytical", "ngspice"],
}


# The routed candidate of the trunk fixture. VIN and VLOAD on Top, the return on Bottom (the headers are through-hole).
def board_t(width: float = 1.0, *, neck: tuple[float, float] | None = None, ground: str = "bottom"):
    """`neck`: (width, length) of a narrow run in the middle of the VLOAD trunk. `ground`: "bottom", or "via" /
    "no_via" to run J3's return on Top and change to Bottom through a via or without one."""
    from makepcb.synthetic import Pcb
    pcb = Pcb((40.0, 25.0))
    pcb.comp("J1", "Header", (3, 5), {1: "VIN", 2: "GND"})
    pcb.comp("F1", "Chip", (8, 10), {1: "VIN", 2: "VLOAD"})
    pcb.comp("J2", "Header", (30, 10), {1: "VLOAD", 2: "GND"})
    pcb.comp("J3", "Header", (30, 20), {1: "VLOAD", 2: "GND"})
    pcb.trace("VIN", [(1.73, 5), (1.73, 10, 0, width), (7, 10, 0, width)])
    trunk = [(9, 10)]
    if neck:
        trunk += [(12, 10, 0, width), (12 + neck[1], 10, 0, neck[0])]
    pcb.trace("VLOAD", [*trunk, (20, 10, 0, width), (28.73, 10, 0, width)])
    pcb.trace("VLOAD", [(20, 10), (20, 20, 0, width), (28.73, 20, 0, width)])
    pcb.trace("GND", [(31.27, 10), (35, 10, 1, width), (35, 2, 1, width), (4.27, 2, 1, width), (4.27, 5, 1, width)])
    if ground == "bottom":
        pcb.trace("GND", [(31.27, 20), (35, 20, 1, width), (35, 10, 1, width)])
    else:
        more = ("via",) if ground == "via" else ()
        pcb.trace("GND", [(31.27, 20), (35, 20, 0, width, *more), (35, 10, 1, width)])
    return pcb


REQUIREMENTS = {"VLOAD": {"max_drop_v": 0.03}, "VIN": {"max_drop_v": 0.03}, "GND": {"max_drop_v": 0.06}}
