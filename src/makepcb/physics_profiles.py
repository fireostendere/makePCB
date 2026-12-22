"""Solver profiles for physics evidence: each runs only where its parameters are complete.

A profile declares the parameters it needs, whether the DC solve of the same net must have SOLVED
first, and what it can honestly compute. Nothing is defaulted: a missing parameter leaves the claim
INCOMPLETE with exactly the missing names. A heavy profile on a net whose DC solve did not succeed
(an open path, say) is refused. Outside a closed form's validity range the profile refuses rather
than extrapolates. EMI and mechanical are registered with their parameters but have no solver; they
are NOT_RUN and never give a number. There is no GPU solver: any device but "cpu" is NOT_RUN.

Every profile is checked against analytic fixtures only. No calibrated, held-out measurement exists
for any of them, so the roadmap's measured fixtures stay NOT_RUN (``MEASURED``).
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from . import spice_scenario
from .copper_solver import solve as copper_solve
from .physics_evidence import Claim, missing_parameters, record_copper

MEASURED = "NOT_RUN: no calibrated held-out measurement for this profile"
# Predeclared convergence: the extrema (frequency and |Z|) of two refinements must agree this closely:
# closed form, golden-section extrema of a sweep and of one twice as dense; ngspice, its last two zooms.
REL_TOL = 1e-6
GOLDEN_TOL = 1e-11  # decades: where the golden-section refinement of an extremum stops
PER_DECADE = 200  # closed-form sweep density
NGSPICE_PER_DECADE = 1000
NGSPICE_ZOOMS, ZOOM_POINTS = 3, 201  # each round narrows the bracket about 100 times
C_MM_PER_PS = 0.299792458  # light in vacuum
MIL_MM = 0.0254
OZ_UM = 35.0  # copper weight as the IPC-2221 range states it: 1 oz/ft2 taken as 35 um


@dataclass(frozen=True)
class Profile:
    name: str
    kind: str
    required: tuple[str, ...]
    after_dc: bool
    method: str  # what it computes and by which named model
    solve: Callable[[Claim, str, dict[str, Any], Claim | None], None] | None


def _dc(claim: Claim, net: str, p: dict[str, Any], dc: Claim | None) -> None:
    board, ends = p["board"], (p["source"], p["sink"])
    nets = {pad.net for pad in board.pads if pad.part and f"{pad.owner}.{pad.number}" in ends}
    if nets != {net}:
        claim.record([], [], incomplete=[f"{' and '.join(ends)} are on {sorted(map(str, nets))}, not {net}"])
        return
    record_copper(claim, copper_solve(board, *ends, **{k: p[k] for k in DC_ARGS}))


def _impedance(caps: list[dict[str, Any]], r_path: float):
    """|Z| seen from the load port as a function of log10(f): the path resistance in series with
    every capacitor branch (ESR + ESL + C) in parallel."""
    import numpy as np

    def mag(x):
        w = 2.0 * math.pi * 10.0 ** np.asarray(x, float)
        y = sum(1.0 / (c["esr_ohm"] + 1j * w * c["esl_h"] + 1.0 / (1j * w * c["c_f"])) for c in caps)
        return np.abs(r_path + 1.0 / y)
    return mag


def _golden(g: Callable[[float], float], a: float, b: float) -> float:
    r = (math.sqrt(5.0) - 1.0) / 2.0
    c, d = b - r * (b - a), a + r * (b - a)
    while b - a > GOLDEN_TOL:
        if g(c) < g(d):
            b, d = d, c
            c = b - r * (b - a)
        else:
            a, c = c, d
            d = a + r * (b - a)
    return (a + b) / 2.0


def _turns(m) -> list[tuple[bool, int]]:
    """Interior samples where |Z| turns: (is a maximum, index)."""
    found = []
    for i in range(1, len(m) - 1):
        if m[i] < m[i - 1] and m[i] <= m[i + 1] or m[i] > m[i - 1] and m[i] >= m[i + 1]:
            found.append((bool(m[i] > m[i - 1]), i))
    return found


def _closed_form(caps, r_path, lo, hi, per_decade):
    """[(is a maximum, f_hz, |Z|)] refined by golden section, and |Z| at the band's two ends."""
    import numpy as np

    mag = _impedance(caps, r_path)
    x = np.linspace(math.log10(lo), math.log10(hi), math.ceil(math.log10(hi / lo) * per_decade) + 1)
    m, found = mag(x), []
    for peak, i in _turns(m):
        sign = -1.0 if peak else 1.0
        at = _golden(lambda t: sign * float(mag([t])[0]), x[i - 1], x[i + 1])
        found.append((peak, float(10.0 ** at), float(mag([at])[0])))
    return found, float(m[0]), float(m[-1])


