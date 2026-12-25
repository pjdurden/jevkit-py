"""Reading and writing `.jevl` records. See docs/specs/record-format-v1.md."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, IO, Iterable, Iterator

from .canonical import record_id, request_id

__all__ = ["Record", "FORMAT_VERSION", "RecordFormatError",
           "read_records", "write_records", "append_record", "load_cassette"]

FORMAT_VERSION = 1

_REQUIRED = ("v", "id", "ts", "model", "request", "answers")


class RecordFormatError(ValueError):
    """A `.jevl` line is malformed, or its version is unreadable."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Record:
    model: str
    state: Any
    questions: dict[str, Any]
    answers: dict[str, Any]
    id: str = ""
    ts: str = field(default_factory=_utcnow)
    usage: dict[str, Any] | None = None
    label: dict[str, Any] | None = None
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not self.id:
            self.id = record_id(self.model, self.state, self.questions)

    @property
    def request_id(self) -> str:
        """Model-independent digest, used to pair across model versions."""
        return request_id(self.state, self.questions)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "v": FORMAT_VERSION,
            "id": self.id,
            "ts": self.ts,
            "model": self.model,
            "request": {"state": self.state, "questions": self.questions},
            "answers": self.answers,
        }
        if self.usage is not None:
            out["usage"] = self.usage
        if self.label is not None:
            out["label"] = self.label
        if self.tags:
            out["tags"] = list(self.tags)
        if self.meta:
            out["meta"] = dict(self.meta)
        # Unknown keys survive a read/write round trip.
        for k, v in self.extra.items():
            out.setdefault(k, v)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, source: str = "<memory>",
                  line_no: int = 0) -> "Record":
        where = f"{source}:{line_no}" if line_no else source
        if not isinstance(raw, dict):
            raise RecordFormatError(f"{where}: record must be a JSON object")

        version = raw.get("v")
        if version is None:
            raise RecordFormatError(f"{where}: missing required key 'v'")
        if not isinstance(version, int) or isinstance(version, bool):
            raise RecordFormatError(f"{where}: 'v' must be an integer, got {version!r}")
        if version > FORMAT_VERSION:
            raise RecordFormatError(
                f"{where}: record format v{version} is newer than this reader "
                f"(v{FORMAT_VERSION}). Upgrade jevkit-core rather than guessing."
            )

        if version < 1:
            raise RecordFormatError(f"{where}: 'v' must be at least 1, got {version!r}")

        missing = [k for k in _REQUIRED if k not in raw]
        if missing:
            raise RecordFormatError(f"{where}: missing required key(s): {', '.join(missing)}")

        request = raw["request"]
        if not isinstance(request, dict) or "questions" not in request:
            raise RecordFormatError(f"{where}: 'request' must be an object with 'questions'")
        if not isinstance(request["questions"], dict):
            raise RecordFormatError(f"{where}: 'questions' must be an object")
        if not isinstance(raw["answers"], dict):
            raise RecordFormatError(f"{where}: 'answers' must be an object")
        if raw.get("label") is not None and not isinstance(raw["label"], dict):
            raise RecordFormatError(f"{where}: 'label' must be an object keyed by question id")

        known = set(_REQUIRED) | {"usage", "label", "tags", "meta"}
        return cls(
            model=raw["model"],
            state=request.get("state"),
            questions=request["questions"],
            answers=raw["answers"],
            id=raw["id"],
            ts=raw["ts"],
            usage=raw.get("usage"),
            label=raw.get("label"),
            tags=list(raw.get("tags") or []),
            meta=dict(raw.get("meta") or {}),
            extra={k: v for k, v in raw.items() if k not in known},
        )


def read_records(path: str | os.PathLike[str] | IO[str]) -> Iterator[Record]:
    """Yield records from a `.jevl` file.

    A line that fails to parse raises. Skipping silently would let a truncated
    golden set look like a passing one.
    """
    if hasattr(path, "read"):
        yield from _read_stream(path, getattr(path, "name", "<stream>"))  # type: ignore[arg-type]
        return
    with open(path, "r", encoding="utf-8") as fh:
        yield from _read_stream(fh, str(path))


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _read_stream(fh: IO[str], source: str) -> Iterator[Record]:
    for line_no, line in enumerate(fh, start=1):
        # `cat` can leave a byte order mark at the start of any line.
        stripped = line.strip().lstrip("\ufeff")
        if not stripped:
            continue
        try:
            raw = json.loads(stripped, parse_constant=_reject_constant)
        except ValueError as exc:
            raise RecordFormatError(f"{source}:{line_no}: invalid JSON: {exc}") from exc
        yield Record.from_dict(raw, source=source, line_no=line_no)


def _to_line(record: Record) -> str:
    raw = record.to_dict()
    line = json.dumps(raw, ensure_ascii=False, allow_nan=False)
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:  # A lone surrogate can only be stored escaped.
        line = json.dumps(raw, allow_nan=False)
    return line + "\n"


def write_records(path: str | os.PathLike[str], records: Iterable[Record]) -> int:
    # Serialize everything before opening the file. Opening truncates it, which
    # would lose data if a record is not serializable or if ``records`` is still
    # being read from the same path.
    lines = [_to_line(record) for record in records]
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    return len(lines)


def append_record(path: str | os.PathLike[str], record: Record) -> None:
    line = _to_line(record).encode("utf-8")
    with open(path, "ab+") as fh:
        # A file that lost its final newline would otherwise glue two records
        # into one unreadable line.
        if fh.seek(0, os.SEEK_END) > 0:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = b"\n" + line
        fh.write(line)


def load_cassette(path: str | os.PathLike[str]) -> dict[str, Record]:
    """Map record id -> Record, last occurrence winning.

    Re-recording a request appends rather than rewrites, so the last line for
    an id is the current answer.
    """
    table: dict[str, Record] = {}
    for record in read_records(path):
        table[record.id] = record
    return table
