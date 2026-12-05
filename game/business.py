"""Business prices and projections shared by services, menus and the calculator."""

from decimal import Decimal, localcontext
import math
import hashlib
import json
from types import SimpleNamespace
from game.core import GameError, positive_quantity

MAX_AMOUNT = 2**63 - 1


def configuration_hash(rules):
    return hashlib.sha256(json.dumps(rules["business"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def dec(value):
    return Decimal(str(value))


def delivery_seconds(spec):
    return spec.get("seconds", round(spec.get("hours", 0) * 3600))


def wage_per_worker(business, cfg):
    return math.ceil(
        dec(cfg["salary_per_worker"])
        / cfg["salary_period_hours"]
        * (1 - (dec(cfg["departments"]["hr"]["effect"]) if business.departments.get("hr") else 0))
    )


def kit_demand(workers, cfg):
    return math.ceil(workers * dec(cfg["kits_per_worker_hour"]))


def scaled(base, factor, exponent, cfg, *, bounded=False):
    if not isinstance(exponent, int) or exponent < 0:
        raise GameError("Некорректный уровень бизнеса.")
    if exponent > cfg["numeric_guard_exponent"]:
        if bounded:
            return Decimal(MAX_AMOUNT)
        raise GameError("Стоимость превышает поддерживаемый денежный диапазон.")
    with localcontext() as ctx:
        ctx.prec = 50
        value = dec(base) * dec(factor) ** exponent
    if value > MAX_AMOUNT:
        if bounded:
            return Decimal(MAX_AMOUNT)
        raise GameError("Стоимость превышает поддерживаемый денежный диапазон.")
    return value


def staff_required(level, cfg):
    return math.ceil(scaled(cfg["base_workers"], cfg["worker_growth"], level - 1, cfg))


def slots(level, cfg):
    return cfg["equipment_slots"] + (level - 1) * cfg["equipment_slots_per_level"]


def warehouse_capacity(level, cfg):
    return math.ceil(scaled(cfg["warehouse_capacity"], cfg["warehouse_capacity_growth"], level - 1, cfg))


def training_price(cfg):
    return cfg["training_money"]


def level_cost(level, cfg):
    return {
        "money": math.ceil(scaled(cfg["upgrade_money"], cfg["upgrade_money_growth"], level - 1, cfg)),
        "cost": {
            k: math.ceil(scaled(v, cfg["upgrade_resource_growth"], level - 1, cfg))
            for k, v in cfg["upgrade_cost"].items()
        },
        "land": math.ceil(scaled(cfg["upgrade_land"], cfg["upgrade_land_growth"], level - 1, cfg)),
    }


def department_cost(level, kind, cfg):
    spec = cfg["departments"].get(kind)
    if not spec:
        raise GameError("Неизвестный отдел бизнеса.")
    return {
        "money": math.ceil(
            scaled(cfg["upgrade_money"] * dec(spec["money_share"]), cfg["upgrade_money_growth"], level - 1, cfg)
        ),
        "cost": {},
    }


def warehouse_cost(level, cfg):
    return {
        "money": math.ceil(scaled(cfg["warehouse_money"], cfg["warehouse_price_growth"], level - 1, cfg)),
        "cost": {
            k: math.ceil(scaled(v, cfg["warehouse_price_growth"], level - 1, cfg))
            for k, v in cfg["warehouse_cost"].items()
        },
        "land": math.ceil(scaled(cfg["warehouse_land"], cfg["warehouse_land_growth"], level - 1, cfg)),
    }


def equipment_cost(level, kind, quantity, cfg, production_level=1, efficiency_level=1):
    positive_quantity(quantity, {})
    spec = cfg["equipment"].get(kind)
    if not spec:
        raise GameError("Неизвестное оборудование.")
    base = scaled(spec["money"], cfg["equipment_price_growth"], level - 1, cfg)
    factor = dec(cfg["equipment_upgrade_growth"])

    def series(count):
        if count > cfg["numeric_guard_exponent"]:
            raise GameError("Стоимость технологии превышает денежный диапазон.")
        return (factor**count - 1) / (factor - 1)

    premium = 1 + dec(cfg["equipment_upgrade_share"]) * (series(production_level - 1) + series(efficiency_level - 1))
    price = math.ceil(base * premium) * quantity
    if price > MAX_AMOUNT:
        raise GameError("Сумма покупки превышает денежный диапазон.")
    # New units inherit paid technology; its resource costs are included as well.
    upgrades = (production_level - 1) * production_level // 2 + (efficiency_level - 1) * efficiency_level // 2
    return {"money": price, "cost": {k: v * upgrades * quantity for k, v in cfg["equipment_upgrade_cost"].items()}}


def equipment_upgrade_cost(level, equipment, axis, cfg):
    current = getattr(equipment, axis + "_level")
    if current >= level + cfg["equipment_level_offset"]:
        raise GameError("Технология достигла предела для этого уровня бизнеса. Сначала повысьте бизнес.")
    base = scaled(cfg["equipment"][equipment.kind]["money"], cfg["equipment_price_growth"], level - 1, cfg)
    price = (
        math.ceil(scaled(base * dec(cfg["equipment_upgrade_share"]), cfg["equipment_upgrade_growth"], current - 1, cfg))
        * equipment.amount
    )
    if price > MAX_AMOUNT:
        raise GameError("Стоимость улучшения превышает денежный диапазон.")
    return {
        "money": price,
        "cost": {k: v * current * equipment.amount for k, v in cfg["equipment_upgrade_cost"].items()},
    }


def rates(business, equipment, rules):
    cfg = rules["business"]
    required = staff_required(business.level, cfg)
    workers = business.workers
    staffing = min(Decimal(1), Decimal(workers) / required)
    base = scaled(cfg["base_revenue"], cfg["revenue_growth"], business.level - 1, cfg, bounded=True)
    energy_growth = scaled(1, cfg["equipment_energy_growth"], business.level - 1, cfg, bounded=True)
    shares = Decimal(0)
    demand = Decimal(0)
    for item in equipment:
        spec = cfg["equipment"][item.kind]
        shares += (
            item.amount
            * dec(spec["income_share"])
            * (1 + (item.production_level - 1) * dec(cfg["equipment_production_bonus"]))
        )
        demand += math.ceil(
            item.amount
            * dec(spec["energy"])
            * energy_growth
            / (1 + (item.efficiency_level - 1) * dec(cfg["equipment_efficiency_bonus"]))
        )
    gross = (
        math.floor(
            min(
                Decimal(MAX_AMOUNT),
                base
                * (1 + shares)
                * (
                    1 + (dec(cfg["departments"]["marketing"]["effect"]) if business.departments.get("marketing") else 0)
                ),
            )
        )
        * min(workers, required)
        // required
    )
    wage = wage_per_worker(business, cfg) * workers
    tax = dec(cfg["tax_rate"]) * (
        1 - (dec(cfg["departments"]["finance"]["effect"]) if business.departments.get("finance") else 0)
    )
    kit_rate = kit_demand(workers, cfg)
    supplied = min(Decimal(1), business.kits / kit_rate) if kit_rate else Decimal(1)
    supply_factor = dec(cfg["unsupplied_revenue"]) + (1 - dec(cfg["unsupplied_revenue"])) * supplied
    gross = math.floor(gross * supplied + math.floor(gross * dec(cfg["unsupplied_revenue"])) * (1 - supplied))
    demand = math.ceil(demand * min(workers, required) / required)
    own_energy = min(demand, business.energy_stock)
    imported = max(Decimal(0), demand - own_energy)
    energy_cost = imported * cfg["energy_import_price"]
    taxes = max(Decimal(0), gross - energy_cost - wage) * tax
    return {
        "required": required,
        "staffing": staffing,
        "base": base,
        "gross": gross,
        "wages": wage,
        "tax_rate": tax,
        "taxes": taxes,
        "kits": kit_rate,
        "energy": demand,
        "energy_cost": energy_cost,
        "cash": math.floor(gross - energy_cost - taxes),
        "net": math.floor(gross - energy_cost - taxes - wage),
        "grid_net": math.floor(
            gross
            - demand * cfg["energy_import_price"]
            - wage
            - max(Decimal(0), gross - demand * cfg["energy_import_price"] - wage) * tax
        ),
        "supply_factor": supply_factor,
    }


def changed(business, **values):
    keys = ("level", "workers", "departments", "kits", "energy_stock", "warehouse_level")
    return SimpleNamespace(**{**{k: getattr(business, k) for k in keys}, **values})
