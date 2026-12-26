# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""pcjson.read, the one reading step for JSON that comes from a PC: size in characters, nesting depth, numbers. Pure, no relay."""
from __future__ import annotations

import json

import pytest

from it_support import pcjson

LIMIT = 256 * 1024


def lists(levels: int) -> str:
    return "[" * levels + "]" * levels


def dicts(levels: int) -> str:
    return '{"a":' * (levels - 1) + "{}" + "}" * (levels - 1)


def refusal(text, limit=None) -> pcjson.Refused:
    with pytest.raises(pcjson.Refused) as e:
        pcjson.read(text, limit)
    return e.value


def test_the_fixed_numbers_and_the_error_type():
    assert pcjson.MAX_DEPTH == 32
    assert pcjson.MAX_MESSAGE == LIMIT
    assert issubclass(pcjson.Refused, ValueError)


@pytest.mark.parametrize("number", [
    "NaN", "Infinity", "-Infinity", "1e400", "-1e400",
    "9223372036854775808", "-9223372036854775809", "18446744073709551616", "1" + "0" * 400,
    pytest.param("1" + "0" * 5000, id="more_digits_than_int_converts"),
    pytest.param("-1" + "0" * 5000, id="minus_more_digits_than_int_converts"),
])
def test_a_number_outside_the_range_becomes_null_wherever_it_is(number):
    out = pcjson.read('{"v":%s,"l":[1,%s,{"k":[%s]}],"keep":"x"}' % (number, number, number))
    assert out == {"v": None, "l": [1, None, {"k": [None]}], "keep": "x"}


@pytest.mark.parametrize("number", [0, -1, 9223372036854775807, -9223372036854775808, 2 ** 53 + 1])
def test_an_integer_inside_signed_64_bit_stays(number):
    out = pcjson.read('{"v":%d,"l":[%d]}' % (number, number))
    assert out == {"v": number, "l": [number]}
    assert type(out["v"]) is int and type(out["l"][0]) is int


def test_other_values_stay_as_they_are():
    text = '{"t":true,"f":false,"z":null,"x":1.5,"big":1e300,"s":"NaN","i":"9223372036854775808","e":{},"l":[]}'
    out = pcjson.read(text)
    assert out == json.loads(text)
    assert out["t"] is True and out["f"] is False and type(out["x"]) is float


def test_booleans_in_a_list_stay_booleans():
    out = pcjson.read("[true,false,1,0]")
    assert [type(v) for v in out] == [bool, bool, int, int]


def test_surrogates_are_left_for_the_separate_step():
    assert pcjson.read('{"\\udc00":["\\ud800"]}') == {"\udc00": ["\ud800"]}


@pytest.mark.parametrize("make", [lists, dicts])
def test_depth_32_is_read_and_33_is_not(make):
    assert pcjson.read(make(32)) == json.loads(make(32))
    assert refusal(make(33)).reason == "too_deep"


def test_a_scalar_inside_the_deepest_container_does_not_count():
    assert pcjson.read("[" * 32 + "1" + "]" * 32) == json.loads("[" * 32 + "1" + "]" * 32)


def test_depth_is_found_behind_shallow_siblings():
    assert refusal('{"a":1,"b":{},"c":' + lists(32) + ',"d":2}').reason == "too_deep"
    assert refusal('{"a":' + lists(32) + ',"b":1}').reason == "too_deep"


def test_a_too_deep_object_still_tells_its_top_level():
    e = refusal('{"t":"res","id":"abc","v":' + lists(32) + "}")
    assert e.reason == "too_deep"
    assert isinstance(e.message, dict) and e.message["t"] == "res" and e.message["id"] == "abc"


def test_a_too_deep_list_has_no_message():
    assert refusal(lists(33)).message is None


@pytest.mark.parametrize("text", [lists(5_000), dicts(5_000)], ids=["lists", "dicts"])
def test_thousands_of_levels_are_refused_without_recursion(text):
    assert refusal(text).reason in ("too_deep", "not_json")


@pytest.mark.parametrize("text", [lists(100_000), '{"a":' * 100_000 + "1" + "}" * 100_000], ids=["lists", "dicts"])
def test_a_hundred_thousand_levels_are_refused(text):
    e = refusal(text)
    assert e.reason in ("too_deep", "not_json") and e.message is None


def test_the_limit_is_inclusive_and_counts_characters():
    text = json.dumps({"v": "\u00e9" * 100}, ensure_ascii=False)
    assert len(text.encode()) > len(text)
    assert pcjson.read(text, len(text)) == {"v": "\u00e9" * 100}
    e = refusal(text, len(text) - 1)
    assert e.reason == "too_large" and e.message is None


def test_the_size_is_judged_before_the_text_is_parsed():
    e = refusal("{not json" + "x" * 100, 50)
    assert e.reason == "too_large" and e.message is None


def test_no_limit_means_no_limit():
    text = json.dumps({"v": "x" * (2 * LIMIT)})
    assert pcjson.read(text) == {"v": "x" * (2 * LIMIT)}


@pytest.mark.parametrize("text", ["", "{", "{broken", "nope", '{"a":1}x', b'"\xff"'])
def test_what_is_not_json_is_refused(text):
    e = refusal(text)
    assert e.reason == "not_json" and e.message is None


def test_bytes_are_read_like_text():
    assert pcjson.read(b'{"a":[1e400,2]}') == {"a": [None, 2]}
    assert pcjson.read(b'{"a":1}', 7) == {"a": 1}
    assert refusal(b'{"a":1}', 6).reason == "too_large"
    assert refusal(lists(33).encode()).reason == "too_deep"
