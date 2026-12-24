"""Small JSON files that survive the battery dying mid-save.

Every save is written out in full next to the old file and only then swapped in, and the version before it stays as
`<name>.json.bak`. A file that can't be read is kept aside as `<name>.broken-<time>.json`, and the .bak is used.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

log = logging.getLogger("vesper.store")
T = TypeVar("T")
_BAD = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


def _backup(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def load(path: Path, read: Callable[[Any], T]) -> T | None:
    """read(the parsed JSON), from the file or else its backup. None if there's nothing usable."""
    try:
        return read(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except _BAD as e:
        log.warning("%s can't be read (%s); keeping it aside", path.name, type(e).__name__)
        try:
            path.replace(path.with_suffix(f".broken-{int(time.time())}.json"))
        except OSError:
            pass
    try:
        out = read(json.loads(_backup(path).read_text(encoding="utf-8")))
    except _BAD:
        return None
    log.warning("using %s, from the save before the last one", _backup(path).name)
    return out


def save(path: Path, data: Any) -> None:
    """Raises OSError if it can't (a full or read-only disk). The old file is still there then."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=1, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())        # on the card, not just in memory, before the old one goes
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    if path.exists():
        path.replace(_backup(path))
    tmp.replace(path)
    try:
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass                            # some file systems can't sync a folder
