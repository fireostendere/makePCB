# Hybrid routing, verification and model-assisted makePCB — implementation roadmap

**Status:** PROPOSED. No product implementation or production acceptance is implied. Baseline: makePCB `effaa02e341a759897572e3cae37a9cea3ab058c`; research donor: [GigaCAD `727cb9fe4556d43249fed5fde6ed43563e5e265c`](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c). The aim is a reliably superior *end-to-end* router and harness, not a faster invalid candidate. Develop on this branch in incremental reviewed commits; do not merge or change production schematics/boards without separate authorization.

## 1. Evidence from the audit (not performance claims)

Six parallel reviews inspected pinned source trees, ran independent synthetic CPU, native KiCad 10.0.8 and ngspice controls. makePCB baseline: **624 passed, 8 skipped** with package installed for subprocess MCP. The longer CPU stress run was interrupted. The archived checkpoint preserves 10 of 216 planned trials (three matched cases across all three modes); no complete CPU benchmark or GPU speedup is claimed.

| Observed result | Design consequence |
|---|---|
| Native KiCad rejected same-layer crossings reported clean by donor fast DRC and 100% pair coupling | Do not reuse donor self-score as final gate or reward; independently verify. |
| Same copper, project width minimum 0.35 mm: native FAIL; donor rule writer recreated minimum 0.127 mm: native PASS | Capture author rule deck separately, run original rules on every candidate, prohibit silent weakening. |
| A locked blind via F.Cu→In1.Cu became through F.Cu→B.Cu on donor no-edit save, with tenting lost | Patch allowed items only; read native attributes back and reject unsupported or changed physical semantics. |
| Actual makePCB vs direction-state Dijkstra on 4096 tiny one-layer masks: 559 both unreachable, 2851 same cost, 686 both reachable with makePCB higher cost | Test full heading-state as an optional local search; not a real-board quality rate. |
| Native-checked CPU polish control: 12.83095→11.56830 mm (−9.84%) using arcs, no native errors or opens before/after | Useful optional candidate operator, not general superiority. |
| CPU copper solver control: 19.494 mΩ vs analytic 19.703 mΩ, true break rejected | Adopt geometry-grounded IR solver; avoid heuristic rail estimates as proof. |
| Real ngspice controls: diode orientation could be indistinguishable; sanitized AUX+ / AUX− collapsed, removing terminator; scenario coverage and child-sheet freshness issues | Model sources/loads and unique nodes explicitly; bind transitive inputs; distinguish screening vs measurement. |
| Frozen CADET + makePCB net-priority choice: eight synthetic boards, both arms 8/8 completed, via 12→6, copper 202.9885→214.2614 mm (+5.55%), no new guard refusals | Useful without training, but tradeoff and tiny homogeneous sample; no full PCBWorld or native production validation. |
| Historical [200-board study](../bench_results/bench_200.md): model + iterative placement 95.4% vs human placement 91.5%, shared router; ground excluded from headline, strict complete ground-inclusive rate only 7% for model+ | Recover previous diffusion placer and ranker artifacts; do not mislabel placement as learned routing or headline completion as native sign-off. |

Sources for audit: donor [GPU router](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/layout/gpu_router.py), [fast diagnostics](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/layout/diagnostics.py), [pair metrics](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/layout/diffpair.py), [rules writer](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/core/project_rules.py), [board writer](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/core/kicad.py), [physics](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/gigacad/pcb/sim/board_verify.py). The separate reproducible audit artifacts were delivered to the project owner. No donor code or weights embedded here.

## 2. Core architecture

```text
canonical source + frozen electrical/physical/author rule contracts
 -> neutral read-only geometry + open components and blocker diagnostics
 -> legal bounded action catalog
 -> deterministic heuristic / frozen policy / learned ranker selects action
 -> CPU A* / optional GPU / external router produces proposed operations
 -> makePCB whole-board guard + refill + connectivity
 -> transactional CAD adapter -> save -> reopen -> exact native readback
 -> independent native ERC/DRC under original author rules
 -> accept or rollback; replay log and validated training records
```

