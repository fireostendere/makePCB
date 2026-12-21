# S3: incremental (ECO) against forced full runs, synthetic two-block fixture

bspice 1.2.0 with ngspice-47, 2026-12-21, WSL2. Fixture: `tests/spice_design.py`, two scenarios, 8 required checks.
Mutation matrix in `tests/test_spice_cli.py`: value on another sheet, model parameter, load, case order, threshold,
unrelated block, value text only, pin remap. On each one the incremental run and the forced full run gave the same
check set, verdicts and reasons, measurements within 1e-9, and exactly the expected scenarios were simulated again.

Seven paired runs of the `unrelated_block` mutation (seconds, wall clock, one machine):

| Run | Full | ECO | Simulated full | Simulated ECO | Reused ECO |
|---|---|---|---|---|---|
| 1 | 0.050 | 0.035 | 2 | 1 | 1 |
| 2 | 0.041 | 0.034 | 2 | 1 | 1 |
| 3 | 0.039 | 0.034 | 2 | 1 | 1 |
| 4 | 0.041 | 0.033 | 2 | 1 | 1 |
| 5 | 0.040 | 0.033 | 2 | 1 | 1 |
| 6 | 0.040 | 0.032 | 2 | 1 | 1 |
| 7 | 0.040 | 0.034 | 2 | 1 | 1 |

One scenario execution is saved. These circuits solve in milliseconds, so the times say nothing about a real
board; no speed claim is made. Peak memory was not measured.
