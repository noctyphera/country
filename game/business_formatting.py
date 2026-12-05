"""Whole-unit business displays; time uses hours/minutes instead of decimal hours."""

import math
from decimal import Decimal
from game.formatting import number as grouped, resource_emoji


def number(value):
    return grouped(math.floor(value)) if isinstance(value, (int, float, Decimal)) else str(value)


def money(value):
    return "¤" + number(value)


def price_text(spec, rules):
    parts = [money(spec["money"])] if spec.get("money") else []
    parts += [resource_emoji(k, rules) + " " + number(n) for k, n in spec.get("cost", {}).items()]
    return " · ".join(parts) or "без затрат"


def duration_hours(hours):
    seconds = max(0, math.floor(Decimal(str(hours)) * 3600))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{number(h)} ч. {m} мин."
    if m:
        return f"{m} мин. {s} сек."
    return f"{s} сек."
