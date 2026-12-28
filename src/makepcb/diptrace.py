"""Materialize one proposal through DipTrace MCP in a private workspace, never in place."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from easyeda_conv.board_reader import Board, read_board
from .iteration import Plan
from easyeda_conv.xml_load import read_bytes


def private_environment(work: Path) -> dict[str, str]:
    """Keep the caller's policy and limits, never extra roots, secrets or persistent state."""
    env = {"DIPTRACE_MCP_WORKSPACE": str(work), "DIPTRACE_MCP_STATE_DIR": str(work / "state")}
    for key in ("DIPTRACE_MCP_POLICY", "DIPTRACE_MCP_MAX_DOCUMENT_BYTES",
                "DIPTRACE_MCP_MAX_SCAN_FILES", "DIPTRACE_MCP_MODEL_CACHE_MAX_BYTES"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _copper(board: Board) -> tuple[Counter, ...]:
    """Compare physical copper, not CAD-specific IDs or the direction in which a trace is stored."""
    def key(point):
        return tuple(round(v, 4) for v in point)  # DipTrace's 0.1 µm grid

    segments = Counter((s.net, s.layer, round(s.width, 4), *sorted((key(s.a), key(s.b))))
                       for s in board.segments if s.a != s.b)
    vias = Counter((p.net, key(p.at), round(p.hole, 4), round(p.shape.radius, 4))
                   for p in board.pads if p.via and p.drilled)
    pads = Counter((p.owner, p.number, p.net, p.layers, key(p.at)) for p in board.pads if not p.via)
    return segments, vias, pads


async def _apply(plan: Plan, work: Path, board: Path, command: list[str], timeout: int = 300) -> str:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    edits = work / "edits.json"
    edits.write_text(json.dumps(plan.document()), encoding="utf-8")
    params = StdioServerParameters(command=command[0], args=command[1:], cwd=work,
                                   env=private_environment(work))
    sha = plan.before.board.source_sha256
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        result = await session.call_tool("apply_trace_edits", {
            "path": str(board), "edits_path": str(edits), "dry_run": False, "expected_sha256": sha,
        }, read_timeout_seconds=timedelta(seconds=timeout))
    if result.isError:
        raise ValueError("DipTrace MCP rejected edits: " + " ".join(getattr(c, "text", "") for c in result.content))
    data = result.structuredContent or json.loads(result.content[0].text)
    tx = data.get("transaction", {})
    if (data.get("ok") is not True or data.get("written") is not True or tx.get("status") != "committed"
            or tx.get("source_sha256") != sha or not tx.get("committed_sha256")):
        raise ValueError("DipTrace MCP did not confirm the transaction")
    return tx["committed_sha256"]


def candidate(plan: Plan, destination: Path, command: list[str] | None = None,
              *, timeout: int = 300) -> str:
    """Publish a new XML file only after the committed bytes and geometry match the plan."""
    if destination.exists():
        raise FileExistsError(f"candidate already exists: {destination}")
    if plan.rejected:
        raise ValueError("cannot apply a rejected proposal")
    plan.verify_inputs()
    source = plan.before.board
    data = read_bytes(source.path)
    if hashlib.sha256(data).hexdigest() != source.source_sha256:
        raise ValueError("the source board changed after planning")
    if plan.edits:
        with TemporaryDirectory(prefix="makepcb-") as folder:
            work = Path(folder).resolve()
            board = work / "candidate.dipxml"
            board.write_bytes(data)
            try:
                request = _apply(plan, work, board, command or ["diptrace-mcp"], timeout)
                digest = asyncio.run(asyncio.wait_for(request, timeout))
            except TimeoutError as exc:
                raise ValueError(f"DipTrace MCP timed out after {timeout} seconds") from exc
            except ImportError as exc:
                raise ValueError("install makepcb[mcp] for --candidate") from exc
            except Exception as exc:
                while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
                    exc = exc.exceptions[0]
                raise ValueError(f"DipTrace MCP: {exc}") from exc
            data = read_bytes(board)
            saved = read_board(board)
            if digest != hashlib.sha256(data).hexdigest() or _copper(saved) != _copper(plan.after.board):
                raise ValueError("DipTrace readback differs from the committed plan")
            if saved.routing_policy_sha256 != source.routing_policy_sha256:
                raise ValueError("DipTrace readback changed the board routing policy")
    plan.verify_inputs()
    # Link the complete file into place atomically without replacing a race winner.
    with TemporaryDirectory(prefix=".makepcb-", dir=destination.parent) as folder:
        complete = Path(folder) / "candidate.dipxml"
        complete.write_bytes(data)
        os.link(complete, destination)
    return hashlib.sha256(data).hexdigest()
