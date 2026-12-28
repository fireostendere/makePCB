"""Route arms over the same board cases under the same budget (roadmap M3 items 4 and 6).

Every arm of one run gets one budget {actions, seconds}: the total for the case, model calls, failed calls,
verification and apply included (the arm's whole wall time is charged to the session before each observe).
"router" calls the current CPU router once on the scope and writes and verifies its plan the way a session
candidate is; "Z0-heuristic" and "Z1-model" choose one catalog action per step; "Z0-portfolio" simulates the
heuristic's choice and two more per step; "Z2-cadet" has no checkpoint here and is not_run. A model call that
fails, whose text select refuses or whose state is not the current one is a failed call: it spends one action and
its time, and the heuristic's choice is used instead (one fallback, never a retry). A policy that repeats an action
already tried on the same revision stops: the router is deterministic, so nothing new would come of it.

One JSONL row per (case, arm), appended with bench_runner.append_row; unknown is null, not zero. `steps` are the
applied {state_id, action_id}; replay() runs their action ids through a fresh session with no seconds budget (a
state id carries the remaining budget, an action id is a digest of the action alone) and returns the final board's
semantic hash. summary() counts strict completion over ALL cases and pairs each arm with "router" and
"Z0-heuristic" on the same cases; only more completed cases make an arm better. Synthetic cases are a control,
not a production benchmark.
"""

from __future__ import annotations

import json
import random
import shutil
import statistics
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import diptrace, route_model
from .bench_runner import STATUSES, _rows, _versions, append_row, file_sha256, semantic_sha256
from easyeda_conv.board_reader import Board, read_board
from .evidence import envelope, verify
from .route_actions import REQUIRED, Refused, RouteSession, _digest, heuristic_policy, portfolio
from .router import plan_route
from .synthetic import Pcb

SCHEMA = "makepcb.route_bench.trial.v1"
ARMS = ("router", "Z0-heuristic", "Z0-portfolio", "Z1-model", "Z2-cadet")
REFERENCES = ("router", "Z0-heuristic")
FAMILIES = ("routable", "walled", "congested", "locked_wall")
BOX = [0.5, 0.5, 19.5, 19.5]
ROW_KEYS = ("schema", "manifest_sha256", "board_id", "family_id", "arm", "seed", "device", "versions", "budgets",
            "cad_writer", "status", "reasons", "started_at", "wall_s", "open_before", "open_after", "actions_used",
            "failed_calls", "fallbacks", "model", "model_calls", "steps", "final_semantic_sha256", "native_drc")


def cases(n: int, seed: int = 0) -> list[dict[str, Any]]:
    """n seeded synthetic cases, the families in turn: two or three nets free to route on two layers; S1 walled in
    by net X's trace on one layer (X rippable); three or four nets crossing on one layer; the wall with X locked,
    which no arm may complete."""
    out = []
    for s in range(seed, seed + n):
        rng, family, pcb = random.Random(s), FAMILIES[s % len(FAMILIES)], Pcb()

        def j(v: float, d: float = 1.0) -> float:
            return round(v + rng.uniform(-d, d), 2)

        scope: dict[str, Any] = {"box": BOX}
        if family == "routable":
            scope["nets"] = [f"S{i}" for i in range(rng.randint(2, 3))]
            for i, net in enumerate(scope["nets"]):
                pcb.comp(f"R{2 * i + 1}", "Chip", (j(4), j(4 + 5 * i)), {1: f"A{i}", 2: net}, silk=None)
                pcb.comp(f"R{2 * i + 2}", "Chip", (j(14), j(4 + 5 * i)), {1: net, 2: f"B{i}"}, silk=None)
        elif family in ("walled", "locked_wall"):
            pcb.layer_names = ["Top"]
            scope["nets"] = ["S1", "X"]
            if family == "locked_wall":
                scope["locked"] = ["X"]
            pcb.comp("R1", "Chip", (j(4.5, 1.5), j(4.5, 1.5)), {1: "A", 2: "S1"}, silk=None)
            pcb.comp("R2", "Chip", (j(14.5, 1.5), j(14.5, 1.5)), {1: "S1", 2: "B"}, silk=None)
            pcb.trace("X", [(0.5, j(10, 1.5)), (19.5, j(10, 1.5), 0, 0.25)])
        else:
            pcb.layer_names = ["Top"]
            k = rng.randint(3, 4)
            scope["nets"] = [f"S{i}" for i in range(k)]
            right = rng.sample(scope["nets"], k)
            for i in range(k):
                y = round(2.5 + 15 / (k - 1) * i, 2)
                pcb.comp(f"L{i}", "Chip", (j(4, 0.5), y), {1: f"A{i}", 2: scope["nets"][i]}, silk=None)
                pcb.comp(f"Q{i}", "Chip", (j(15, 0.5), y), {1: right[i], 2: f"B{i}"}, silk=None)
        out.append({"id": f"{family}-{s}", "family": family, "seed": s, "pcb": pcb, "scope": scope})
    return out


