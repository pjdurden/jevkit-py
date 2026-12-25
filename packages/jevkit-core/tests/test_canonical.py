import json
import pytest
from jevkit_core import canonical_json, digest, record_id, request_id


def test_key_order_does_not_change_canonical_form():
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})


def test_canonical_form_has_no_insignificant_whitespace():
    assert canonical_json({"a": [1, 2]}) == b'{"a":[1,2]}'


def test_canonical_form_is_utf8_not_escaped():
    assert canonical_json({"k": "café"}) == '{"k":"café"}'.encode("utf-8")


def test_non_finite_numbers_are_rejected():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            canonical_json({"x": bad})
    with pytest.raises(ValueError):
        canonical_json({"nested": {"deep": [float("nan")]}})


def test_digest_is_stable_and_prefixed():
    d = digest({"a": 1})
    assert d.startswith("sha256:") and len(d) == 71
    assert d == digest({"a": 1})


def test_request_id_ignores_model_but_record_id_does_not():
    state, questions = "hello", {"q": {"type": "noul", "instructions": "ok?"}}
    assert record_id("jev-1.13.0", state, questions) != record_id("jev-1.14.0", state, questions)
    assert request_id(state, questions) == request_id(state, questions)


def test_record_id_changes_when_state_changes():
    q = {"q": {"type": "noul", "instructions": "ok?"}}
    assert record_id("m", "a", q) != record_id("m", "b", q)


@pytest.mark.parametrize("value, expected", [
    # Expected strings are what JSON.stringify prints.
    (1.0, b"1"), (-0.0, b"0"), (0.1, b"0.1"), (-2.50, b"-2.5"), (100.0, b"100"),
    (1e16, b"10000000000000000"), (1.5e20, b"150000000000000000000"), (1e21, b"1e+21"),
    (1.25e25, b"1.25e+25"), (1e-6, b"0.000001"), (1e-7, b"1e-7"), (1.5e-9, b"1.5e-9"),
    (5e-324, b"5e-324"), (1.7976931348623157e308, b"1.7976931348623157e+308"),
])
def test_floats_are_written_the_way_javascript_writes_them(value, expected):
    assert canonical_json(value) == expected


def test_large_integers_do_not_collide():
    assert digest(2**63) != digest(2**63 + 1)


def test_lone_surrogates_are_escaped():
    assert canonical_json({"\ud800": "\udfff"}) == b'{"\\ud800":"\\udfff"}'


def test_non_string_keys_keep_their_digest_after_a_reload():
    for value in ({9: "a", 10: "b"}, {1: "a", "2": "b"}, {True: 1, None: 2, 1.5: 3}):
        assert digest(value) == digest(json.loads(json.dumps(value)))
