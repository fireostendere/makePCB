"""A learned action ranker for RouteSession, trained on the action log's real outcomes (roadmap M4 items 3 and 4).

features: one (observation, catalog entry) pair as a fixed-length vector under a versioned schema; the outcome is
never an input. labels: every action of a logged state whose real outcome is known (the chosen one and the
portfolio's alternatives), judged by route_reward on the checker's result: accepted (guard clean, evidence verified)
or not, and the connections completed from the partition when the log keeps it. not_run, unsupported and error
are no label. train: a pairwise logistic ranker in numpy (within a state the better action scores higher), full-batch
gradient descent with momentum under a hard budget of epochs and wall seconds; the first to run out stops it and the
reason is kept. GBDT would need a new dependency, so the logistic model is the baseline.

A checkpoint holds weights, initial weights, optimizer state, schema hash, the training log's last-line sha256,
seed, loss and gradient-norm history and its parent; it is stored under its own sha256, so rollback is loading the
parent. ranker_policy is a drop-in for heuristic_policy. run_case lets the heuristic drive and records the ranker's
choice beside it (shadow); the ranker drives only with canary=True. Nothing here makes it a default.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import action_log
from .action_log import ActionLog
from .route_actions import KINDS, Refused, RouteSession, heuristic_policy
from .route_bench import _scoped
from .route_diagnose import REASONS
from .route_reward import compare, connections

SCHEMA = "makepcb.route_ranker.features.v1"
# Not the placement encoder's: that one encodes part placements, a different feature schema from these actions.
FEATURES = (*(f"kind:{k}" for k in KINDS), *(f"reason:{r}" for r in REASONS),
            "target", "target_first", "target_rank", "escapes", "min_escape", "via_site", "blockers",
            "cutting_blockers", "congestion", "congestion_known", "open_groups", "open_nets", "layers", "pairs",
            "in_pair", "actions_left", "seconds_left", "seconds_unbounded", "factor")
SCHEMA_SHA256 = hashlib.sha256(json.dumps([SCHEMA, FEATURES]).encode()).hexdigest()
LR, MOMENTUM, L2 = 0.1, 0.9, 1e-3
NO_LABEL = ("not_run", "unsupported", "error")
HEURISTIC = {"name": "Z0-heuristic", "version": "1", "weights_sha256": None}
TEACHER = {"name": "Z0-portfolio", "version": "1", "weights_sha256": None}


def features(observation: dict[str, Any], entry: dict[str, Any]) -> list[float]:
    """The vector of one catalog entry in its observation, in FEATURES order: its kind, the open group it targets
    (reason, rank, escapes, via site, blockers, congestion) and the state (open groups, layers, pairs, budget)."""
    p, groups = entry["params"], observation["open"]
    nets = p.get("nets") or ([p["net"]] if "net" in p else [])
    rank = next((i for i, g in enumerate(groups) if (g["id"] == p["group"] if "group" in p else g["net"] in nets)),
                None)
    x = dict.fromkeys(FEATURES, 0.0)
    x[f"kind:{entry['kind']}"] = 1.0
    if rank is not None:
        g = groups[rank]
        escapes = [sum(t["escape"].values()) for t in g["terminals"]]
        congestion = [v for v in g["congestion"].values() if v is not None]
        x.update({f"reason:{g['reason']}": 1.0, "target": 1.0, "target_first": float(rank == 0),
                  "target_rank": rank / len(groups), "escapes": math.log1p(sum(escapes)),
                  "min_escape": float(min(escapes, default=0)), "via_site": float(g["via_site"] is not None),
                  "blockers": math.log1p(len(g["blockers"])),
                  "cutting_blockers": math.log1p(sum(bool(b["cuts"]) for b in g["blockers"])),
                  "congestion": sum(congestion) / len(congestion) if congestion else 0.0,
                  "congestion_known": float(bool(congestion))})
    budget = observation["budget"]
    x.update({"open_groups": math.log1p(len(groups)), "open_nets": math.log1p(len({g["net"] for g in groups})),
              "layers": float(len(observation["layers"])), "pairs": float(len(observation["pairs"])),
              "in_pair": float(any(set(nets) & set(pair) for pair in observation["pairs"])),
              "actions_left": math.log1p(budget["actions"]),
              "seconds_left": math.log1p(budget["seconds"]) if budget["seconds"] is not None else 0.0,
              "seconds_unbounded": float(budget["seconds"] is None), "factor": float(p.get("factor", 1))})
    if len(x) != len(FEATURES):
        raise ValueError(f"outside feature schema {SCHEMA}: {sorted(set(x) - set(FEATURES))}")
    return [x[f] for f in FEATURES]


def labels(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """state_id -> {observation, catalog, outcomes: action_id -> {valid, connections}} for every logged action
    whose real outcome is known. The log keeps the partition of the chosen action only: an alternative's
    connections are unknown (None), never guessed."""
    states: dict[str, dict[str, Any]] = {}
    for r in records:
        out, chosen = r["outcome"], action_log.label(r)
        known = [(chosen["action_id"], chosen["state"], out["partition_after"])] if chosen else []
        known += [(a["action_id"], a["state"], None) for a in (out or {}).get("alternatives", ())
                  if a["state"] not in NO_LABEL]
        if not known:
            continue
        st = states.setdefault(r["state_id"], {"observation": r["observation"], "outcomes": {},
                                               "catalog": {a["id"]: a for a in r["catalog"]}})
        for aid, state, partition in known:
            st["outcomes"].setdefault(aid, {"valid": state == "accepted", "connections": connections(partition)})
    return states


def pairs(states: dict[str, dict[str, Any]]) -> np.ndarray:
    """One row per ordered pair of a state that route_reward decides: features(better) - features(worse)."""
    rows = []
    for st in states.values():
        obs, catalog, outcomes = st["observation"], st["catalog"], st["outcomes"]
        for a, b in itertools.combinations(sorted(outcomes), 2):
            result = compare(outcomes[a], outcomes[b])["result"]
            if result in ("better", "worse"):
                hi, lo = (a, b) if result == "better" else (b, a)
                rows.append(np.subtract(features(obs, catalog[hi]), features(obs, catalog[lo])))
    return np.array(rows, dtype=float).reshape(-1, len(FEATURES))


def train(diffs: np.ndarray, *, seed: int, max_epochs: int, max_seconds: float, data_sha256: str,
          parent: dict[str, Any] | None = None) -> dict[str, Any]:
    """Minimise the mean pairwise logistic loss log(1 + exp(-w.d)) + L2/2 |w|^2 by full-batch gradient descent with
    momentum, from the parent's weights and optimizer state or from seeded small random weights. Stops at the
    first of max_epochs and max_seconds."""
    if not len(diffs):
        raise ValueError("no training pairs")
    rng = np.random.default_rng(seed)
    w = parent["weights"].copy() if parent else rng.normal(0.0, 0.01, len(FEATURES))
    velocity = parent["velocity"].copy() if parent else np.zeros(len(FEATURES))
    initial, loss, grad_norm, stop, start = w.copy(), [], [], "max_epochs", time.monotonic()
    for _ in range(max_epochs):
        if time.monotonic() - start >= max_seconds:
            stop = "max_seconds"
            break
        margin = diffs @ w
        loss.append(float(np.logaddexp(0.0, -margin).mean() + L2 / 2 * w @ w))
        grad = -(diffs.T @ (1.0 / (1.0 + np.exp(margin)))) / len(diffs) + L2 * w
        grad_norm.append(float(np.linalg.norm(grad)))
        velocity = MOMENTUM * velocity - LR * grad
        w = w + velocity
    return {"schema": SCHEMA, "schema_sha256": SCHEMA_SHA256, "features": list(FEATURES), "weights": w,
            "initial": initial, "velocity": velocity, "steps": (parent["steps"] if parent else 0) + len(loss),
            "seed": seed, "data_sha256": data_sha256, "pairs": len(diffs), "parent": parent["sha256"] if parent else None,
            "budget": {"max_epochs": max_epochs, "max_seconds": max_seconds}, "stop": stop, "loss": loss,
            "grad_norm": grad_norm, "wall_s": round(time.monotonic() - start, 3)}


def save(model: dict[str, Any], folder: Path) -> str:
    """Write the checkpoint as folder/<sha256>.json (a parent is never overwritten); set and return the sha256."""
    data = {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in model.items() if k != "sha256"}
    raw = json.dumps(data, sort_keys=True).encode()      # repr of a float round-trips exactly
    sha = hashlib.sha256(raw).hexdigest()
    Path(folder).mkdir(parents=True, exist_ok=True)
    (Path(folder) / f"{sha}.json").write_bytes(raw)
    model["sha256"] = sha
    return sha


def load(path: Path) -> dict[str, Any]:
    """A checkpoint written by save; refused when edited or trained under another feature schema."""
    raw = Path(path).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if Path(path).stem != sha:
        raise ValueError(f"{path}: content does not match its sha256 name")
    model = json.loads(raw)
    if model.get("schema_sha256") != SCHEMA_SHA256:
        raise ValueError(f"{path}: trained under feature schema {model.get('schema_sha256')}, this is {SCHEMA_SHA256}")
    for key in ("weights", "initial", "velocity"):
        model[key] = np.array(model[key], dtype=float)
    return {**model, "sha256": sha}


def rollback(model: dict[str, Any], folder: Path) -> dict[str, Any]:
    """The parent checkpoint of a model."""
    if model["parent"] is None:
        raise ValueError("no parent: this model was trained from initialisation")
    return load(Path(folder) / f"{model['parent']}.json")


def log_sha256(log: Path) -> str:
    """The training data's identity: the sha256 of the action log's last line, which chains every line before it."""
    return action_log._sha(Path(log).read_bytes().splitlines()[-1])


def fit(log: Path, folder: Path, *, seed: int, max_epochs: int, max_seconds: float,
        parent: dict[str, Any] | None = None) -> dict[str, Any]:
    """Train on every label of the log (from the parent, if given) and save the checkpoint."""
    model = train(pairs(labels(action_log.read(log))), seed=seed, max_epochs=max_epochs, max_seconds=max_seconds,
                  data_sha256=log_sha256(log), parent=parent)
    save(model, folder)
    return model


def score(model: dict[str, Any], observation: dict[str, Any], catalog: list[dict[str, Any]]) -> np.ndarray:
    return np.array([features(observation, a) for a in catalog], dtype=float).reshape(-1, len(FEATURES)) \
        @ model["weights"]


def ranker_policy(model: dict[str, Any]) -> Callable[[dict, list[dict]], dict[str, str]]:
    """heuristic_policy's signature: the highest-scoring action other than stop (the first on a tie); stop when
    nothing else is legal."""
    def policy(observation: dict, catalog: list[dict]) -> dict[str, str]:
        moves = [a for a in catalog if a["kind"] != "stop"] or catalog
        best = moves[int(np.argmax(score(model, observation, moves)))]
        return {"state_id": observation["state_id"], "action_id": best["id"]}
    return policy


def run_case(path: Path, scope: dict, budget: dict, work: Path, log: Path, family_id: str, seed: int, *,
             model: dict[str, Any] | None = None, canary: bool = False,
             command: list[str] | None = None) -> dict[str, Any]:
    """One case as route_bench's session arms run it, every decision through ActionLog.decide. The heuristic drives;
    with a saved `model` the ranker's choice is only recorded beside it (shadow), unless canary=True, the one way
    the ranker drives."""
    if canary and model is None:
        raise ValueError("canary: a saved model is needed to drive")
    Path(work).mkdir(parents=True, exist_ok=True)
    session, tried = RouteSession(work, command), set()
    recorder = ActionLog(log, session, family_id, seed)
    drive = ranker_policy(model) if canary else heuristic_policy
    shadow = ranker_policy(model) if model is not None and not canary else None
    by = {"name": "L-ranker", "version": SCHEMA, "weights_sha256": model["sha256"]} if canary else HEURISTIC
    start, steps, beside, visited, reasons = time.monotonic(), [], [], [], []
    while True:
        session.spent["seconds"] = time.monotonic() - start
        obs = session.observe_route(*_scoped(path, scope), budget)
        if not obs["open"]:
            break
        catalog = session.enumerate_actions(obs["state_id"])
        choice = session.select(json.dumps(drive(obs, catalog)))
        visited.append(str(path))
        if shadow:
            mine = shadow(obs, catalog)["action_id"]
            beside.append({"state_id": obs["state_id"], "applied": choice["action_id"], "ranker": mine,
                           "agree": mine == choice["action_id"]})
        action = next(a for a in catalog if a["id"] == choice["action_id"])
        if action["kind"] == "stop":
            reasons.append("the policy chose stop")
            break
        if (session.revision, action["id"]) in tried:
            reasons.append(f"no safe action: {action['kind']} {action['id']} already tried on this revision")
            break
        tried.add((session.revision, action["id"]))
        try:
            out = recorder.decide(json.dumps(choice), by)
        except Refused as exc:
            reasons.append(f"simulate refused: {exc}")
            break
        if out["state"] == "accepted":
            path = session.candidates[out["candidate_id"]].output
            steps.append(choice)
    wall = time.monotonic() - start
    status = ("timeout" if budget["seconds"] is not None and wall > budget["seconds"]
              else "complete" if not obs["open"] and steps else "partial")
    return {"status": status, "reasons": reasons, "steps": steps, "shadow": beside, "visited": visited,
            "open_after": len(obs["open"]), "actions_used": session.spent["actions"], "wall_s": round(wall, 3)}


def dagger_round(model: dict[str, Any], runs: list[tuple[dict, dict]], budget: dict, log: Path, folder: Path,
                 work: Path, *, k: int, max_epochs: int, max_seconds: float,
                 command: list[str] | None = None) -> dict[str, Any]:
    """One DAgger round. runs: (case {id, family, seed, scope}, run_case result of the ranker driving as canary) on
    training cases. Every board a failed run passed through is relabelled by the independent deterministic teacher
    (route_actions.portfolio, through ActionLog) and appended to the log; then the model is retrained from itself
    under the same budget. Returns the child checkpoint (its parent: this model)."""
    for case, result in runs:
        if result["status"] == "complete":
            continue
        for i, path in enumerate(dict.fromkeys(result["visited"])):
            session = RouteSession(Path(work) / case["id"] / f"teacher-{i}", command)
            session.workdir.mkdir(parents=True, exist_ok=True)
            obs = session.observe_route(*_scoped(Path(path), case["scope"]), budget)
            if obs["open"]:
                ActionLog(log, session, case["family"], case["seed"]).portfolio(obs["state_id"], TEACHER, k)
    return fit(log, folder, seed=model["seed"], max_epochs=max_epochs, max_seconds=max_seconds, parent=model)


def shadow_report(model: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """The ranker beside logged decisions: how often it agrees with the heuristic and with the logged choice, and
    the real state of its choice where the log has one (the portfolio simulated it), else not_simulated."""
    policy, seen = ranker_policy(model), Counter()
    for r in records:
        out = r["outcome"]
        if out is None:
            continue
        mine = policy(r["observation"], r["catalog"])["action_id"]
        real = {a["action_id"]: a["state"] for a in out["alternatives"]}
        if out["action_id"] is not None:
            real[out["action_id"]] = out["state"]
        seen["states"] += 1
        seen["agree_heuristic"] += mine == heuristic_policy(r["observation"], r["catalog"])["action_id"]
        seen["agree_logged"] += mine == out["action_id"]
        seen[f"ranker_choice:{real.get(mine, 'not_simulated')}"] += 1
    return dict(seen)


def paired_ci(diffs: list[float], clusters: list[str], n: int = 10_000, seed: int = 0) -> dict[str, Any]:
    """Mean paired difference with a bootstrap 95% interval that resamples whole clusters."""
    by: dict[str, list[float]] = defaultdict(list)
    for d, c in zip(diffs, clusters, strict=True):
        by[c].append(d)
    names = sorted(by)
    sums, counts = np.array([sum(by[c]) for c in names]), np.array([len(by[c]) for c in names])
    pick = np.random.default_rng(seed).integers(0, len(names), (n, len(names)))
    means = sums[pick].sum(1) / counts[pick].sum(1)
    return {"mean": float(sums.sum() / counts.sum()), "ci95": [float(np.percentile(means, 2.5)),
            float(np.percentile(means, 97.5))], "clusters": len(names), "cases": int(counts.sum())}
