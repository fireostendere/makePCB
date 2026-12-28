"""Scoped rip-up and repair on top of router.route: the copper of the fewest nets that wall an open piece in.

The incumbent board is a snapshot. For an open piece whose diagnosis (route_diagnose) names nets whose copper alone
closes it in (`cuts`), the smallest legal group of them (fewest nets, then least copper) has its copper ripped up
near the conflict; the open net is routed, then the group again, both by router.route with partial=True. The result
replaces the incumbent only when route_guard passes it as it passes the router's own results, it completes more
connections, keeps every connection it had, and leaves everything outside the open net and the group as it was
(evidence.untouched_digest); otherwise the incumbent stays, the very same object. Locked, frozen and priority nets
(the caller's set), nets with copper of the frozen board where they would be ripped, and a pair net without its
mate are never ripped.

Alternatives run as separate processes (`run_workers`), each under an address-space and a wall-time cap.
"""

from __future__ import annotations

import hashlib
import os
import pickle
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from easyeda_conv.board_reader import Board
from .cleanup import _key, _segment_keys, apply
from .evidence import untouched_digest
from easyeda_conv.geom import Box, box_gap
from .iteration import Snapshot
from .route_diagnose import Diagnosis, diagnose
from .route_guard import _lost_connections, guarded_route
from .router import Policy, _edit, _pairs, route

STOPS = ("no open connections", "no legal action", "repeated state", "budget")


def revision(board: Board) -> str:
    return hashlib.sha256(repr(board).encode()).hexdigest()


def completed(snapshot: Snapshot) -> int:
    """Connections made: part pads with a net less the pieces they lie in, after a full refill (the guard's view)."""
    part = snapshot.pad_partition
    return len(part) - len({(pad[0], piece) for pad, piece in part.items()})


@dataclass(frozen=True)
class Action:
    net: str                     # the open piece's net, routed first
    piece: tuple[str, ...]       # its terminals, "R5.1@9.000,15.000"
    group: tuple[str, ...]       # the nets ripped up and routed again, sorted
    area: Box                    # where their copper is ripped up
    copper: float                # mm of their copper there

    @property
    def key(self) -> tuple:
        return self.net, self.piece, self.group


@dataclass
class Repair:
    board: Board                 # the incumbent at the end: `board` itself when nothing was accepted
    done: int                    # its completed connections
    stop: str                    # one of STOPS
    tried: list[dict[str, Any]]  # each attempt: revision, action, accepted, reason, seconds


def _in(at: tuple[float, float], box: Box) -> bool:
    return box[0] <= at[0] <= box[2] and box[1] <= at[1] <= box[3]


def actions(board: Board, diag: Diagnosis, box: Box, *, locked: frozenset[str] = frozenset(),
            frozen: Board | None = None, margin: float = 1.0) -> list[Action]:
    """The legal actions on the open pieces, each piece's smallest group first."""
    known = sorted({p.net for p in board.pads if p.net} | {s.net for s in board.segments})
    mate = {a: b for pos, neg, _ in _pairs(board, known) for a, b in ((pos, neg), (neg, pos))}
    held = _segment_keys(frozen) if frozen is not None else set()
    held_vias = {_key(p.at) for p in frozen.pads if p.via} if frozen is not None else set()
    out = []
    for f in diag.findings:
        piece = tuple(f"{t.ref}@{t.at[0]:.3f},{t.at[1]:.3f}" for t in f.terminals)
        for owner in sorted({b.owner for b in f.blockers if b.cuts and not b.owner.startswith("<")}):
            group = tuple(sorted({owner, mate[owner]} if owner in mate else {owner}))
            if set(group) & locked:
                continue
            boxes = [b.box for b in f.blockers if b.owner in group]
            area = (max(box[0], min(b[0] for b in boxes) - margin), max(box[1], min(b[1] for b in boxes) - margin),
                    min(box[2], max(b[2] for b in boxes) + margin), min(box[3], max(b[3] for b in boxes) + margin))
            segs = [s for s in board.segments if s.net in group and box_gap(s.shape.box, area) <= 0]
            if any((s.layer, *sorted((_key(s.a), _key(s.b)))) in held for s in segs) or any(
                    p.via and p.net in group and _in(p.at, area) and _key(p.at) in held_vias for p in board.pads):
                continue
            if segs:
                out.append(Action(f.net, piece, group, area, round(sum(s.length for s in segs), 6)))
    return sorted(out, key=lambda a: (len(a.group), a.copper, a.key))


