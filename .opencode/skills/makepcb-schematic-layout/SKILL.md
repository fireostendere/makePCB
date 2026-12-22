---
name: makepcb-schematic-layout
description: "Apply when generating, redrawing, cleaning up, reviewing, or delivering a schematic with makePCB. Use functional frames, aligned repeated blocks, actual local wires, and native CAD acceptance."
---

# makePCB schematic layout

Read the [design rules](../../../docs/DESIGN_RULES.md#drawing) before changing geometry and the [quality gates](../../../docs/QUALITY_GATES.md#schematic-gates) before reporting a result. Start from the existing electrically correct schematic, not a new netlist-to-drawing run when only presentation is requested.

1. **Inventory the design.** List all sheets and functional groups. Allocate each circuit island to a named frame with one line stating what it does; keep its local support parts and connector with it. Give shared circuitry a separate block instead of duplicating it or leaving it floating on the sheet.
2. **Lay out frames first.** Set a common grid, margins, gutters, frame weight and title position. Put identical channels in equal cells with matched offsets, symbol orientation, connector/pin positions and numbering in reading order. Let unrelated blocks span cells where needed. Align the edges that make reading easier; do not force a bulky circuit into a tiny cell or shrink text.
3. **Make the first sheet a map for multi-sheet designs.** Show the main signal and power paths in functional lanes with sheet references. Identify paths with text, not color alone. Overview arrows are documentation, not electrical connections. A one-sheet schematic needs no extra overview. Example: on a repeated six-channel I/O sheet, put each driver and its corresponding connector together in one cell of a 2×3 grid; put common resources in a separate named block.
4. **Keep real CAD conductors.** Local connections must be followable pin-to-pin without highlighting. Place related parts first, then use short orthogonal wires and clear junctions. Keep grounds aligned below and supply up where practical under the design rules. Use exact native net ports for justified long routes and inter-block or inter-sheet interfaces. Do not replace local wiring to get a clean screenshot. Move a connected island with its wires, or re-land every wire endpoint deliberately.
5. **Verify the whole drawing.** At page fit and detail zoom check every sheet, including the overview. Record one row per sheet: title, changed/unchanged, block count, orphan groups, ambiguous crossings, text/wire/frame conflicts, and evidence. Separate documentary lines from electrical wires. Clean existing makePCB checks are necessary evidence where supported, not proof that alignment, descriptions or block ownership look right. Do not convert visual remarks into electrical failures or suppress findings to finish.
6. **Prove the circuit stayed the same.** For presentation-only work compare physical component/section, pin-to-pad, net membership/name and NC records before and after; preserve values and footprints and check against the PCB when available. For DipTrace exports follow the staged checks below; report SCH-IDENTITY separately from SCH-DRAWING and the overall verdict. For an intentional circuit change, use the updated electrical design as the reference, not the old revision. Run the supported makePCB gates on the result. For DipTrace, save and reopen a native .dch, run native ERC and use the round-trip exports as native evidence. Export the preview/PDF from that reopened file. Keep .dchxml as interchange/evidence, not as a substitute for .dch. Report file-only and native results separately; if CAD is unavailable, state what was not run.

   After a presentation-only edit, run `makepcb edited.dchxml --presentation-of original.dchxml --json` on the file DipTrace saved and re-exported (never on a file a script wrote), with the original frozen export as `ORIGINAL`. SCH-PRESENTATION must PASS: same circuit, same symbols, every wire still a wire. SCH-PRESENTATION-REVIEW lists the frames and descriptions with remarks; it never fails, so go through the list by eye on the reopened file and an empty list is not proof the page reads well.

## DipTrace: hold the original at every stage

1. Export the **actual source** from DipTrace as schematic XML (mm). Freeze the original and record its SHA-256. Do not substitute a recreated netlist, a traced PDF, or a fresh generic-symbol redraw. If the source cannot be exported or the drawing profile is unsupported, stop the preservation claim and report what is missing.
2. Keep one JSON report per stage. Run the baseline first, then after **each** edit or batch, before continuing. Replace the example filenames with the actual files:

   ```sh
   makepcb original.dchxml --preserve-drawing original.dchxml --offline --json > 00-baseline.json
   makepcb candidate.dchxml --preserve-drawing original.dchxml --offline --json > 01-edit.json
   makepcb framed.dchxml --preserve-drawing approved.dchxml --schematic approved.dchxml --offline --json > 02-layout.json
   makepcb framed.dchxml --preserve-drawing approved.dchxml --schematic approved.dchxml --rules rules.json --native native-run --json > 03-native.json
   ```

3. For linked sheets repeat the first two commands at every stage. In the last two commands omit **only** `--schematic approved.dchxml`: SCH-IDENTITY requires a flat design. Do not flatten the file. Verify the child blocks, connector assignments, wire and bus paths, point counts, pair polarities and classes, declared bus ordinals and physical taps independently; [SCH-DRAWING scope](../../../docs/QUALITY_GATES.md#linked-sheets-and-buses-drawing-delta-not-electrical-acceptance) is deliberately narrower than electrical signoff. Record any unlisted taps or collapsed wire/branch records as inherited or new. Never invent a connection to silence a finding. SCH-WIRE-FORM still blocks on bus taps, even when listed.
4. Exit 0 means no blocking result under the chosen mode; offline still permits NOT_RUN and is **not** acceptance. Exit 1 means a gate blocked; inspect the full report even when a delta passes. Exit 2 means an input/format error, not a report. Do not advance on an unexplained failure. Compare inherited failures to the frozen baseline and identify them explicitly.
5. SCH-DRAWING protects existing symbol strokes, placement, paths and joints. Add frames, titles, annotations and a documentary overview without moving the circuit. Never replace a wire with ports to clear a frame. New elements may be added; only use an independently reviewed electrical revision as `approved.dchxml` after checking the intended change. A deliberate relocation or replacement needs separate, explicit review of that exact delta; there is no automatic exemption. Never bless the current candidate as its own baseline.
6. Inspect each rendered page and enlarged details even on PASS. Confirm actual symbol artwork, port labels, pin numbers, line junctions and alignment. Keep the native ERC and reopen evidence separate from file-only checks.

## Firmware-backed interfaces

When a driver relies on a GPIO, review the actual symbol terminal and **all**
peers across child sheets. Freeze the [pin contract](../../../docs/PIN_CONTRACT.md)
and its SHA in PCB_BUILD.md. Run
`makepcb control.dchxml --pin-contract pins.json --offline --json` and, once
the board is staged,
`makepcb control-pcb.dipxml --schematic control.dchxml --pin-contract board-pins.json --offline --json`.
Exit 0 offline is static evidence only; 1 blocks, 2 is an input error.
Report FW-PINS separately from FW-HIL (NOT_RUN). Never infer pin direction,
real firmware behaviour or pad binding from a label or a matching GPIO number.
