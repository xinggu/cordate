"""Numerical example owned by this configuration, not the framework core."""

import math
import random


def _integer(value, name, lower, upper):
    """Accept finite JSON integer values; never coerce bool or truncate floats."""
    if type(value) is int:
        normalized = value
    elif type(value) is float and math.isfinite(value) and value.is_integer():
        normalized = int(value)
    else:
        raise ValueError(f"{name} must be an integer")
    if not lower <= normalized <= upper:
        raise ValueError(f"{name} must be between {lower} and {upper}")
    return normalized


def estimate_pi(arguments, context):
    """Return a bounded Monte Carlo estimate without external side effects.

    M07 validates the published input/output schemas and wraps this data in its
    ToolResult.  These local checks also make direct reference use predictable.
    Exceptions from checkpoint() propagate; partial samples are not returned as
    a completed result.  Use a controlled worker for CPU-bound execution.
    """
    if not isinstance(arguments, dict) or set(arguments) != {"samples", "seed"}:
        raise ValueError("arguments must contain exactly samples and seed")
    samples = _integer(arguments["samples"], "samples", 100, 1_000_000)
    seed = _integer(arguments["seed"], "seed", 0, 4_294_967_295)

    rng = random.Random(seed)
    inside = 0
    for index in range(samples):
        if index % 4096 == 0:
            context.checkpoint()
        x = rng.uniform(-1.0, 1.0)
        y = rng.uniform(-1.0, 1.0)
        if x * x + y * y <= 1.0:
            inside += 1
    context.checkpoint()

    proportion = inside / samples
    return {
        "samples": samples,
        "seed": seed,
        "inside": inside,
        "estimate": 4.0 * proportion,
        "standard_error": 4.0 * math.sqrt(proportion * (1.0 - proportion) / samples),
    }
