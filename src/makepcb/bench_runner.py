"""Bounded, reproducible benchmark trials: one JSONL row per board, arm and seed.

    makepcb-bench run <manifest.json> --results <trials.jsonl>
    makepcb-bench hash <board>       # the two hashes a manifest entry needs
    makepcb-bench doctor             # what this machine can run, and what it cannot

Every board's bytes, semantic hash and rules are checked before any trial starts; one
mismatch refuses the whole run. Arm A, the current makePCB CPU router, runs in a child
process under the manifest's timeout and memory cap. Arms this runner cannot run are
recorded as not_run with the reason, never as a result. Rows are appended under an
exclusive lock and a trial already in the results file is skipped, so an interrupted
run resumes without duplicates. Status "complete" means the router joined every open
net and its whole-board guard accepted the edits; native DRC is not run (null).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from easyeda_conv.board_reader import Board, read_board
from .diptrace import _copper
from .iteration import rules_digest

SCHEMA = "makepcb.bench.manifest.v1"
TRIAL_SCHEMA = "makepcb.bench.trial.v1"
# Arms of docs/ROUTER_HYBRID_ROADMAP.md section 4; only A runs here.
ARMS = ("A", "B", "C", "D", "E", "F", "G", "Z0", "Z1", "Z2", "L", "P")
STATUSES = ("complete", "partial", "timeout", "rejected", "error", "unsupported", "not_run")
SPLITS = ("train", "validation", "test")
BUDGETS = ("timeout_s", "memory_mb", "attempts", "workers")
TASK = "FULL: route every net in pieces inside the board outline"
_HEX = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9._-]+")


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def semantic_sha256(board: Board) -> str:
    """The board as makePCB reads it: copper, pad shapes, keepouts and routing policy.

    Not XML indentation, attribute or element order, CAD ids or trace direction, so a
    re-saved file of the same design keeps its hash while the byte hash changes.
    """
    def items(counter: Counter) -> list[str]:
        return sorted(json.dumps([key, n], default=sorted) for key, n in counter.items())

    shapes = Counter((p.owner, p.number, repr(p.shape)) for p in board.pads if not p.via)
    keepouts = Counter((sorted(layers) if layers is not None else None, repr(shape))
                       for layers, shape in board.keepouts)
    parts = [items(c) for c in (*_copper(board), shapes, keepouts)] + [board.routing_policy_sha256]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def validate(doc: Any) -> list[str]:
    """Every way the manifest breaks bench/manifest.schema.json; empty when it is valid."""
    errors: list[str] = []

    def keys(obj: Any, where: str, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> bool:
        if not isinstance(obj, dict):
            errors.append(f"{where}: expected an object")
            return False
        errors.extend(f"{where}: missing {k}" for k in required if k not in obj)
        errors.extend(f"{where}: unknown key {k}" for k in obj if k not in required + optional)
        return all(k in obj for k in required)

    def integer(value: Any, minimum: int) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= minimum

    def text(value: Any, pattern: re.Pattern | None = None) -> bool:
        return isinstance(value, str) and bool(value) and (pattern is None or bool(pattern.fullmatch(value)))

    if not keys(doc, "manifest", ("schema", "split_version", "seeds", "arms", "budgets", "boards")):
        return errors
    if doc["schema"] != SCHEMA:
        errors.append(f"schema: expected {SCHEMA}")
    if not text(doc["split_version"]):
        errors.append("split_version: expected a non-empty string")
    seeds, arms = doc["seeds"], doc["arms"]
    if not (isinstance(seeds, list) and seeds and all(integer(s, 0) for s in seeds) and len(set(seeds)) == len(seeds)):
        errors.append("seeds: expected a non-empty list of distinct integers >= 0")
    if not (isinstance(arms, list) and arms and all(a in ARMS for a in arms) and len(set(arms)) == len(arms)):
        errors.append(f"arms: expected a non-empty list of distinct arms from {', '.join(ARMS)}")
    budgets = doc["budgets"]
    if keys(budgets, "budgets", BUDGETS, ("router_seconds",)):
        t = budgets["timeout_s"]
        if not (isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t < float("inf")):
            errors.append("budgets.timeout_s: expected a positive number")
        r = budgets.get("router_seconds")
        # the router's own deadline must leave the trial time to judge and return its partial result
        if "router_seconds" in budgets and not (isinstance(r, (int, float)) and not isinstance(r, bool) and 0 < r
                                                and (not isinstance(t, (int, float)) or r < t)):
            errors.append("budgets.router_seconds: expected a positive number below timeout_s")
        for name, minimum in (("memory_mb", 64), ("attempts", 1), ("workers", 1)):
            if not integer(budgets[name], minimum):
                errors.append(f"budgets.{name}: expected an integer >= {minimum}")
    boards = doc["boards"]
    if not (isinstance(boards, list) and boards):
        errors.append("boards: expected a non-empty list")
        boards = []
    ids: set[str] = set()
    families: dict[str, str] = {}
    for i, b in enumerate(boards):
        where = f"boards[{i}]"
        if not keys(b, where, ("id", "family_id", "split", "path", "sha256", "semantic_sha256", "rules", "locks")):
            continue
        if not text(b["id"], _ID) or b["id"] in ids:
            errors.append(f"{where}.id: expected a unique name of letters, digits, '.', '_', '-'")
        else:
            ids.add(b["id"])
        if not text(b["family_id"]):
            errors.append(f"{where}.family_id: expected a non-empty string")
        elif families.setdefault(b["family_id"], b["split"]) != b["split"]:
            # A family in two splits leaks the held-out boards into tuning.
            errors.append(f"{where}: family {b['family_id']} is in both {families[b['family_id']]} and {b['split']}")
        if b["split"] not in SPLITS:
            errors.append(f"{where}.split: expected one of {', '.join(SPLITS)}")
        if not text(b["path"]):
            errors.append(f"{where}.path: expected a non-empty string")
        for name in ("sha256", "semantic_sha256"):
            if not text(b[name], _HEX):
                errors.append(f"{where}.{name}: expected 64 lowercase hex digits")
        rules = b["rules"]
        if rules is not None and keys(rules, f"{where}.rules", ("path", "sha256")):
            if not text(rules["path"]) or not text(rules["sha256"], _HEX):
                errors.append(f"{where}.rules: expected a path and its 64-hex sha256")
        locks = b["locks"]
        if not (isinstance(locks, list) and all(text(n) for n in locks) and len(set(locks)) == len(locks)):
            errors.append(f"{where}.locks: expected a list of distinct net names")
    return errors


def load_manifest(path: Path) -> dict[str, Any]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    errors = validate(doc)
    if errors:
        raise ValueError(f"invalid manifest {path}: " + "; ".join(errors))
    return doc


def verify_inputs(doc: dict[str, Any], base: Path) -> list[dict[str, Any]]:
    """Each board with its resolved files; refuse the run on the first input that is not the one recorded."""
    boards = []
    for b in doc["boards"]:
        path = base / b["path"]
        if file_sha256(path) != b["sha256"]:
            raise ValueError(f"board {b['id']}: {path} bytes do not match the manifest sha256")
        board = read_board(path)
        if semantic_sha256(board) != b["semantic_sha256"]:
            raise ValueError(f"board {b['id']}: makePCB reads {path} differently from the manifest semantic_sha256")
        rules = base / b["rules"]["path"] if b["rules"] else None
        if rules is not None and rules_digest(rules) != b["rules"]["sha256"]:
            raise ValueError(f"board {b['id']}: rules {rules} do not match the manifest sha256")
        nets = {p.net for p in board.pads if p.net} | {s.net for s in board.segments}
        missing = sorted(set(b["locks"]) - nets)
        if missing:
            raise ValueError(f"board {b['id']}: locked nets not on the board: {missing}")
        boards.append({**b, "file": path, "rules_file": rules})
    return boards


def _key(row: dict[str, Any]) -> tuple:
    return row["board_id"], row["arm"], row["seed"]


def _rows(data: bytes) -> list[dict[str, Any]]:
    rows = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line torn by a crash is no record; its trial runs again
        if isinstance(row, dict):
            rows.append(row)
    return rows


def append_row(results: Path, row: dict[str, Any]) -> bool:
    """Append one row under an exclusive lock unless its trial is already recorded; False when it was."""
    with open(results, "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
        f.seek(0)
        data = f.read()
        old = _rows(data)
        if any(r.get("manifest_sha256") != row["manifest_sha256"] for r in old):
            raise ValueError(f"{results} holds trials of another manifest; use a new results file")
        if any(_key(r) == _key(row) for r in old):
            return False
        line = json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        os.write(f.fileno(), (b"\n" if data and not data.endswith(b"\n") else b"") + line)
        os.fsync(f.fileno())
    return True


def _child() -> None:
    """Run one arm A trial; the spec on stdin, the result as JSON on stdout."""
    import resource

    spec = json.load(sys.stdin)
    cap = spec["memory_mb"] << 20
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    out: dict[str, Any] = {"nets_requested": None, "nets_left": None, "edits": None, "route_s": None, "document": None}
    try:
        from .router import Search, plan_route

        board = read_board(Path(spec["board"]))
        if not board.outline:
            raise ValueError("board has no outline to route inside")
        xs, ys = [p[0] for p in board.outline], [p[1] for p in board.outline]
        start = time.monotonic()
        rules = Path(spec["rules"]) if spec["rules"] else None
        plan, nets, left = plan_route(board, (min(xs), min(ys), max(xs), max(ys)), rules=rules,
                                      max_tries=spec["attempts"], search=Search(seconds=spec.get("router_seconds")))
        out.update(route_s=round(time.monotonic() - start, 3), nets_requested=len(nets), nets_left=len(left),
                   edits=len(plan.edits), document=plan.document())
        touched = sorted({e["net"] for e in plan.edits if e.get("net") in spec["locks"]})
        if not nets:  # complete with nothing asked would inflate strict completion
            out.update(status="unsupported", reasons=["nothing to route"])
        elif plan.rejected:
            out.update(status="rejected", reasons=[f"{i['gate']} {', '.join(i['objects'])}: {i['message']}"
                                                   for i in plan.review["issues"]])
        elif touched:
            out.update(status="rejected", reasons=[f"edits on locked nets {touched}"])
        elif left:
            out.update(status="partial", reasons=[f"left in pieces: {', '.join(left)}"])
        else:
            out.update(status="complete", reasons=[])
    except MemoryError:
        out.update(status="error", reasons=[f"memory budget of {spec['memory_mb']} MB exceeded"], document=None)
    except Exception as exc:  # the row must record any failure, not lose it
        last = (str(exc).strip().splitlines() or [""])[-1]  # numpy's ImportError ends with the cause
        out.update(status="error", reasons=[f"{type(exc).__name__}: {last}"], document=None)
    out["max_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    json.dump(out, sys.stdout)


def _arm_a(spec: dict[str, Any], seed: int, timeout: float) -> dict[str, Any]:
    src = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONHASHSEED=str(seed), OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
               MKL_NUM_THREADS="1", PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])))
    try:
        proc = subprocess.run([sys.executable, "-c", "from makepcb.bench_runner import _child; _child()"],
                              input=json.dumps(spec), capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "reasons": [f"no result within {timeout} s; the child was killed"]}
    try:
        return json.loads(proc.stdout)
    except ValueError:
        tail = proc.stderr.strip().splitlines()[-1:] or ["no output"]
        return {"status": "error", "reasons": [f"child exited {proc.returncode}: {tail[0]}"]}


def _trial(board: dict[str, Any], arm: str, seed: int, doc: dict[str, Any], manifest_sha: str,
           versions: dict[str, Any], artifacts: Path) -> dict[str, Any]:
    budgets = doc["budgets"]
    row = {"schema": TRIAL_SCHEMA, "manifest_sha256": manifest_sha, "split_version": doc["split_version"],
           "board_id": board["id"], "family_id": board["family_id"], "split": board["split"],
           "board_sha256": board["sha256"], "semantic_sha256": board["semantic_sha256"],
           "rules_sha256": board["rules"]["sha256"] if board["rules"] else None, "locks": board["locks"],
           "arm": arm, "seed": seed, "task": TASK, "device": "cpu" if arm == "A" else None, "versions": versions,
           "budgets": budgets, "status": "not_run", "reasons": [f"arm {arm} is not implemented in this runner"],
           "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "wall_s": None,
           "route_s": None, "max_rss_mb": None, "nets_requested": None, "nets_left": None, "edits": None,
           "native_drc": None, "artifacts": {}}
    if arm != "A":
        return row
    spec = {"board": str(board["file"]), "rules": str(board["rules_file"]) if board["rules_file"] else None,
            "locks": board["locks"], "attempts": budgets["attempts"], "memory_mb": budgets["memory_mb"],
            "router_seconds": budgets.get("router_seconds")}
    start = time.monotonic()
    result = _arm_a(spec, seed, budgets["timeout_s"])
    row["wall_s"] = round(time.monotonic() - start, 3)
    document = result.pop("document", None)
    row.update({k: v for k, v in result.items() if k in row})
    if document is not None:
        artifacts.mkdir(parents=True, exist_ok=True)
        out = artifacts / f"{board['id']}-{arm}-{seed}.edits.json"
        out.write_text(json.dumps(document, indent=1), encoding="utf-8")
        # relative to the results file, so the results folder can move as a whole
        row["artifacts"] = {"edits": {"path": str(out.relative_to(artifacts.parent)), "sha256": file_sha256(out)}}
    return row


def run(manifest: Path, results: Path, log: Any = print) -> list[dict[str, Any]]:
    """Run every trial not yet in `results`; return the rows appended by this call."""
    doc = load_manifest(manifest)
    boards = verify_inputs(doc, manifest.parent)
    manifest_sha = file_sha256(manifest)
    old = _rows(results.read_bytes()) if results.exists() else []
    if any(r.get("manifest_sha256") != manifest_sha for r in old):
        raise ValueError(f"{results} holds trials of another manifest; use a new results file")
    done = {_key(r) for r in old}
    todo = [(b, arm, seed) for b in boards for arm in doc["arms"] for seed in doc["seeds"]
            if (b["id"], arm, seed) not in done]
    versions = {name: info["version"] for name, info in _versions().items()}
    artifacts = results.parent / f"{results.stem}.artifacts"
    appended = []
    with ThreadPoolExecutor(doc["budgets"]["workers"]) as pool:  # threads only wait on child processes
        for row in pool.map(lambda t: _trial(*t, doc, manifest_sha, versions, artifacts), todo):
            if append_row(results, row):
                appended.append(row)
                log(f"{row['board_id']} {row['arm']} seed {row['seed']}: {row['status']} {'; '.join(row['reasons'])}")
    log(f"{len(appended)} trials appended, {len(done)} already in {results}")
    return appended


def _command(cmd: list[str], timeout: float = 60) -> dict[str, Any]:
    """The first output line of a version command; unavailable with the reason when it cannot run."""
    exe = shutil.which(cmd[0])
    if exe is None:
        return {"available": False, "version": None, "reason": f"{cmd[0]} not on PATH"}
    try:
        proc = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "version": None, "reason": f"{cmd[0]}: {exc}"}
    lines = (proc.stdout + proc.stderr).strip().splitlines() or [""]
    if proc.returncode:
        return {"available": False, "version": None, "reason": f"{' '.join(cmd)} exited {proc.returncode}: {lines[0]}"}
    return {"available": True, "version": lines[0], "path": exe}


def _versions() -> dict[str, dict[str, Any]]:
    """The versions every trial row records: interpreter, numpy and the makePCB source revision."""
    out: dict[str, dict[str, Any]] = {"python": {"available": True, "version": sys.version.split()[0],
                                                 "path": sys.executable}}
    try:
        import numpy
        out["numpy"] = {"available": True, "version": numpy.__version__}
    except Exception as exc:  # a broken install is a finding, not a crash
        out["numpy"] = {"available": False, "version": None, "reason": str(exc)}
    repo = str(Path(__file__).resolve().parents[2])
    sha = _command(["git", "-C", repo, "rev-parse", "HEAD"])
    if sha["available"]:
        # untracked modules under src run too, so they count as uncommitted
        dirty = _command(["git", "-C", repo, "status", "--porcelain", "--", "src"])
        if dirty["available"] and dirty["version"]:
            sha["version"] += "+uncommitted"
        elif not dirty["available"]:
            sha.update(available=False, reason=dirty["reason"])
    out["makepcb"] = sha
    return out


_TORCH = """import json, torch
gpu = torch.cuda.is_available()
print(json.dumps({"torch": torch.__version__, "cuda": torch.version.cuda, "hip": getattr(torch.version, "hip", None),
                  "device": torch.cuda.get_device_name(0) if gpu else None}))"""


def doctor() -> dict[str, dict[str, Any]]:
    """What this machine can run. Unavailable carries the reason; nothing is guessed or assumed."""
    out = _versions()
    try:
        model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), None)
    except OSError:
        model = None
    out["cpu"] = {"available": True, "version": model or platform.processor() or platform.machine(),
                  "cores": os.cpu_count()}
    kicad = _command(["kicad-cli", "version"])
    if not kicad["available"]:
        image = "kicad/kicad:10.0"
        docker = _command(["docker", "image", "inspect", image, "--format", "{{.Id}}"])
        if docker["available"]:
            kicad = _command(["docker", "run", "--rm", image, "kicad-cli", "version"], timeout=180)
            kicad["via"] = f"docker {image}"
        else:
            kicad["reason"] += f"; docker {image}: {docker['reason']}"
    out["kicad"] = kicad
    out["ngspice"] = _command(["ngspice", "--version"])
    out["java"] = _command(["java", "-version"])
    jar = os.environ.get("FREEROUTING_JAR")
    try:
        if not jar:
            raise OSError("FREEROUTING_JAR not set")
        version = f"jar sha256 {file_sha256(Path(jar))}"
        out["freerouting"] = {"available": out["java"]["available"], "version": version, "path": jar,
                              "reason": None if out["java"]["available"] else "java unavailable"}
    except OSError as exc:
        out["freerouting"] = {"available": False, "version": None, "reason": str(exc)}
    out["diptrace_mcp"] = _command(["diptrace-mcp", "--version"])
    try:
        proc = subprocess.run([sys.executable, "-c", _TORCH], capture_output=True, text=True, timeout=120)
        info = json.loads(proc.stdout) if proc.returncode == 0 else None
        reason = None if info else (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        info, reason = None, str(exc)
    out["torch"] = ({"available": True, "version": info["torch"], "cuda": info["cuda"], "hip": info["hip"]}
                    if info else {"available": False, "version": None, "reason": reason})
    out["gpu"] = ({"available": True, "version": info["device"], "backend": "rocm" if info["hip"] else "cuda"}
                  if info and info["device"] else
                  {"available": False, "version": None,
                   "reason": "torch sees no GPU device" if info else f"torch unavailable: {reason}"})
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-bench", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run_cmd = sub.add_parser("run", help="run the trials of a manifest not yet in the results file")
    run_cmd.add_argument("manifest", type=Path)
    run_cmd.add_argument("--results", type=Path, required=True, help="the trials, JSONL, appended")
    hash_cmd = sub.add_parser("hash", help="print a board's byte and semantic sha256")
    hash_cmd.add_argument("board", type=Path)
    sub.add_parser("doctor", help="report the tools and devices this machine has, as JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            run(args.manifest, args.results)
        elif args.command == "hash":
            print(json.dumps({"sha256": file_sha256(args.board), "semantic_sha256": semantic_sha256(read_board(args.board))}))
        else:
            print(json.dumps(doctor(), indent=1))
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