def _scoped(path: Path, scope: dict) -> tuple[Board, dict]:
    """The board and the scope less nets no longer on it (a ripped net without pads is gone)."""
    board = read_board(path)
    known = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
    return board, {**scope, "nets": [n for n in scope["nets"] if n in known]}


def _open(path: Path, scope: dict, work: Path) -> int:
    """Open groups of the board in scope, as observe_route sees them (the bench's measure, not charged to an arm)."""
    return len(RouteSession(work).observe_route(*_scoped(path, scope), {"actions": 0, "seconds": None})["open"])


def _router(path: Path, scope: dict, work: Path, command: list[str] | None, row: dict) -> Path:
    """The current CPU router once over the scope, written and verified like a session candidate."""
    board = read_board(path)
    nets = sorted(scope["nets"])
    plan, _, left = plan_route(board, tuple(BOX), nets=nets)
    touched = sorted({e["net"] for e in plan.edits if e.get("net") in scope.get("locked", ())})
    status = "rejected" if plan.rejected or touched else "partial" if left else "candidate"
    output, refusals = None, []
    if touched:
        refusals.append(f"edits on locked nets {touched}")
    if status == "candidate":
        output = work / "router.dipxml"
        try:
            diptrace.candidate(plan, output, command)
        except (OSError, ValueError) as exc:
            refusals.append(f"write refused: {exc}")
            output, status = None, "rejected"
    if status == "rejected":
        row["status"] = "rejected"
    refusals += verify(envelope(plan, status, {}, nets=nets, box=tuple(BOX), output=output, required=REQUIRED))
    row["actions_used"] = 1
    row["reasons"] += refusals
    return output if output is not None and not refusals else path


def _session(arm: str, path: Path, scope: dict, budget: dict, work: Path, command: list[str] | None,
             model: dict | None, start: float, row: dict) -> Path:
    """Observe, choose, simulate, verify, apply until the board is complete, the policy stops or the budget is spent."""
    session, tried = RouteSession(work, command), set()
    while True:
        session.spent["seconds"] = time.monotonic() - start
        obs = session.observe_route(*_scoped(path, scope), budget)
        sid = obs["state_id"]
        if not obs["open"]:
            break
        catalog = session.enumerate_actions(sid)
        if arm == "Z0-portfolio":
            cand = portfolio(session, sid)
            row["actions_used"] = session.spent["actions"]
            if cand is None:
                row["reasons"].append("no verified candidate among the portfolio's actions")
                break
            path = Path(session.apply_verified(cand["id"], obs["source_sha256"])["path"])
            row["steps"].append({"state_id": sid, "action_id": cand["action_id"]})
            continue
        choice = None
        if arm == "Z1-model" and len(catalog) > 1:       # with only stop left there is nothing to choose
            call = route_model.choose(model["url"], model["name"], obs, catalog,
                                      timeout=max(1.0, obs["budget"]["seconds"]))
            try:
                if call["text"] is None:
                    raise Refused("no_reply", call["error"])
                choice = session.select(call["text"])
                if choice["state_id"] != sid:
                    raise Refused("not_current_state")
            except Refused as exc:
                call["refused"], choice = exc.code, None
                session.spent["actions"] += 1        # a failed call spends its action; its time is in the wall
                row["failed_calls"] += 1
                row["fallbacks"] += 1
            row["model_calls"].append(call)
        choice = choice or heuristic_policy(obs, catalog)
        action = next(a for a in catalog if a["id"] == choice["action_id"])
        row["actions_used"] = session.spent["actions"]
        if action["kind"] == "stop":
            row["reasons"].append("the policy chose stop" if obs["budget"]["actions"] and obs["budget"]["seconds"] != 0
                                  else "budget spent: only stop is left")
            break
        if (session.revision, action["id"]) in tried:
            row["reasons"].append(f"no safe action: {action['kind']} {action['id']} already tried on this revision")
            break
        tried.add((session.revision, action["id"]))
        try:
            cand = session.simulate_action(sid, action["id"])
        except Refused as exc:
            row["reasons"].append(f"simulate refused: {exc}")
            break
        finally:
            row["actions_used"] = session.spent["actions"]
        if session.verify_candidate(cand["id"]) == []:
            path = Path(session.apply_verified(cand["id"], obs["source_sha256"])["path"])
            row["steps"].append(choice)
    return path


