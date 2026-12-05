"""Config-only calculator: never opens a database connection."""

import shlex
import math
from decimal import Decimal
from game.core import GameError, positive_quantity
from game.formatting import money, number
from game.progression import building_cost, factory_upgrade_cost, bank_upgrade_cost
from game.formatting import resource_emoji


def calculate(request, rules):
    try:
        parts = shlex.split(request.strip())
    except ValueError as exc:
        raise GameError("Проверьте кавычки в названии.") from exc
    if len(parts) < 2 or not parts[-1].isascii() or not parts[-1].isdecimal():
        raise GameError("Пример: рассчитать лесопилка 100. Для улучшений: рассчитать улучшение лесопилка 2.")
    qty = int(parts.pop())
    positive_quantity(qty, rules)
    mode = "build"
    if parts[0].casefold() in {"улучшение", "улучшить"}:
        mode = "upgrade"
        parts.pop(0)
    elif parts[0].casefold() in {"купить", "построить", "покупка", "постройка"}:
        parts.pop(0)
    name = " ".join(parts).casefold().replace("ё", "е")
    lookup = {k.casefold(): k for cat in ("buildings", "units", "properties", "cases", "resources") for k in rules[cat]}
    for cat in ("buildings", "units", "properties", "cases", "resources"):
        lookup.update({v["name"].casefold().replace("ё", "е"): k for k, v in rules[cat].items()})
    lookup.update(rules["calculator"]["aliases"])
    key = lookup.get(name, name)
    note = ""
    if mode == "upgrade":
        title, spec, note = upgrade_cost(key, qty, rules)
    elif key in rules["buildings"]:
        spec = building_cost(rules, key, qty)
        title = rules["buildings"][key]["name"]
        note = f"\nНужно земли: {number(rules['buildings'][key]['land'] * qty)}. Базовая цена постройки."
    elif key in rules["units"]:
        spec = {
            "money": rules["units"][key]["money"] * qty,
            "cost": {k: n * qty for k, n in rules["units"][key]["cost"].items()},
        }
        title = rules["units"][key]["name"]
    elif key in rules["properties"] or key in rules["cases"]:
        cat = "properties" if key in rules["properties"] else "cases"
        if cat == "properties" and qty != 1:
            raise GameError("Каждый предмет имущества можно иметь только в одном экземпляре.")
        source = rules[cat][key]
        title = source["name"]
        spec = {"money": source["price"] * qty, "cost": {}}
    elif key == "rocket" or key in rules["space"]["items"]:
        source = rules["space"]
        source = (
            {"money": source["rocket_money"], "cost": source["rocket_cost"]}
            if key == "rocket"
            else source["items"][key]
        )
        title = rules["resources"][key]["name"]
        spec = {"money": source["money"] * qty, "cost": {k: n * qty for k, n in source["cost"].items()}}
    elif key in rules["resources"] and rules["resources"][key].get("tradable"):
        price = math.ceil(
            Decimal(rules["resources"][key]["price"]) * Decimal(str(rules["market"]["system_buy_multiplier"]))
        )
        title = rules["resources"][key]["name"]
        spec = {"money": price * qty, "cost": {}}
        note = "\nПокупка у Торговой палаты."
    elif name in {"видеокарта", "видеокарты", "видеокарт"}:
        cfg = rules["mining"]
        title = "Видеокарты"
        spec = {"money": cfg["card_price"] * qty, "cost": {k: n * qty for k, n in cfg["card_cost"].items()}}
    elif key == "residence":
        if qty > len(rules["residence"]["levels"]):
            raise GameError("Всего 20 уровней резиденции.")
        title = "Резиденция"
        spec = {"money": sum(x["price"] for x in rules["residence"]["levels"][:qty]), "cost": {}}
        note = f"\nС нуля до уровня {qty}."
    elif name in {"малое дело", "малый бизнес", "small_business"}:
        if qty != 1:
            raise GameError("У страны может быть только одно малое дело.")
        cfg = rules["small_business"]
        title = cfg["name"]
        spec = {"money": cfg["open_money"], "cost": cfg["open_cost"]}
    elif name in {"бизнес", "лицензия бизнеса", "business"}:
        if qty != 1:
            raise GameError("У страны может быть только один бизнес.")
        cfg = rules["business"]
        title = "Лицензия бизнеса"
        spec = {"money": cfg["license_money"]}
        note = f"\nНужно свободной земли: {cfg['license_land']}. Обучение и зарплаты отдельно."
    elif name in {"комплект снабжения", "комплекты снабжения", "комплекты", "комплект"}:
        title = "Комплекты снабжения бизнеса"
        spec = {"money": 0, "cost": {k: v * qty for k, v in rules["business"]["kit_craft_cost"].items()}}
    elif name in rules["business"]["equipment"] or any(
        name == s["name"].casefold() for s in rules["business"]["equipment"].values()
    ):
        from game.business import equipment_cost

        kind = next(k for k, s in rules["business"]["equipment"].items() if name in {k, s["name"].casefold()})
        title = rules["business"]["equipment"][kind]["name"]
        spec = equipment_cost(1, kind, qty, rules["business"])
        note = "\nДля бизнеса первого уровня, без улучшений технологий. Вместимость не проверяется."
    else:
        raise GameError("Название не найдено. Можно использовать ключ из конфига, например lumber, nuclear или bank.")
    lines = [f"{title} × {number(qty)}", f"Деньги: {money(spec['money'])}"]
    for k, n in spec.get("cost", {}).items():
        lines.append(f"{resource_emoji(k, rules)}: {number(n)}")
    return "\n".join(lines) + note + "\nКалькулятор использует только конфиг и не проверяет вашу страну."


