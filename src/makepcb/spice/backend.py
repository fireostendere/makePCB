"""Run the user's own local `bspice` as a subprocess: explicit argument vector, no shell, bounded time.

BetterSPICE is never bundled or downloaded; a missing executable is reported, not replaced.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

# Sub-commands the adapter may start. The document editor, `mcp`, `app`, `serve` and `import` are not among them.
ALLOWED = frozenset({"--version", "op", "tran", "dc", "ac", "verify", "export-spice"})


@dataclass(frozen=True)
class Run:
    argv: tuple[str, ...]
    returncode: int | None  # None: the process did not finish (timeout or could not start)
    stdout: str
    stderr: str
    seconds: float
    failure: str = ""  # "timeout" or "cannot_start", else empty


def find() -> str | None:
    """The bspice to use: MAKEPCB_BSPICE if set (and only it), else the one on PATH."""
    named = os.environ.get("MAKEPCB_BSPICE")
    if named is not None:
        return named if Path(named).is_file() else None
    return shutil.which("bspice")


def run(exe: str, args: list[str], cwd: Path, timeout: float = 120.0) -> Run:
    if not args or args[0] not in ALLOWED:
        raise ValueError(f"bspice sub-command not allowed: {args[:1]}")
    argv = (exe, *args)
    start = time.monotonic()
    try:
        done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False, preexec_fn=_limit if os.name == "posix" else None)
    except subprocess.TimeoutExpired as e:
        return Run(argv, None, _text(e.stdout), _text(e.stderr), time.monotonic() - start, "timeout")
    except OSError as e:
        return Run(argv, None, "", str(e), time.monotonic() - start, "cannot_start")
    return Run(argv, done.returncode, done.stdout, done.stderr, time.monotonic() - start)


def _limit() -> None:
    """Address space of the child, MAKEPCB_SPICE_MAX_MEMORY_MB (default 4096). Not available on Windows."""
    import resource
    size = int(os.environ.get("MAKEPCB_SPICE_MAX_MEMORY_MB", "4096")) * 2 ** 20
    resource.setrlimit(resource.RLIMIT_AS, (size, size))


def _text(raw: bytes | str | None) -> str:
    return raw.decode(errors="replace") if isinstance(raw, bytes) else raw or ""
