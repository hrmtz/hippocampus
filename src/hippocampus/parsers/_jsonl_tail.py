"""Byte-oriented helpers for resumable JSONL parsing."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class JsonlRecord:
    offset: int
    end: int
    line_number: int
    entry: dict | None


def iter_complete_jsonl(path: Path, start_offset: int = 0) -> Iterator[JsonlRecord]:
    """Yield newline-terminated JSON objects at or after ``start_offset``.

    A trailing partial line is intentionally left unread so callers can store
    its starting offset and retry it after the writer appends the remainder.
    If a legacy/foreign offset lands in the middle of a line, parsing resumes
    at the next line boundary.
    """
    with open(path, "rb") as stream:
        offset = max(0, int(start_offset))
        if offset:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                stream.readline()
                offset = stream.tell()
            else:
                stream.seek(offset)

        line_number = 0
        while True:
            raw_offset = stream.tell()
            raw = stream.readline()
            if not raw:
                return
            if not raw.endswith(b"\n"):
                return
            end = stream.tell()
            entry = None
            try:
                decoded = json.loads(raw.decode("utf-8"))
                if isinstance(decoded, dict):
                    entry = decoded
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                pass
            yield JsonlRecord(raw_offset, end, line_number, entry)
            line_number += 1
