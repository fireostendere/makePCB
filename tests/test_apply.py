"""Board write retries are not partial deliveries or opportunities to drop an edit."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from makepcb import cleanup, diptrace
from makepcb.apply import apply_saved, main
from easyeda_conv.board_reader import read_board
from makepcb.iteration import SCHEMA, Snapshot
from makepcb.synthetic import Pcb


def _job(tmp_path, n=3):
    pcb = Pcb()
    for i in range(n):
        pcb.trace(f"N{i}", [(1, 1), (3, 1, 0, 0.25), (3, 4, 0, 0.25)])
    source = pcb.write(tmp_path)
    edits = [{"net": net, "layer": "Top", "width": 0.25,
              "old": [[1, 1], [3, 1], [3, 4]], "new": [[1, 1], [3, 4]]} for net in pcb.nets]
    proposal = tmp_path / "edits.json"
    proposal.write_text(json.dumps({"schema": SCHEMA, "edits": edits, "board": "ignored.dipxml",
                                    "source_sha256": read_board(source).source_sha256}))
    return source, proposal, tmp_path / "output.dipxml", tmp_path / "progress"


def _adapter(monkeypatch, stop=None):
    calls = []

    async def write(plan, work, board, command, timeout):
        assert board.parent == work and read_board(board).source_sha256 == plan.before.board.source_sha256
        calls.append([e["net"] for e in plan.edits])
        pcb = Pcb()
        for segment in plan.after.board.segments:
            pcb.trace(segment.net, [segment.a, (*segment.b, segment.layer, segment.width)])
        board.write_bytes(pcb.xml())
        if len(calls) == stop:
            raise TimeoutError  # died after writing XML but before confirming the commit
        return hashlib.sha256(board.read_bytes()).hexdigest()

    monkeypatch.setattr(diptrace, "_apply", write)
    return calls


def test_interrupted_write_retries_only_unverified_suffix(tmp_path, monkeypatch):
    job = source, proposal, output, state = _job(tmp_path)
    initial = source.read_bytes()
    calls = _adapter(monkeypatch, stop=2)
    with pytest.raises(ValueError, match=r"\[1:3\].*timed out"):
        apply_saved(*job, batch_ends=[1, 3])
    assert len(list(state.glob("*.partial"))) == 1 and not output.exists()
    assert source.read_bytes() == initial
    digest = apply_saved(*job, batch_ends=[1, 3], timeout=600)
    assert calls == [["N0"], ["N1", "N2"], ["N1", "N2"]]
    expected = cleanup.apply(read_board(source), json.loads(proposal.read_text())["edits"])
    assert diptrace._copper(read_board(output)) == diptrace._copper(expected)
    assert digest == hashlib.sha256(output.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        apply_saved(*job, batch_ends=[1, 3])
    # A crash after the last checkpoint but before publication needs no CAD transaction.
    another = tmp_path / "another.dipxml"
    assert apply_saved(source, proposal, another, state, batch_ends=[1, 3]) == digest
    assert len(calls) == 3 and not another.samefile(output) and source.read_bytes() == initial


@pytest.mark.parametrize("stale", ["board", "plan", "partition", "policy", "source-hash", "copper"])
def test_do_not_resume_stale_or_corrupt_checkpoint(tmp_path, monkeypatch, stale):
    job = source, proposal, output, state = _job(tmp_path)
    calls = _adapter(monkeypatch, stop=2)
    with pytest.raises(ValueError, match="timed out"):
        apply_saved(*job, batch_size=1)
    partial, = state.glob("*.partial")
    if stale == "board":
        source.write_bytes(source.read_bytes() + b"\n")
    elif stale == "plan":
        proposal.write_text(proposal.read_text() + " ")
    elif stale == "policy":
        monkeypatch.setenv("DIPTRACE_MCP_POLICY", "read_only")
    elif stale == "source-hash":
        partial.write_bytes(partial.read_bytes() + b"\n")
    elif stale == "copper":
        # Even a consistent file/digest pair cannot stand for the wrong edit prefix.
        partial.write_bytes(source.read_bytes())
        partial.rename(state / f"{partial.stem.rsplit('-', 1)[0]}-{read_board(source).source_sha256}.partial")
    with pytest.raises(ValueError, match="changed after planning|checkpoint"):
        apply_saved(*job, batch_size=2 if stale == "partition" else 1)
    assert len(calls) == 2 and not output.exists()


def test_readback_mismatch_never_becomes_checkpoint(tmp_path, monkeypatch):
    job = source, proposal, output, state = _job(tmp_path)

    async def dishonest(plan, *args):
        return plan.before.board.source_sha256

    monkeypatch.setattr(diptrace, "_apply", dishonest)
    with pytest.raises(ValueError, match="readback"):
        apply_saved(*job)
    assert not list(state.iterdir()) and not output.exists()


def test_dependent_edits_are_not_split_or_skipped(tmp_path, monkeypatch):
    job = source, proposal, output, state = _job(tmp_path)
    calls = _adapter(monkeypatch)
    doc = json.loads(proposal.read_text())
    remove = {"op": "remove", "net": "N1", "layer": "Top", "points": [[1, 1], [3, 1]]}
    doc["edits"] = [doc["edits"][0], remove, remove]  # second removal is stale
    proposal.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="dependent"):
        apply_saved(*job, batch_size=2)
    for bad in ([1, 2], [1, 1, 3], [0, 3]):
        with pytest.raises(ValueError, match="increase"):
            apply_saved(*job, batch_ends=bad)
    with pytest.raises(ValueError, match=r"\[1:3\].*N1.*not on the board"):
        apply_saved(*job, batch_ends=[1, 3])
    assert calls == [["N0"]] and not output.exists() and len(list(state.glob("*.partial"))) == 1


def test_legacy_noop_and_output_collision(tmp_path):
    source, proposal, output, state = _job(tmp_path, n=0)
    doc = json.loads(proposal.read_text())
    digest = doc.pop("source_sha256")
    proposal.write_text(json.dumps(doc))
    args = [str(source), "--plan", str(proposal), "--candidate", str(output), "--checkpoint", str(state)]
    assert main(args) == 2 and not output.exists()
    assert main(args + ["--source-sha256", digest]) == 0 and output.read_bytes() == source.read_bytes()
    assert main(args + ["--source-sha256", digest]) == 2


def test_real_mcp_checkpoints_match_planned_copper(tmp_path):
    command = os.environ.get("MAKEPCB_TEST_DIPTRACE_MCP")
    if not command:
        pytest.skip("set MAKEPCB_TEST_DIPTRACE_MCP to an absolute diptrace-mcp executable with geometry")
    path = Path(__file__).parent / "fixtures" / "attiny85-arduino-clone-pcb.dipxml"
    proposal, output, state = tmp_path / "plan.json", tmp_path / "new.dipxml", tmp_path / "state"
    plan = cleanup.plan_cleanup(read_board(path))
    proposal.write_text(json.dumps(plan.document()))
    assert len(plan.edits) > 1
    ends = f"{len(plan.edits) // 2},{len(plan.edits)}"
    assert main([str(path), "--plan", str(proposal), "--candidate", str(output),
                 "--checkpoint", str(state), "--batch-ends", ends, "--diptrace-stdio", command]) == 0
    assert len(list(state.glob("*.partial"))) == 2
    candidate = Snapshot(read_board(output))
    assert diptrace._copper(candidate.board) == diptrace._copper(plan.after.board)
    assert not (candidate.blockers - plan.before.blockers)


@pytest.mark.parametrize("changed", ["source", "plan", "destination"])
def test_concurrent_changes_do_not_publish_or_overwrite(tmp_path, monkeypatch, changed):
    job = source, proposal, output, state = _job(tmp_path)
    _adapter(monkeypatch)
    write = diptrace._apply

    async def race(*args):
        digest = await write(*args)
        if changed == "destination":
            output.write_bytes(b"created by another process")
        else:
            path = source if changed == "source" else proposal
            path.write_bytes(path.read_bytes() + b"\n")
        return digest

    monkeypatch.setattr(diptrace, "_apply", race)
    with pytest.raises((FileExistsError, ValueError), match="already exists|changed during"):
        apply_saved(*job)
    if changed == "destination":
        assert output.read_bytes() == b"created by another process"
    else:
        assert not output.exists()


def test_real_mcp_refuses_removing_via_on_remaining_run(tmp_path):
    command = os.environ.get("MAKEPCB_TEST_DIPTRACE_MCP")
    if not command:
        pytest.skip("set MAKEPCB_TEST_DIPTRACE_MCP to an absolute diptrace-mcp executable with geometry")
    pcb = Pcb()
    pcb.trace("SIG", [(1, 1), (2, 1, 0, 0.25, "via"), (2, 3, 1, 0.25)])
    source = pcb.write(tmp_path)
    proposal, output, state = tmp_path / "plan.json", tmp_path / "new.dipxml", tmp_path / "state"
    proposal.write_text(json.dumps({"schema": SCHEMA, "source_sha256": read_board(source).source_sha256,
                                    "edits": [{"op": "remove", "net": "SIG", "vias": [[2, 1]]}]}))
    with pytest.raises(ValueError, match=r"\[0:1\].*SIG.*via.*trace point that stays"):
        apply_saved(source, proposal, output, state, command=[command])
    assert not output.exists() and not list(state.iterdir()) and source.read_bytes() == pcb.xml()


def test_real_mcp_large_plan(tmp_path):
    command = os.environ.get("MAKEPCB_TEST_DIPTRACE_MCP")
    if not command:
        pytest.skip("set MAKEPCB_TEST_DIPTRACE_MCP to an absolute diptrace-mcp executable with geometry")
    # Fourteen separated chains of 20 segments each, including chains spanning batches.
    pcb = Pcb(size=(120, 90))
    edits = []
    for i in range(280):
        x, y, net = 3 + (i % 20) * 5, 3 + (i // 20) * 5, f"NET{i // 20}"
        pcb.nets.setdefault(net, [])
        edits.append({"op": "add", "net": net, "width": 0.2, "points": [[x, y], [x + 5, y]], "layers": ["Top"]})
    source = pcb.write(tmp_path)
    proposal, output, state = tmp_path / "plan.json", tmp_path / "new.dipxml", tmp_path / "state"
    board = read_board(source)
    proposal.write_text(json.dumps({"schema": SCHEMA, "source_sha256": board.source_sha256, "edits": edits}))
    digest = apply_saved(source, proposal, output, state, command=[command])
    candidate = read_board(output)
    assert len(list(state.glob("*.partial"))) == 9 and len(candidate.segments) == 280
    assert candidate.source_sha256 == digest and source.read_bytes() == pcb.xml()
    assert diptrace._copper(candidate) == diptrace._copper(cleanup.apply(board, edits))
