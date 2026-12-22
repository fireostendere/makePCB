"""Append-only decision log over a RouteSession: the training records of a route policy (roadmap M4 item 1).

Each decision is two JSONL lines. The `decision` line (observation exactly as the policy saw it, the full catalog,
the choice and who made it, hashes, seed, provenance) is on disk before the action runs; the `outcome` line
(state, reasons, physical partitions, native evidence, alternatives, costs) follows it. A crash in between leaves
an observation without an outcome, never an outcome without its observation. Every line carries the sha256 of
the line before it, so an edited or deleted line breaks the chain and the reader refuses the log. ActionLog only
calls the session and writes; it never changes what the session does. bench/action_log.schema.json is the same
contract; `validate` checks it by hand (the core has no dependencies).

Outcome states: accepted (the evidence verified the candidate; the chosen one is also applied), rejected, partial,
timeout (the session's own statuses or verify's refusals), not_run (nothing ran: stop, budget, stale state),
unsupported, error (an exception; the action's quality is unknown). `label` gives no label for not_run,
unsupported, error or a decision without an outcome; rejected, partial and timeout are kept and labelled negative.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import route_actions
from .bench_runner import _versions
from .route_actions import KINDS, Refused, RouteSession

SCHEMA = "makepcb.action_log.v1"
STATES = ("accepted", "rejected", "partial", "timeout", "unsupported", "error", "not_run")
BACKEND = "makepcb.router cpu"      # RouteSession always runs the in-process CPU router
_HEX = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{32}")


def _sha(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def validate(entry: Any) -> list[str]:
    """Every way one log line breaks bench/action_log.schema.json; empty when it is valid."""
    errors: list[str] = []

    def keys(obj: Any, where: str, required: tuple[str, ...]) -> bool:
        if not isinstance(obj, dict):
            errors.append(f"{where}: expected an object")
            return False
        errors.extend(f"{where}: missing {k}" for k in required if k not in obj)
        errors.extend(f"{where}: unknown key {k}" for k in obj if k not in required)
        return all(k in obj for k in required)

    def text(value: Any, pattern: re.Pattern | None = None) -> bool:
        return isinstance(value, str) and bool(value) and (pattern is None or bool(pattern.fullmatch(value)))

    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < float("inf")

    def check(ok: bool, message: str) -> None:
        if not ok:
            errors.append(message)

    def partition(value: Any) -> bool:
        return value is None or isinstance(value, dict) and all(
            isinstance(groups, list) and all(isinstance(g, list) and all(isinstance(p, str) for p in g)
                                              for g in groups) for groups in value.values())

    if not isinstance(entry, dict) or entry.get("type") not in ("decision", "outcome"):
        return ["type: expected decision or outcome"]
    common = ("schema", "type", "id", "prev_sha256", "at")
    if entry["type"] == "decision":
        ok = keys(entry, "decision", common + ("family_id", "source_sha256", "rules_sha256", "state_id", "revision",
                                               "observation", "catalog", "choice", "seed", "provenance"))
    else:
        ok = keys(entry, "outcome", common + ("action_id", "candidate_id", "state", "reasons", "partition_before",
                                              "partition_after", "native", "alternatives", "costs",
                                              "revision_after"))
    if not ok:
        return errors
    check(entry["schema"] == SCHEMA, f"schema: expected {SCHEMA}")
    check(text(entry["id"], _ID), "id: expected 32 lowercase hex digits")
    check(entry["prev_sha256"] is None or text(entry["prev_sha256"], _HEX), "prev_sha256: expected sha256 or null")
    check(text(entry["at"]), "at: expected an ISO time")
    if entry["type"] == "decision":
        check(text(entry["family_id"]), "family_id: expected a non-empty string")
        for name in ("source_sha256", "state_id", "revision"):
            check(text(entry[name], _HEX), f"{name}: expected sha256")
        check(entry["rules_sha256"] is None or text(entry["rules_sha256"], _HEX), "rules_sha256: sha256 or null")
        check(isinstance(entry["observation"], dict) and entry["observation"].get("state_id") == entry["state_id"],
              "observation: expected the observation of state_id")
        catalog = entry["catalog"]
        if isinstance(catalog, list) and catalog:
            for i, a in enumerate(catalog):
                if keys(a, f"catalog[{i}]", ("id", "kind", "params")):
                    check(text(a["id"]) and a["kind"] in KINDS and isinstance(a["params"], dict),
                          f"catalog[{i}]: expected id, a kind from {', '.join(KINDS)} and params")
        else:
            errors.append("catalog: expected a non-empty list")
        if keys(entry["choice"], "choice", ("action_id", "by")):
            check(entry["choice"]["action_id"] is None or isinstance(catalog, list) and entry["choice"]["action_id"]
                  in {a.get("id") for a in catalog if isinstance(a, dict)}, "choice.action_id: not in the catalog")
            by = entry["choice"]["by"]
            if keys(by, "choice.by", ("name", "version", "weights_sha256")):
                check(text(by["name"]) and text(by["version"]), "choice.by: name and version are non-empty strings")
                check(by["weights_sha256"] is None or text(by["weights_sha256"], _HEX),
                      "choice.by.weights_sha256: sha256 or null (no model)")
        check(isinstance(entry["seed"], int) and not isinstance(entry["seed"], bool) and entry["seed"] >= 0,
              "seed: expected an integer >= 0")
        if keys(entry["provenance"], "provenance", ("makepcb", "backend")):
            check(entry["provenance"]["makepcb"] is None or text(entry["provenance"]["makepcb"]),
                  "provenance.makepcb: git sha or null")
            check(text(entry["provenance"]["backend"]), "provenance.backend: expected a non-empty string")
        return errors
    check(entry["action_id"] is None or text(entry["action_id"]), "action_id: string or null")
    check(entry["candidate_id"] is None or text(entry["candidate_id"]), "candidate_id: string or null")
    check(entry["state"] in STATES, f"state: expected one of {', '.join(STATES)}")
    reasons = entry["reasons"]
    check(isinstance(reasons, list) and all(isinstance(r, str) for r in reasons), "reasons: list of strings")
    check(entry["state"] == "accepted" or bool(reasons), "reasons: every state but accepted carries reasons")
    for name in ("partition_before", "partition_after"):
        check(partition(entry[name]), f"{name}: net -> groups of pads, or null")
    check(entry["native"] is None or isinstance(entry["native"], dict), "native: object, or null when not run")
    check(entry["revision_after"] is None or text(entry["revision_after"], _HEX), "revision_after: sha256 or null")
    alternatives = entry["alternatives"]
    if isinstance(alternatives, list):
        for i, a in enumerate(alternatives):
            if keys(a, f"alternatives[{i}]", ("action_id", "candidate_id", "state", "reasons", "open_groups_after")):
                check(a["state"] in STATES and isinstance(a["reasons"], list), f"alternatives[{i}]: state, reasons")
    else:
        errors.append("alternatives: expected a list")
    costs = entry["costs"]
    if keys(costs, "costs", ("wall_s", "cpu_s", "gpu_s", "calls", "tokens")):
        check(number(costs["wall_s"]) and number(costs["cpu_s"]), "costs: wall_s and cpu_s are seconds >= 0")
        # Unknown is null, never zero: no GPU ran, or no model was asked.
        check(costs["gpu_s"] is None or number(costs["gpu_s"]) and costs["gpu_s"] > 0, "costs.gpu_s: > 0 or null")
        check(costs["tokens"] is None or isinstance(costs["tokens"], int) and not isinstance(costs["tokens"], bool)
              and costs["tokens"] > 0, "costs.tokens: integer > 0 or null")
        check(isinstance(costs["calls"], int) and not isinstance(costs["calls"], bool) and costs["calls"] >= 0,
              "costs.calls: integer >= 0")
    return errors


def append(path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Chain the entry to the last line and append it under an exclusive lock; refuse an invalid entry."""
    with open(path, "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)   # the lock bench_runner.append_row takes; released when the file closes
        end, size, lines = f.seek(0, os.SEEK_END), 4096, []
        while end:                       # read back from the end until the last line is whole
            f.seek(max(0, end - size))
            lines = f.read().splitlines()
            if len(lines) > 1 or size >= end:
                break
            size *= 2
        entry = {**entry, "prev_sha256": _sha(lines[-1]) if lines else None}
        errors = validate(entry)
        if errors:
            raise ValueError("invalid log entry: " + "; ".join(errors))
        os.write(f.fileno(), json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
                 + b"\n")
        os.fsync(f.fileno())
    return entry


def read(path: Path) -> list[dict[str, Any]]:
    """The decisions, each with its `outcome` line or None; refuse a log with an invalid, edited or deleted line."""
    decisions: dict[str, dict[str, Any]] = {}
    prev = None
    for n, line in enumerate(Path(path).read_bytes().splitlines(), 1):
        try:
            entry = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"line {n}: not JSON") from exc
        errors = validate(entry)
        if errors:
            raise ValueError(f"line {n}: " + "; ".join(errors))
        if entry["prev_sha256"] != prev:
            raise ValueError(f"line {n}: hash chain broken (a line before it was edited, deleted or reordered)")
        prev = _sha(line)
        if entry["type"] == "decision":
            if entry["id"] in decisions:
                raise ValueError(f"line {n}: decision {entry['id']} logged twice")
            decisions[entry["id"]] = {**entry, "outcome": None}
        else:
            record = decisions.get(entry["id"])
            if record is None or record["outcome"] is not None:
                raise ValueError(f"line {n}: outcome without its decision, or a second outcome")
            record["outcome"] = entry
    return list(decisions.values())


