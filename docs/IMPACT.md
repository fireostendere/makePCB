# Review what a PCB edit touched

`makepcb-impact` is read-only. It compares two DipTrace PCB exports; neither
board is edited, and the output is not an edit plan or a DRC verdict.

```sh
uv run makepcb-impact frozen.dipxml candidate.dipxml --out impact.json
uv run makepcb-impact frozen.dipxml candidate.dipxml --out parity.json --parity
uv run makepcb-impact frozen.dipxml candidate.dipxml --out inspect.json \
  --check-connectivity --svg inspect.svg --svg-layer 0 --svg-box 15,0,30,15
```

Use fresh output names. For a project with external rules pass both
`--before-rules before.json` and `--after-rules after.json` (they may be the
same path). The report records both board and rules SHA-256 hashes. The MCP
tool `inspect_impact` returns the same report with the optional
`connectivity` and `parity` flags, without writing any files.

- **Changed copper** is the difference in geometry, not trace or via IDs.
  The report includes both the old and new bounds, and through holes and
  through vias affect every copper layer they cross. Segment subdivision can
  still be reported as a change; it is not a safe reason to skip checks.
- **Check scope** includes neighbours around the changed geometry, both
  members of a differential pair, and touched pours as whole pours, not just
  the polygon inside the dirty box. Differential pairs near the adjacent
  side of a touched pour are also named. A net in this list is **not**
  permission to move its copper.
- **Connectivity** (`--check-connectivity`) compares all component-pad
  groups of each scoped net. It refills those nets against the entire board
  before building the reduced connectivity graph. This can detect an open
  outside the dirty box even when the other pad and its tracks did not move.
  It is a makePCB-model check, independent of saved ratlines, not native
  DipTrace verification.
- **Parity** (`--parity`) additionally computes the complete connectivity
  of both boards, compares the reported deltas, and exits 1 on a mismatch
  after writing the evidence. It does not test clearance, SI or every DRC
  gate. Use it to validate any new usage of the scope estimator.
- **Full review** is indicated when routing settings, rules, layer stack,
  outline, pour definitions, electrical pad assignment, keep-outs or other
  global metadata change, or when the report cannot classify an export
  change. A requested connectivity check then checks all nets.
- **Overlay** shows old copper in red, new in cyan, and unchanged geometry
  dimmed, in a fixed layer and window. SVG layer IDs are DipTrace's numeric
  IDs, not a zero-based stack index. The SVG intentionally omits pour fill.

The intended loop is: inspect what changed, review the local geometry, route
only the intended edit set, and verify the resulting candidate. Keep
unchanged copper fixed. Run the full makePCB gates and native CAD DRC before
release, even when the report and parity are clean.