def run_bench(case_list: list[dict], budget: dict, results: Path, work: Path, *, arms: tuple[str, ...] = ARMS,
              command: list[str] | None = None, model: dict | None = None, log: Any = print) -> list[dict]:
    """Run each arm on each case under the one `budget` {actions: int, seconds: number}; append and return the rows.
    `model`: {url, name, weights (path or None), device} of a local OpenAI-compatible server; None: Z1 not_run."""
    if set(budget) != {"actions", "seconds"} or type(budget["actions"]) is not int or budget["actions"] < 1 \
            or not isinstance(budget["seconds"], (int, float)) or not budget["seconds"] > 0:
        raise ValueError("budget: actions (int >= 1) and seconds (> 0), the same for every arm")
    work.mkdir(parents=True, exist_ok=True)
    paths = {}
    for c in case_list:
        (work / c["id"]).mkdir(exist_ok=True)
        paths[c["id"]] = c["pcb"].write(work / c["id"], "case.dipxml")
    manifest = _digest([budget, [[c["id"], c["scope"], file_sha256(paths[c["id"]])] for c in case_list]])
    unreachable = "no model endpoint given" if model is None else route_model.reachable(model["url"])
    provenance = None
    if model is not None and unreachable is None:
        provenance = {"name": model["name"], "file": None, "sha256": None, "seed": route_model.SEED, "temperature": 0}
        if model.get("weights"):
            provenance.update(route_model.weights(Path(model["weights"])))
    versions = {name: info["version"] for name, info in _versions().items()}
    done = {(r["board_id"], r["arm"]) for r in _rows(results.read_bytes())} if results.exists() else set()
    rows = []
    for c in case_list:
        for arm in arms:
            if (c["id"], arm) in done:
                continue
            row = {k: None for k in ROW_KEYS}
            row.update(schema=SCHEMA, manifest_sha256=manifest, board_id=c["id"], family_id=c["family"], arm=arm,
                       seed=c["seed"], versions=versions, budgets=budget, status="not_run", reasons=[], steps=[],
                       started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       cad_writer=f"{diptrace._apply.__module__}.{diptrace._apply.__qualname__}")
            path, arm_work = paths[c["id"]], work / c["id"] / arm
            if arm == "Z2-cadet":
                row["reasons"] = ["no CADET checkpoint on this machine; not downloaded"]
            elif arm == "Z1-model" and unreachable:
                row["reasons"] = [unreachable]
            else:
                shutil.rmtree(arm_work, ignore_errors=True)   # leftovers of an interrupted trial
                arm_work.mkdir()
                row.update(device="cpu", open_before=_open(path, c["scope"], arm_work))
                if arm == "Z1-model":
                    row.update(device=f"cpu + {model.get('device')}", model=provenance, model_calls=[],
                               failed_calls=0, fallbacks=0)
                row["status"] = "partial"           # _router: rejected; settled below
                start = time.monotonic()
                try:
                    final = _router(path, c["scope"], arm_work, command, row) if arm == "router" else \
                        _session(arm, path, c["scope"], budget, arm_work, command, model, start, row)
                    row["wall_s"] = round(time.monotonic() - start, 3)
                    row["open_after"] = _open(final, c["scope"], arm_work)
                    row["final_semantic_sha256"] = semantic_sha256(read_board(final))
                    if row["wall_s"] > budget["seconds"]:
                        row["status"] = "timeout"
                        row["reasons"].append(f"wall {row['wall_s']} s over the budget of {budget['seconds']} s")
                    elif row["open_after"] == 0 and final != path:
                        row["status"] = "complete"
                    else:
                        row["reasons"].append(f"{row['open_after']} open groups left")
                except Exception as exc:     # the row must record any failure, not lose it
                    row.update(status="error", wall_s=round(time.monotonic() - start, 3))
                    row["reasons"].append(f"{type(exc).__name__}: {exc}")
            if append_row(results, row):
                rows.append(row)
                log(f"{c['id']} {arm}: {row['status']} {'; '.join(row['reasons'])}")
    return rows


