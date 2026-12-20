# Hybrid routing roadmap: report per item

Report on [the roadmap](ROUTER_HYBRID_ROADMAP.md), item by item. Work is on branch `roadmap-impl`,
not merged and not pushed. Benchmark inputs, result rows, checkpoints and measurement scripts are
kept outside the repository (private boards); this report gives counts and hashes only.

## Reading this report

- **Nothing was promoted to default.** Every new routing option, backend and policy is opt-in. The
  only change to default behaviour of the router is speed: same routes, less time.
- States used below: **done** (the item's text is implemented and tested), **done, parts NOT_RUN**
  (implemented; some evidence could not be produced here and is named), **measured, no gain**
  (implemented and measured; it did not beat the baseline and stays off).
- Tools that were really run: native KiCad 10.0.9 (docker image `kicad/kicad:10.0`), ngspice 44.2
  (docker image built from `debian:trixie-slim` with the `ngspice` package), torch 2.9.1 on ROCm 7.2.0
  with an AMD Radeon RX 9070 XT. Not available: NVIDIA GPU, DipTrace MCP on Linux, FreeRouting,
  calibrated physical measurements, a CADET checkpoint.
- Synthetic cases are controls, not production benchmarks. Where a number comes from synthetic
  cases only, the item says so.
- Test suite at the end: see the last section.

## Corpus baseline and the measured effect of the router work

Same 201 boards, same hashes, arm A, 180 s per board, 3 workers, seed 1. "Complete" means the
router's own status plus makePCB's whole-board guard; native DRC was not run in any of these runs.

- Baseline: code 263f02c.
- R1: the M1.6 speed-up only (a409e25).
- R2: c021ec8, which adds the supply-width fixes below and a 165 s limit for the router itself
  (`budgets.router_seconds`), so a slow board ends as `partial` and not as `timeout`.

| | baseline | R1 | R2 |
|---|---|---|---|
| complete / partial / timeout / rejected | 72 / 4 / 87 / 38 | 89 / 6 / 36 / 70 | 98 / 64 / 0 / 39 |
| strict completion | 35.82% | 44.28% | 48.76% |
| routed share of nets, ground excluded, pooled | 0.2738 | 0.3834 | 0.6549 |
| wall time p50 / p95 | 135.0 s / 180.2 s | 42.9 s / 180.1 s | 34.3 s / 165.4 s |
| rejected with PCB-WIDTH as the first gate | 20 | 39 | 0 |
| peak memory | 1174 MB | 2056 MB | 2206 MB |

Paired against the baseline (175 families, 95% bootstrap interval clustered by family):

| | R1 | R2 |
|---|---|---|
| strict completion gain | +8.46 pp [+5.00, +12.25] | +12.94 pp [+8.63, +17.68] |
| boards better / same / worse | 17 / 184 / 0 | 26 / 175 / 0 |
| routed share gain, ground excluded | +0.0903 [+0.0548, +0.1286] | +0.3207 [+0.2666, +0.3770] |
| baseline-complete boards no longer complete | 0 | 0 |
| copper the guard accepted in the baseline and rejects now | 0 boards | 0 boards |

On the 72 boards complete in both runs the routes are identical to the baseline in R1 (same
artifact hash) and in R2 (same edit lists).

What limits these numbers:

- The machine was quieter during R1 and R2 than during the baseline. A control of 12 baseline
  boards rerun with the old code under the current load: 1 of 6 timeouts became complete with no
  code change, and route time on the 6 complete boards fell from 541.5 s to 258.7 s (R1: 165.8 s).
  Under equal load the speed-up is about 36% on those boards, not the 65-70% of the raw
  comparison, and part of R1's completion gain is load. A rerun of all 201 boards with the old
  code under the current load was not done.
- R2's 21 boards that went from rejected to complete or partial are not a load effect: those
  baseline runs had finished and were rejected by the width gate.
- R2 changes three things at once (speed-up, width fixes, router limit); its gain is not split.
- Promotion rule of roadmap section 4: the lower bound of the completion gain is above zero in
  both runs and there is no new hard-gate regression, but p95 wall time improved by 0.02% (R1) and
  8.2% (R2), short of the 20% asked. Not promoted.
- R1's 70 rejections are mostly former timeouts that now finish and are then refused by the guard.

### Supply width, after the roadmap items

Asked for after the baseline showed 20 boards rejected by PCB-WIDTH:

- c714246: a supply net at the house default width (0.5 mm, no declared current) is never laid
  narrower; with no way at that width it stays open and the stage says so.
- c021ec8: PCB-WIDTH allows such a net a neck of at most 1 mm into a pad narrower than the trace,
  and the router lays that neck. ROUTE-MIN-WIDTH in `routing.py` has no such allowance.

Those 20 boards, routed one at a time: before 20 rejected and 0 of 443 nets; after c714246 none
rejected and 394 of 443 nets; after c021ec8 none rejected, 401 of 443 nets, 6 boards complete and
9 with one net left. Why those 9 keep one net open was not investigated.

Data, logs and hashes: `/home/devil/pcbdata/bench/roadmap_m0/rerun/` (not in this repository).

## M0: evidence, immutable constraints, trustworthy baseline

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M0.1 manifest and bounded runner | done | `bench/manifest.schema.json`, `bench_runner.py`, command `makepcb-bench` (`run`, `hash`, `doctor`) | Hash mismatch refuses the run; a real timeout gives status `timeout`; a resumed run adds no row twice; two processes do not interleave lines | Only arm A runs; other arms are recorded `not_run` with a reason |
| M0.2 positive/negative controls | done, parts NOT_RUN | `controls.py`: 12 paired controls | 10 negatives rejected by makePCB; every one that can be written as KiCad is rejected by native DRC for the right reason, every positive is native-clean | Two strict xfails: via span/tenting (the DipTrace reader keeps neither), missing 3D model (reported as a remark, see M5.6) |
| M0.3 evidence envelope | done | `evidence.py`; `Plan.evidence`, `--rule-deck` on the planning CLIs | Each refusal has its own test: missing hash, changed rule deck, change outside scope, lost connection, uncovered check | Coverage counts exist for 6 route gates; CLEARANCE, FABLIMITS, VIAS, THERMAL, WIDTH have no independent count, so an envelope requiring all route gates does not verify yet |
| M0.4 native readback | done | `native_readback.py`, `native_drc.py` | The audit's cases reproduced natively: a blind via returned as through without tenting is refused; 0.2 mm trace under a 0.35 mm author minimum fails and the weakened deck is refused; same-layer crossing fails | Readback needs "before" saved by the same KiCad version (a KiCad 9 file re-saved by 10 differs in 37 fields) |
| M0.5 baseline, doctor, checkpoints | done | Baseline rows for 201 held-out boards; `doctor` | See the section above | Native DRC not run on the corpus (null in every row); GPU and FreeRouting arms `not_run` |

## M1: CPU router and scoped repair

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M1.1 direction-state reference search | done; as a router option: measured, no gain | `route_reference.py`; `Search.reference_window` | Oracle checked against brute force on 4096 masks. Finding: the existing search is dearer in 13–15% of seeded cases and missed a reachable goal in 2 of 150 | As an option on 24 corpus boards: same boards complete, 2.4x median time. Off |
| M1.2 open-connection model | done | `route_diagnose.py` | Names the blocking net with coordinates and whether removing it alone opens the piece; agrees with the router on what is open; never changes the board | Blocker groups of several nets are not built |
| M1.3 global soft guide | measured, no gain | `route_global.py`; `Search.global_guide` | Tile boundary cases 39/40/41/80/81, serpentine, detour, fallback, plateau vs convergence tested | On corpus boards: no completion gain, +43% median time. On synthetic walls it lost connections in one case. Off |
| M1.4 scoped rip-up | measured, no gain | `route_repair.py` | Rollback, locked nets, repeated-state stop, process workers with time and memory caps tested | On corpus boards all 32 repair attempts were rejected by the guard. Off |
| M1.5 incremental check | done | `incremental.py` | Equal to the full check on 100 seeded edits in the suite and 560 more run once | Time ratio 0.77–0.80 on small synthetic boards only |
| M1.6 profile and optimise | done, measured gain | `router.py`: tiled heuristic, one rasterisation per run, memoryviews; reasons for giving up; `Search(seconds=)`, `--seconds`; per-stage timings; `tests/test_router_golden.py` | 15 pinned cases byte-identical before and after; 7 boards x 3 repeats: 57.7 s to 29.9 s (-48%) with identical expansion counts | No cross-call cache (no caller would hit it) |

M1 acceptance: oracle parity and incremental/full equivalence are met; the ablation was run under
equal budgets; of the four optional arms none showed a measured improvement, so only the speed-up
ships as default.

## M2: optional GPU backend

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M2.1 GridJobV1 / CandidateV1 | done | `grid_job.py` | Independent `check` rejects an obstacle crossing, a jump, a wrong cost, an illegal layer change; the router's own paths pass it at the router's cost | `route()` is not wired to build jobs |
| M2.2 H/V/Z sweep | done | `sweep_backend.py` (numpy or torch) | Agrees with an independent Dijkstra on 8192 exhaustive masks and 150 seeded cases; same costs on the Radeon up to 2048x2048x2 | Models axis moves, penalties and vias only: a real router job (diagonals, turn cost, pad entry, via gap) is answered `unsupported` |
| M2.3 negotiated congestion | done | `sweep_negotiate.py` | A result is accepted only when an independent overlap check passes; planted overlap rejected; group repair and rollback tested | Axis-aligned model only |
| M2.4 GPU stack | done, parts NOT_RUN | `gpu_stack.py` | Vendor decided from a computation on the device; a fake "CUDA" that computes on the CPU is detected; real out-of-memory returned as an error with the device left usable | NVIDIA/CUDA arm NOT_RUN: no such device |
| M2.5 profiling, tiles, batching | done | Window-local state, measurements | Transfers negligible; small kernels are launch-bound (GPU about 5x slower than numpy at 64x64); batching 11x faster at kernel level but not added: the negotiation has no independent equal-shape jobs | Native readback of sweep results NOT_RUN |

M2 acceptance: **not promoted.** Time to the first validated solution, GPU against numpy on the same
negotiation: slower at 64 and 128, equal at 256, 42% better p95 at 512. The bar is met only on the
largest grid and without native validation, and the backend cannot take a real router job.

## M3: models without new training

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M3.1 `observe_route` | done | `route_actions.py`, MCP tool | State id stable across sessions, changed by one trace; unknowns listed, never guessed | Native locks are unknown to the reader |
| M3.2 `enumerate_actions` | done | same | Finite catalog, `stop` always present; no rip-up of a locked net, no illegal layer | Corridor action is a hard window, not the soft guide |
| M3.3 simulate / verify / apply | done | same, five MCP tools | Strict JSON selector: nine malformed inputs each refused with a code; stale state refused; simulation leaves the board unchanged; only a verified candidate on the current revision applies | No hard wall-clock kill inside one action |
| M3.4 frozen model arm | measured, no gain; CADET NOT_RUN | `route_model.py` | Real inference: a local 4B instruct model on the Radeon, 52 calls, 0 malformed. It completed 0 of 24 control cases | CADET NOT_RUN: no checkpoint on disk, none downloaded |
| M3.5 recover placer artifacts | done | `bench/placer_artifacts.json` | Code, three checkpoints, dataset and split located and hashed; checkpoints load and run; the reports' tables recompute from the stored rows | Which checkpoint produced which bench arm is recorded nowhere |
| M3.6 equal-budget benchmark | done | `route_bench.py` | Same actions and wall seconds per arm, failed calls counted, replay reproduces the board. 24 controls: router once 12, heuristic 18, portfolio 18, model 0 | Synthetic controls with a stand-in CAD writer; no native DRC |

M3 acceptance: selector and stale-state tests fail closed; the model does not beat the heuristic, so
the deterministic heuristic is the fallback in use.

## M4: optional learned route policy

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M4.1 action log | done | `action_log.py`, `bench/action_log.schema.json` | Observation on disk before the action runs; hash chain detects an edited or deleted line; negatives kept; `not_run` gives no label | The last line's deletion is not detectable |
| M4.2 split and licences | done | `dataset_split.py` | Signature invariant to translation, rotation, mirroring, names; groups never straddle splits; locked groups do not move. Check of the existing placer dataset: no repository in two splits, but 30 test boards are exact geometric copies of train boards; no per-source licence recorded | Whether those 30 are in the 201-board bench sample was not checked |
| M4.3 ranker | measured, no gain | `route_ranker.py` | Pairwise logistic model, labels from real checker results; 1431 pairs; loss 0.692 to 0.030; weights changed, reload bit-identical | GBDT needs a new dependency; pointer/GNN not warranted by the numbers |
| M4.4 imitation, shadow, DAgger | done | same | Hard epoch and time budget with the stop reason recorded; lineage and rollback; shadow mode never changes what is applied; canary needs an explicit flag | The DAgger round added no new pairs (the failures are cases the teacher cannot solve); RL not warranted: every completed episode is one step |
| M4.5 lexicographic reward | done | `route_reward.py` | A hard violation is never outweighed by any second-tier gain; an unknown metric is never zero or best | The second tier is unused in training: the log does not hold those values per alternative |

M4 acceptance: training was executed and the changed weights, reload and lineage verified. On 37
held-out control cases the ranker completed 27, the heuristic 27; paired difference 0.0, 95% CI
[0, 0]. **No promotion**: the ranker stays in shadow. Independent native DRC: NOT_RUN.

## M5: placement, schematic quality, workmanship and mechanics

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M5.1 schematic presentation edits | done | `presentation.py`, `makepcb --presentation-of`, a paragraph in the schematic layout skill | Both files read from disk; a pin moved, a symbol's drawing changed, a wire replaced by labels, a missing child sheet each fail; frames, groups and texts listed for review | Does not check that rerouted wires land on pin tips: the plain gates still run. Readability stays a human review |
| M5.2 placement candidates | done | `place_candidates.py` | Fixed parts and parts outside an ECO scope may not move; overlaps legalized or refused naming the parts; FULL and ECO never summarized together | No absolute rotation or side flip in the board model; not run on a real board |
| M5.3 polish operators | done | `polish.py` | Each operator has an accepted and a rejected case; native control: arc polish 15.0 to 14.14 mm, KiCad DRC clean before and after | Tapers unsupported (one width per segment) |
| M5.4 pair metric | done | `pair_metric.py`; PCB-DIFFPAIR now fails a crossing | Found and closed: a declared pair crossing on one layer passed both pair gates | Only crossings are wired into the gate; coverage and terminal checks are in the metric only |
| M5.5 return path on real fill | done | `return_path.py`; remark gate PCB-RETURNPATH | The existing PCB-REFPLANE already judged by fill, never by outline. Added: slots from merged clearance holes, stitching at layer changes, open islands | Stitching distance is a house value, hence a remark. `Layout.pour_links` still joins by outline when a pour has no fill (reached from `impact.py` and `incremental.py`): changing it changes connectivity results and needs the owner's decision |
| M5.6 ECAD/MCAD bridge | done, real boards INCOMPLETE by design | `mcad_bridge.py`; remark gate PCB-3DMODEL | Transforms against hand-computed points incl. bottom side; clash judged at minimum and maximum material | No pin-1 source and no tolerances in the board file, so every real board is INCOMPLETE until the caller supplies them. STEP is read as a bounding box only |

## M6: optional physics evidence

| Item | State | What exists | Evidence | Open |
|---|---|---|---|---|
| M6.1 DC copper solver | done | `copper_solver.py`; gate PCB-IR-DROP when the rules declare cases | Coupon +0.24% of analytic, error halves with the cell; two-layer path with a via +0.12%; a 1 um break is an open path; KCL residual below 1e-10 A | Peak current density is a lower bound at inside corners; one source and one sink |
| M6.2 scenario-bound SPICE | done | `spice_scenario.py` | Real ngspice: reversed diode 0 V against 4.22 V; AUX+ and AUX- stay distinct; no source invented for a named rail; a changed input makes the record stale | DC operating point only; hierarchy blocks refused, not expanded |
| M6.3 solver profiles | done, parts NOT_RUN | `physics_profiles.py` | PDN resonance within 2e-9 of the formula, anti-resonance within 7e-7, ngspice and closed form agree; thermal and line estimates refuse outside their ranges | Measured fixtures NOT_RUN (none exist); EMI and mechanical have no solver; no GPU solver. The IPC-2221 / IPC-2141 validity ranges were taken from secondary sources, not checked against the IPC documents |
| M6.4 evidence states | done | `physics_evidence.py` | Geometry, simulation and measurement never merged; zero evaluated, a missing parameter or a subject chosen by name alone is never a pass | — |

## Defects found on the way

- The router's compressed A* returns a dearer path in 13–15% of cases and can miss a reachable goal
  when pad entry directions are set. Not fixed: the exact search costs 2.4x time for no completion gain.
- A declared pair that crosses on one layer passed PCB-DIFFPAIR and PCB-PAIRFANOUT. Fixed.
- The evidence digest treated a via's drill as untouchable, refusing any edit with a via. Fixed.
- A widened search routed only one net, so the result could never verify. Fixed.
- The DipTrace reader reads every via as through and keeps no tenting. Open.
- No gate reported open pour islands. Now a remark.
- The route guard rejects 38 of 201 corpus boards the router itself produced, 20 of them on trace
  width. Open: this is the largest non-timeout loss in the baseline.
- The placer dataset has 30 test boards that are geometric copies of train boards. Open.

## Decisions left to the owner

1. Merge of `roadmap-impl`.
2. Whether a missing 3D model file blocks (PCB-3DMODEL is a remark now).
3. Whether `Layout.pour_links` stops joining by outline when a pour has no fill.
4. Whether to pursue an axis-only routing mode: the sweep negotiation solved every 256 and 512 grid
   control within budget where the router did not, on a simpler problem.
5. The dataset copies across splits before any retraining of the placer.

## Test suite

`uv run pytest` at c021ec8: 1026 passed, 13 skipped, 2 xfailed.
