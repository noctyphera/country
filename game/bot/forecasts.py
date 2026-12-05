"""Readable previews; projected resource value is explicitly not a cash payment."""

from dataclasses import replace
from decimal import Decimal
from game.effects import change_building, production, energy, economy_state
from game.formatting import money, number, coin_amount
from game.progression import mining_card_limit


def signed_money(value):
    return ("+" if value >= 0 else "−") + money(abs(value))


def production_change(rules, before, after, kind):
    a, b = production(before, rules), production(after, rules)
    daily = Decimal(b["value"] - a["value"]) * 86400 / rules["jobs"]["production_seconds"]
    return f"Выпуск: {number(a['kinds'].get(kind, 0))} → {number(b['kinds'].get(kind, 0))}/цикл.\nСтоимость прироста выпуска: {signed_money(daily)}/сут."


async def energy_change(session, rules, before, after):
    from game.services.extras import market_state
    from decimal import ROUND_FLOOR

    a, b = energy(before, rules), energy(after, rules)
    lines = [
        f"Выработка: {number(a['energy'])} → {number(b['energy'])} кВт⋅ч/цикл.",
        f"Активные карты: {number(a['active'])} → {number(b['active'])}.",
        f"Добыча: {coin_amount(a['microcoins'], rules['crypto']['scale'])} → {coin_amount(b['microcoins'], rules['crypto']['scale'])} монеты/цикл.",
        f"Продажа энергии: {money(a['income'])} → {money(b['income'])}/цикл.",
        f"В резерв бизнеса: {number(a['business'])} → {number(b['business'])} кВт⋅ч/цикл.",
    ]
    if b["microcoins"] != a["microcoins"]:
        market = await market_state(session, rules)
        sale = int(
            (Decimal(market.price) * (1 - Decimal(str(rules["crypto"]["spread"])))).to_integral_value(
                rounding=ROUND_FLOOR
            )
        )
        delta = (
            Decimal(b["income"] - a["income"])
            + Decimal(b["microcoins"] - a["microcoins"]) * sale / rules["crypto"]["scale"]
        )
        lines.append(
            "Эквивалент прироста при текущем курсе: "
            + signed_money(delta * 86400 / rules["jobs"]["income_seconds"])
            + "/сут."
        )
    else:
        lines.append(
            "Прирост продажи энергии: "
            + signed_money(Decimal(b["income"] - a["income"]) * 86400 / rules["jobs"]["income_seconds"])
            + "/сут."
        )
    lines.append(
        "Прогноз при текущем топливе, состоянии и режиме; суточный — при их сохранении. Курс может измениться, ремонт не вычтен."
    )
    return "\n".join(lines)


async def action_effect(session, rules, country, code, args):
    if code not in {"build", "fup", "cards", "mup", "eup", "efix", "sup", "hup", "bankup"}:
        return ""
    if code in {"sup", "hup"}:
        cfg = rules["intelligence"]
        if code == "hup":
            level = country.hacker_level
            before = (
                min(cfg["hack_max_chance"], cfg["hack_base_chance"] + level * cfg["hack_level_chance"]) if level else 0
            )
            after = min(cfg["hack_max_chance"], cfg["hack_base_chance"] + (level + 1) * cfg["hack_level_chance"])
            return f"Шанс кибероперации: {number(before * 100)}% → {number(after * 100)}%." + (
                " Подразделение будет открыто." if not level else ""
            )
        level = country.spy_level

        def chance(spy_level):
            return min(
                cfg["spy_max_chance"],
                max(
                    cfg["spy_min_chance"],
                    cfg["spy_base_chance"]
                    + spy_level * cfg["spy_level_chance"]
                    + min(cfg["spy_agent_bonus_cap"], country.spies * cfg["spy_per_agent_chance"]),
                ),
            )

        return f"Шанс кражи до учёта защиты цели: {number(chance(level) * 100)}% → {number(chance(level + 1) * 100)}%. Фактический зависит от страны противника."
    if code == "bankup":
        from game.models import Building
        from game.progression import bank_limit

        bank = await session.get(Building, (country.id, "bank"))
        level = bank.level if bank else 1
        return f"Максимальный вклад: {money(bank_limit(rules, level))} → {money(bank_limit(rules, level + 1))}."
    before = await economy_state(session, rules, country)
    if code in {"build", "fup"}:
        if not args:
            return ""
        key = args[0]
        amount, level = before.buildings.get(key, (0, 1))
        if code == "build" and len(args) < 2:
            return ""
        after = (
            change_building(before, key, amount + args[1], level)
            if code == "build"
            else change_building(before, key, amount, level + 1)
        )
        if rules["buildings"][key].get("resource"):
            return (
                production_change(rules, before, after, key)
                + "\nРыночная стоимость ресурсов, без автоматической продажи; охрана пересчитана для нового выпуска."
            )
        if key == "house":
            places = args[1] * rules["economy"]["house_capacity"]
            return f"Жильё: {number(amount * rules['economy']['house_capacity'])} → {number((amount + args[1]) * rules['economy']['house_capacity'])} мест.\nПри заселении новых мест: до +{money(Decimal(places) * rules['economy']['tax_per_person'] * 3600 / rules['jobs']['income_seconds'])} налогов/час. Люди появятся постепенно при достаточном питании."
        if key in {"solar", "nuclear"}:
            return await energy_change(session, rules, before, after)
        return ""
    if code == "cards":
        if not args:
            return ""
        after = replace(before, mining_cards=before.mining_cards + args[0])
        demand = after.mining_cards * rules["mining"]["energy_per_card"]
        text = f"Карт станет: {number(after.mining_cards)}/{number(mining_card_limit(rules, before.mining_level))}.\nПотребность всей фермы: {number(demand)} кВт⋅ч/цикл.\n"
    elif code == "mup":
        after = replace(before, mining_level=before.mining_level + 1)
        text = f"Вместимость: {number(mining_card_limit(rules, before.mining_level))} → {number(mining_card_limit(rules, after.mining_level))} карт.\n"
    elif code == "eup":
        after = replace(before, energy_level=before.energy_level + 1)
        text = ""
    else:
        after = replace(
            before,
            condition=min(rules["energy"]["condition_max"], before.condition + rules["energy"]["maintenance_restore"]),
        )
        text = ""
    return text + await energy_change(session, rules, before, after)
