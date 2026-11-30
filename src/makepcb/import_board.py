"""Isolated helper executed with the Python installation supplied by KiCad."""

import sys
from pathlib import Path


def main() -> int:
    try:
        import pcbnew
    except ImportError:
        return 78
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