def _rip(board: Board, action: Action) -> list[dict[str, Any]]:
    """Remove edits for the group's segments that reach into the area and its vias inside it."""
    group = set(action.group)
    edits = [{"op": "remove", "net": s.net, "layer": board.layer_name(s.layer), "points": [list(s.a), list(s.b)]}
             for s in board.segments if s.net in group and box_gap(s.shape.box, action.area) <= 0]
    for net in action.group:
        vias = [list(p.at) for p in board.pads if p.via and p.net == net and _in(p.at, action.area)]
        if vias:
            edits.append({"op": "remove", "net": net, "vias": vias})
    return edits


def attempt(board: Board, box: Box, action: Action, *, rules: Path | None = None, policy: Policy | None = None,
            budget: int = 400_000, max_tries: int = 8, incumbent: Snapshot | None = None) -> dict[str, Any]:
    """One rip-up and re-route: {"accepted", "reason", "done", "board"}; a refusal returns `board` itself."""
    before = incumbent if incumbent is not None else Snapshot(board, rules)
    base = policy or Policy()
    ripped = apply(board, _rip(board, action))
    adds: list[dict[str, Any]] = []
    for nets in ([action.net], list(action.group)):
        routes, _left = route(apply(ripped, adds), nets, box, rules=rules, policy=base, budget=budget,
                              max_tries=max_tries, partial=True)
        adds += [_edit(r, base) for r in routes]
    after = Snapshot(apply(ripped, adds), rules)
    scope = [action.net, *action.group]
    plan = guarded_route(before, after, adds, box, scope, [], base.width)
    was, now = completed(before), completed(after)
    if plan.rejected:
        first = plan.review["issues"][0]
        reason = f"guard: {first['gate']} {', '.join(first['objects'])} {first['message']}"
    elif _lost_connections(before, after):
        reason = "a connection made before is open"
    elif now <= was:
        reason = f"{now} connections, not more than {was}"
    elif untouched_digest(board, scope, box) != untouched_digest(after.board, scope, box):
        reason = "copper outside the open net and the group changed"
    else:
        return {"accepted": True, "reason": "accepted", "done": now, "board": after.board}
    return {"accepted": False, "reason": reason, "done": was, "board": board}


def repair(board: Board, box: Box, nets: list[str] | None = None, *, rules: Path | None = None,
           policy: Policy | None = None, locked: frozenset[str] = frozenset(), frozen: Board | None = None,
           attempts: int = 8, seconds: float = 300.0, budget: int = 400_000, max_tries: int = 8,
           margin: float = 1.0) -> Repair:
    """Repair the board in turn until a stop reason. A (revision, action) already tried is not tried again; when
    every legal action on the revision was, the loop stops. `seconds` is checked between attempts."""
    start = time.monotonic()
    inc = Snapshot(board, rules)
    done = completed(inc)
    seen: set[tuple] = set()
    tried: list[dict[str, Any]] = []
    legal: list[Action] | None = None
    while True:
        if len(tried) >= attempts or time.monotonic() - start >= seconds:
            stop = "budget"
            break
        if legal is None:
            diag = diagnose(inc.board, box, nets, rules=rules, policy=policy)
            if not diag.findings:
                stop = "no open connections"
                break
            legal = actions(inc.board, diag, box, locked=locked, frozen=frozen, margin=margin)
        if not legal:
            stop = "no legal action"
            break
        rev = revision(inc.board)
        todo = [a for a in legal if (rev, a.key) not in seen]
        if not todo:
            stop = "repeated state"
            break
        action = todo[0]
        seen.add((rev, action.key))
        t0 = time.monotonic()
        out = attempt(inc.board, box, action, rules=rules, policy=policy, budget=budget, max_tries=max_tries,
                      incumbent=inc)
        tried.append({"revision": rev, "action": action.key, "accepted": out["accepted"], "reason": out["reason"],
                      "seconds": round(time.monotonic() - t0, 3)})
        if out["accepted"]:
            inc, done, legal = Snapshot(out["board"], rules), out["done"], None
    return Repair(inc.board, done, stop, tried)


