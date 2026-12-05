"""Shared deterministic combined-arms combat. No database access or player timers."""

from copy import deepcopy
from decimal import Decimal
import math
from sqlalchemy import case, func


def dec(value):
    return Decimal(str(value))


def points(force, powers):
    return {
        key: int(force.get(key, 0)) * (1 if key == "soldiers" else powers[key]) for key in powers.keys() | {"soldiers"}
    }


def formation(force, rules, alliance=False, weights=None):
    cfg = rules["combat"]
    powers = {k: v["power"] for k, v in rules["units"].items()}
    return formation_values(points(force, powers), cfg, alliance, weights)


def formation_values(values, cfg, alliance=False, weights=None):
    keys = [k for k in cfg["roles"] if k != "soldiers" or not alliance]
    total = sum(values.get(k, 0) for k in keys)
    if total <= 0:
        return {"raw": 0, "efficiency": Decimal(0), "power": 0, "coverage": {k: Decimal(0) for k in keys}}
    share_sum = sum(dec(cfg["roles"][k]["share"]) for k in keys)
    original = weights or {k: v["share"] for k, v in cfg["roles"].items()}
    weight_sum = sum(dec(original[k]) for k in keys)
    coverage = {
        k: min(Decimal(1), Decimal(values.get(k, 0)) / (Decimal(total) * dec(cfg["roles"][k]["share"]) / share_sum))
        for k in keys
    }
    completeness = sum(coverage[k] * dec(original[k]) / weight_sum for k in keys)
    efficiency = dec(cfg["base_efficiency"]) + (1 - dec(cfg["base_efficiency"])) * completeness
    potential = total * efficiency
    if weights is None:
        supported = sum(
            min(Decimal(values.get(k, 0)), Decimal(total) * dec(cfg["roles"][k]["share"]) / share_sum) for k in keys
        )
        potential = total * dec(cfg["base_efficiency"]) + supported * (1 - dec(cfg["base_efficiency"]))
        efficiency = potential / total
    return {"raw": total, "efficiency": efficiency, "power": math.floor(potential), "coverage": coverage}


def formation_sql(values, rules, alliance=False):
    cfg = rules["combat"]
    keys = [k for k in cfg["roles"] if k != "soldiers" or not alliance]
    total = sum(values[k] for k in keys)
    shares = sum(dec(cfg["roles"][k]["share"]) for k in keys)
    supported = 0
    for key in keys:
        target = total * (dec(cfg["roles"][key]["share"]) / shares)
        supported += case((values[key] <= target, values[key]), else_=target)
    return func.floor(total * dec(cfg["base_efficiency"]) + supported * (1 - dec(cfg["base_efficiency"])))


def force_value(force, rules):
    from game.war_loot import personnel_prices

    soldier, _ = personnel_prices(rules)
    return force.get("soldiers", 0) * soldier + sum(
        force.get(k, 0) * price for k, price in rules["market"]["unit_prices"].items()
    )


def raw(force, powers):
    return sum(points(force, powers).values())


