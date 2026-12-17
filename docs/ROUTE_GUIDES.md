# Guided local routing

Supply optional hard bounds in the same project rules JSON passed to `makepcb-route --rules`
or to MCP `plan_route(rules=...)`. A guide is a plan for a connection, **not** a set of bypasses
for clearance, drill, keep-out or refill checks.

```json
{
  "route_guides": {
    "SIG": {
      "corridors": [
        {"layer":"Top",    "box":[4,7,11,9]},
        {"layer":"Bottom", "box":[9,7,16,9]}
      ],
      "via_windows": [[9.5,7.8,10.5,8.2]]
    }
  }
}
```

```sh
makepcb-route board.dipxml --box 2,4,18,14 --nets SIG --rules rules.json --verbose --out edits.json
```

- Keys are exact board net names. Layer names must name unique signal layers.
  Rectangles are closed `[x0,y0,x1,y1]` bounds in board mm, with positive width and height.
- Corridors constrain the **centreline**, including the paths into the pads. Each new connection
  must traverse the whole list in order, in either direction, with no gaps. Give neighbouring
  boxes enough overlap for the 0.05 mm routing grid. A layer change needs usable overlap on both
  layers. This is intended for a two-terminal connection, not a single guide for a branched tree.
- Via windows constrain centres of **new** vias. Omit the field to leave via placement up to
  ordinary constraints, or specify `[]` to forbid new vias. Existing copper is not moved.
  Via windows alone are valid for a net with multiple connections.
- Both search passes and congestion negotiation honour the masks. After clean-up, via snapping
  and edit normalization, the entire polyline is checked geometrically against the ordered boxes.
  If the shortcut failed, the original search path is tried. The search explores the union of
  the corridors, not every possible visitation order: an infeasible or out-of-order result can
  leave the net open even when a different path exists. Check `left` and `--verbose`; a guided
  search reports `guided=1`. Automatic Python pair trunks on a guided pair are unsupported.
- Guides do not automatically turn on the power stage, edit the other lane of a pair, or certify
  impedance or DRC. They constrain new **router** edits only; review any subsequent manual or
  cleanup edits separately. For controlled pair rules see [local repairs](PAIR_REPAIRS.md).
