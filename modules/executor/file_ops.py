"""Safe filesystem operations: collision avoidance, move, quarantine, and undo."""

from __future__ import annotations

import shutil
from pathlib import Path


def resolve_collision(destination: Path) -> Path:
    """Return a non-colliding path by appending _1, _2, ... when needed."""
    if not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix
    parent = destination.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def safe_move(source: Path, destination: Path) -> Path:
    """Move source -> destination safely without overwriting any existing file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    final_dest = resolve_collision(destination)
    shutil.move(str(source), str(final_dest))
    return final_dest


def send_to_recycle_bin(path: Path) -> bool:
    """Send file to OS Recycle Bin if send2trash is installed; return False otherwise."""
    try:
        from send2trash import send2trash  # type: ignore[import-not-found]
    except ImportError:
        return False
    send2trash(str(path))
    return True
