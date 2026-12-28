"""A bounded action interface over the router for a deterministic policy or a frozen model (roadmap M3 items 1-3).

observe_route -> enumerate_actions -> select (the only input a policy or model gives) -> simulate_action (router and
guard on a copy) -> verify_candidate (written by the existing DipTrace MCP adapter, read back, evidence envelope) ->
apply_verified (that written file becomes the session's revision; the source file is never touched).
PCB-UNROUTED, PCB-STUB, PCB-FAB, PCB-VIAINPAD, PCB-DIFFPAIR and PCB-REFPLANE report coverage; the envelope requires
PCB-UNROUTED alone (REQUIRED); evidence is unchanged.
Every refusal is a Refused with a reason code. The router has no wall-clock stop: the seconds budget is checked
before and charged after an action, and an action that overran its share is a timeout candidate, never verified.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

from . import diptrace
from easyeda_conv.board_reader import Board, read_board
from .cleanup import apply
from .evidence import Evidence, envelope, rule_deck, verified, verify
from .iteration import Plan, Snapshot, rules_digest
from .route_diagnose import TILE_MM, diagnose
from .route_guard import guarded_route
from .router import Policy, Search, plan_route, rip

KINDS = ("route_group", "prioritize", "corridor", "layer", "strategy", "widen_search", "rip_up", "stop")
REQUIRED = ["PCB-UNROUTED"]
BUDGET = 400_000            # plan_route's default A* expansions
WIDEN = (2, 4)              # multiples of the search budgets; 4 is the hard maximum
STRATEGIES = {"power_first": {"power_first": True}, "local_only": {"escalate": False}}
UNKNOWN = ["required_current", "impedance", "native_locks", "native_drc"]   # never guessed here


class Refused(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rip(board: Board, box: tuple[float, float, float, float], net: str) -> list[dict]:
    """router.rip's edits removing this net's runs wholly inside the box, and nothing of any other net."""
    return rip(board, box, keep=({p.net for p in board.pads if p.net} | {s.net for s in board.segments}) - {net})


def _rules_json(rules: Path | None) -> dict:
    return json.loads(rules.read_text(encoding="utf-8")) if rules is not None else {}


@dataclasses.dataclass
class _State:
    board: Board
    rules: Path | None
    box: tuple[float, float, float, float]
    nets: list[str]
    locked: list[str]
    width: float
    spent: dict[str, float]          # the session's spending when observed
    observation: dict[str, Any]
    catalog: dict[str, dict] | None = None


@dataclasses.dataclass
class _Candidate:
    public: dict[str, Any]
    plan: Plan
    state: _State
    refusals: list[str] | None = None
    evidence: Evidence | None = None
    output: Path | None = None


class RouteSession:
    """States, candidates and spending of one routing run. `workdir`: written candidates and derived rules."""

    def __init__(self, workdir: Path, command: list[str] | None = None) -> None:
        self.workdir, self.command = Path(workdir), command
        self.revision: str | None = None
        self.spent = {"actions": 0, "seconds": 0.0}
        self.states: dict[str, _State] = {}
        self.candidates: dict[str, _Candidate] = {}

    def observe_route(self, board: Board | Path | str, scope: dict, budget: dict,
                      rules: Path | None = None) -> dict[str, Any]:
        """scope {box: [x0, y0, x1, y1] mm, nets?: editable nets (default every net with a pad), locked?: nets whose
        copper may not be ripped}; budget {actions: int, seconds: float | None}: the run's total. The observed board
        becomes the session's current revision."""
        board = board if isinstance(board, Board) else read_board(Path(board))
        if "box" not in scope or set(scope) - {"box", "nets", "locked"}:
            raise ValueError("scope: box, optional nets and locked")
        if set(budget) != {"actions", "seconds"} or type(budget["actions"]) is not int:
            raise ValueError("budget: actions (int) and seconds (number or null)")
        box = tuple(float(v) for v in scope["box"])
        if len(box) != 4 or not all(map(math.isfinite, box)) or not (box[0] < box[2] and box[1] < box[3]):
            raise ValueError("scope.box: non-empty x0, y0, x1, y1 in mm")
        known = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
        nets = sorted(scope.get("nets") or {p.net for p in board.pads if p.net and not p.via})
        if set(nets) - known:
            raise ValueError(f"scope.nets: unknown {sorted(set(nets) - known)}")
        # the router never moves differential pairs (rip() skips them)
        locked = sorted(set(scope.get("locked", ())) | {n for a, b, _ in board.diff_pairs for n in (a, b)})
        actions = max(0, budget["actions"] - self.spent["actions"])
        seconds = None if budget["seconds"] is None else max(0.0, round(budget["seconds"] - self.spent["seconds"], 3))
        width = plan_route(board, box, nets=[], rules=rules)[0].review["base_width_mm"]   # the router's own width
        diag = diagnose(board, box, nets, rules=rules, policy=Policy(width=width))
        groups = []
        for f in diag.findings:
            at = f.terminals[0].at
            i, j = int((at[1] - box[1]) // TILE_MM), int((at[0] - box[0]) // TILE_MM)
            around = {name: [v for row in rows[max(i - 1, 0):i + 2] for v in row[max(j - 1, 0):j + 2]]
                      for name, rows in diag.congestion.items()}
            groups.append({
                "id": f"{f.net}/{f.group}", "net": f.net, "group": f.group, "reason": f.reason,
                "terminals": [{"ref": t.ref, "at": list(t.at), "escape": t.escape} for t in f.terminals],
                "via_site": list(f.via_site) if f.via_site else None,
                "blockers": [{**dataclasses.asdict(b), "at": list(b.at), "box": list(b.box)} for b in f.blockers],
                "congestion": {name: round(sum(v) / len(v), 3) if v else None for name, v in around.items()}})
        # most constrained first: fewest ways out, no via site, most blockers
        groups.sort(key=lambda g: (sum(e for t in g["terminals"] for e in t["escape"].values()),
                                   g["via_site"] is not None, -len(g["blockers"]), g["net"], g["group"]))
        rules_sha = rules_digest(rules)
        scope_out = {"box": list(box), "nets": nets, "locked": locked}
        remaining = {"actions": actions, "seconds": seconds}
        state_id = _digest([board.source_sha256, rules_sha, scope_out, remaining])
        observation = {
            "state_id": state_id, "source_sha256": board.source_sha256, "rules_sha256": rules_sha,
            "scope": scope_out, "budget": remaining,
            "layers": [board.layer_name(k) for k in board.layers if k not in board.plane_layers],
            "open": groups, "pairs": [[a, b] for a, b in diag.pairs if a in nets and b in nets],
            "immutable": {"locked_nets": locked, "fixed_parts": sorted({ref for ref, _ in board.parts}),
                          "nets_outside_scope": sorted(known - set(nets))},
            "unknown": UNKNOWN}
        self.revision = board.source_sha256
        if state_id not in self.states:
            self.states[state_id] = _State(board, rules, box, nets, locked, width, dict(self.spent), observation)
        return observation

    def _state(self, state_id: Any) -> _State:
        st = self.states.get(state_id) if isinstance(state_id, str) else None
        if st is None:
            raise Refused("unknown_state")
        if st.board.source_sha256 != self.revision:
            raise Refused("stale_state", "the board moved on")
        return st

    def remaining(self, state_id: str) -> dict[str, Any]:
        st = self._state(state_id)
        left = st.observation["budget"]
        seconds = left["seconds"]
        return {"actions": left["actions"] - (self.spent["actions"] - st.spent["actions"]),
                "seconds": None if seconds is None else seconds - (self.spent["seconds"] - st.spent["seconds"])}

    def enumerate_actions(self, state_id: str) -> list[dict[str, Any]]:
        st = self._state(state_id)
        if st.catalog is None:
            st.catalog = self._catalog(st)
        return list(st.catalog.values())

    def _catalog(self, st: _State) -> dict[str, dict]:
        obs, entries = st.observation, []

        def add(kind: str, **params: Any) -> None:
            entries.append({"kind": kind, "params": params})

        if obs["budget"]["actions"] > 0 and obs["budget"]["seconds"] != 0:
            guided = set(_rules_json(st.rules).get("route_guides", {}))     # never override the author's guide
            margin = Search().margin_mm
            for g in obs["open"]:
                add("route_group", group=g["id"], net=g["net"])
                for owner in sorted({b["owner"] for b in g["blockers"]
                                     if b["cuts"] and b["owner"] in st.nets and b["owner"] not in st.locked}):
                    if _rip(st.board, st.box, owner):        # rip() leaves closed loops and runs leaving the box
                        add("rip_up", group=g["id"], net=g["net"], blocker=owner)
            for net in dict.fromkeys(g["net"] for g in obs["open"]):
                add("prioritize", nets=[net])
                for factor in WIDEN:
                    add("widen_search", net=net, factor=factor)
                x0, y0, x1, y1 = st.box
                at = [p.at for p in st.board.pads if p.net == net and not p.via
                      and x0 <= p.at[0] <= x1 and y0 <= p.at[1] <= y1]
                xs, ys = [x for x, _ in at], [y for _, y in at]
                window = [max(x0, min(xs) - margin), max(y0, min(ys) - margin),
                          min(x1, max(xs) + margin), min(y1, max(ys) + margin)] if at else None
                if window and window != list(st.box) and window[0] < window[2] and window[1] < window[3]:
                    add("corridor", net=net, box=window)
                terminals = [t for g in obs["open"] if g["net"] == net for t in g["terminals"]]
                for layer in obs["layers"] if net not in guided else ():
                    if all(t["escape"].get(layer) for t in terminals):
                        add("layer", net=net, layer=layer)
            for pair in obs["pairs"]:
                add("prioritize", nets=pair)
            for name in STRATEGIES:
                add("strategy", name=name)
        add("stop")
        return {_digest(e)[:16]: {"id": _digest(e)[:16], **e} for e in entries}

    def _action(self, st: _State, action_id: Any) -> dict:
        catalog = st.catalog if st.catalog is not None else self._catalog(st)
        st.catalog = catalog
        if not isinstance(action_id, str) or action_id not in catalog:
            raise Refused("unknown_action", "not in this state's catalog")
        return catalog[action_id]

    def select(self, text: Any) -> dict[str, str]:
        """The only input a policy or model gives: exactly {"state_id": str, "action_id": str}, else Refused."""
        def unique(items: list[tuple[str, Any]]) -> dict:
            if len({k for k, _ in items}) != len(items):
                raise Refused("duplicate_key")
            return dict(items)

        try:
            choice = json.loads(text, object_pairs_hook=unique)
        except Refused:
            raise
        except (TypeError, ValueError) as exc:
            raise Refused("not_json", str(exc)) from exc
        if not isinstance(choice, dict):
            raise Refused("not_object")
        keys = {"state_id", "action_id"}
        if keys - choice.keys():
            raise Refused("missing_key", ", ".join(sorted(keys - choice.keys())))
        if choice.keys() - keys:
            raise Refused("extra_key", ", ".join(sorted(choice.keys() - keys)))
        if not all(isinstance(choice[k], str) for k in keys):
            raise Refused("wrong_type", "state_id and action_id are strings")
        self._action(self._state(choice["state_id"]), choice["action_id"])
        return choice

    def simulate_action(self, state_id: str, action_id: str, budget: float | None = None) -> dict[str, Any]:
        """Run the action on a copy through the router and its guard. `budget`: wall seconds this action may use
        (default: all that remain). Spends one action and the seconds taken; never changes the session's board."""
        st = self._state(state_id)
        action = self._action(st, action_id)
        if action["kind"] == "stop":
            raise Refused("stop", "stop ends the run; nothing to simulate")
        if budget is not None and not (math.isfinite(budget) and budget > 0):
            raise ValueError("budget: positive seconds")
        left = self.remaining(state_id)
        seconds = left["seconds"]
        if left["actions"] <= 0 or (seconds is not None and (seconds <= 0 or (budget or 0) > seconds)):
            raise Refused("budget_exhausted")
        limit = budget if budget is not None else left["seconds"]
        start = time.monotonic()
        try:
            plan, left_nets = self._run(st, action)
            after = diagnose(plan.after.board, st.box, st.nets, rules=st.rules, policy=Policy(width=st.width))
        finally:
            elapsed = time.monotonic() - start
            self.spent["actions"] += 1
            self.spent["seconds"] += elapsed
        status = ("rejected" if plan.rejected else "timeout" if limit is not None and elapsed > limit
                  else "partial" if left_nets else "candidate")
        cid = _digest([state_id, action_id])[:16]
        public = {"id": cid, "state_id": state_id, "action_id": action_id, "base_revision": st.board.source_sha256,
                  "proposal": plan.preview(),
                  "outcome": {"status": status, "open_groups_before": len(st.observation["open"]),
                              "open_groups_after": len(after.findings), "left": left_nets,
                              "findings": [{"group": f"{f.net}/{f.group}", "reason": f.reason} for f in after.findings],
                              "edits": len(plan.edits), "seconds": round(elapsed, 3)}}
        self.candidates[cid] = _Candidate(public, plan, st)
        return public

    def _run(self, st: _State, action: dict) -> tuple[Plan, list[str]]:
        board = copy.deepcopy(st.board)
        kind, p = action["kind"], action["params"]
        call: dict[str, Any] = {"box": st.box, "nets": [p.get("net")], "rules": st.rules, "width": st.width}
        if kind in ("prioritize", "strategy"):
            call["nets"] = list(dict.fromkeys(g["net"] for g in st.observation["open"]))
            call["search"] = Search(priority_nets=tuple(p["nets"])) if kind == "prioritize" \
                else Search(**STRATEGIES[p["name"]])
        elif kind == "corridor":
            call["box"] = tuple(p["box"])
        elif kind == "widen_search":
            # every open net, this one first: widening one net alone leaves the others open, which never verifies
            call["nets"] = list(dict.fromkeys(g["net"] for g in st.observation["open"]))
            call["budget"] = BUDGET * p["factor"]
            call["search"] = Search(local_budget=Search().local_budget * p["factor"], priority_nets=(p["net"],))
        elif kind == "layer":
            data = _rules_json(st.rules)
            data["route_guides"] = {**data.get("route_guides", {}),
                                    p["net"]: {"corridors": [{"layer": p["layer"], "box": list(st.box)}]}}
            call["rules"] = self.workdir / f"rules-{_digest(action)[:16]}.json"
            call["rules"].write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        elif kind == "rip_up":
            removed = _rip(board, st.box, p["blocker"])
            call["nets"] = [p["net"], p["blocker"]]
            routed, nets, left = plan_route(apply(board, removed), **call)
            before = Snapshot(board, st.rules)       # the evidence must see the ripped copper as a change
            if routed.rejected:
                return Plan(before, before, [], routed.review), left
            review = guarded_route(before, routed.after, routed.edits, st.box, nets, left, st.width)
            if review.rejected:
                return review, left
            return Plan(before, routed.after, removed + routed.edits, review.review), left
        plan, _, left = plan_route(board, **call)
        return plan, left

    def verify_candidate(self, candidate_id: str) -> list[str]:
        """Write the candidate through the DipTrace MCP adapter, read it back into the evidence envelope and return
        evidence.verify's refusals (an empty list: verified). Only a `candidate` status is written."""
        c = self.candidates.get(candidate_id) if isinstance(candidate_id, str) else None
        if c is None:
            raise Refused("unknown_candidate")
        if c.refusals is not None:
            return c.refusals
        st, status, refusals = c.state, c.public["outcome"]["status"], []
        if status == "candidate":
            self._state(c.public["state_id"])
            c.output = self.workdir / f"{candidate_id}.dipxml"
            try:
                diptrace.candidate(c.plan, c.output, self.command)
            except (OSError, ValueError) as exc:
                refusals.append(f"write refused: {exc}")
                c.output = None
        c.evidence = envelope(c.plan, status, rule_deck([st.rules]) if st.rules else {}, nets=st.nets, box=st.box,
                              output=c.output, required=REQUIRED)
        c.refusals = refusals + verify(c.evidence)
        return c.refusals

    def apply_verified(self, candidate_id: str, expected_revision: str) -> dict[str, Any]:
        """Accept a verified candidate whose base is both expected_revision and the current revision."""
        c = self.candidates.get(candidate_id) if isinstance(candidate_id, str) else None
        if c is None:
            raise Refused("unknown_candidate")
        base = c.public["base_revision"]
        if expected_revision != base:
            raise Refused("wrong_revision")
        if base != self.revision:
            raise Refused("stale_state", "the board moved on")
        if c.refusals != []:
            raise Refused("unverified", "; ".join(c.refusals or ["verify_candidate not run"]))
        board = read_board(c.output)
        if board.source_sha256 != c.evidence.output_sha256:
            raise Refused("output_changed")
        self.revision = board.source_sha256
        return {"revision": board.source_sha256, "path": str(c.output),
                "evidence": json.loads(verified(c.evidence).to_json())}


def heuristic_policy(observation: dict, catalog: list[dict]) -> dict[str, str]:
    """Most constrained open group: rip up a rippable net that encloses it, widen once on a search cap, route it
    first when a legal way exists; otherwise stop."""
    def pick(kind: str, **match: Any) -> str | None:
        return next((a["id"] for a in catalog if a["kind"] == kind
                     and all(a["params"].get(k) == v for k, v in match.items())), None)

    choice = None
    if observation["open"]:
        g = observation["open"][0]
        if g["reason"] == "enclosed_by_net":
            choice = pick("rip_up", group=g["id"])
        elif g["reason"] == "cap_hit":
            choice = pick("widen_search", net=g["net"], factor=WIDEN[0])
        elif g["reason"] == "routable":
            choice = pick("prioritize", nets=[g["net"]])
    return {"state_id": observation["state_id"], "action_id": choice or pick("stop")}


def portfolio(session: RouteSession, state_id: str, k: int = 3) -> dict[str, Any] | None:
    """Simulate the heuristic's choice and the next catalog actions, k in all, under an equal split of the seconds
    left; return the verified candidate that leaves the fewest open groups (then the quickest), or None."""
    catalog = {a["id"]: a for a in session.enumerate_actions(state_id)}
    first = heuristic_policy(session.states[state_id].observation, list(catalog.values()))["action_id"]
    left = session.remaining(state_id)
    picks = [a for a in dict.fromkeys([first, *catalog]) if catalog[a]["kind"] != "stop"]
    picks = picks[:max(0, min(k, left["actions"]))]
    share = None if left["seconds"] is None or not picks else left["seconds"] / len(picks)
    best = None
    for action_id in picks:
        choice = session.select(json.dumps({"state_id": state_id, "action_id": action_id}))
        try:
            cand = session.simulate_action(choice["state_id"], choice["action_id"], share)
        except Refused as exc:      # an earlier action overran its share
            if exc.code != "budget_exhausted":
                raise
            break
        rank = (cand["outcome"]["open_groups_after"], cand["outcome"]["seconds"])
        if session.verify_candidate(cand["id"]) == [] and (best is None or rank < best[0]):
            best = rank, cand
    return best[1] if best else None