def _ac(caps, r_path, sweeps: list[str], engine) -> list | str:
    """One ngspice run of the network driven by 1 A AC at the load port: (f, |V|) per sweep."""
    import numpy as np

    lines = ["* makepcb pdn_ac: impedance seen from the load port", ".options noopac",
             "Iport 0 p DC 0 AC 1", f"Rpath p b {r_path:.12g}"]
    for k, c in enumerate(caps):
        lines += [f"Resr{k} b m{k} {c['esr_ohm']:.12g}", f"Lesl{k} m{k} n{k} {c['esl_h']:.12g}",
                  f"C{k} n{k} 0 {c['c_f']:.12g}"]
    lines += [".control", "set numdgt=15"]
    for k, sweep in enumerate(sweeps):
        lines += [f"ac {sweep}", f"wrdata {engine.deck.replace('deck.cir', f'out{k}.txt')} vm(p)"]
    lines += [".endc", ".end", ""]
    with TemporaryDirectory() as folder:
        (Path(folder) / "deck.cir").write_text("\n".join(lines), encoding="utf-8")
        proc = subprocess.run([a.replace("{dir}", folder) for a in engine.argv]
                              + ["-b", engine.deck.replace("{dir}", folder)],
                              capture_output=True, text=True, timeout=300)
        outs = [Path(folder) / f"out{k}.txt" for k in range(len(sweeps))]
        if proc.returncode or not all(o.is_file() for o in outs):
            return f"ngspice exit {proc.returncode}: {(proc.stdout + proc.stderr).strip()[-800:]}"
        return [np.loadtxt(o, ndmin=2) for o in outs]


def _ngspice(caps, r_path, lo, hi, engine):
    """The last two zoom rounds: a log sweep finds where |Z| turns, then each round sweeps
    linearly across the two samples around every turn found by the round before."""
    coarse = _ac(caps, r_path, [f"dec {NGSPICE_PER_DECADE} {lo:.12g} {hi:.12g}"], engine)
    if isinstance(coarse, str):
        return coarse
    f, m = coarse[0][:, 0], coarse[0][:, 1]
    brackets, rounds = [(peak, f[i - 1], f[i + 1]) for peak, i in _turns(m)], []
    for _ in range(NGSPICE_ZOOMS):
        data = _ac(caps, r_path, [f"lin {ZOOM_POINTS} {a:.12g} {b:.12g}" for _, a, b in brackets], engine) \
            if brackets else []
        if isinstance(data, str):
            return data
        found, nxt = [], []
        for (peak, _, _), d in zip(brackets, data):
            i = int(d[:, 1].argmax() if peak else d[:, 1].argmin())
            found.append((peak, float(d[i, 0]), float(d[i, 1])))
            nxt.append((peak, d[max(i - 1, 0), 0], d[min(i + 1, len(d) - 1), 0]))
        rounds.append((found, float(m[0]), float(m[-1])))
        brackets = nxt
    return rounds[-2:]


