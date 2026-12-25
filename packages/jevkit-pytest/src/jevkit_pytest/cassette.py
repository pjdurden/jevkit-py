"""Record and replay jev requests so tests do not hit the API.

A model call in a test is slow, costs money, needs a key in CI, and can change
its answer under you when the alias moves. The fix is the one VCR established
for HTTP: record real responses once, replay them forever, re-record on purpose.

A cassette is a `.jevl` file, the same format `drift`, `bench` and `calibrate`
read, so a recording made by your test suite is also a golden set you can replay
against the next model version.
"""

from __future__ import annotations

import copy
import inspect
import json
import os
from pathlib import Path
from typing import Any, Callable

from jevkit_core import Record, append_record, normalize_question, read_records, record_id

__all__ = ["Cassette", "CassetteMiss", "Mode"]

Mode = str  # "replay" | "record" | "auto" | "passthrough"

_MODES = ("replay", "record", "auto", "passthrough")


class CassetteMiss(LookupError):
    """A request was not on the cassette and the mode forbids recording."""


def _plain(value: Any) -> Any:
    """A JSON-shaped copy of ``value``, sharing nothing mutable with it.

    Requests and answers may hold SDK objects at any depth, and none of those
    can be written to a cassette as they are.
    """
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (str, int, float)):
        return value
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump())
    if hasattr(value, "__dict__"):
        return {k: _plain(v) for k, v in vars(value).items() if not k.startswith("_")}
    return value


def _plain_question(qid: str, question: Any) -> Any:
    """A question as sent to the HTTP API.

    ``Choice``/``Score``/``Noul`` objects may carry their type only in the class
    name, so it is written out here. A question built from an object therefore matches a
    recording of the same question written as a dict.
    """
    out = _plain(question)
    if isinstance(question, dict) or not isinstance(out, dict):
        return out
    out = {k: v for k, v in out.items() if v is not None}
    if "type" not in out:
        out["type"] = normalize_question(qid, question).type
    return out


def _plain_questions(questions: dict[str, Any]) -> dict[str, Any]:
    return {qid: _plain_question(qid, q) for qid, q in questions.items()}


def _response_to_parts(response: Any) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Pull (model, answers, usage) out of an SDK response or a plain dict."""
    if isinstance(response, dict):
        model, answers, usage = response.get("model", ""), response.get("answers", {}), response.get("usage")
    else:
        model = getattr(response, "model", "")
        answers = getattr(response, "answers", {})
        usage = getattr(response, "usage", None)

    # Through JSON, because the SDK keys Score levels by int and the file cannot.
    # A replay in this run then looks the same as one in the next.
    answers, usage = json.loads(json.dumps([_plain(answers or {}), _plain(usage)]))
    return str(model or ""), answers, usage


class _Levels(dict):
    """Score levels, readable as ``["1"]`` like the JSON or ``[1]`` like the SDK."""

    def __missing__(self, key: Any) -> Any:
        if isinstance(key, int) and str(key) in self:
            return self[str(key)]
        raise KeyError(key)


class _Fields(dict):
    """A dict whose keys are readable as attributes too."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(
                f"no field {name!r}; recorded fields are {', '.join(sorted(self)) or '(none)'}"
            ) from exc


class ReplayedAnswer(_Fields):
    """A replayed answer.

    Subclasses ``dict`` so ``answer["choice"]`` works, and mirrors the keys onto
    attributes so ``answer.choice`` works too. Test code written against either
    the SDK objects or the raw JSON keeps working without a shim.
    """

    def __init__(self, raw: dict[str, Any]) -> None:
        super().__init__(raw)
        if raw.get("type") == "score":
            for name in ("probabilities", "legend"):
                if isinstance(raw.get(name), dict):
                    self[name] = _Levels(raw[name])


class ReplayedResponse:
    """What a cassette hands back in place of a live API response."""

    def __init__(self, record: Record) -> None:
        self._record = record
        self.model = record.model
        # Copies, so a test that edits an answer does not change the next replay.
        self.answers = {
            qid: ReplayedAnswer(copy.deepcopy(a)) for qid, a in record.answers.items()
        }
        self.usage = None if record.usage is None else _Fields(copy.deepcopy(record.usage))
        self.id = record.id

    def _of_type(self, answer_type: str) -> dict[str, ReplayedAnswer]:
        return {qid: a for qid, a in self.answers.items() if a.get("type") == answer_type}

    # The SDK response groups answers this way, and its quickstart reads them so.

    @property
    def choices(self) -> dict[str, ReplayedAnswer]:
        return self._of_type("choice")

    @property
    def scores(self) -> dict[str, ReplayedAnswer]:
        return self._of_type("score")

    @property
    def nouls(self) -> dict[str, ReplayedAnswer]:
        return self._of_type("noul")

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"ReplayedResponse(model={self.model!r}, answers={list(self.answers)})"


