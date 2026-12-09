"""Pure calculations used by operational processing metrics."""


def percentage(numerator: float, denominator: float) -> float:
    """Return a stable percentage without division-by-zero surprises."""
    if denominator <= 0:
        return 0.0
    return round(numerator * 100.0 / denominator, 2)


def optional_round(value, digits: int = 3) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)
