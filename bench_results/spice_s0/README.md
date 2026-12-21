# S0 evidence: real bspice run of the synthetic divider and RC

Run on 2026-12-21, Ubuntu 24.04 (WSL2), x86_64. The backend is the user's own local install; nothing of it is in this repository.

| What | Identity |
|---|---|
| bspice | `bspice 1.2.0 (engine: linked)`, sha256 `ca45985c0025058b4970e3ecb6cd5e99084476c48145c84aae87bebb5d49c017` |
| taken from | official release `betterspice-v1.2.0`, `BetterSPICE-1.2.0-Linux-Full-x86_64.AppImage`, sha256 `a0eb405fdc5b465681196c2ea68a155987fae35e19224f93a03383a43f6ef238` (equal to the release's SHA256SUMS.txt); its build manifest names commit `4c437a5d`, the plan's inspected source is `e249ea80` |
| ngspice | bundled `libngspice.so`, `ngspice-47`, sha256 `86fb63a18977c845462e425d444b35ab9873476955ac6b852f93199fbd27d4a4`; `bspice verify` reported `ng_points` > 0 for every compared analysis |

Reproduce: `MAKEPCB_BSPICE=<path to bspice> python -m makepcb.spice.evaluate tests/fixtures/spice <out>`.
The commands it starts are in each `*.command.json`: `bspice op divider.bsc`,
`bspice tran rc.bsc --stop 5m --max-step 10u --out rc.step10u.tran.json`, `bspice verify <file.bsc> --json <report>`.

Result (`results.json`): 9 required checks, 8 PASS, 1 FAIL, 0 NOT_RUN, 0 ERROR; inputs unchanged by SHA-256.

| Scenario | Check | Measured | Frozen band | Verdict |
|---|---|---|---|---|
| divider.nominal | V(MID), op | 2.5 V | 2.499 to 2.501 V | PASS |
| divider.nominal | bspice vs ngspice, V(MID) | 0 V apart | upstream 1 uV or 1e-6 | PASS |
| divider.r2_2k (seeded fault) | V(MID), op | 3.3333 V | 2.499 to 2.501 V | FAIL, as it must |
| divider.r2_2k | bspice vs ngspice, V(MID) | agree | upstream | PASS (agreement did not rescue the claim) |
| rc.step10u | V(OUT) at 0.9 ms, before the edge | 0 V | -1 to 1 mV | PASS |
| rc.step10u | V(OUT) 1 ms after the edge | 0.631938 V | 0.6271 to 0.6371 V | PASS |
| rc.step10u | bspice vs ngspice, V(OUT) | 19.5 uV max | upstream 0.1 % of range | PASS |
| rc.step5u | V(OUT) at 0.9 ms | 0 V | -1 to 1 mV | PASS |
| rc.step5u | V(OUT) 1 ms after the edge | 0.631937 V | 0.6271 to 0.6371 V | PASS |

The closed form for the 1 us ramp gives 0.631936 V; the ideal step gives 0.632121 V.
Negative control on the real tool: bspice copied away from its ngspice library gives
`compare.ngspice: NOT_RUN missing_ngspice` and the scenario verdict NOT_RUN though the band passed
(`tests/test_spice_backend_real.py`).

This proves the backend runs and the S0 fixtures measure as calculated. It is not ERC, DRC, a board result or a
statement about any real design.