def _pdn_ac(claim: Claim, net: str, p: dict[str, Any], dc: Claim) -> None:
    caps, band, method = p["capacitors"], p["band_hz"], p["method"]
    if not isinstance(caps, list) or not isinstance(band, (list, tuple)):
        claim.record([], [], incomplete=["capacitors must be a list, band_hz a pair"])
        return
    refs = [c.get("ref") if isinstance(c, dict) else None for c in caps]
    bad = [f"capacitor {r}: {k} must be a positive number" for c, r in zip(caps, refs) if isinstance(c, dict)
           for k in ("c_f", "esr_ohm", "esl_h") if not _positive(c.get(k))]
    if None in refs or len(set(refs)) != len(refs):
        bad.append("every capacitor needs its own ref")
    if not (len(band) == 2 and all(map(_positive, band)) and band[0] < band[1]):
        bad.append("band_hz must be (low, high), 0 < low < high")
    if method not in ("closed_form", "ngspice"):
        bad.append("method must be closed_form or ngspice")
    if bad:
        claim.record([], [], incomplete=bad)
        return
    r_path = dc.values["resistance_ohm"]
    meta = {}
    if method == "ngspice":
        engine = spice_scenario.find_engine()
        if isinstance(engine, str):
            claim.record(refs, [], not_run=[engine])
            return
        runs, meta = _ngspice(caps, r_path, *band, engine), {"engine": engine.version}
        if isinstance(runs, str):
            claim.record(refs, [], failures=[runs])
            return
    else:
        runs = [_closed_form(caps, r_path, *band, n) for n in (PER_DECADE, 2 * PER_DECADE)]
    (before, *_), (found, z_lo, z_hi) = runs
    detail = {**meta, "minima": [[f, z] for peak, f, z in found if not peak],
              "maxima": [[f, z] for peak, f, z in found if peak], "path_resistance_ohm": r_path,
              "rel_tol": REL_TOL, "model": "lumped: path resistance in series with the parallel capacitor branches;"
                                       " no VRM, no plane spreading inductance"}
    if len(before) != len(found) or any(a[0] != b[0] or abs(a[1] / b[1] - 1.0) > REL_TOL
                                        or abs(a[2] / b[2] - 1.0) > REL_TOL
                                        for a, b in zip(before, found)):
        claim.record(refs, [], incomplete=["the extrema moved on refinement: not converged"], detail=detail)
        return
    peak = max([z_lo, z_hi] + [z for is_max, _, z in found if is_max])
    claim.record(refs, refs, values={"max_z_ohm": peak}, detail=detail)


