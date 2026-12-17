# Remove proven redundant signal copper

`makepcb-cleanup` normally reshapes tracks without changing their layer.
Use a separate, opt-in pass to offer removals:

```sh
uv run --extra route makepcb-cleanup board.dipxml \
  --prune-nets SIG_A,SIG_B --box 0,0,20,20 --frozen reviewed.dipxml \
  --rules rules.json --out prune.json
```

Omit optional inputs only if the board has no corresponding frozen baseline or
project rules. The MCP tool `plan_cleanup` takes the same explicit scope as a
`prune_nets` list. An empty edit array means no qualifying improvement.

Only completely isolated static vias and simple dead-end branches are
candidates. The pass does not reshape routes, erase parallel paths or remove
layer-changing vias; it skips power, ground, planes, pairs, net or trace locks,
frozen geometry, tuning constraints and thermal or declared protected nets.
List unusual critical signal names under `protected_nets` in the project rules.
The entire candidate is refilled and rejected unless the pad groups are
identical and the checks and workmanship improve without regressions.

This is a proposal. To apply a removal plan in batches, manually specify safe
transaction boundaries (or use one transaction). Reopen the candidate and
run the full gates and native DRC for release.
