"""Config-driven prices and bonuses, shared by services, SQL ticks and calculator."""

from decimal import Decimal
import math
from sqlalchemy import select
from game.models import Country
from game.core import power_expression, production_expression


def factory_upgrade_cost(rules, level):
    """One technology upgrade for the entire factory type, with linear pricing."""
    cfg = rules["industry"]
    return {
        "money": cfg["upgrade_money"] * level,
        "cost": {key: amount * level for key, amount in cfg["upgrade_cost"].items()},
    }


def building_cost(rules, kind, quantity):
    """New buildings inherit their type's purchased technology at the base build price."""
    spec = rules["buildings"][kind]
    return {"money": spec["money"] * quantity, "cost": {key: amount * quantity for key, amount in spec["cost"].items()}}


def mining_card_limit(rules, level):
    return rules["mining"]["cards_per_level"] * level


def expansion_factor(rules, land, quantity):
    """Sum parcel prices in logarithmic time; large requests must not block the bot."""
    cfg = rules["expansion"]
    n, m, a, b = quantity, cfg["scaling_land"], cfg["land_per_purchase"], land
    total = quantity
    while True:
        total += (n - 1) * n * (a // m) // 2 + n * (b // m)
        a, b = a % m, b % m
        maximum = a * n + b
        if maximum < m:
            return total
        n, b = maximum // m, maximum % m
        m, a = a, m


def required_power(production, rules):
    cfg = rules["military_economy"]
    return max(cfg["minimum_power"], math.ceil(Decimal(str(production)) * Decimal(str(cfg["power_per_production"]))))


async def military_status(session, rules, country):
    power, production = (
        await session.execute(
            select(power_expression(rules), production_expression(rules)).where(Country.id == country.id)
        )
    ).one()
    required = required_power(production, rules)
    readiness = min(1, float(power) / required) if country.army_hunger >= rules["military_economy"]["hunger_min"] else 0
    return {"power": int(power), "production": int(production), "required": required, "readiness": readiness}


def economic_scale(production, rules):
    cfg = rules["daily_bonus"]
    return min(cfg["max_scale"], max(1, 1 + int(production) // cfg["scale_unit"]))


def bank_limit(rules, level):
    return math.floor(
        Decimal(rules["banking"]["maximum_deposit"])
        * Decimal(str(rules["banking"]["deposit_limit_growth"])) ** (level - 1)
    )


def bank_upgrade_cost(rules, level):
    cfg = rules["banking"]
    factor = Decimal(str(cfg["upgrade_cost_growth"])) ** (level - 1)
    return {
        "money": math.ceil(cfg["upgrade_money"] * factor),
        "cost": {k: math.ceil(n * factor) for k, n in cfg["upgrade_cost"].items()},
    }


def deposit_return(deposit, now):
    """Return the principal minus the frozen penalty; matured deposits pay full interest."""
    from game.core import aware

    if aware(deposit.matures_at) <= now:
        return deposit.payout, False
    return math.floor(Decimal(deposit.principal) * (1 - Decimal(str(deposit.early_loss_share)))), True


def export_value(rules, asset, quantity, readiness):
    unit = asset in rules["units"]
    price = rules["market"]["unit_prices"][asset] if unit else rules["resources"][asset]["price"]
    multiplier = rules["market"]["unit_export_multiplier" if unit else "system_sell_multiplier"]
    base = math.floor(Decimal(price) * quantity * Decimal(str(multiplier)))
    return math.floor(
        Decimal(base) * (1 + Decimal(str(rules["military_economy"]["export_bonus"])) * Decimal(str(readiness)))
    )
