# Licensed under the LGPL: https://www.gnu.org/licenses/old-licenses/lgpl-2.1.en.html
# For details: https://github.com/pylint-dev/astroid/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/astroid/blob/main/CONTRIBUTORS.txt

"""Tests for typed unknowns: values whose type is known but not their value.

``int(text)`` infers to an ``Instance`` of ``int`` ("some int"). Operations on
such values keep the type when it can be known.
"""

from __future__ import annotations

import pytest

from astroid import bases, extract_node, nodes, util


def _infer_all(code: str) -> list:
    return extract_node(code).inferred()


def _infer_expression(expression: str) -> list[str]:
    """Describe what ``expression`` infers to, with ``text`` an unknown value."""
    return [_describe(i) for i in _infer_all(f"def f(text):\n    {expression} #@")]


def _describe(inferred) -> str:
    if isinstance(inferred, util.UninferableBase):
        return "Uninferable"
    if type(inferred) is bases.Instance:
        return f"some {inferred.name}"
    if isinstance(inferred, nodes.Const):
        return repr(inferred.value)
    return type(inferred).__name__


@pytest.mark.parametrize(
    "code, expected",
    [
        ("2 + 3", "5"),
        ("int(text) + 1", "some int"),
        ("1 + int(text)", "some int"),
        ("int(text) + int(text)", "some int"),
        ("int(text) / 2", "some float"),
        ("float(text) * 2", "some float"),
        ("int(text) + 2.5", "some float"),
        ("int(text) * 1j", "some complex"),
        ("True & int(text)", "some int"),
        ("'apple' * int(text)", "some str"),
        ("b'pear' * int(text)", "some bytes"),
        ("'%d apples' % int(text)", "some str"),
        ("int(text) ** 2", "Uninferable"),
        ("[] + int(text)", "Uninferable"),
        ("int(text) + None", "Uninferable"),
        ("int(text) + 'banana'", "Uninferable"),
    ],
)
def test_binary_operation(code: str, expected: str) -> None:
    assert _infer_expression(code) == [expected]


def test_augmented_assignment() -> None:
    code = """
    apples = int(input())
    apples += 1
    apples #@
    """
    assert [_describe(i) for i in _infer_all(code)] == ["some int"]


def test_unsupported_binary_operation() -> None:
    node = extract_node("int(input()) + 'banana'")
    [error] = node.type_errors()
    assert str(error) == "unsupported operand type(s) for +: 'int' and 'str'"


@pytest.mark.parametrize(
    "code, expected",
    [
        ("-int(text)", "some int"),
        ("~int(text)", "some int"),
        ("not int(text)", "some bool"),
        ("+float(text)", "some float"),
        ("~float(text)", "Uninferable"),
        ("-text", "Uninferable"),
    ],
)
def test_unary_operation(code: str, expected: str) -> None:
    assert _infer_expression(code) == [expected]


def test_unsupported_unary_operation() -> None:
    node = extract_node("~float(input())")
    [error] = node.type_errors()
    assert "bad operand type for unary ~: float" in str(error)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("int(text) < 3", "some bool"),
        ("int(text) == 'apple'", "some bool"),
        ("1 <= int(text) <= 10", "some bool"),
        ("int(text) < 3 < 2", "False"),
        ("int(text) < 'apple'", "Uninferable"),
        ("int(text) == []", "Uninferable"),
        ("1 < 2", "True"),
        ("text < 3", "Uninferable"),
    ],
)
def test_comparison(code: str, expected: str) -> None:
    assert _infer_expression(code) == [expected]


@pytest.mark.parametrize(
    "code, expected",
    [
        ("int(text).bit_length()", "some int"),
        ("(5).bit_count()", "some int"),
        ("int(text).to_bytes(2)", "some bytes"),
        ("float(text).is_integer()", "some bool"),
        ("float(text).hex()", "some str"),
        ("len(text)", "some int"),
        ("len(list(text))", "some int"),
        ("str(text)", "some str"),
        ("str()", "''"),
        ("str(text).strip()", "some str"),
        ("str(text) + 'apple'", "some str"),
        ("'kiwi'.find('z')", "some int"),
        ("'kiwi'.encode()", "some bytes"),
        ("b'kiwi'.upper()", "some bytes"),
    ],
)
def test_call_result(code: str, expected: str) -> None:
    assert _infer_expression(code) == [expected]


def test_join_keeps_both_values() -> None:
    code = """
    def apples(basket, text):
        if basket:
            count = 1
        else:
            count = int(text) + 1
        count #@
    """
    assert [_describe(i) for i in _infer_all(code)] == ["1", "some int"]