Keep existing `router.py`, `route_guard.py`, `iteration.py`, `impact.py`, `apply.py`, `route_guides.py`, `board_gates.py`, `pin_contract.py`, `handoff.py` as the current authority rather than replacing them wholesale. Separate allowed edit scope from affected verification scope. Keep net identities, scheme, fixed placement, locks, existing joined pad groups, native via type/span/tenting, padstacks, holes, outline, stack, classes, exceptions and rules immutable. Never invent required current, impedance or source. Unsupported/missing evidence is NOT_RUN, not PASS. No native DRC claim from foreign formats. Candidate, partial, generated, rejected, timeout, verified and release acceptance are separate outcomes.

## 3. Sequenced issue-level implementation plan

Each issue has its own tests, owner-visible evidence and candidate PR. Checkboxes are intentionally open. Start M0, then M1. M3 frozen-policy work can run after M0; M2 GPU and M4 training must not block the CPU core.

### M0 — evidence, immutable constraints, trustworthy baseline (P0)

- [ ] Add `bench/manifest.schema.json` and a bounded reproducible runner with board family ID, byte/semantic hashes, tool/solver versions, explicit rules and locks, seeds and timeout/resource budgets, results and artifact hashes. Versioned split manifest; immutable seed.
- [ ] Build positive/negative synthetic fixtures for actual shorts, 20–200 µm terminal gap, true arc vs chord, pair crossing, trace width against original rules, blind via span/tenting, QFN escape, GND island cut, missing physical model and schematic dependencies.
- [ ] Wrap existing Plan/Snapshot evidence in a versioned envelope: input, rule/dependency, candidate and output hashes; applicable checks and coverage; pre/post connectivity partition including planes; exact untouched contract. Native DRC runs separately on original .pro/.dru, exclusions and rule files. No candidate may weaken them.
- [ ] Read native artifacts back, compare field-by-field type/span/locks/tenting/geometry/pin mapping plus original schematic. Refuse unsupported objects rather than drop unknown fields. Distinguish reader/fill/proposal/apply/native results.
- [ ] Record current makePCB CPU baseline on complete paired corpus. Install/version doctor for CPU, native KiCad, DipTrace MCP, optional GPU/FreeRouting; report unsupported arms honestly. Idempotent append-only checkpoints and process-safe locking.

**Acceptance:** existing tests green; all negative controls independently rejected, positive controls pass; frozen geometry/rule deck unchanged, no partial result reported as complete. Reproduce with fresh checkout. No default route work until established.

### M1 — improve CPU router and scoped repair (P0/P1)

- [ ] Full direction-state reference search Dijkstra/A* (x,y,layer,heading). Use exhaustive tiny and seeded obstacle controls, same turn/via masks. Compare with existing compressed A*; extend only bounded elusively difficult local windows to avoid unnecessary memory expansion.
- [ ] Model open pad groups, escape/via availability, obstacles/keepouts, congestion maps by layer, exact legal transitions, conflict graph, routed pair obligations and blocked corridors. Return reasons and coordinates, not another unconditional router attempt.
- [ ] Multi-resolution global soft guide: coarse capacities/history, broad corridors, then bounded local fine search; fall back to existing full A* when narrow guidance fails. Test 39/40/80/81 subnet boundaries, serpentine paths and long detours. Do not confuse target plateau with convergence.
- [ ] Scope negotiated congestion/rip-up to minimal blocker groups, preserve priority/frozen routes, snapshot incumbent, rollback when validity or completed connectivity drops. Detect repeated same revision/same action state. Independent alternative CPU workers, process-based with memory/time caps; no GIL-bound threads for CPU routing.
- [ ] Use `impact.py` and explicit dependency closure for incremental checking: old/new copper, all neighboring objects/layers, vias, connected groups, refill islands and return paths. Rule/stack/global geometry change invalidates broad dependencies. Outside editable region remain read-only even when verification covers it; if proof insufficient fallback full check.
- [ ] Profile and optimize actual memory/copy/raster/clearance hotpaths, cache immutable maps with policy/revision digest; bounded search with distinct cap/timeout reasons and per-stage timings.

**Acceptance:** exact oracle parity on supported controls, zero accepted hard regressions on independent checker, incremental/full equivalence on mutation corpus. Compare ablations (baseline, guides only, rip-up only, both) under equal budget; measured improvement required. Existing CLI/API remains compatible and fallback available.

### M2 — optional genuine GPU backend (P1, after M0/M1)

