"""Exact integer budgeting of country-war loot, shared across money and resources."""

from fractions import Fraction


def fraction_of(amount: int, share) -> int:
    ratio = Fraction(str(share))
    return amount * ratio.numerator // ratio.denominator


def personnel_prices(rules):
    soldier = (
        rules["recruitment"]["money_per_soldier"]
        + rules["recruitment"]["food_per_soldier"] * rules["resources"]["food"]["price"]
    )
    spy = (
        soldier
        + rules["intelligence"]["spy_training_money"]
        + rules["intelligence"]["spy_training_food"] * rules["resources"]["food"]["price"]
    )
    return soldier, spy


def plan_loot(balance: int, inventory: dict[str, int], army_value: int, rules: dict):
    """Return money, resource counts, market value and cap; never exceed either cap."""
    cfg = rules["country_war"]
    cap = fraction_of(army_value, cfg["loot_army_value_share"])
    cash = fraction_of(balance, cfg["loot_share"])
    resources = {
        k: fraction_of(n, cfg["loot_share"])
        for k, n in inventory.items()
        if rules["resources"].get(k, {}).get("tradable")
    }
    resources = {k: n for k, n in resources.items() if n > 0}
    prices = {k: rules["resources"][k]["price"] for k in resources}
    available = cash + sum(resources[k] * prices[k] for k in resources)
    budget = min(cap, available)
    if available > budget:
        actual_cash = cash * budget // available
        actual_resources = {k: n * budget // available for k, n in resources.items()}
        remaining = budget - actual_cash - sum(actual_resources[k] * prices[k] for k in resources)
        extra = min(cash - actual_cash, remaining)
        actual_cash += extra
        remaining -= extra
        for key in sorted(resources):
            extra = min(resources[key] - actual_resources[key], remaining // prices[key])
            actual_resources[key] += extra
            remaining -= extra * prices[key]
        cash, resources = actual_cash, actual_resources
    resources = {k: n for k, n in resources.items() if n > 0}
    total = cash + sum(n * prices[k] for k, n in resources.items())
    return cash, resources, total, cap
