"""makepcb.ranks: whose way matters more, told from the parts a net joins."""
from makepcb.ranks import LOOSE, PAIR, QUIET, SIGNAL, SUPPLY, ranks

from test_plan import board, smd


def test_a_net_is_ranked_by_what_it_joins():
    ic = [smd("U1", str(k), n, 10 + k, 5) for k, n in enumerate(("SW", "FB", "+5V", "GND", "XI", "DATA", "BTN", "nFLT", "D_P"))]
    others = [smd("L1", "1", "SW", 3, 2), smd("L1", "2", "+3V3", 4, 2), smd("C1", "1", "+3V3", 5, 2), smd("C1", "2", "GND", 6, 2), smd("U2", "1", "+3V3", 7, 2),
              smd("Y1", "1", "OSC", 3, 8), smd("Y1", "2", "GND", 4, 8), smd("U2", "2", "OSC", 7, 3), smd("U2", "3", "DATA", 7, 4),
              smd("SW1", "1", "KEY", 5, 8), smd("SW1", "2", "GND", 6, 8), smd("R1", "1", "PULLED", 7, 8), smd("R1", "2", "+3V3", 8, 8),
              smd("J1", "1", "D_P", 1, 1), smd("R2", "1", "DATA", 1, 5), smd("R2", "2", "OUT", 2, 5)]
    got = ranks(board([*ic, *others]), ["SW", "FB", "+3V3", "OSC", "KEY", "PULLED", "OUT", "D_P", "GND"], pairs=["D_P"], supplies=["+3V3"])
    assert got == {"SW": SUPPLY, "FB": QUIET, "+3V3": SUPPLY, "OSC": QUIET, "KEY": LOOSE, "PULLED": LOOSE, "OUT": SIGNAL, "D_P": PAIR, "GND": LOOSE}
    assert PAIR > SUPPLY > QUIET >= SIGNAL > LOOSE
