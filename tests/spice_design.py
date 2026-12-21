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
    return {"schema": "makepcb.spice-models.v1", "instances": {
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