def replay(case: dict, steps: list[dict], actions: int, work: Path, command: list[str] | None = None) -> str:
    """Re-run the applied steps' action ids through a fresh session; the final board's semantic sha256."""
    work.mkdir(parents=True, exist_ok=True)
    path, session = case["pcb"].write(work, "case.dipxml"), RouteSession(work, command)
    for step in steps:
        obs = session.observe_route(*_scoped(path, case["scope"]), {"actions": actions, "seconds": None})
        choice = session.select(json.dumps({"state_id": obs["state_id"], "action_id": step["action_id"]}))
        cand = session.simulate_action(choice["state_id"], choice["action_id"])
        refusals = session.verify_candidate(cand["id"])
        if refusals:
            raise ValueError(f"replay diverged at {step['action_id']}: {refusals}")
        path = Path(session.apply_verified(cand["id"], obs["source_sha256"])["path"])
    return semantic_sha256(read_board(path))


def check_row(row: dict) -> list[str]:
    """Why a row breaks this file's row format; empty when it is valid."""
    errors = [f"missing {k}" for k in ROW_KEYS if k not in row] + [f"unknown key {k}" for k in row if k not in ROW_KEYS]
    if row.get("status") not in STATUSES:
        errors.append(f"status {row.get('status')!r} not in {STATUSES}")
    if row.get("arm") not in ARMS:
        errors.append(f"arm {row.get('arm')!r} not in {ARMS}")
    if row.get("status") != "complete" and not row.get("reasons"):
        errors.append("a result short of complete needs its reasons")
    if row.get("status") == "not_run" and any(row.get(k) is not None for k in ("wall_s", "open_after", "actions_used")):
        errors.append("a not_run row carries no measurements")
    return errors


def summary(rows: list[dict], case_ids: list[str]) -> dict[str, dict]:
    """Per arm: strict completion over ALL cases (a missing or not_run row is not complete), statuses, actions,
    model calls, failed calls and latency, and the paired count against each reference on the same cases."""
    by = {(r["board_id"], r["arm"]): r for r in rows}
    for row in rows:
        if check_row(row):
            raise ValueError(f"{row.get('board_id')} {row.get('arm')}: {'; '.join(check_row(row))}")
    for c in case_ids:
        if len({json.dumps(r["budgets"], sort_keys=True) for (b, _), r in by.items() if b == c}) > 1:
            raise ValueError(f"case {c}: arms ran under different budgets")
    done = {arm: {c for c in case_ids if by.get((c, arm), {}).get("status") == "complete"} for arm in ARMS}
    out = {}
    for arm in ARMS:
        mine = [by[(c, arm)] for c in case_ids if (c, arm) in by]
        calls = [call for r in mine for call in r["model_calls"] or []]
        latency = [call["latency_s"] for call in calls]
        out[arm] = {"cases": len(case_ids), "complete": len(done[arm]),
                    "statuses": dict(Counter(by[(c, arm)]["status"] if (c, arm) in by else "missing"
                                             for c in case_ids)),
                    "actions_used": sum(r["actions_used"] or 0 for r in mine),
                    "model_calls": len(calls) if calls or arm == "Z1-model" else None,
                    "failed_calls": sum(r["failed_calls"] or 0 for r in mine) if calls else None,
                    "latency_p50_s": statistics.median(latency) if latency else None,
                    "latency_max_s": max(latency) if latency else None}
        for ref in REFERENCES:
            wins, losses = len(done[arm] - done[ref]), len(done[ref] - done[arm])
            out[arm][f"vs_{ref}"] = {"both": len(done[arm] & done[ref]), "only_this": wins, "only_ref": losses,
                                     "neither": len(case_ids) - len(done[arm] | done[ref]), "better": wins > losses}
    return out
