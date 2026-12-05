"""Side-effect-free projections matching the next production and income SQL ticks."""

from dataclasses import dataclass, replace
from decimal import Decimal
import math
from sqlalchemy import select
from game.models import Building, Inventory, Business, BusinessEquipment, utcnow
from game.progression import military_status
from game.services.extras import extra_state


def decimal(value):
    return Decimal(str(value))


@dataclass
class Economy:
    buildings: dict
    power: int
    army_hunger: float
    independent: bool
    energy_level: int
    condition: float
    uranium: int
    mining_cards: int
    mining_level: int
    mining_enabled: bool
    business_demand: Decimal = Decimal(0)
    business_stock: Decimal = Decimal(0)


async def economy_state(session, rules, country):
    rows = (
        await session.execute(
            select(Building.kind, Building.amount, Building.level).where(Building.country_id == country.id)
        )
    ).all()
    status = await military_status(session, rules, country)
    uranium = await session.scalar(
        select(Inventory.amount).where(Inventory.country_id == country.id, Inventory.resource == "uranium")
    )
    extra = await extra_state(session, country.id)
    business = await session.get(Business, country.id)
    demand = Decimal(0)
    if business:
        from game.business import rates
        from game.services.business import current_status

        if current_status(business, utcnow()) == "running":
            equipment = list(
                await session.scalars(select(BusinessEquipment).where(BusinessEquipment.country_id == country.id))
            )
            demand = rates(business, equipment, rules)["energy"]
    return Economy(
        {key: (amount, level) for key, amount, level in rows},
        status["power"],
        country.army_hunger,
        country.independent,
        country.energy_level,
        country.energy_condition,
        uranium or 0,
        extra.mining_cards,
        extra.mining_level,
        extra.mining_enabled,
        demand,
        business.energy_stock if business else Decimal(0),
    )


def change_building(state, kind, amount=None, level=None):
    counts = dict(state.buildings)
    old_amount, old_level = counts.get(kind, (0, 1))
    counts[kind] = (old_amount if amount is None else amount, old_level if level is None else level)
    return replace(state, buildings=counts)


def production(state, rules):
    by_kind = {}
    base_value = Decimal(0)
    for key, (amount, level) in state.buildings.items():
        spec = rules["buildings"][key]
        if not spec.get("resource"):
            continue
        base = amount * spec["output"] * (1 + (level - 1) * decimal(rules["industry"]["output_bonus_per_level"]))
        by_kind[key] = base
        base_value += base * rules["resources"][spec["resource"]]["price"]
    military = rules["military_economy"]
    required = max(military["minimum_power"], math.ceil(base_value * decimal(military["power_per_production"])))
    ready = (
        min(Decimal(1), Decimal(state.power) / required) if state.army_hunger >= military["hunger_min"] else Decimal(0)
    )
    bonus = 1 + ready * decimal(military["production_bonus"])
    resources = {}
    for key, amount in by_kind.items():
        resource = rules["buildings"][key]["resource"]
        resources[resource] = resources.get(resource, Decimal(0)) + amount * bonus
    actual = {key: math.floor(amount) for key, amount in resources.items()}
    return {
        "kinds": {key: math.floor(amount * bonus) for key, amount in by_kind.items()},
        "resources": actual,
        "value": sum(amount * rules["resources"][key]["price"] for key, amount in actual.items()),
    }


def energy(state, rules):
    cfg = rules["energy"]
    mi = rules["mining"]
    solar = state.buildings.get("solar", (0, 1))[0]
    nuclear = state.buildings.get("nuclear", (0, 1))[0]
    powered = (
        min(nuclear, state.uranium // cfg["uranium_per_nuclear"]) if state.condition > 0 and state.independent else 0
    )
    generated = (
        math.floor(
            (solar * cfg["solar_kwh"] + powered * cfg["nuclear_kwh"])
            * (1 + (state.energy_level - 1) * decimal(cfg["level_bonus"]))
            * decimal(state.condition)
            / cfg["condition_max"]
        )
        if state.independent
        else 0
    )
    active = min(state.mining_cards, generated // mi["energy_per_card"]) if state.mining_enabled else 0
    consumed = active * mi["energy_per_card"]
    business_power = min(
        generated - consumed,
        math.ceil(
            max(Decimal(0), state.business_demand * rules["business"]["energy_buffer_hours"] - state.business_stock)
        ),
    )
    coins = math.floor(active * mi["microcoins_per_card"] * (1 + (state.mining_level - 1) * decimal(mi["level_bonus"])))
    return {
        "energy": generated,
        "active": active,
        "consumed": consumed,
        "microcoins": coins,
        "income": math.floor((generated - consumed - business_power) * cfg["price_per_kwh"]),
        "business": business_power,
        "demand": state.mining_cards * mi["energy_per_card"],
    }
