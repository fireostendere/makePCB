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
  the net attempt. These limits are not wall-clock timeouts.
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
