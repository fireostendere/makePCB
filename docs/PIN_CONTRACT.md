# Firmware pins: prove the declarations, not the hardware

A GPIO index is not a package pin number or a net name. Review a mapping once
against the part data, the chosen CAD revision and the actual driver. Keep it
in version control. Never generate the expected pin map from the candidate
being tested or update hashes blindly to clear a failure.

```sh
makepcb control.dchxml --pin-contract pins.json --offline --json
makepcb control-pcb.dipxml --schematic control.dchxml --pin-contract board-pins.json --offline --json
```

The second contract also requires `board_sha256` for that exact PCB export.
Neither command writes a file or launches a compiler. The MCP tool
`check_design` takes the same optional path as `pin_contract`. Only automatic
DipTrace XML detection is supported. Use the ordinary CAD checks too.

## Minimal example

For this example `pins.h` defines `#define LINK_PIN 7`, `driver.h` directly
includes `"pins.h"` and defines `#define DRIVER_PIN LINK_PIN`. The named
`main.c` includes `"driver.h"` and references `DRIVER_PIN` in its body.
Package pin U1.23 is labelled GPIO7 and has exactly two other physical peers.
Replace every digest placeholder with the 64 lowercase hex digits of SHA-256
over that file's actual bytes, not normalized text.

```json
{
  "schema": "makepcb.pin-contract.v1",
  "schematic_sha256": "<schematic digest>",
  "headers": {"pins.h": "<pins digest>", "driver.h": "<driver digest>"},
  "sources": {"main.c": "<main digest>"},
  "uses": {"DRIVER_PIN": "main.c"},
  "coverage": {"U1": [7]},
  "pins": [
    {
      "pin": "U1.23", "gpio": 7, "net": "LINK",
      "macro": "LINK_PIN", "aliases": ["DRIVER_PIN"],
      "peers": {"R1.2": "B", "U2.9": "EN"}
    }
  ]
}
```

- Lock the contract itself in `PCB_BUILD.md` with `Firmware pin contract: pins.json`
  and `Firmware pin contract SHA-256:` followed by its lowercase digest in backticks.
  Run `makepcb-handoff . --offline --json` from the project. Missing, ambiguous or
  changed contract hashes block the handoff. Use one reviewed contract per stage.
- The contract and each input must fit within 1 MiB. Use up to 64 UTF-8 files,
  relative to the contract directory, without symlinks or parent traversal.
  `headers` accepts .h/.hpp; `sources` also accepts .c/.cpp/.txt. Sources not
  named in `uses` are checked **only by hash** (e.g. build inputs).
- `coverage` declares the exact required GPIO indices per reference. One row per
  GPIO. Pin names start with GPIO, GP or IO followed by the decimal index, with
  an optional slash function. Each `peers` object is the full nonempty set of
  other physical RefDes.pin keys and exact symbol pin names, not just one load.
  For an explicitly hardware-only row replace `macro` and `aliases` with
  `"pad_only": true`. Such a row does **not** assert input mode or inactivity.
  At least one firmware declaration and one source reference are required.
- The static C subset is deliberately small: top-level object-like decimal
  literals or direct aliases (one optional pair of parentheses), ordinary
  whole-file include guards, quoted direct includes relative to the file.
  Each entry of `uses` must be an actual checked macro or alias referenced
  after its declaring header is included in a pinned .c or .cpp file.
  Comments, strings and conditional bodies do not count. Redefinitions,
  conditional or missing definitions, complex expressions and continuations
  cannot supply a checked pin. This is not a preprocessor or control-flow analysis.
- The schematic must satisfy the [drawing profile](QUALITY_GATES.md#protect-an-original-drawing).
  The gate cross-checks placed pins against net membership, resolves explicit
  child links, and requires one declared wire graph per selected local net.
  Within **one** net, a shared bus ID is a declared connection, not proof of
  its electrical membership; SCH-WIRE-FORM still blocks unsupported bus taps.
  No resistor, switch or adjacent label is treated as a wire. A missing footprint
  permits only a symbol terminal claim; see `schematic_footprint_bindings`.
  A board run additionally compares each selected physical pad group, not the
  text of its net. It does not replace PCB-NETLIST, clearance, routing or native DRC.

**FW-PINS** reports the input hashes and the rows actually compared. Failure
blocks even offline. **FW-HIL** always reports NOT_RUN: no assertion about the
compiled image, direction, levels or a live device follows from source tokens.
Exit 0 offline means no blocking findings; exit 1 means a gate blocks (including
NOT_RUN in strict mode), exit 2 means an input or usage error. Check all gates.
