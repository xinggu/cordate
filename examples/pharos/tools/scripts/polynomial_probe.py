"""Small exact polynomial experiments; no arbitrary code or hidden state writes.

Coefficients are in ascending degree order. Inputs are rational strings, e.g.
"-2", "1/3" or "0.5". A finite grid is evidence about that grid only.
"""
from __future__ import annotations

from fractions import Fraction
import re

from cordate.errors import ResearchError

_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\d+/[1-9]\d*)\Z")


def _fail(message):
    raise ResearchError("invalid_arguments", message)


def _number(value):
    if not isinstance(value, str) or len(value) > 80 or not _NUMBER.fullmatch(value):
        _fail("Use bounded rational or decimal strings, not expressions or code")
    return Fraction(value)


def _polynomial(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 33:
        _fail("A polynomial needs 1..33 coefficients in ascending degree order")
    return [_number(v) for v in values]


def _evaluate(coefficients, x):
    value = Fraction(0)
    for coefficient in reversed(coefficients):
        value = value * x + coefficient
    return value


def probe(arguments, context):
    """Return exact experiment output; callers save it with ordinary state tools."""
    operation = arguments["operation"]
    context.checkpoint()
    if operation == "expand":
        if set(arguments) != {"operation", "factors"}:
            _fail("expand accepts only operation and factors")
        factors = arguments["factors"]
        if not isinstance(factors, list) or not 1 <= len(factors) <= 8:
            _fail("Supply 1..8 polynomial factors")
        product = [Fraction(1)]
        for values in factors:
            factor = _polynomial(values)
            if len(product) + len(factor) - 2 > 64:
                _fail("Expanded degree must not exceed 64")
            context.checkpoint()
            result = [Fraction(0)] * (len(product) + len(factor) - 1)
            for i, a in enumerate(product):
                for j, b in enumerate(factor):
                    result[i + j] += a * b
            product = result
        return {"operation": operation, "arithmetic": "exact_rational", "coefficients": list(map(str, product)),
                "scope": "algebraic expansion of the supplied finite polynomial factors"}
    if operation == "evaluate":
        if set(arguments) != {"operation", "coefficients", "points"}:
            _fail("evaluate accepts operation, coefficients and points")
        coefficients = _polynomial(arguments["coefficients"])
        points = arguments["points"]
        if not isinstance(points, list) or not 1 <= len(points) <= 256:
            _fail("Supply 1..256 points")
        values = []
        for point in points:
            context.checkpoint()
            x = _number(point)
            values.append({"x": str(x), "value": str(_evaluate(coefficients, x))})
        return {"operation": operation, "arithmetic": "exact_rational", "values": values,
                "scope": "only the supplied points; not a proof for all inputs"}
    if operation == "grid_check":
        required = {"operation", "coefficients", "start", "stop", "relation"}
        if not required <= set(arguments) or set(arguments) - required - {"step"}:
            _fail("grid_check requires coefficients, integer start/stop and relation; step is optional")
        coefficients = _polynomial(arguments["coefficients"])
        start, stop, step = arguments["start"], arguments["stop"], arguments.get("step", 1)
        if any(type(v) is not int or abs(v) > 10**9 for v in (start, stop, step)) or step == 0:
            _fail("Grid parameters must be bounded integers and step nonzero")
        grid = range(start, stop, step)
        if not 1 <= len(grid) <= 10000:
            _fail("The finite grid must contain 1..10000 points; stop is exclusive")
        tests = {"ge_zero": lambda v: v >= 0, "le_zero": lambda v: v <= 0,
                 "eq_zero": lambda v: v == 0, "gt_zero": lambda v: v > 0,
                 "lt_zero": lambda v: v < 0}
        relation = arguments["relation"]
        if relation not in tests:
            _fail("Unknown comparison relation")
        checked = 0
        counterexample = None
        for x in grid:
            context.checkpoint()
            value = _evaluate(coefficients, Fraction(x))
            checked += 1
            if not tests[relation](value):
                counterexample = {"x": str(x), "value": str(value)}
                break
        return {"operation": operation, "arithmetic": "exact_rational", "checked": checked,
                "requested_points": len(grid), "passed_on_grid": counterexample is None,
                "counterexample": counterexample, "relation": relation,
                "scope": "finite integer grid only; no universal mathematical claim"}
    _fail("Unknown polynomial experiment")
