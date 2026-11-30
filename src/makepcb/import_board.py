"""Isolated helper executed with the Python installation supplied by KiCad."""

import json
import sys
from pathlib import Path


def main() -> int:
    try:
        import pcbnew
    except ImportError:
        return 78
    if sys.argv[1] == "--routing":
        source, destination = sys.argv[2:4]
        board = pcbnew.LoadBoard(source)
        if board is None:
            raise ValueError("could not load KiCad board")

        def position(p):
            return {"x_mm": pcbnew.ToMM(p.x), "y_mm": pcbnew.ToMM(p.y)}

        tracks = []
        for item in board.GetTracks():
            if isinstance(item, pcbnew.PCB_VIA):
                continue
            arc = isinstance(item, pcbnew.PCB_ARC)
            record = {"type": "arc" if arc else "track", "net_name": item.GetNetname(),
                      "layer": pcbnew.LayerName(item.GetLayer()), "width_mm": pcbnew.ToMM(item.GetWidth()),
                      "start": position(item.GetStart()), "end": position(item.GetEnd())}
            if arc:
                record["mid"] = position(item.GetMid())
            tracks.append(record)
        nets = [net.GetNetname() for net in board.GetNetInfo().NetsByNetcode().asdict().values()]
        payload = {"tracks": tracks, "nets": nets}
        if "--netlist" in sys.argv[4:]:
            refs = []
            connections = {}
            for footprint in board.GetFootprints():
                if footprint.GetAttributes() & pcbnew.FP_BOARD_ONLY:
                    continue
                ref = footprint.GetReference()
                refs.append(ref)
                for pad in footprint.Pads():
                    net, pin = pad.GetNetname(), pad.GetNumber()
                    if net and pin:
                        connections.setdefault(net, set()).add((ref, pin))
            payload["netlist"] = {
                "schema": "makepcb.netlist.v1", "components": refs,
                "nets": [{"name": net, "pins": [{"ref": ref, "pin": pin} for ref, pin in sorted(pins)]}
                         for net, pins in sorted(connections.items())],
            }
        Path(destination).write_text(json.dumps(payload))
        return 0
    source, destination = sys.argv[1:]
    manager = pcbnew.PCB_IO_MGR
    kind = manager.FindPluginTypeFromBoardPath(source)
    if kind == manager.FILE_TYPE_NONE:
        raise ValueError("installed KiCad has no board importer for this file")
    project = Path(destination).with_suffix(".kicad_pro")
    project.write_text("{}", encoding="utf-8")
    settings = pcbnew.GetSettingsManager()
    settings.LoadProject(str(project))
    context = settings.GetProject(str(project))
    if context is None:
        raise ValueError("KiCad could not initialize a temporary project")
    board = manager.Load(kind, source, None, None, context)
    if board is None or not pcbnew.SaveBoard(destination, board):
        raise ValueError("KiCad could not convert the board")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
