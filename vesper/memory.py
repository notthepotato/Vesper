"""Vesper's long-term notes: a small JSON file of things you asked it to remember."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_NOTES = 200


@dataclass
class Note:
    id: int
    text: str
    created: float


class MemoryStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.notes: list[Note] = []
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text())
                self.notes = [Note(**n) for n in data.get("notes", [])]
            except (json.JSONDecodeError, TypeError):
                # Keep the broken file around instead of silently wiping it.
                self.path.rename(self.path.with_suffix(f".broken-{int(time.time())}.json"))
                self.notes = []

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"notes": [asdict(n) for n in self.notes]}, indent=2))
        tmp.replace(self.path)

    def add(self, text: str) -> Note:
        next_id = max((n.id for n in self.notes), default=0) + 1
        note = Note(id=next_id, text=text.strip(), created=time.time())
        self.notes.append(note)
        if len(self.notes) > MAX_NOTES:
            self.notes = self.notes[-MAX_NOTES:]
        self._save()
        return note

    def remove(self, note_id: int) -> Note | None:
        for i, n in enumerate(self.notes):
            if n.id == note_id:
                removed = self.notes.pop(i)
                self._save()
                return removed
        return None

    def as_prompt_block(self, max_chars: int | None = None) -> str:
        """All notes, or with max_chars the newest ones that fit."""
        if not self.notes:
            return "(nothing saved yet)"
        lines = [f"- [note {n.id}] {n.text}" for n in self.notes]
        if max_chars is not None:
            kept, size = 0, 0
            for line in reversed(lines):
                size += len(line) + 1
                if size > max_chars:
                    break
                kept += 1
            if kept < len(lines):
                lines = [f"({len(lines) - kept} older notes not shown)"] + lines[len(lines) - kept:]
        return "\n".join(lines)