def upgrade_cost(key, levels, rules):
    """Quote from a stated starting level, without looking up player ownership."""
    cost = {}
    if key in {"малое дело", "малый бизнес", "small_business"}:
        from game.small_business import upgrade_cost as small_cost

        cfg = rules["small_business"]
        if levels >= cfg["max_level"]:
            raise GameError("Превышен максимальный уровень малого дела.")
        specs = [small_cost(level, cfg) for level in range(1, levels + 1)]
        return (
            cfg["name"],
            {
                "money": sum(s["money"] for s in specs),
                "cost": {k: sum(s["cost"].get(k, 0) for s in specs) for k in cfg["upgrade_cost"]},
            },
            f"\nУровень 1 → {levels + 1}.",
        )
    if key in {"бизнес", "business", "склад бизнеса"}:
        from game.business import level_cost, warehouse_cost

        if levels > rules["business"]["numeric_guard_exponent"]:
            raise GameError("Стоимость превышает денежный диапазон.")
        cash, land = 0, 0
        for level in range(1, levels + 1):
            spec = (warehouse_cost if key == "склад бизнеса" else level_cost)(level, rules["business"])
            cash += spec["money"]
            land += spec["land"]
            for resource, amount in spec["cost"].items():
                cost[resource] = cost.get(resource, 0) + amount
        return (
            "Склад бизнеса" if key == "склад бизнеса" else "Бизнес",
            {"money": cash, "cost": cost},
            f"\nУровень 1 → {levels + 1}. Дополнительная земля: {number(land)}. Без стоимости отделов, обучения и зарплат.",
        )
    if key == "bank":
        if levels >= rules["banking"]["max_level"]:
            raise GameError("Превышен максимальный уровень банка.")
        cash = 0
        for level in range(1, levels + 1):
            spec = bank_upgrade_cost(rules, level)
            cash += spec["money"]
            for resource, amount in spec["cost"].items():
                cost[resource] = cost.get(resource, 0) + amount
        return "Банк", {"money": cash, "cost": cost}, f"\nУровень 1 → {levels + 1}."
    if key in rules["buildings"] and rules["buildings"][key].get("resource"):
        if levels >= rules["industry"]["max_level"]:
            raise GameError("Превышен максимальный уровень предприятий.")
        cash = 0
        for level in range(1, levels + 1):
            spec = factory_upgrade_cost(rules, level)
            cash += spec["money"]
            for k, n in spec["cost"].items():
                cost[k] = cost.get(k, 0) + n
        return (
            rules["buildings"][key]["name"],
            {"money": cash, "cost": cost},
            (f"\nОбщая технология типа: уровень 1 → {levels + 1}. Единая цена за весь тип заводов."),
        )
    if key == "residence":
        catalog = rules["residence"]["levels"]
        if levels > len(catalog):
            raise GameError("Превышен максимальный уровень резиденции.")
        return (
            "Резиденция",
            {"money": sum(x["price"] for x in catalog[:levels]), "cost": {}},
            f"\nС нуля до уровня {levels}.",
        )
    specs = {
        "mining": ("Майнинг-ферма", rules["mining"], "upgrade"),
        "energy": ("Энергосеть", rules["energy"], "upgrade"),
        "spies": ("Школа разведки", rules["intelligence"], "spy_research"),
        "hackers": ("Киберцентр", rules["intelligence"], "hack_research"),
    }
    if key not in specs:
        raise GameError("Укажите завод, энергосеть, майнинг, разведку, киберцентр или резиденцию.")
    title, cfg, prefix = specs[key]
    start = 0 if key == "hackers" else 1
    if start + levels > cfg["max_level"]:
        raise GameError("Превышен максимальный уровень.")
    factor = levels * (levels + 1) // 2
    return (
        title,
        {
            "money": cfg[prefix + "_money"] * factor,
            "cost": {k: n * factor for k, n in cfg[prefix + "_cost"].items()},
        },
        f"\nРасчёт: уровень {start} → {start + levels}; без учёта имеющихся улучшений.",
    )
