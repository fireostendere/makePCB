"""Write a saved board proposal in a separate process, resuming only verified prefixes."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import diptrace
from easyeda_conv.board_reader import Board, read_board
from .cleanup import apply
from .iteration import SCHEMA, Plan, Snapshot, proposal_digest, rules_digest
from easyeda_conv.xml_load import read_bytes

MAX_PLAN_BYTES = 8 * 1024 * 1024  # DipTrace MCP apply_trace_edits limit


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ends(edits: list[dict], size: int, ends: list[int] | None) -> list[int]:
    n = len(edits)
    if ends is not None:
        if not ends or ends[-1] != n or any(a >= b for a, b in zip([0] + ends, ends)):
            raise ValueError("--batch-ends must increase from >0 through the total edit count")
        return ends
    if size < 1:
        raise ValueError("--batch-size must be positive")
    if n > size and any(e.get("op") in ("remove", "move") for e in edits):
        raise ValueError("use explicit --batch-ends to keep dependent rip-up/move edits together, "
                         "or --batch-size at least the total edit count")
    return list(range(size, n, size)) + ([n] if n else [])


def _resume(directory: Path, job: str, ends: list[int]) -> tuple[int, Path | None]:
    """Each completed prefix is one immutable XML file; incomplete writes are never resumed."""
    directory.mkdir(mode=0o700, exist_ok=True)
    entries = sorted(path for path in directory.iterdir() if not path.name.startswith(".makepcb-"))
    for i, path in enumerate(entries):
        if (i >= len(ends) or path.is_symlink() or not path.is_file()
                or not path.name.startswith(f"{ends[i]:05d}-{job}-") or path.suffix != ".partial"):
            raise ValueError("stale or unexpected checkpoint; use a fresh --checkpoint directory")
    return (ends[len(entries) - 1], entries[-1]) if entries else (0, None)


def _model(board: Board, edits: list[dict], offset: int) -> Board:
    try:
        return apply(board, edits)
    except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"edits [{offset}:{offset + len(edits)}] do not replay on the board: {exc}") from exc


def apply_saved(source: Path, plan: Path, destination: Path, checkpoint: Path, *,
                batch_size: int = 32, batch_ends: list[int] | None = None, timeout: int = 300,
                source_sha256: str | None = None, command: list[str] | None = None,
                rules: Path | None = None) -> str:
    """Commit ordered batches on copies. Only the full verified result can become a candidate."""
    if timeout < 1 or timeout > 86400 or command == []:
        raise ValueError("use a timeout in 1..86400 seconds and a nonempty MCP command")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"candidate already exists: {destination}")
    if checkpoint.is_symlink() or any(path.resolve().is_relative_to(checkpoint.resolve())
                                      for path in (source, plan, destination, rules) if path is not None):
        raise ValueError("keep source, plan and candidate outside the dedicated checkpoint directory")

    raw = read_bytes(plan, MAX_PLAN_BYTES)
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise ValueError(f"expected a {SCHEMA} proposal object, not a bare edit list")
    edits = doc.get("edits")
    if not isinstance(edits, list) or len(edits) > 10_000 or not all(isinstance(e, dict) for e in edits):
        raise ValueError("expected a list of at most 10,000 edits")
    ends = _ends(edits, batch_size, batch_ends)
    board = read_board(source)  # never trust the path embedded in the JSON
    sha = board.source_sha256
    if "source_sha256" not in doc and source_sha256 is None:
        raise ValueError("legacy proposal: supply the original --source-sha256 from planning")
    if doc.get("source_sha256", sha) != sha or source_sha256 not in (None, sha):
        raise ValueError("the source board changed after planning")
    policy = board.routing_policy_sha256
    rules_hash = rules_digest(rules)
    if doc.get("rules_sha256") != rules_hash:
        raise ValueError("external rules changed after planning; use --rules with the original file")
    if any(key in doc for key in ("rules_sha256", "routing_policy_sha256", "proposal_sha256", "review")):
        review = doc.get("review")
        if (doc.get("routing_policy_sha256") != policy or "rules_sha256" not in doc
                or doc.get("proposal_sha256") != proposal_digest(sha, policy, rules_hash, edits, review)):
            raise ValueError("proposal changed after planning; regenerate the plan")
        if review is not None and (not isinstance(review, dict) or review.get("rejected") is not False):
            raise ValueError("cannot apply a rejected proposal")

    plan_hash = _sha(raw)
    identity = ["makepcb.apply.v1", sha, plan_hash, ends, command, diptrace.private_environment(Path("."))]
    job = _sha(json.dumps(identity, sort_keys=True).encode())
    start, previous = _resume(checkpoint, job, ends)
    expected = board
    current = Snapshot(board)
    if previous is not None:
        expected = _model(expected, edits[:start], 0)
        board = read_board(previous)
        if (previous.name != f"{start:05d}-{job}-{board.source_sha256}.partial"
                or board.routing_policy_sha256 != policy or diptrace._copper(board) != diptrace._copper(expected)):
            raise ValueError("checkpoint readback does not match the verified prefix")
        current = Snapshot(board)
        print(f"Resuming after {start}/{len(edits)} verified edits", flush=True)

    del board, raw
    for end in ends:
        if end <= start:
            continue
        batch = edits[start:end]
        expected = _model(expected, batch, start)
        proposal = Plan(current, Snapshot(expected), batch)
        try:
            with TemporaryDirectory(prefix=".makepcb-", dir=checkpoint) as folder:
                staged = Path(folder) / "batch.dipxml"
                digest = diptrace.candidate(proposal, staged, command, timeout=timeout)
                saved = checkpoint / f"{end:05d}-{job}-{digest}.partial"
                os.link(staged, saved)
            current = Snapshot(read_board(saved))
            if current.board.source_sha256 != digest:
                raise ValueError("checkpoint changed during write")
        except (OSError, ValueError) as exc:
            raise ValueError(f"edits [{start}:{end}] refused (MCP edit 0 = plan edit {start}): {exc}") from exc
        print(f"Verified {end}/{len(edits)} edits: {digest}", flush=True)
        start = end

    if (_sha(read_bytes(source)) != sha or _sha(read_bytes(plan, MAX_PLAN_BYTES)) != plan_hash
            or rules_digest(rules) != rules_hash):
        raise ValueError("source board, plan or rules changed during apply")
    # The no-op path rechecks the verified bytes and atomically links a *copy*, never a checkpoint.
    return diptrace.candidate(Plan(current, current, []), destination)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="makepcb-apply", description=__doc__)
    parser.add_argument("source", type=Path, help="original DipTrace XML board")
    parser.add_argument("--plan", type=Path, required=True, help=f"saved {SCHEMA} proposal")
    parser.add_argument("--candidate", type=Path, required=True, help="new output XML, never overwritten")
    parser.add_argument("--checkpoint", type=Path, required=True, help="private directory for this run and retries")
    parser.add_argument("--source-sha256", help="original planning hash for legacy proposals only")
    parser.add_argument("--rules", type=Path, help="the same external rules as at planning, if any")
    batches = parser.add_mutually_exclusive_group()
    batches.add_argument("--batch-size", type=int, default=32, help="edits per transaction (default 32)")
    batches.add_argument("--batch-ends", help="comma-separated cumulative counts for dependency-safe boundaries")
    parser.add_argument("--timeout", type=int, default=300, help="seconds per MCP process (default 300)")
    parser.add_argument("--diptrace-stdio", nargs=argparse.REMAINDER, help="MCP command and args, last option")
    args = parser.parse_args(argv)
    try:
        ends = None if args.batch_ends is None else [int(n) for n in args.batch_ends.split(",")]
        digest = apply_saved(args.source, args.plan, args.candidate, args.checkpoint, batch_size=args.batch_size,
                             batch_ends=ends, timeout=args.timeout, source_sha256=args.source_sha256,
                             command=args.diptrace_stdio, rules=args.rules)
        print(f"Candidate (not acceptance): {args.candidate} SHA-256 {digest}")
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
