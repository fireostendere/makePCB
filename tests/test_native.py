"""The search core in C against the Python it stands in for: the same path cell for cell, the same counts, on random boards."""

import random
import types
from collections import Counter
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from makepcb import native, router  # noqa: E402
from makepcb.router import Policy  # noqa: E402

pytestmark = pytest.mark.skipif(native.library() is None, reason="no C compiler here")


def both(monkeypatch, call):
    """What the call gives through the C core and through the Python."""
    fast = call()
    with monkeypatch.context() as patch:
        patch.setattr(native, "library", lambda: None)
        slow = call()
    return fast, slow


@pytest.mark.parametrize("seed", range(60))
def test_same_path(monkeypatch, seed):
    rnd, rng = random.Random(seed), np.random.default_rng(seed)
    layers, ny, nx = rnd.choice((1, 2, 4)), rnd.randint(20, 90), rnd.randint(20, 90)
    m = types.SimpleNamespace(res=0.05, ny=ny, nx=nx, layers=list(range(layers)))
    free = rng.random((layers, ny, nx)) > rnd.choice((0.05, 0.2, 0.35))
    vfree = rng.random((ny, nx)) > 0.5
    goal = np.zeros_like(free)
    cell = lambda: (rnd.randrange(layers), rnd.randrange(ny), rnd.randrange(nx))  # noqa: E731
    goals, starts = [cell() for _ in range(rnd.choice((1, 3, 200)))], [cell() for _ in range(rnd.choice((1, 4)))]
    for c in goals:
        goal[c] = True
    pol = Policy(turn_cost=rnd.choice((0.0, 0.5)), layer_dir=rnd.choice(({}, {0: "h", 1: "v"})), layer_cost=rnd.choice(({}, {0: 1.5})))
    pen = rnd.choice((None, (rng.random(free.shape) * 9).astype(np.float32)))
    vpen = rnd.choice((None, rng.random(vfree.shape) * 9))
    ways = lambda cells: {c: rnd.randrange(8) for c in cells if rnd.random() < 0.7}  # noqa: E731
    out, into = ways(starts), ways(goals)
    allowed = sorted(rnd.sample(range(layers), rnd.randint(1, layers)))
    budget = rnd.choice((4_000_000, 300))

    def call():
        stats = Counter()
        return router.astar(m, free, vfree, starts, goal, pol, allowed, pen, vpen, budget, out, into, stats=stats), stats

    fast, slow = both(monkeypatch, call)
    assert fast == slow
    assert (lambda r: r[0] == r[1])(both(monkeypatch, lambda: router._reachable(free, starts, goal, vfree, allowed)))
    assert (lambda r: r[0] == r[1])(both(monkeypatch, lambda: router._reachable(free, starts, goal, None, allowed)))


def test_deadline_is_told(monkeypatch):
    m = types.SimpleNamespace(res=0.05, ny=300, nx=300, layers=[0])
    free, goal = np.ones((1, 300, 300), bool), np.zeros((1, 300, 300), bool)
    goal[0, 299, 299] = True
    free[0, 290, :] = False
    stats = Counter()
    assert router.astar(m, free, np.zeros((300, 300), bool), [(0, 0, 0)], goal, Policy(), [0], stats=stats, deadline=1e-6) is None
    assert stats["deadline"] == 1 and stats["expanded"] == 4096


def test_copper_laid_on_the_map_is_pythons_and_comes_off_again(monkeypatch):
    from easyeda_conv.geom import Shape
    rng = np.random.default_rng(3)
    shapes = [Shape(tuple(map(tuple, rng.uniform(1, 9, (n, 2)))), float(rng.uniform(0, 0.6)), filled) for n, filled in ((1, False), (2, False), (2, False), (4, True), (3, True), (2, False)) for _ in range(4)]

    def made(native_on):
        m = object.__new__(router.Map)
        m.x0, m.y0, m.res, m.nx, m.ny, m.reach, m.log = 0.0, 0.0, 0.05, 201, 201, 1.0, []
        m.sides = {}
        m.d1, m.d2, m.n1 = np.full((2, 201, 201), np.inf, np.float32), np.full((2, 201, 201), np.inf, np.float32), np.full((2, 201, 201), -1, np.int32)
        if not native_on:
            monkeypatch.setattr(native, "lay", lambda *a: None)
        for k, shape in enumerate(shapes):
            m._add(shape, k % 5, k % 2)
        monkeypatch.undo()
        return m

    one, other = made(True), made(False)
    if native.library() is None:
        pytest.skip("no compiler")
    for a, b in ((one.d1, other.d1), (one.d2, other.d2)):
        assert np.array_equal(np.where(a <= 0.95, a, 9), np.where(b <= 0.95, b, 9))
    assert np.array_equal(np.where(one.d1 <= 0.95, one.n1, -1), np.where(other.d1 <= 0.95, other.n1, -1))
    for m in (one, other):
        m.take_back(0)
        assert np.isinf(m.d1).all() and np.isinf(m.d2).all() and (m.n1 == -1).all()


def test_clearances_are_pythons():
    from easyeda_conv.board_reader import Board, Pad
    from makepcb.cleanup import FabSpace
    from easyeda_conv.geom import Shape
    rnd = random.Random(5)
    at = lambda: (rnd.uniform(1, 19), rnd.uniform(1, 19))  # noqa: E731
    pads = []
    for k in range(120):
        x, y = c = at()
        w, h, net = rnd.uniform(0.2, 1.2), rnd.uniform(0.2, 1.2), rnd.choice("ABC") if k % 7 else None
        shape = Shape(((x - w, y - h), (x + w, y - h), (x + w, y + h), (x - w, y + h)), filled=True) if k % 3 else Shape((c,), 0.3)
        pads.append(Pad("U", str(k), net, None if k % 3 == 0 else frozenset({k % 2}), shape, c, hole=0.3 if k % 3 == 0 else 0.0, via=k % 6 == 0))
    board = Board(Path("random"), "", ((0, 0), (20, 0), (20, 20), (12, 20), (12, 14), (0, 14)), [0, 1], {}, pads, [], [], [], [], [],
                  [(at(), 1.0, "") for _ in range(3)], 0, [], {}, None, None, {}, keepouts=[(None, Shape(((3, 3), (5, 3), (5, 6)), filled=True)), ({1}, Shape((at(),), 1.0))])
    fast, slow = FabSpace(board, {}), FabSpace(board, {})
    slow.fast = None
    assert fast.fast is not None
    laid = [("A", 0, Shape((at(), at()), 0.1)) for _ in range(6)]
    for space in (fast, slow):
        for net, layer, shape in laid:
            space.add(layer, shape, net, "trace")
        space.add_via((9.0, 9.0), 0.3, "B")
        space.drop(0, len(space.items[0]) - 1)
        space.drop(-1, len(space.holes) - 1)
    said = []
    for _ in range(3000):
        a = at()
        b = (a[0] + rnd.uniform(-2, 2), a[1] + rnd.uniform(-2, 2))
        seg, layer, net = Shape((a, b) if rnd.random() < 0.8 else (a,), rnd.choice((0.05, 0.1, 0.3))), rnd.randrange(2), rnd.choice("ABCD")
        said.append(fast.segment_ok(seg, layer, net))
        assert said[-1] == slow.segment_ok(seg, layer, net)
        assert fast.via_ok(a, 0.45, 0.2, net) == slow.via_ok(a, 0.45, 0.2, net)
    assert 300 < sum(said) < 2700
