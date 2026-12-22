# Bounded routing and staged board edits

The router works on the requested board window. Its output is a proposal, not a
claim that all nets are connected or that the board passes manufacturing checks.
The input copper is fixed. Inspect the reported **left in pieces** list as well
as the before/after checks, even if the command exits successfully.

```sh
uv run --extra route makepcb-route board.dipxml --box 0,0,100,80 \
  --power-first --priority-nets SENSE_A --local-only --verbose --out first.json
```

Use actual board extents and net names. `--priority-nets` does not add nets to
`--nets`; it marks an exact subset to try before ordinary signals. `--power-first`
adds nets whose automatic supply policy requires a wider trace (rules-based
currents, or house name heuristics without a rules file). For critical rails,
name them explicitly. Nets in the same priority class can negotiate with each
other. An ordinary signal cannot rip up a priority track. This does not freeze
pours or override the usual neck-down policy. Inspect PCB-WIDTH and specify
`Policy.min_width` in the Python API when narrowing is prohibited.

Without a rules file a net that is a supply by its name is held to the house
default width and is never laid narrower: PCB-WIDTH has no current to judge a
neck by, fails any narrower segment, and the route guard would turn down the
whole plan. Into a pad too narrow for that width it takes the short neck the gate
allows (under 1 mm, on the pad's layer) and runs at its width beyond it
(`Policy.neck`). A connection with no way like that is left open and reported.

## How the limits work

- A failed net gets **one** attempt per combination of other routed copper and
  effective width/via geometry by default. `--unchanged-attempts 2` permits a
  second. Refill alone does not reset the cap. Adding/removing a route, moving a
  via, or changing the automatic supply width allows another attempt, subject to
  `--max-tries` (8 per net) and the run's round/patience limits. This state is
  local to the invocation; starting the same command from scratch resets it.
- Each connection first looks inside the start piece's bounding box extended to
  the nearest tree cell plus `--local-margin` (2 mm). `--local-only` leaves any
  necessary detour outside this window open. Otherwise the search can escalate
  to the entire requested `--box`. If the local window already covers this box,
  automatic mode makes only the full search. Board geometry and refill still
  use the requested box. In Python, `pairs=True` also uses these search windows;
  local-only suppresses the second comparative run without pair trunks.
- Before A*, a row flood admits any turn, including ones the router prohibits.
  If even this optimistic search cannot reach a goal, no A* is needed on that
  grid. A successful flood never creates a trace. Logs distinguish `local-cut`,
  `disconnected` (whole box), `full` (A* escalation), and `budget` (limit hits).
- `--local-budget` defaults to 30,000 expansions, capped by the current pass's
  budget. `--budget` defaults to 400,000 expansions for full A*; negotiation uses
  five times this value. Each cap applies **per pass**: on exhaustion A* can
  make one weighted retry (1.2) under the same cap. Different widths, pieces and
  negotiation can each start new searches. `expanded` sums actual expansions for
  the net attempt. These limits are not wall-clock timeouts; `--seconds` (Python
  `Search(seconds=...)`) is one, for the whole routing call: no new net starts
  after it, and a running A* stops within 4096 expansions (`deadline: ...` in
  the log). The nets still waiting are left in pieces.
- Each verbose line names why a search gave up, once per failed search:
  `fail-unreachable` (not even the flood reaches a goal: proved for the window
  searched), `fail-no-path` (A* expanded every state it keeps: it keeps one
  heading per cell, so this is not a proof), `fail-cap` (the expansion budget),
  `fail-deadline` (the wall clock). `t-map`, `t-refill`, `t-masks`, `t-search`
  and `t-negotiate` are seconds spent per stage on that net; plan_route also
  logs `timing: route ... s, guard ... s` (the before/after checks).
- Two opt-in search hooks, off by default, in Python only:
  `Search(reference_window=True)` runs route_reference's exact heading-state
  search in a local window whose A* path bends or that A* failed in (at most
  four states per A* expansion) and keeps its path only when it is cheaper;
  `Search(global_guide=True)` plans every net coarsely first (route_global)
  and searches each net's pieces inside its corridor before the usual search
  (`corridor=` and `global-fallback=` in the log). Nets with a route guide keep
  their guide.
- For a net being routed, the CLI and MCP report advisory checks of single-side
  pads with a same-component neighbour at up to 0.8 mm pitch. `--via-reach` is
  the margin around the pad box (1.5 mm, 0 disables). The probe uses reachable
  entry cells, allowed destination layers and through-drill masks including
  inner copper, holes and keepouts. A missing local via is **not** a hard
  failure: a same-side connection or a longer fan-out can still work. A
  potential via is not a guarantee that the final route will be legal.

The Python API accepts `route(..., search=Search(escalate=False), log=print)`
and the same options on `plan_route`. MCP `plan_route` accepts `priority_nets`
(list), `power_first`, `unchanged_attempts`, `max_tries`, `local_margin`,
`local_budget`, `local_only`, `budget` and `via_reach`; it returns `diagnostics`
alongside the existing plan and `left` list.

## A whole board: plan, relay, finish

For a board with most of its nets open:

```sh
makepcb-route board.dipxml --box 0,0,100,115 --rules project.json --power-first \
  --plan 10 --plane-nets GND --relay 5 --budget 4000000 --out plan.json
```

- `--plan SECONDS` first lays all nets out at once: every net takes its cheapest way,
  places wanted by several nets grow dearer until each has one taker (first on a
  0.125 mm lattice, then 0.05 mm). The nets are then drawn in that plan's corridors.
  `--plane-nets GND` plans the vias of the plane's pads in the same run, so that a
  signal does not take the only place a ground via has.
- `--relay N`: up to N passes in which each net is taken up and laid again among all
  the others, kept only when the board gets better. Then the board is finished as a
  whole (`finish()`): a pair whose lines run apart is taken up and laid again as a pair
  among the finished copper (`pair_match.together`), copper without a job goes
  (`spare.drop`), traces are drawn again
  among their final neighbours (`plan.settle`), runs slide to where the drawing gates
  find less (`nudge`), the lines of a pair are made as long as each other
  (`pair_match`), a plane's vias stand where the pour closes round them (`seat`),
  wide traces narrow only where they enter a pad (`spare.tuck`), and a supply that one
  tight spot had thinned is made as wide as its current asks wherever it has the room
  (`fatten`) and in one width from pad to pad (`even`). No step may join less than was joined, lead a supply past its capacitor or
  part the lines of a pair.
- Supply capacitors are chained first: supply, farthest capacitor, nearest capacitor,
  pin. Pins of one net in a row are joined by one bar as wide as the net or as the pads
  are long; fine pins (under 0.5 mm) get the bar beside them and a finger each.
- A supply that has no way at its full width is tried narrower in steps, never at once at
  the signal width. Wide copper does not run over a narrower pad of its own net; it
  enters it by a neck.
- Nets are ranked by the parts they join (`ranks`): pairs, supplies, crystals and converter
  feedback, signals, then pull-ups, LEDs, buttons and ground taps. A lighter net makes room
  for a supply before the supply narrows: when the supply is laid, and once more when all
  is laid. A trace that made room is laid again; if it finds no way, nothing is moved. It may
  take a via more only for each 2 mm of narrow supply that this makes as wide as the rest.
- A supply keeps one width from pad to pad. It has a neck only at a pin that takes no wider,
  and a short run has the pin's width all along. A run with no way in one width is reported
  in the log as `stays: no way in one width`.
- `nets.<name>.width_mm` in the rules asks for more width than the current needs; the
  net's branches grow in the same proportion.
- The search runs in a small C core (`native/`), compiled at first use with the
  system's C compiler. Without one the same search runs in Python, far slower.

Memory: about 1.5 GB for 100 x 115 mm in the fine plan. A 212-part board took 6 to 10
minutes on one thread.

`makepcb-refdes board.dipxml named.dipxml` then puts each part's name beside it, clear
of pads, vias and other names, all chosen together; names without a place are listed.
In Python `refdes.reserve(board)` before routing keeps the places of names that have few.
Only the top side is handled.

## Resume from copper, not from a blank board

For a strict power-first stage, route only the critical nets, inspect the result,
then apply the accepted proposal to a **new** file. Use fresh names and a
different checkpoint directory for each stage. For example, with DipTrace MCP
configured as described in the README:

```sh
uv run --extra route makepcb-route board.dipxml --box 0,0,100,80 \
  --nets VBUS,VCC --verbose --out rails.json
# Review rails.json and the gate output first. Apply only a nonempty plan.
uv run --extra mcp makepcb-apply board.dipxml --plan rails.json \
  --candidate rails.dipxml --checkpoint rails-checkpoints
uv run --extra route makepcb-route rails.dipxml --box 0,0,100,80 \
  --nets SIG_A,SIG_B --local-only --verbose --out signals.json
```

After applying the signal plan to another new file, rerun only its remaining
nets with escalation enabled (omit `--local-only`). Use the same rules file in
every planning step. Earlier tracks stay fixed; newly cut pours can still
change connectivity. Refill and check the complete board after each stage.

## Check a route before exporting it

`makepcb-route` and the read-only MCP tool `plan_route` check a whole proposal on
a privately refilled model, not just the selected nets or window. They compare
the nine cleanup invariants plus the board's own PCB-FAB and the supply-current
PCB-WIDTH gates. Existing failures do not have to vanish to make progress.
The planner does not count a shorter list of open nets as proof: **each set of
component pads previously joined must still be joined**. A cut in another net's
pour outside the box can therefore reject an apparently successful connection.
Unchanged NOT_RUN checks are not a success and must still be addressed at sign-off.
With explicit rules, give a supply its current before routing that supply.

For a rejected attempt, the CLI writes diagnostic JSON, exits nonzero and never
publishes a candidate. MCP returns a diagnostic plan, not a server error. The
returned edits are empty, and the actual after-state is the original board.
Inspect the route proposal's `review` object:

- `box_mm`, `requested` and `left` describe the local task **after** the decision.
- `before`, `attempted`, `attempted_left` and `attempted_copper` describe the
  attempted result, even if rejected. The widths are the actual proposed widths,
  not a claim of measured impedance or a ban on correctly cooled short necks.
- `rejected`, `issue_count` and `issues` give the decision and up to 20 examples,
  each with its gate, location and affected objects where available.

The low-level Python `route()` remains a search primitive, not this guard.
Passing the quick checks does not replace full-board or native CAD review.

### Keep the rules fixed across planning and writing

```sh
uv run --extra route makepcb-route board.dipxml --box 0,0,100,80 \
  --nets SIG --rules project.json --out plan.json
# Check review.rejected, review.left and edits before proceeding.
uv run --extra mcp makepcb-apply board.dipxml --plan plan.json --rules project.json \
  --candidate trial.dipxml --checkpoint trial-state
```

New board plans bind the source, board policy, rule file bytes (or absence),
ordered edits and review with SHA-256. A missing or changed rules file, even a
formatting-only edit, requires the original bytes or a new plan. The file may be
relocated: no rules path supplied by the plan is opened. The direct
`--candidate` path and `makepcb-apply` also check the readback's stack, class
assignments, DRC inputs, pair declarations and pour settings. A changed fill or
a cleared DRC-results flag is not by itself a policy change.

These digests detect accidental edits, not an adversary regenerating the plan.
Legacy plans do not gain a historical rules hash. Regenerate them when policy
identity matters. Bare third-party `apply_trace_edits` does **not** enforce the
makePCB guard; use the makePCB entry points above.

## Opt-in modules beside the router

Each is opt-in, not default: `makepcb-route` and `plan_route` run exactly as
above unless a caller uses one of these in Python (the action interface also as
MCP tools). Each module's docstring and tests say what it does and does not prove.

- `route_reference.py`: exact reference A* over (layer, cell, heading, cells since
  the last via), an oracle for the router's compressed A* on small windows.
- `route_diagnose.py`: why open connections stay open (escapes, via sites,
  blockers, congestion), read-only, on the router's own grid.
- `route_global.py`: coarse global routing over tiles as a soft corridor for the
  fine A*, falling back to the full search when the guide fails.
- `route_repair.py`: scoped rip-up and repair of the fewest nets that wall an open
  piece in; the result replaces the incumbent only when the route guard passes it
  and it completes more connections while keeping every one it had.
- `incremental.py`: the route checks of one edit on an explicit dependency
  closure; whatever cannot be proven local runs in full and says why.
- `route_actions.py`: the action catalog (observe, enumerate, simulate, verify,
  apply) for a deterministic policy or a frozen model; MCP tools `observe_route`,
  `enumerate_actions`, `simulate_action`, `verify_candidate`, `apply_verified`.
- `grid_job.py`, `sweep_backend.py`, `sweep_negotiate.py`: a frozen grid job, the
  H/V/Z sweep backend checked against a CPU oracle, and negotiated congestion
  over it; a backend never writes.
- `polish.py`: polish operators (straight runs, corner arcs, pad entries, dead
  branches and isolated vias, width transitions) as candidate edits, judged again
  on the refilled whole board under the same rules.