def _child() -> None:
    """Run one pickled call (fn, args, kwargs) under an address-space cap; argv: input, output, megabytes."""
    import resource

    src, dst, mb = sys.argv[1], sys.argv[2], int(sys.argv[3])
    resource.setrlimit(resource.RLIMIT_AS, (mb << 20, mb << 20))
    try:
        with open(src, "rb") as f:
            fn, args, kwargs = pickle.load(f)
        result = {"status": "done", "value": fn(*args, **kwargs)}
    except MemoryError:
        result = {"status": "memory", "reason": f"memory cap of {mb} MB exceeded"}
    except Exception as exc:  # the outcome must record any failure
        result = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
    with open(dst, "wb") as f:
        pickle.dump(result, f)


def run_workers(calls: list[tuple[Any, tuple, dict[str, Any]]], *, workers: int = 2, memory_mb: int = 2048,
                seconds: float = 120.0) -> list[dict[str, Any]]:
    """Each picklable call (fn, args, kwargs) in its own process, at most `workers` at once, in the calls' order.
    Per call {"status": "done", "value"} or {"status": "timeout" | "memory" | "error", "reason"}."""
    src = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONHASHSEED="0", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
               PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])))
    outs: list[dict[str, Any]] = [{} for _ in calls]
    with tempfile.TemporaryDirectory() as tmp:
        waiting, running = list(range(len(calls))), {}
        while waiting or running:
            while waiting and len(running) < workers:
                k = waiting.pop(0)
                path = Path(tmp, str(k))
                path.with_suffix(".in").write_bytes(pickle.dumps(calls[k]))
                with open(path.with_suffix(".err"), "wb") as err:
                    proc = subprocess.Popen(
                        [sys.executable, "-c", "from makepcb.route_repair import _child; _child()",
                         str(path.with_suffix(".in")), str(path.with_suffix(".out")), str(memory_mb)],
                        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
                running[k] = (proc, time.monotonic(), path)
            for k, (proc, t0, path) in list(running.items()):
                if proc.poll() is None:
                    if time.monotonic() - t0 < seconds:
                        continue
                    proc.kill()
                    proc.wait()
                    outs[k] = {"status": "timeout", "reason": f"no result within {seconds} s; the worker was killed"}
                elif path.with_suffix(".out").exists():
                    outs[k] = pickle.loads(path.with_suffix(".out").read_bytes())
                else:
                    tail = path.with_suffix(".err").read_text(errors="replace").strip().splitlines()[-1:] or [""]
                    outs[k] = {"status": "error", "reason": f"worker exited {proc.returncode}: {tail[0]}"}
                del running[k]
            time.sleep(0.05)
    return outs


def best(outcomes: list[dict[str, Any]], keys: list[tuple]) -> int | None:
    """The accepted outcome with the most connections, ties to the smallest key; None when none was accepted."""
    ok = [k for k, o in enumerate(outcomes) if o.get("status") == "done" and o["value"]["accepted"]]
    return min(ok, key=lambda k: (-outcomes[k]["value"]["done"], keys[k]), default=None)


def alternatives(board: Board, box: Box, nets: list[str] | None = None, *, rules: Path | None = None,
                 policy: Policy | None = None, locked: frozenset[str] = frozenset(), frozen: Board | None = None,
                 budget: int = 400_000, max_tries: int = 8, margin: float = 1.0, workers: int = 2,
                 memory_mb: int = 2048, seconds: float = 120.0) -> tuple[Board, list[dict[str, Any]]]:
    """Every legal action on the board tried in its own process; the best accepted board, or `board` itself, and
    each action's outcome (its "action" key added, the board left out)."""
    legal = actions(board, diagnose(board, box, nets, rules=rules, policy=policy), box, locked=locked,
                    frozen=frozen, margin=margin)
    kw = {"rules": rules, "policy": policy, "budget": budget, "max_tries": max_tries}
    outs = run_workers([(attempt, (board, box, a), kw) for a in legal], workers=workers, memory_mb=memory_mb,
                       seconds=seconds)
    k = best(outs, [a.key for a in legal])
    chosen = board if k is None else outs[k]["value"]["board"]
    report = [{"action": a.key, "status": o["status"], **({key: v for key, v in o["value"].items() if key != "board"}
                                                          if o["status"] == "done" else {"reason": o["reason"]})}
              for a, o in zip(legal, outs)]
    return chosen, report
