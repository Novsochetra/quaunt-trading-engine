"""Deterministic condition expressions (treatment / baseline sets).

A tiny, safe expression language parsed with :mod:`ast` (never ``eval``):

* identifiers = feature column names (``vol_compression_flag``, ``h4_dist_sma_50`` ...),
* numeric / boolean literals, ``+ - * /``, unary ``-``,
* comparisons ``< <= > >= == !=`` (chains allowed), ``and`` / ``or`` / ``not``, parentheses.

Example: ``h4_dist_sma_50 > 0 and h4_sma_slope_50 > 0 and oi_base_change_24 > 0``.

Rows where any referenced identifier is null are *excluded* from both treatment and baseline
(:func:`condition_valid`), never treated as False.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable
from functools import reduce

import polars as pl


class ConditionError(ValueError):
    pass


_CMP: dict[type[ast.cmpop], Callable[[pl.Expr, pl.Expr], pl.Expr]] = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}
_BIN: dict[type[ast.operator], Callable[[pl.Expr, pl.Expr], pl.Expr]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
MAX_LENGTH = 2000


def _parse(text: str) -> ast.expr:
    if not text.strip():
        raise ConditionError("empty condition")
    if len(text) > MAX_LENGTH:
        raise ConditionError("condition too long")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise ConditionError(f"invalid condition syntax: {exc.msg}") from None
    return tree.body


def identifiers(text: str) -> list[str]:
    """Sorted unique identifiers referenced by the condition (validates the syntax)."""
    node = _parse(text)
    _to_expr(node)  # validate
    return sorted({n.id for n in ast.walk(node) if isinstance(n, ast.Name)})


def to_expr(text: str) -> pl.Expr:
    """Compile a condition into a polars boolean expression."""
    return _to_expr(_parse(text))


def _to_expr(node: ast.expr) -> pl.Expr:
    if isinstance(node, ast.BoolOp):
        parts = [_to_expr(v) for v in node.values]
        op = operator.and_ if isinstance(node.op, ast.And) else operator.or_
        return reduce(op, parts)
    if isinstance(node, ast.UnaryOp):
        inner = _to_expr(node.operand)
        if isinstance(node.op, ast.Not):
            return ~inner
        if isinstance(node.op, ast.USub):
            return -inner
        if isinstance(node.op, ast.UAdd):
            return inner
    if isinstance(node, ast.Compare):
        left = _to_expr(node.left)
        terms: list[pl.Expr] = []
        for cmp_op, comp in zip(node.ops, node.comparators, strict=True):
            fn = _CMP.get(type(cmp_op))
            if fn is None:
                raise ConditionError(f"unsupported comparison {type(cmp_op).__name__}")
            right = _to_expr(comp)
            terms.append(fn(left, right))
            left = right
        return reduce(operator.and_, terms)
    if isinstance(node, ast.BinOp):
        fn2 = _BIN.get(type(node.op))
        if fn2 is None:
            raise ConditionError(f"unsupported operator {type(node.op).__name__}")
        return fn2(_to_expr(node.left), _to_expr(node.right))
    if isinstance(node, ast.Name):
        return pl.col(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, bool | int | float):
        return pl.lit(node.value)
    raise ConditionError(f"unsupported element {type(node).__name__} in condition")


def condition_valid(text: str) -> pl.Expr:
    """True where every identifier of the condition is non-null."""
    names = identifiers(text)
    if not names:
        return pl.lit(True)
    return pl.all_horizontal([pl.col(n).is_not_null() for n in names])
