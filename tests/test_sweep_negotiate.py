"""Negotiated congestion over the sweep: two nets that want one gap in a wall end up apart and validated; with room
for one only the incumbent comes back, flagged; plateau, round cap and time are told apart; the independent check
rejects overlaps (planted, spacing, via barrels, terminals) whatever the bookkeeping says; only the conflicting group
is re-solved; a round that loses validated connections is rolled back; memory does not grow with connections x
board. The device test runs only where torch sees a GPU."""

import tracemalloc

import numpy as np
import pytest

from makepcb import sweep_negotiate as sn
from makepcb.sweep_negotiate import Connection, Problem, negotiate, validate


def wall(gaps, extra=(), space=0, ny=11, nx=11):
    """One layer, a wall down column 5 open at the rows `gaps`; a: row 3 and b: row 5 must both cross it."""
    free = np.ones((1, ny, nx), bool)
    free[0, :, 5] = False
    free[0, list(gaps), 5] = True
    conns = (Connection("a", "A", ((0, 3, 0),), ((0, 3, 10),)), Connection("b", "B", ((0, 5, 0),), ((0, 5, 10),)))
    return Problem(obstacle=~free, via_site=np.zeros((ny, nx), bool), step=((1.0, 1.0),), via=10.0, spans=(),
                   connections=conns + tuple(extra), space=space)


FAR = (Connection("c", "C", ((0, 0, 0),), ((0, 0, 4),)), Connection("d", "D", ((0, 1, 0),), ((0, 1, 4),)))


def manhattan(*points):
    """Single-layer path through the waypoints, each in line with the one before."""
    path = [(0, *points[0])]
    for i, j in points[1:]:
        assert i == path[-1][1] or j == path[-1][2]
        while path[-1][1:] != (i, j):
            _L, pi, pj = path[-1]
            path.append((0, pi + int(np.sign(i - pi)), pj + int(np.sign(j - pj))))
    return tuple(path)


def test_two_nets_that_want_one_gap_end_up_apart_and_validated():
    p = wall([4, 8])
    r = negotiate(p)
    assert r.status == "converged" and r.accepted and r.problems == []
    assert r.rounds > 1                                   # round one put both through row 4: negotiated apart
    assert sorted(r.paths) == ["a", "b"] and validate(p, r.paths) == []
    assert {c[1] for c in r.paths["a"] if c[2] == 5} != {c[1] for c in r.paths["b"] if c[2] == 5}
    assert r.backends == {"numpy-cpu"}


def test_room_for_one_returns_the_flagged_incumbent():
    p = wall([4])
    r = negotiate(p, plateau=3, max_rounds=50)
    assert r.status == "plateau" and r.rounds < 50 and not r.accepted
    assert len(r.paths) == 1 and validate(p, r.paths) == []          # nothing overlapping handed out
    assert any("a and b" in w for w in r.problems)


def test_plateau_round_cap_and_time_are_told_apart():
    still_improving = negotiate(wall([4, 8]), max_rounds=1)
    assert still_improving.status == "round_cap" and not still_improving.accepted
    assert len(still_improving.paths) == 1 and validate(wall([4, 8]), still_improving.paths) == []
    assert negotiate(wall([4]), plateau=100, max_rounds=4).status == "round_cap"
    assert negotiate(wall([4]), plateau=2, max_rounds=100).status == "plateau"
    out_of_time = negotiate(wall([4, 8]), time_s=0.0)
    assert out_of_time.status == "time" and not out_of_time.accepted and out_of_time.paths == {}


def test_an_unreachable_connection_is_converged_but_not_accepted():
    p = wall([])
    r = negotiate(p)
    assert r.status == "converged" and not r.accepted and r.paths == {}
    assert any("unreachable" in w for w in r.problems)


def test_independent_check_rejects_overlaps_the_bookkeeping_calls_fine(monkeypatch):
    p = wall([4])
    planted = {"a": manhattan((3, 0), (4, 0), (4, 10), (3, 10)), "b": manhattan((5, 0), (4, 0), (4, 10), (5, 10))}
    assert any("a and b" in w for w in validate(p, planted))
    monkeypatch.setattr(sn, "_overused", lambda *a: {})        # the bookkeeping now sees no overuse at all
    r = negotiate(p, plateau=3)
    assert not r.accepted and len(r.paths) == 1 and validate(p, r.paths) == []


