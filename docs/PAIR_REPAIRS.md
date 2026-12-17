# Routing one side of an impedance-controlled pair

The router reads both lanes but writes only the named nets. Pair recognition uses the board’s
declarations and the same `_DP/_DM` or `D+/D-` names as PCB-DIFFPAIR. Example project rule:

```json
{"impedance":{"height_mm":0.21,"er":4.4,"copper_oz":1,"nets":{"USB_D?":90}}}
```

```sh
makepcb-route board.dipxml --box 0,0,20,20 --nets USB_DP --rules rules.json --out dp.json
```

For this stack, a 0.20 mm minimum gap and 0.10 mm minimum width give a **0.292 mm** line
by the existing surface microstrip estimate. Asking for USB_DP alone is **not** a request for
one 90-ohm line. Matching the mate alone in the rules is enough. A larger declared
pair gap remains in effect. Conflicting target impedances, ambiguous pair membership,
incompatible per-net width overrides and incompatible fixed widths/layers are errors.
The generic `--width` supplies a default, not an override for controlled pairs. There is no
automatic narrow-width fallback on these pairs.

A one-lane repair requires an existing mate. On the proposed copper, the router checks
both nets for opens, skew, matching layers, and the new trace/via gaps to the mate. It
conservatively limits total uncoupled **new** trace to 6.35 mm across the repair;
parallel overlaps within 1° and 0.05 mm of the estimated pitch count as coupled.
A refusal is not permission to change the fixed lane. Review it explicitly; if needed
select both lanes for a new proposal. Asking for both does **not** guarantee coupling:
the ordinary router may route the two separately. The Python `pairs=True` trunk mode
is experimental and remains opt-in.

These are local routing constraints, not an impedance measurement or sign-off. Verify the
actual stack with the fab, review coupled lengths and return paths, and run the full board
checks including native DRC after applying a proposal to a copy.
