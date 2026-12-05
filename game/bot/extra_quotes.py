"""Read-only exact quotes for optional actions before confirmation."""

from sqlalchemy import select
from decimal import Decimal
import math
from game.models import Country, Building, BankDeposit, utcnow
from game.services.extras import extra_state, market_state
from game.progression import factory_upgrade_cost, building_cost, bank_upgrade_cost, deposit_return
from game.formatting import money, number
from game.bot.extra_views import cost


async def quote(session, rules, tg, code, args):
    c = await session.scalar(select(Country).where(Country.telegram_id == tg))
    if not c:
        return ""
    e = await extra_state(session, c.id)
    from game.bot.upgrades import upgrade_ceiling

    if await upgrade_ceiling(session, rules, tg, code, args):
        return "Достигнут максимальный уровень."
    if code in {"cbuy", "csell"}:
        m = await market_state(session, rules)
        factor = Decimal(1) + (
            Decimal(str(rules["crypto"]["spread"])) if code == "cbuy" else -Decimal(str(rules["crypto"]["spread"]))
        )
        price = math.ceil(m.price * factor) if code == "cbuy" else math.floor(m.price * factor)
        return f"Курс сейчас {money(price)}, сумма {money(price * args[0])}. Цена заново проверяется при подтверждении; минутный рынок может измениться."
    if code in {"pbuy", "psell"}:
        spec = rules["properties"][args[0]]
        price = (
            spec["price"] if code == "pbuy" else math.floor(Decimal(spec["price"]) * Decimal(str(spec["resale_share"])))
        )
        return f"{spec['name']}: {money(price)}."
    if code == "casebuy":
        return f"{rules['cases'][args[0]]['name']} × {number(args[1])}: {money(rules['cases'][args[0]]['price'] * args[1])}."
    if code == "deposit":
        return f"Заморозить {money(args[1])} на {args[0]} ч.; к получению {money(args[1] + math.floor(Decimal(args[1]) * Decimal(str(rules['banking']['plans'][str(args[0])]))))}."
    if code == "cards":
        return cost(
            {
                "money": rules["mining"]["card_price"] * args[0],
                "cost": {k: n * args[0] for k, n in rules["mining"]["card_cost"].items()},
            },
            rules,
        )
    if code == "mup":
        return cost(
            {
                "money": rules["mining"]["upgrade_money"] * e.mining_level,
                "cost": {k: n * e.mining_level for k, n in rules["mining"]["upgrade_cost"].items()},
            },
            rules,
        )
    if code == "resup":
        if e.residence_level >= len(rules["residence"]["levels"]):
            return "Достигнут максимальный уровень."
        x = rules["residence"]["levels"][e.residence_level]
        return f"Уровень {e.residence_level + 1}: {x['name']}, {money(x['price'])}."
    if code == "fup":
        b = await session.get(Building, (c.id, args[0]))
        qty = b.amount if b else 0
        level = b.level if b else 1
        if level >= rules["industry"]["max_level"]:
            return "Превышен максимальный уровень."
        spec = factory_upgrade_cost(rules, level)
        return f"{number(qty)} зданий, ур. {level} → {level + 1}. Цена за весь тип: " + cost(spec, rules)
    if code == "bankup":
        bank = await session.get(Building, (c.id, "bank"))
        return cost(bank_upgrade_cost(rules, bank.level if bank else 1), rules)
    if code == "depearly":
        deposit = await session.get(BankDeposit, args[0])
        if not deposit or deposit.country_id != c.id or deposit.claimed_at:
            return "Ваш незавершённый вклад не найден."
        payment, early = deposit_return(deposit, utcnow())
        return (
            f"Вы получите {money(payment)}. Потеря {money(deposit.principal - payment)}, без процентов."
            if early
            else f"Срок завершился: к получению {money(payment)} без потерь."
        )
    if code == "bankbuild":
        return cost(building_cost(rules, "bank", 1), rules)
    if code == "bet":
        return f"Ставка {money(args[1])}. Игра {rules['casino']['games'][args[0]]['name']}. Бросок и результат в личном чате."
    return ""
