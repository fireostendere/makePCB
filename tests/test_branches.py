"""The order the pieces of a supply net are joined in, and the current each joint carries."""

import pytest

pytest.importorskip("numpy")

from makepcb.router import Branches  # noqa: E402


def test_the_trunk_comes_in_at_the_largest_capacitor_and_light_pieces_hang_on_it():
    feed = Branches(frozenset({"Q1.1"}), {"U1.2": 0.9, "U1.3": 0.9, "D1.1": 0.04, "U2.1": 0.7}, 3.0)
    at = {"Q1.1": (0, 0, 1), "D1.1": (5, 0, 1), "U1.2": (20, 0, .1), "U1.3": (20.5, 0, .1), "C1.1": (20, 2, 1), "C2.1": (21.5, 2, 2), "U2.1": (40, 0, 1), "C9.1": (60, 0, 1)}
    names = list(at)
    order, carried = feed.order([[(n, at[n][:2], at[n][2])] for n in names])
    by = dict(zip(names, carried))
    assert [names[k] for k in order][:2] == ["Q1.1", "C2.1"]                # past the LED, to the part's large capacitor
    assert by["C2.1"] == pytest.approx(2.5) and by["U2.1"] == pytest.approx(0.7)
    assert by["U1.2"] <= 1.8 and by["D1.1"] == pytest.approx(0.04) and by["C9.1"] == 0
    assert feed.width(9.0) == feed.width(3.0) == pytest.approx(1.37)         # never more than the net's whole current
    assert Branches(frozenset({"X.1"}), {}, 1.0).order([[("U1.1", (0, 0), 1)]]) is None