def balanced_alliance_force(original, rules):
    """Build a mixed NPC within the same nominal power budget."""
    powers = {k: v["power"] for k, v in rules["units"].items()}
    budget = raw(original, powers)
    if budget < sum(powers.values()):
        return dict(original)
    shares = {k: dec(rules["combat"]["roles"][k]["share"]) for k in powers}
    total = sum(shares.values())
    result = {k: 1 for k in powers}
    remaining = budget - sum(powers.values())
    for key, power in powers.items():
        count = min(remaining // power, max(0, math.floor(budget * shares[key] / total / power) - 1))
        result[key] += count
        remaining -= count * power
    for key in sorted(powers, key=lambda k: result[k] * powers[k] / shares[k]):
        count = remaining // powers[key]
        result[key] += count
        remaining -= count * powers[key]
    return result


def supply_need(side, battle):
    resources = {}
    for key, count in side["force"].items():
        for resource, rate in battle["cfg"]["supply_per_unit"].get(key, {}).items():
            resources[resource] = resources.get(resource, Decimal(0)) + count * dec(rate)
    return {key: math.ceil(value) for key, value in resources.items() if value > 0}


def new_battle(a, b, rules, duration_seconds, alliance=False):
    cfg = deepcopy(rules["combat"])
    count = max(1, min(cfg["max_rounds"], math.ceil(duration_seconds / cfg["phase_seconds"])))
    battle = {
        "version": 2,
        "cfg": cfg,
        "powers": {k: v["power"] for k, v in rules["units"].items()},
        "alliance": alliance,
        "round": 0,
        "rounds": count,
        "seconds": duration_seconds / count,
        "history": [],
        "sides": {},
    }
    for key, force in [("a", a), ("b", b)]:
        force = {role: int(force.get(role, 0)) for role in cfg["roles"] if role != "soldiers" or not alliance}
        side = {
            "force": force,
            "initial": dict(force),
            "initial_raw": raw(force, battle["powers"]),
            "reinforced": 0,
            "score": 0,
            "order": "balanced",
            "repair_for": -1,
            "carry": {role: "0" for role in force},
            "losses": {role: 0 for role in force},
        }
        need = supply_need(side, battle)
        side["supplies"] = {k: n * min(count, cfg["opening_supply_rounds"]) for k, n in need.items()}
        battle["sides"][key] = side
    return battle


def supply_topup(side, battle):
    left = min(battle["cfg"]["supply_target_rounds"], battle["rounds"] - battle["round"])
    return {
        key: max(0, amount * left - side["supplies"].get(key, 0))
        for key, amount in supply_need(side, battle).items()
        if amount * left > side["supplies"].get(key, 0)
    }


def repair_cost(side, battle):
    power = raw(side["force"], battle["powers"])
    return {
        key: math.ceil(power * dec(rate))
        for key, rate in battle["cfg"]["repair_cost_per_power"].items()
        if power * dec(rate) > 0
    }


def reinforce(side, battle, available):
    remaining = max(0, math.floor(side["initial_raw"] * dec(battle["cfg"]["reinforcement_share"])) - side["reinforced"])
    powers = battle["powers"]
    added = {}
    for key in side["force"]:
        side["force"][key] = min(side["force"][key], available.get(key, 0))
    keys = list(side["force"])
    shares = sum(dec(battle["cfg"]["roles"][key]["share"]) for key in keys)
    target_total = raw(side["force"], powers) + remaining
    for fill_deficits in (True, False):
        status = formation_values(points(side["force"], powers), battle["cfg"], battle["alliance"])
        for key in sorted(keys, key=lambda k: status["coverage"].get(k, Decimal(1))):
            unit_power = 1 if key == "soldiers" else powers[key]
            reserve = max(0, available.get(key, 0) - side["force"][key])
            count = min(reserve, remaining // unit_power)
            if fill_deficits:
                target = target_total * dec(battle["cfg"]["roles"][key]["share"]) / shares
                count = min(count, max(0, math.floor(target / unit_power) - side["force"][key]))
            if count:
                side["force"][key] += count
                added[key] = added.get(key, 0) + count
                remaining -= count * unit_power
                side["reinforced"] += count * unit_power
    return added


def advance_round(battle):
    cfg = battle["cfg"]
    index = battle["round"]
    phase = cfg["phases"][index % len(cfg["phases"])]
    info = {}
    strengths = {}
    for key, side in battle["sides"].items():
        need = supply_need(side, battle)
        ration = min([Decimal(1)] + [Decimal(side["supplies"].get(k, 0)) / amount for k, amount in need.items()])
        for resource, amount in need.items():
            side["supplies"][resource] = max(0, side["supplies"].get(resource, 0) - amount)
        efficiency = dec(cfg["unsupplied_strength"]) + (1 - dec(cfg["unsupplied_strength"])) * ration
        form = formation_values(points(side["force"], battle["powers"]), cfg, battle["alliance"], phase["weights"])
        own = cfg["tactics"][side["order"]]
        opponent = battle["sides"]["b" if key == "a" else "a"]
        counter = Decimal(1)
        if opponent["order"] in own["beats"]:
            counter += dec(cfg["counter_bonus"])
        elif side["order"] in cfg["tactics"][opponent["order"]]["beats"]:
            counter -= dec(cfg["counter_bonus"])
        strength = Decimal(form["raw"]) * form["efficiency"] * efficiency * dec(own["strength"]) * counter
        strengths[key] = strength
        info[key] = {"order": side["order"], "ration": str(ration), "strength": str(strength), "losses": {}}
    total = strengths["a"] + strengths["b"]
    fraction = Decimal("0.5") if total == 0 else strengths["a"] / total
    apoints = math.floor(cfg["points_per_round"] * fraction)
    awarded = {"a": apoints, "b": cfg["points_per_round"] - apoints}
    for key, side in battle["sides"].items():
        side["score"] += awarded[key]
        share = fraction if key == "a" else 1 - fraction
        rate = (dec(cfg["round_loss_base"]) + dec(cfg["round_loss_disadvantage"]) * (1 - share)) * dec(
            cfg["tactics"][side["order"]]["losses"]
        )
        if side["repair_for"] == index:
            rate *= dec(cfg["repair_loss_multiplier"])
        for role, amount in side["force"].items():
            exact = amount * rate + dec(side["carry"].get(role, "0"))
            lost = min(amount, math.floor(exact))
            side["carry"][role] = str(exact - lost)
            side["force"][role] -= lost
            side["losses"][role] += lost
            info[key]["losses"][role] = lost
        info[key]["points"] = awarded[key]
    battle["history"].append({"round": index + 1, "name": phase["name"], "a": info["a"], "b": info["b"]})
    battle["round"] += 1
    return {key: info[key]["losses"] for key in info}


def winner_side(battle):
    difference = battle["sides"]["a"]["score"] - battle["sides"]["b"]["score"]
    tolerance = dec(battle["cfg"]["draw_margin_share"]) * battle["rounds"] * battle["cfg"]["points_per_round"]
    if abs(difference) <= tolerance:
        return None
    return "a" if difference > 0 else "b"


def alliance_action_cost(side, battle, action):
    if action == "supply":
        missing = supply_topup(side, battle)
        if not missing:
            return 0
        need = supply_need(side, battle)
        fraction = Decimal(sum(missing.values())) / max(1, sum(need.values()))
        return math.ceil(side["initial_raw"] * dec(battle["cfg"]["alliance_supply_money_per_power"]) * fraction)
    if action == "repair":
        return math.ceil(raw(side["force"], battle["powers"]) * dec(battle["cfg"]["alliance_repair_money_per_power"]))
    return 0