class Cassette:
    """A recorded set of jev requests, replayed by request digest.

    ``mode`` controls what happens on a miss:

    - ``replay``      raise ``CassetteMiss``. The right default for CI.
    - ``auto``        replay a hit, call through and append on a miss.
    - ``record``      always call through and append, ignoring existing entries.
    - ``passthrough`` never touch the cassette.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        system_one: Callable[..., Any] | None = None,
        *,
        mode: Mode = "replay",
        model: str = "jev-latest",
    ) -> None:
        if mode not in _MODES:
            raise ValueError(f"mode must be one of {_MODES}, got {mode!r}")
        self.path = Path(path)
        self.mode = mode
        self.model = model
        self._system_one = system_one
        self._entries = self._load() if self.path.exists() and mode != "record" else {}
        self.played: list[str] = []
        self.recorded: list[str] = []

    def _load(self) -> dict[str, Record]:
        """Index the file by *requested*-model digest.

        A record stores the model that actually answered, which is what the
        format requires: `jev-latest` is an alias and the response says
        `jev-1.13.0`. But a test asks for the alias, so indexing on the answering
        model would miss every lookup. The requested model is kept in `meta` at
        record time and used to rebuild the index here.

        Later entries win, so re-recording a request appends rather than
        requiring a rewrite.
        """
        entries: dict[str, Record] = {}
        for record in read_records(self.path):
            requested = str(record.meta.get("requested_model") or record.model)
            entries[record_id(requested, record.state, record.questions)] = record
        return entries

    # -- introspection -----------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def unplayed(self) -> list[str]:
        """Entries on the cassette that were neither replayed nor recorded in this run.

        Usually means a test was deleted or a question was reworded, leaving a
        stale recording that will quietly rot.
        """
        return sorted(set(self._entries) - set(self.played) - set(self.recorded))

    def contains(self, state: Any, questions: dict[str, Any], *, model: str | None = None) -> bool:
        key = record_id(model or self.model, _plain(state), _plain_questions(questions))
        return key in self._entries

    # -- the call ----------------------------------------------------------

    def system_one(self, state: Any, questions: dict[str, Any], **kwargs: Any) -> Any:
        """Drop-in for a client's ``system_one``.

        Signature matches what both official SDKs expose, so a cassette can be
        passed anywhere a client is expected in a test.
        """
        model = kwargs.pop("model", None) or self.model

        if self.mode == "passthrough":
            return self._call_through(state, questions, model=model, **kwargs)

        for name in ("assets", "extra_body"):
            if kwargs.get(name) is not None:
                raise ValueError(
                    f"{name}= changes the answer but is not part of a .jevl record, so a "
                    f"cassette would replay the wrong one. Use mode='passthrough'."
                )

        # Copied before the call, so the record holds what was asked even if the
        # client or the test changes these objects afterwards.
        sent_state, sent_questions = _plain(state), _plain_questions(questions)
        key = record_id(model, sent_state, sent_questions)

        if self.mode != "record":
            hit = self._entries.get(key)
            if hit is not None:
                self.played.append(key)
                return ReplayedResponse(hit)

        if self.mode == "replay":
            raise CassetteMiss(
                f"no recording for this request on {self.path}.\n"
                f"  digest: {key}\n"
                f"  Re-run with mode='auto' (or --jev-record) to record it, and commit the "
                f"updated cassette."
            )

        response = self._call_through(state, questions, model=model, **kwargs)
        if inspect.isawaitable(response):
            if inspect.iscoroutine(response):
                response.close()
            raise TypeError(
                "system_one returned an awaitable. A cassette records synchronous clients "
                "only; pass a synchronous callable."
            )
        actual_model, answers, usage = _response_to_parts(response)
        record = Record(
            model=actual_model or model,
            state=sent_state,
            questions=sent_questions,
            answers=answers,
            usage=usage,
            meta={"requested_model": model},
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        append_record(self.path, record)
        self._entries[key] = record
        # The live response is returned rather than the record: recording must
        # not change what the code under test sees.
        self.recorded.append(key)
        return response

    __call__ = system_one

    def _call_through(self, state: Any, questions: dict[str, Any], **kwargs: Any) -> Any:
        if self._system_one is None:
            raise CassetteMiss(
                f"cassette {self.path} is in mode {self.mode!r} and needs to call the API, "
                f"but no client was supplied. Pass system_one= when constructing it."
            )
        return self._system_one(state, questions, **kwargs)