def test_spacing_via_barrels_terminals_and_illegal_moves_are_caught():
    p = wall([4, 8], space=1)
    rows = {"a": manhattan((3, 0), (4, 0), (4, 10), (3, 10)), "b": manhattan((5, 0), (5, 1), (8, 1), (8, 10), (5, 10))}
    assert any("within 1 cells" in w for w in validate(p, rows))       # rows 4 and 5 are 1 apart, more is asked
    obstacle = np.zeros((3, 3, 5), bool)
    three = Problem(obstacle=obstacle, via_site=np.ones((3, 5), bool), step=((1, 1),) * 3, via=5.0, spans=((0, 2),),
                    connections=(Connection("t", "T", ((0, 1, 0),), ((2, 1, 4),)),
                                 Connection("m", "M", ((1, 0, 2),), ((1, 2, 2),))))
    through = ((0, 1, 0), (0, 1, 1), (0, 1, 2), (2, 1, 2), (2, 1, 3), (2, 1, 4))
    across = ((1, 0, 2), (1, 1, 2), (1, 2, 2))
    assert validate(three, {"t": through}) == [] and validate(three, {"m": across}) == []
    assert any("t and m" in w or "m and t" in w for w in validate(three, {"t": through, "m": across}))  # barrel
    assert any("terminal" in w for w in validate(p, {"a": manhattan((3, 0), (5, 0), (5, 4), (4, 4), (4, 10),
                                                                     (3, 10))}))
    assert any("obstacle" in w for w in validate(p, {"a": manhattan((3, 0), (3, 10))}))      # through the wall


def test_group_repair_re_solves_only_the_conflicting_connections():
    p = wall([4, 8], FAR)
    r = negotiate(p)
    assert r.accepted and len(r.paths) == 4 and validate(p, r.paths) == []
    assert r.solved[0] == ["a", "b", "c", "d"] and len(r.solved) > 1
    assert all(set(ids) <= {"a", "b"} for ids in r.solved[1:])


def test_a_round_that_loses_valid_connections_is_rolled_back(monkeypatch):
    real, calls = sn._route, []

    def bad_second_round(p, cp, c, *rest):
        calls.append(c.id)
        if len(calls) in (5, 6):                     # round two re-solves a and b: lay them across c and d
            return {"a": manhattan((3, 0), (3, 2), (1, 2), (1, 3), (4, 3), (4, 10), (3, 10)),
                    "b": manhattan((5, 0), (5, 1), (0, 1), (0, 2), (2, 2), (2, 4), (8, 4), (8, 10), (5, 10))}[c.id], \
                "", 1, "planted"
        return real(p, cp, c, *rest)

    monkeypatch.setattr(sn, "_route", bad_second_round)
    p = wall([4, 8], FAR)
    r = negotiate(p)
    assert calls[4:6] == ["a", "b"] and 2 in r.rolled_back
    assert r.accepted and validate(p, r.paths) == []


def test_peak_memory_does_not_scale_with_connections_times_board():
    n = 256
    board = n * n * 8                                          # one float64 cost grid of the board
    peaks = {}
    for k in (4, 4, 16):                                       # the first run warms numpy's own caches
        conns = tuple(Connection(f"n{x}", f"N{x}", ((0, 8 + 15 * x, 100),), ((0, 8 + 15 * x, 112),))
                      for x in range(k))
        p = Problem(obstacle=np.zeros((1, n, n), bool), via_site=np.zeros((n, n), bool), step=((1.0, 1.0),),
                    via=10.0, spans=(), connections=conns)
        tracemalloc.start()
        r = negotiate(p)
        peaks[k] = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert r.accepted and r.window_cells * 20 < n * n          # fine jobs stayed in their windows
    assert peaks[16] < 6 * board < 16 * board / 2                  # far below one grid per connection
    assert peaks[16] < 1.3 * peaks[4]


def test_device_negotiation_matches_numpy():
    torch = pytest.importorskip("torch", reason="torch is not importable in this interpreter (optional backend)")
    if not torch.cuda.is_available():
        pytest.skip("torch sees no GPU")
    p = wall([4, 8], FAR)
    on, ref = negotiate(p, device="cuda"), negotiate(p)
    assert on.accepted and on.paths == ref.paths and validate(p, on.paths) == []
    assert on.backends == {"torch-rocm" if torch.version.hip else "torch-cuda"}
