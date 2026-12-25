"""RFC 8785 JSON Canonicalization, and the digests jevkit builds on it."""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from typing import Any

__all__ = ["canonical_json", "digest", "request_id", "record_id"]


def _check_finite(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"cannot canonicalize non-finite number: {value!r}")
    if isinstance(value, dict):
        for v in value.values():
            _check_finite(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _check_finite(v)


def _number(value: float) -> str:
    """Shortest round-trip form, laid out the way ECMAScript does it.

    RFC 8785 defines number formatting as what JavaScript's ``JSON.stringify``
    emits: ``1.0`` is ``1``, ``1e16`` is ``10000000000000000``. Python's own
    ``repr`` finds the same digits but lays them out differently.
    """
    if value == 0:
        return "0"
    sign, digit_tuple, exp = Decimal(repr(value)).as_tuple()
    digits = "".join(map(str, digit_tuple))
    point = len(digits) + exp
    digits = digits.rstrip("0")
    if 0 < point <= 21:
        if len(digits) <= point:
            body = digits.ljust(point, "0")
        else:
            body = f"{digits[:point]}.{digits[point:]}"
    elif -6 < point <= 0:
        body = "0." + "0" * -point + digits
    else:
        mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
        body = f"{mantissa}e{point - 1:+d}"
    return ("-" if sign else "") + body


def _string(value: str) -> str:
    # A lone surrogate has no UTF-8 form. JSON.stringify escapes it, so do that.
    return re.sub(
        "[\ud800-\udfff]",
        lambda m: f"\\u{ord(m.group()):04x}",
        json.dumps(value, ensure_ascii=False),
    )


def _key(key: Any) -> str:
    """The string ``json.dumps`` writes for this key, so an id survives a reload."""
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, (bool, int, float)):
        return next(iter(json.loads(json.dumps({key: None}))))
    raise TypeError(f"cannot canonicalize key of type {type(key).__name__}")


def _serialize(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, int):
        return int.__repr__(value)
    if isinstance(value, float):
        return _number(float(value))
    if isinstance(value, dict):
        items = sorted(((_key(k), v) for k, v in value.items()), key=lambda kv: kv[0])
        return "{" + ",".join(f"{_string(k)}:{_serialize(v)}" for k, v in items) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(_serialize, value)) + "]"
    raise TypeError(f"cannot canonicalize value of type {type(value).__name__}")


def canonical_json(value: Any) -> bytes:
    """Serialize to canonical JSON, following RFC 8785.

    Object keys sorted by code point, no insignificant whitespace, UTF-8,
    numbers in shortest form. NaN and Infinity are rejected rather than emitted
    as invalid JSON.

    One deliberate difference: an ``int`` beyond 2**53 keeps all its digits
    rather than being rounded to a double, so two large ids never share a digest.
    """
    _check_finite(value)
    return _serialize(value).encode("utf-8")


def digest(value: Any) -> str:
    """`sha256:<hex>` over the canonical form of ``value``."""
    return "sha256:" + hashlib.sha256(canonical_json(value)).hexdigest()


def request_id(state: Any, questions: dict[str, Any]) -> str:
    """Digest of state + questions, with no model.

    This is what pairs a golden-set record with its replay on a different
    model version, since the full record id includes the model and would
    therefore differ.
    """
    return digest({"questions": questions, "state": state})


def record_id(model: str, state: Any, questions: dict[str, Any]) -> str:
    """Digest of model + state + questions. The record's ``id`` field."""
    return digest({"model": model, "questions": questions, "state": state})
