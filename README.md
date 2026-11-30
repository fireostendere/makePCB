# makePCB

Quality gates for PCB designs, separate from any CAD driver.

A blocking gate looks for what can stop the circuit or the board from working or being
made; its finding is a FAIL. A remarking gate looks at how the drawing reads; its finding
is a REMARK, counted but never a reason to stop.

Today the gates read DipTrace XML exports (`.dchxml`, `.dipxml`). The CAD drivers
(for example the DipTrace MCP server) call this package; it depends on none of them.

```
uv run makepcb <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>]
               [--schematic <file.dchxml>] [--json] [--offline]
uv run pytest
```

Every gate, its limit and the source of that limit: [docs/QUALITY_GATES.md](docs/QUALITY_GATES.md).