def label(record: dict[str, Any]) -> dict[str, Any] | None:
    """A training label for the action whose outcome this is, or None. not_run / unsupported / error / no outcome
    are never labels; rejected, partial and timeout are negatives with their reasons."""
    out = record.get("outcome")
    if out is None or out["action_id"] is None or out["state"] in ("not_run", "unsupported", "error"):
        return None
    return {"state_id": record["state_id"], "action_id": out["action_id"], "positive": out["state"] == "accepted",
            "state": out["state"], "reasons": out["reasons"]}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ActionLog:
    """Records every decision taken through it on one RouteSession. `by` of each call: {name, version,
    weights_sha256 (the model's weights file; null for a heuristic)}."""

    def __init__(self, path: Path, session: RouteSession, family_id: str, seed: int) -> None:
        self.path, self.session, self.family_id, self.seed = Path(path), session, family_id, seed
        self.provenance = {"makepcb": _versions()["makepcb"]["version"], "backend": BACKEND}

    def decide(self, text: str, by: dict[str, Any], budget: float | None = None,
               tokens: int | None = None) -> dict[str, Any]:
        """A policy's choice: select (a refused choice is raised and not logged), log, simulate, verify, and apply
        when verified. Returns the outcome line; an exception is logged as not_run or error, then raised."""
        choice = self.session.select(text)
        sid, aid = choice["state_id"], choice["action_id"]

        def run() -> dict[str, Any] | None:
            if self.session.states[sid].catalog[aid]["kind"] == "stop":
                return {"action_id": aid, "state": "not_run", "reasons": ["stop: the policy ended the run"]}
            return self._accept(self.session.simulate_action(sid, aid, budget)["id"])
        return self._decision(sid, aid, by, run, tokens)

    def portfolio(self, state_id: str, by: dict[str, Any], k: int = 3, tokens: int | None = None) -> dict[str, Any]:
        """route_actions.portfolio: the choice is made by simulating, so the decision line has no action and the
        outcome line names the one kept; every candidate it simulated is an alternative."""
        def run() -> dict[str, Any] | None:
            best = route_actions.portfolio(self.session, state_id, k)
            return None if best is None else self._accept(best["id"])
        return self._decision(state_id, None, by, run, tokens)

    def _accept(self, cid: str) -> dict[str, Any]:
        out = self._judge(cid)
        if out["state"] == "accepted":
            try:
                applied = self.session.apply_verified(cid, self.session.candidates[cid].public["base_revision"])
                out.update(revision_after=applied["revision"], native=applied["evidence"]["native_drc"])
            except Refused as exc:
                out.update(state="rejected", reasons=[f"apply refused: {exc}"])
        return out

    def _judge(self, cid: str) -> dict[str, Any]:
        refusals = self.session.verify_candidate(cid)      # cached by the session when already verified
        c = self.session.candidates[cid]
        status = c.public["outcome"]["status"]
        state = "accepted" if not refusals else "rejected" if status == "candidate" else status
        return {"action_id": c.public["action_id"], "candidate_id": cid, "state": state, "reasons": refusals,
                "partition_before": c.evidence.partition_before, "partition_after": c.evidence.partition_after,
                "native": c.evidence.native_drc, "open_groups_after": c.public["outcome"]["open_groups_after"]}

    def _decision(self, sid: str, aid: str | None, by: dict[str, Any], run: Callable[[], dict[str, Any] | None],
                  tokens: int | None) -> dict[str, Any]:
        obs = self.session.states[sid].observation
        decision = append(self.path, {
            "schema": SCHEMA, "type": "decision", "id": uuid.uuid4().hex, "at": _now(), "family_id": self.family_id,
            "source_sha256": obs["source_sha256"], "rules_sha256": obs["rules_sha256"], "state_id": sid,
            "revision": self.session.revision, "observation": obs, "catalog": self.session.enumerate_actions(sid),
            "choice": {"action_id": aid, "by": by}, "seed": self.seed, "provenance": self.provenance})
        seen, actions = set(self.session.candidates), self.session.spent["actions"]
        wall, cpu = time.monotonic(), time.process_time()
        out: dict[str, Any] = {"action_id": aid, "candidate_id": None, "partition_before": None,
                               "partition_after": None, "native": None, "revision_after": None}
        failure = None
        try:
            result = run()
            new = [c for c in self.session.candidates if c not in seen]
            out.update(result if result is not None else
                       {"state": "rejected" if new else "not_run",
                        "reasons": ["no simulated alternative verified" if new else "nothing was simulated"]})
        except Refused as exc:                  # the session refused before the action ran
            out.update(state="not_run", reasons=[str(exc)])
            failure = exc
        except Exception as exc:                # logged, then raised: the recorder hides nothing
            out.update(state="error", reasons=[f"{type(exc).__name__}: {exc}"])
            failure = exc
        out.pop("open_groups_after", None)
        alternatives = []
        for cid in self.session.candidates if failure is None else ():   # judging again could fail again
            if cid not in seen and cid != out["candidate_id"]:
                alt = self._judge(cid)
                alternatives.append({k: alt[k] for k in ("action_id", "candidate_id", "state", "reasons",
                                                         "open_groups_after")})
        out.update(schema=SCHEMA, type="outcome", id=decision["id"], at=_now(), alternatives=alternatives,
                   costs={"wall_s": round(time.monotonic() - wall, 3), "cpu_s": round(time.process_time() - cpu, 3),
                          "gpu_s": None, "calls": self.session.spent["actions"] - actions, "tokens": tokens})
        out = append(self.path, out)
        if failure is not None:
            raise failure
        return out