- [ ] Define `GridJobV1` with source/rule SHA, mm origin/grid, ordered layers, frozen mask/owner geometry, terminal sets, legal transitions and costs, and `CandidateV1` with path, net/group ID, status, diagnostics, device/policy version, costs, time/memory and budget. No backend direct writes.
- [ ] Independently implement H/V/Z sweep primitive using [GAMER](https://doi.org/10.1109/TCAD.2022.3184281); reference CPU oracle for optimal cost and unreachable, expensive direct/cheap long paths, through/blind via transitions when supported, actual path reaching source, bounds. Use exact final geometry checks. No GPU timing from paper.
- [ ] Negotiate resource overuse with [PathFinder](https://janders.eecg.utoronto.ca/1387_2015/readings/pathfinder.pdf), coarse then fine, group repairs and rollback. Correctness before speed; never accept unvalidated overlap.
- [ ] Optional GPU stack, lazy import, actual ROCm Radeon and NVIDIA CUDA tests with driver/PyTorch/Triton versions; no silent CPU masquerading as GPU. PyTorch `torch.cuda` naming alone is not proof of NVIDIA or AMD support. Test small/large kernels, deterministic semantics, OOM handling.
- [ ] Profile transfer/JIT, use tile-local mutable states with shared immutable masks, avoid K full-board grids and unbounded VRAM; batch independent jobs only if measured beneficial. Record cold and warm timings, real wall-time to first accepted/native-clean candidate.

**Acceptance:** CPU oracle agreement, original native rule deck, no new validity losses; supported GPU must show pre-registered paired improvement at equal resources (example ≥20% better p95 end-to-end time or higher strict completion at same time), including transfers, refill, readback and validation. If not met keep optional/discard, never claim paper VLSI speedup as PCB measurement.

### M3 — useful models without new training (P1, after M0)

- [ ] `observe_route(revision, scope)` returns stable state ID, exact source/rules revision, open group IDs/terminal geometry, layer/corridor/escape features, blockers, remaining budget, immutable constraints and unknown fields.
- [ ] `enumerate_actions(state_id)` returns legal catalog: route selected group, prioritize declared net/pair, choose soft corridor, legal layer, alternate strategy/backend, bounded increase of search, local rip-up within scope, stop. No arbitrary edits, no invented params.
- [ ] `simulate_action(state_id, action_id, budget)` returns guarded proposal and actual outcomes (no mutation); `verify_candidate` and `apply_verified(candidate_id, expected_revision)` accept only current proven candidate using existing MCP. Model outputs strict JSON `{state_id, action_id}`; unknown/stale/duplicate/extra keys or out-of-scope IDs rejected. Start with deterministic policy and portfolio before model.
- [ ] Compare frozen existing authorized text/decision model and small local available model via same catalog to heuristic. External CADET only a research-mode net-choice adapter with correct mask/tokenizer/weights, not full PCBWorld or ready DipTrace integration. Separate model observation from solver outcome; model cannot read future labels.
- [ ] Recover original makePCB learned diffusion placer/evaluator code and checkpoint, feature normalization and dataset version if available. Existing [60-board](../bench_results/bench_4arms.md) and [200-board](../bench_results/bench_200.md) reports are evidence, not executable artifacts. Fixed-placement routing separate from optional placement; no training/remote paid inference required for base operation.
- [ ] Benchmark exact same action count and total wall budget, including failed calls/validation. Deterministic replay, stop or explicit escalation when no safe action. Use only approved and configured model provider; no forced update of weights.

**Acceptance:** real model inference demonstrated if model arm enabled; strict selector and stale-state tests fail closed. No model can modify CAD directly or grade itself. Compare to strong heuristic and actual current CPU router, not a weak dummy. If no held-out improvement, use deterministic fallback.

### M4 — optional self-improving route policy, explicit separate work (P2)

- [ ] Persist append-only pre-action observation, immutable revision/rule hashes, candidate action IDs, chosen action, alternatives, accepted/rejected/timeout/unsupported states, exact physical before/after partitions, native evidence, elapsed/CPU/GPU/time/call costs, model/solver provenance, checkpoints and seed. Negative outcomes retained; NOT_RUN never positive label.
- [ ] Split by project/repository and geometric family before any augmentation; normalized duplicate detection; locked validation/test groups; no derived variants leaking between splits. Existing original placement artifacts located and checked before retraining. Record per-source licensing.
- [ ] Train inexpensive baseline GBDT/logistic pairwise/listwise ranker, then small pointer/GNN only if warranted; reuse placement encoder only under exact feature/schema compatibility. Label legal actions by actual worker/checker results, not self-reported LLM or donor `--no-drc` default.
- [ ] Budgeted supervised imitation and frozen shadow/canary; DAgger-style re-labeling on novel failures with independent deterministic teacher, replay; RL or world-model only after demonstrating multi-step benefit. Reproducible original weights, checkpoints, loss/gradients, optimizer state, schema and hashes, rollback; no indefinite training.
- [ ] Reward lexicographic: valid/total connectivity first (incl GND), only then Pareto of length/via/skew/refplane/time/resource. Never compensate new hard violation with less copper. Any unknown physical requirement stays unknown.

**Acceptance:** if training executed verify actual changed weight/reload and lineage; paired held-out strict clean result, independent native DRC, equal total budget and confidence intervals by board family. No live policy automatic replacement. Only after measured superiority promote opt-in.

### M5 — placement, schematic quality, workmanship and mechanics (P1/P2)

- [ ] Preserve original real wires, symbols/internal graphics, electrical identity for presentation edits; use existing schematic layout skill and design rules. Frames, descriptions and readable groups require review after save/reopen, not PDF-only. 
- [ ] Placement candidates with real dimensions/groups, connector locks, service access, courtyard and escape/congestion features; use legalizer and 3D constraints to reject overlaps. Holdout fixed-connector and authorized ECO subset separately.
- [ ] Opt-in polish operators: exact curves/arc path, width transition, padentry, stubs/vias, straight runs; independently validate clearance/contact/return path after refill. Keep original locked geometry untouched. Route candidate before/after comparison on same rule deck.
- [ ] Pair metric based on bidirectional parallel coverage and actual gap along tracks and same plane, route terminal correspondence, branch/arc/transition support, skew, fanout exceptions; separate geometric metric from measured impedance. Crossing or separated traces must not pass as coupled.
- [ ] Actual filled-copper reference plane and return path analysis, via shadow/hole spacing, legal stitching, open islands. Never use unfilled zone outline as evidence.
- [ ] ECAD/MCAD read-only bridge: explicit common coordinate datum + transforms, 3D pin-to-pad identity/orientation, component/connector fit, tolerance model, assembly clash, screw/access envelope. Missing model or unknown critical tolerance is INCOMPLETE, not passed; visual review supplements geometry.

**Acceptance:** native roundtrip and original rule deck, exact geometry/electrical/frozen identity, known negative cases caught and valid controls passed. Compare actual quality on completed boards, no unsupported arcs/meshes silently dropped.

### M6 — optional physics evidence, not a certificate (P2)

- [ ] CPU current/voltage distribution on exact copper + vias; explicit source/sink cases, return path, temperature and material, verified KCL, analytic coupon and mesh convergence. Open-path must produce failure, not finite resistance. Trace geometry segmentation invariant.
- [ ] Scenario-bound SPICE with actual component models and explicit source/load domains; unique reversible net names, no independent ideal source on every named rail, check diode orientation, conditional power paths, scenario completeness and reorder invariance; child schematic/transitive inputs invalidate evidence.
- [ ] PDN AC, thermal, SI, EM/EMI and mechanical solver profiles only where parameter-complete. Real stackup, dielectric, frequency, loads, boundary/port conditions; analytical and measured held-out fixtures, convergence and tolerances predeclared. Grounded DC before heavy solvers. Keep GPU simulation optional; test CPU and GPU separately.
- [ ] Evidence states geometry/simulation/measurement separate; include evaluated vs required objects/parameters, not only number of findings. Zero models evaluated never means PASS. No blanket SI/PI or startup claims from naming heuristics.
 
**Acceptance:** verified matching analytical coupon, KCL, open and diode reversal traps, unique nodes, transitive dependency and scenario coverage; measured physical claims only from calibrated experiments. Simulation cannot replace native ERC/DRC/HIL or certified emissions.

## 4. Benchmark and go/no-go contract

### Immutable inputs & arms
Use a paired, immutable board seed, identical placement/allowed changes, native rule deck/stack/netlist and required scope; same time, attempt and worker/resource budgets. FULL and ECO are distinct benchmark tracks. Test 2L/4L/6+, light/dense/QFN, fixed connectors, critical power and differential pairs, true ground and keepouts. Board-family / normalized-geometry split before tuning. Synthetic controls are **not** production benchmarks. Hold out real authorized boards, do not publish private schematics.

Arm A current makePCB; B direction-state and soft guide; C conflict-group repair; D B+C + incremental; E D with GPU; F FreeRouting verified DSN/SES under original rules; G GigaCAD hardware verified under original rules; Z0 heuristic portfolio; Z1 frozen text/local decision planner; Z2 frozen CADET; L trained ranker; P historical placement model separately. Run relevant subset in each milestone. Unsupported or unavailable arms are NOT_RUN with reason; no fabricated parity. FreeRouting Java/runtime, native DRC and format conversion verified first.

### Metrics, controls and logging
- Primary strict completion / number of ALL eligible boards: pad and plane connectivity including GND, independent native clean ERC/DRC as applicable, identity, scope and rule checks. Full partial/timeout/rejected/error/unsupported counts.
- Paired *complete* layouts: copper length, signal vs GND vias, per-net pair coverage/gap/skew, corners/pad entry, reference planes, power widths and mechanical clearances. Report paired denominator; no shorter-but-incomplete winner. Pareto tradeoffs, separate pre-declared objective.
- Time-to-first-valid, end-to-end p50/p95, individual setup/solver/refill/native validation, model latency/tokens/cost, max attempts, CPU/VRAM, tool/version. Record cold JIT and warm timing, GPU synchronization. Report worst 10%/board strata, cluster confidence intervals by board family.
- Initial CPU stress design: 216 synthetic trials planned across 6/10/16 crossing nets, 2/4 layers, 12 random seeds, local-only / escalation / wider margin, equal width and expansion budget; capped per attempt and total run. This experiment compares CPU settings only, not a GPU claim. Do not silently exclude timeouts.
- Mutation tests: width rule altered, wrong pad identity, crossing pair, microscopic open, discarded via span/tenting, GND pour split, unsupported arc, moved component, changed stack/rule with identical copper, missing STEP or SPICE scenario, stale model action, no DRC report. Positive controls for each. Scope compare full verification with incremental.
- Append JSONL per trial: schema version, family ID, source/rule hashes, seed, task, arm/device/versions, budgets, result status and reasons, exact native/Gate coverage, old/new connectivity, changed frozen geometry, quality/time/memory, model hashes/costs, artifact SHAs. Unknowns null, not zeros. Preserve failures.

### Promotion
Before any default change, zero accepted invalid control fixtures, no new hard-gate/strict-completion regression within declared target strata, statistically meaningful paired gain at equal resource budget (for example lower 95% confidence bound on strict completion gain, or ≥20% p95 wall-time improvement at unchanged validity). Report tradeoffs, tail/worst-case results, sample size and unsupported scope. Keep default CPU fallback. Owner reviews implementation and separately authorizes merge; no claim of production readiness without independent native and applicable physical evidence.

## 5. Research sources, licenses and scope

- [GAMER ICCAD 2021 and TCAD extension](https://doi.org/10.1109/TCAD.2022.3184281), [PathFinder FPGA paper](https://janders.eecg.utoronto.ca/1387_2015/readings/pathfinder.pdf), [Cypress](https://github.com/NVlabs/Cypress), [PCBWorld](https://arxiv.org/abs/2607.05915), [CADET](https://arxiv.org/abs/2611.16913), [DreamerV3+FR](https://doi.org/10.1016/j.eswa.2026.131424).
- CADET research checkpoint [public model](https://huggingface.co/LG-AI-Research/CADET/blob/a3d83c2ee1d101326be6d88ae86a6792e77c2f6e/cadet.pt) SHA256 `12b0533901fd659d7c549ca5ae5a4621ca194f19402314d0a6dff23bfef00333`; [PCBWorld v1.0.1](https://github.com/LGAI-Research/PCBWorld/tree/b3d62f5c37e7528670d112e03d9a90029f23f4f3). Different environment and separate noncommercial weights license. 
- makePCB Apache-2.0, donor [PolyForm Noncommercial](https://public-forge.lalala.ing/timoha/gigacad/src/commit/727cb9fe4556d43249fed5fde6ed43563e5e265c/LICENSE). Project owner confirmed noncommercial research; does not imply Apache relicensing or permission for unrelated model weights. Independently implement publication algorithms, or preserve provenance/notice/terms with explicit permission for distribution in a separate optional component. No third-party code, weights, user-private designs or artifacts in this public plan.