def _positive(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


IPC2221_K = {"external": 0.048, "internal": 0.024}


def _thermal(claim: Claim, net: str, p: dict[str, Any], dc: Claim) -> None:
    current, width, copper, layer = p["current_a"], p["width_mm"], p["copper_um"], p["layer"]
    if layer not in IPC2221_K or not all(map(_positive, (current, width, copper))):
        claim.record([net], [], incomplete=["layer must be external or internal; current, width and"
                                            " copper positive numbers"])
        return
    area = (width / MIL_MM) * (copper / (MIL_MM * 1000.0))  # mil2
    rise = (current / (IPC2221_K[layer] * area ** 0.725)) ** (1.0 / 0.44)
    out = [why for bad, why in ((current > 35.0, f"current {current:g} A over 35 A"),
                                (width > 400 * MIL_MM, f"width {width:g} mm over 400 mil"),
                                (not 0.5 * OZ_UM <= copper <= 3 * OZ_UM, f"copper {copper:g} um outside 0.5..3 oz"),
                                (not 10.0 <= rise <= 100.0, f"rise {rise:.3g} C outside 10..100 C")) if bad]
    if out:
        claim.record([net], [], not_run=["outside the IPC-2221 curve fit's validity range: " + "; ".join(out)])
        return
    claim.record([net], [net], values={"temperature_rise_c": rise})


def _si(claim: Claim, net: str, p: dict[str, Any], dc: Claim) -> None:
    geometry, h, er, w, copper = p["geometry"], p["height_mm"], p["er"], p["width_mm"], p["copper_um"]
    if geometry not in ("microstrip", "stripline") or not all(map(_positive, (h, er, w, copper))):
        claim.record([net], [], incomplete=["geometry must be microstrip or stripline; height, er, width"
                                            " and copper positive numbers"])
        return
    t = copper / 1000.0
    if geometry == "microstrip":
        out = [why for bad, why in ((not 0.1 < w / h < 2.0, f"w/h = {w / h:.3g} outside 0.1..2.0"),
                                    (not 1.0 < er < 15.0, f"Er = {er:g} outside 1..15")) if bad]
    else:  # h is the plane-to-plane spacing b
        out = [why for bad, why in ((h <= t or w / (h - t) >= 0.35, "w/(b-t) not under 0.35"),
                                    (t / h >= 0.25, f"t/b = {t / h:.3g} not under 0.25"),
                                    (er < 1.0, f"Er = {er:g} under 1")) if bad]
    if out:
        claim.record([net], [], not_run=[f"outside the IPC-2141 {geometry} formula's validity range: "
                                         + "; ".join(out)])
        return
    if geometry == "microstrip":
        z0, e_eff = 87.0 / math.sqrt(er + 1.41) * math.log(5.98 * h / (0.8 * w + t)), 0.475 * er + 0.67
    else:
        z0, e_eff = 60.0 / math.sqrt(er) * math.log(4.0 * h / (0.67 * math.pi * (0.8 * w + t))), er
    claim.record([net], [net], values={"z0_ohm": z0, "delay_ps_per_mm": math.sqrt(e_eff) / C_MM_PER_PS},
                 detail={"effective_er": e_eff})


DC_ARGS = ("current_a", "copper_um", "resistivity_ohm_m", "alpha_per_c", "reference_c", "temperature_c",
           "cell_mm", "plating_um", "layer_depth_mm")
PROFILES = {p.name: p for p in (
    Profile("dc", "simulation", ("board", "source", "sink", *DC_ARGS), False,
            "copper_solver: DC grid solve on the net's exact copper and vias (screening)", _dc),
    Profile("pdn_ac", "simulation", ("capacitors", "band_hz", "method"), True,
            "PDN AC: |Z(f)| from the load port, explicit C/ESR/ESL per capacitor and the DC path resistance;"
            " closed form or ngspice AC", _pdn_ac),
    Profile("thermal", "simulation", ("current_a", "width_mm", "copper_um", "layer"), True,
            "screening: IPC-2221 curve fit I = k dT^0.44 A^0.725 (A in mil2; k 0.048 external, 0.024 internal),"
            " steady state, valid to 35 A, 400 mil, 0.5..3 oz, 10..100 C rise; not a field solve", _thermal),
    Profile("si", "geometry", ("geometry", "height_mm", "er", "width_mm", "copper_um"), True,
            "geometry-derived estimate: IPC-2141 lossless closed form; microstrip 87/sqrt(Er+1.41) ln(5.98h/(0.8w+t)),"
            " 0.1<w/h<2, 1<Er<15, delay from Er_eff 0.475Er+0.67; stripline 60/sqrt(Er) ln(4b/(0.67 pi (0.8w+t))),"
            " w/(b-t)<0.35, t/b<0.25; not a measured impedance", _si),
    Profile("emi", "simulation", ("geometry", "frequency_band_hz", "sources", "boundary_conditions", "limit"),
            False, "no solver implemented", None),
    Profile("mechanical", "simulation", ("outline", "material", "loads", "supports", "limit"), False,
            "no solver implemented", None),
)}


def _inputs(params: dict[str, Any]) -> dict[str, str]:
    rest = {k: v for k, v in params.items() if k != "board"}
    text = json.dumps(rest, sort_keys=True, default=repr)
    inputs = {"parameters": hashlib.sha256(text.encode()).hexdigest()}
    if "board" in params and params["board"] is not None:
        inputs["board"] = params["board"].source_sha256
    return inputs


def run(name: str, net: str, params: dict[str, Any], *, tolerance: dict[str, tuple[float, float]] | None = None,
        dc: Claim | None = None, device: str = "cpu") -> Claim:
    """One profile on one net. ``tolerance`` is declared on the claim before anything runs;
    ``dc`` is the claim of the dc profile on the same net."""
    profile = PROFILES[name]
    if extra := sorted(set(params) - set(profile.required)):
        raise ValueError(f"{name} has no parameters {', '.join(extra)}")
    claim = Claim(profile.kind, (net,), profile.required, {k: params.get(k) for k in profile.required},
                  _inputs(params), method=profile.method, tolerance=tolerance)
    meta = {"profile": name, "device": device, "measured_fixture": MEASURED}
    if device != "cpu":
        return claim.record([], [], not_run=[f"device {device}: no GPU solver; GPU simulation is optional"
                                             " and not implemented"], detail=meta)
    if profile.solve is None:
        return claim.record([], [], not_run=["no solver implemented"], detail=meta)
    if missing_parameters(claim):
        return claim.record([], [], detail=meta)  # state() names exactly what is missing
    if profile.after_dc:
        if dc is None:
            why = "no dc claim"
        elif dc.subject != (net,) or dc.detail.get("profile") != "dc":
            why = f"the dc claim given is not the dc profile on {net}"
        elif dc.detail.get("status") != "SOLVED":
            why = f"dc {dc.detail.get('status')}: {dc.detail.get('note')}"
        else:
            why = ""
        if why:
            return claim.record([], [], not_run=[f"grounded DC first: {why}"], detail=meta)
    profile.solve(claim, net, params, dc)
    claim.detail = {**meta, **claim.detail}
    return claim
