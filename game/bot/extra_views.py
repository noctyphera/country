"""Optional systems rendered as small, navigable sections with exact previews."""

import math
import asyncio
from decimal import Decimal
from html import escape
from sqlalchemy import select, func
from game.models import Building, Collection, BankDeposit, CryptoTrade, CasinoBet, utcnow
from game.core import country, aware
from game.services.extras import extra_state, market_state
from game.progression import (
    military_status,
    factory_upgrade_cost,
    bank_limit,
    bank_upgrade_cost,
    deposit_return,
    mining_card_limit,
)
from game.formatting import number, money, remaining, coin_amount, price_text, date_time
from game.bot.assets import available_image
from game.bot.presentation import chunks, label, ordered


def act(text, code, value=""):
    return text, "a", code + ("~" + value if value else "")


def nav(back="other"):
    return [[("‹ Назад", "p", back), ("⌂ Главная", "p", "home")]]


def cost(spec, rules):
    return price_text(spec, rules)


async def image_placeholder(spec):
    return (
        "" if spec and await asyncio.to_thread(available_image, spec["image"]) else "\n🖼 Иллюстрация пока недоступна."
    )


async def render_extra(session, rules, tg, page):
    c = await country(session, tg, lock=False)
    e = await extra_state(session, c.id)
    if page == "other.small":
        from game.bot.small_business_views import render

        return await render(session, rules, tg)
    if page == "other":
        rows = [
            [("🪙 Криптобиржа", "p", "other.crypto"), ("🏝 Имущество", "p", "other.properties")],
            [("🎁 Ежедневный бонус", "p", "other.daily"), ("🎰 Казино", "p", "other.casino")],
            [("📦 Кейсы", "p", "other.cases"), ("🏭 Улучшения заводов", "p", "other.upgrades")],
            [("🏦 Банк", "p", "other.bank"), ("🪖 Боеготовность", "p", "other.military")],
            [("🛍 Малое дело", "p", "other.small"), ("🏢 Бизнес", "p", "biz")],
        ]
        if c.independent:
            rows.append([("⛏ Майнинг", "p", "other.mining"), ("🏰 Резиденция", "p", "other.residence")])
        return "<b>✨ Прочее</b>\nРазвитие, коллекции и развлечения.\nКазна: " + money(c.money), rows + nav("home")
    if page in {"other.mining", "other.residence"} and not c.independent:
        return "Раздел откроется после независимости.", nav()
    if page == "other.crypto":
        cfg = rules["crypto"]
        m = await market_state(session, rules)
        buy = math.ceil(Decimal(m.price) * (1 + Decimal(str(cfg["spread"]))))
        sell = math.floor(Decimal(m.price) * (1 - Decimal(str(cfg["spread"]))))
        text = f"<b>🪙 {cfg['name']}</b>\n\nМонет: {coin_amount(e.crypto, cfg['scale'])}\n\nКурс: {money(m.price)} ({'+' if m.price >= m.previous_price else ''}{number(m.price - m.previous_price)})\nПокупка: {money(buy)}/монета\nПродажа: {money(sell)}/монета\n\nСледующая сделка: {remaining(e.crypto_ready_at)}"
        return text, [
            [act("Купить", "cbuy"), act("Продать", "csell")],
            [("⟳ Курс", "p", page), ("📜 История сделок", "p", "other.crypto.history")],
        ] + nav()
    if page == "other.crypto.history":
        trades = await session.scalars(
            select(CryptoTrade)
            .where(CryptoTrade.country_id == c.id)
            .order_by(CryptoTrade.id.desc())
            .limit(rules["crypto"]["history_size"])
        )
        lines = [
            f"<b>📜 Последние {rules['crypto']['history_size']} сделок</b>",
            "Количество · курс · сумма · время",
            "",
        ]
        for trade in trades:
            side = "🟢 Куплено" if trade.side == "buy" else "🔴 Продано"
            lines.append(
                f"<b>[{date_time(trade.created_at)}]</b> {side} {number(trade.quantity)} · {money(trade.price)} · {money(trade.total)}"
            )
        if len(lines) == 3:
            lines.append("Сделок пока нет.")
        return "\n".join(lines), nav("other.crypto")
    if page == "other.properties":
        rows = [
            [(spec["emoji"] + " " + spec["name"], "p", "other.props." + key)]
            for key, spec in rules["property_categories"].items()
        ]
        return "<b>🏝 Имущество</b>\n7 категорий · по 10 предметов. Каждый — в одном экземпляре.", rows + nav()
    if page.startswith("other.props."):
        group = page.rpartition(".")[2]
        category = rules["property_categories"].get(group)
        if not category:
            return "Категория не найдена.", nav("other.properties")
        owned = {
            row.kind
            for row in await session.scalars(
                select(Collection).where(
                    Collection.country_id == c.id, Collection.category == "property", Collection.amount > 0
                )
            )
        }
        items = sorted(
            ((key, spec) for key, spec in rules["properties"].items() if spec["category"] == group),
            key=lambda pair: pair[1]["price"],
        )
        rows = [
            [(f"{'✓ ' if key in owned else ''}{spec['name']} · {money(spec['price'])}", "p", "property." + key)]
            for key, spec in items
        ]
        return (
            f"<b>{category['emoji']} {category['name']}</b>\nКазна: {money(c.money)}\nОт простого к редкому. ✓ — уже в коллекции.",
            rows + nav("other.properties"),
        )
    if page.startswith("property."):
        key = page.partition(".")[2]
        spec = rules["properties"].get(key)
        if not spec:
            return "Имущество не найдено.", nav("other.properties")
        row = await session.get(Collection, (c.id, "property", key))
        owned = bool(row and row.amount)
        category = rules["property_categories"][spec["category"]]
        text = f"<b>{category['emoji']} {escape(spec['name'])}</b>\nЦенность: {spec['tier']}/10\n{'✓ В вашей коллекции' if owned else 'Ещё не приобретено'}\nЦена: {money(spec['price'])}\nПродажа: {money(math.floor(Decimal(spec['price']) * Decimal(str(spec['resale_share']))))}"
        text += await image_placeholder(spec)
        button = act("Продать", "psell", key) if owned else act("Купить", "pbuy", key)
        return text, [[button]] + nav("other.props." + spec["category"])
    if page == "other.daily":
        cfg = rules["daily_bonus"]
        status = await military_status(session, rules, c)
        reward = min(
            cfg["maximum_money"], max(cfg["minimum_money"], math.floor(status["production"] * cfg["production_factor"]))
        )
        available = e.daily_day != utcnow().date().isoformat()
        return (
            f"<b>🎁 Ежедневный бонус</b>\n\nДеньги сейчас: {money(reward)}.\n"
            + ("Можно получить сегодня." if available else "Уже получен. Новый бонус после полуночи МСК."),
            ([[act("Получить", "daily")]] if available else []) + nav(),
        )
    if page == "other.cases":
        owned = {
            r.kind: r.amount
            for r in await session.scalars(
                select(Collection).where(Collection.country_id == c.id, Collection.category == "case")
            )
        }
        lines = [
            "<b>📦 Кейсы</b>",
            f"До {rules['case_opening']['individual_threshold']} кейсов — отдельные броски; большие пакеты — {rules['case_opening']['batch_samples']} бросков с множителями и остатком.",
            "Имущество открывается по одному.",
        ]
        for key, spec in rules["cases"].items():
            lines.append(f"{spec['name']}: {money(spec['price'])} · в наличии {number(owned.get(key, 0))}")
        rows = [[act("Купить кейсы", "casebuy"), act("Открыть пакет", "caseopen")]]
        if owned.get("property", 0):
            rows.append([act("🏝 Открыть имущество (1)", "propopen")])
        rows.append([("Состав и шансы", "p", "other.odds"), ("История открытий", "p", "case.history")])
        return "\n".join(lines), rows + nav()
    if page == "other.odds" or page.startswith("other.odds."):
        raw_index = page.rpartition(".")[2] if page.startswith("other.odds.") else "0"
        if not raw_index.isdecimal():
            return "Страница не найдена.", nav("other.cases")
        index = int(raw_index)
        entries = []
        for spec in rules["cases"].values():
            total = sum(drop["weight"] for drop in spec["drops"])
            for drop in spec["drops"]:
                loot = [
                    label(key, rules) + " × " + number(amount)
                    for cat in ("resources", "units")
                    for key, amount in drop.get(cat, {}).items()
                ]
                if "property" in drop:
                    loot.append(escape(rules["properties"][drop["property"]]["name"]))
                if "crypto_value" in drop:
                    loot.append("крипта на " + money(drop["crypto_value"]))
                chance = f"{drop['weight'] / total * 100:.8f}".rstrip("0").rstrip(".").replace(".", ",")
                entries.append(f"{spec['name']} · {chance}%: " + ", ".join(loot))
        size = rules["ui"]["page_size"]
        index = min(max(0, index), (len(entries) - 1) // size)
        rows = []
        if index:
            rows.append([("‹ Предыдущие", "p", f"other.odds.{index - 1}")])
        if (index + 1) * size < len(entries):
            rows.append([("Следующие ›", "p", f"other.odds.{index + 1}")])
        return "<b>Содержимое и шансы</b>\n\n" + "\n\n".join(entries[index * size : (index + 1) * size]), rows + nav(
            "other.cases"
        )
    if page == "other.casino":
        cfg = rules["casino"]
        games = cfg["games"]
        wagered = await session.scalar(
            select(func.coalesce(func.sum(CasinoBet.stake), 0)).where(
                CasinoBet.country_id == c.id, CasinoBet.status != "refunded"
            )
        )
        lines = [
            "<b>🎰 Казино</b>\n",
            f"Казна: {money(c.money)}\nВсего поставлено: {money(wagered)}\n",
            f"🎲 Чётное число: 2/4/6, выплата {number(games['dice']['payout'])}× (шанс 50%).",
            f"🎯 Яблочко: 6, выплата {number(games['darts']['payout'])}× (шанс 1/6).",
            f"🎰 Одинаковые символы: {number(games['slots']['triple'])}×; три семёрки: {number(games['slots']['jackpot'])}×; пара: {number(games['slots']['pair'])}×; иначе 0.",
        ]
        return "\n".join(lines), [[act(v["name"], "bet", k)] for k, v in cfg["games"].items()] + nav()
    if page == "other.upgrades":
        buttons = []
        lines = [
            "<b>🏭 Улучшение заводов</b>\n",
        ]
        buildings = {
            b.kind: b
            for b in await session.scalars(select(Building).where(Building.country_id == c.id, Building.amount > 0))
        }
        from game.effects import economy_state, change_building
        from game.bot.forecasts import production_change

        economy = await economy_state(session, rules, c)
        for kind in ordered(buildings, rules):
            b = buildings[kind]
            if not rules["buildings"][b.kind].get("resource"):
                continue
            if b.level >= rules["industry"]["max_level"]:
                continue
            heading = f"<b>{label(b.kind, rules)}</b>"
            price = factory_upgrade_cost(rules, b.level)
            effect = production_change(rules, economy, change_building(economy, kind, level=b.level + 1), kind)
            lines.append(f"{heading}\nУр. {b.level} → {b.level + 1}: " + cost(price, rules) + "\n" + effect)
            buttons.append(
                (
                    f"{rules['buildings'][b.kind].get('emoji', '🏭')} {rules['buildings'][b.kind]['name']} ↑{b.level + 1}",
                    "u",
                    f"{b.kind}.{b.level}",
                )
            )
        if not buttons:
            lines.append(
                "Нет предприятий, доступных для улучшения. Постройте новый тип или проверьте максимальные уровни в производстве."
            )
        return "\n\n".join(lines), chunks(buttons, 2) + nav()
    if page == "other.bank":
        bank = await session.get(Building, (c.id, "bank"))
        cfg = rules["banking"]
        if not bank or not bank.amount:
            return "<b>🏦 Государственный банк</b>\nДля вкладов постройте банк:\n" + cost(
                rules["buildings"]["bank"], rules
            ), [[act("Построить банк", "bankbuild")]] + nav()
        limit = bank_limit(rules, bank.level)
        lines = [
            f"<b>🏦 Банк · ур. {bank.level}/{cfg['max_level']}</b>",
            f"Казна: {money(c.money)}\nМакс. вклад: {money(limit)} · мин.: {money(cfg['minimum_deposit'])}\nАктивных вкладов: до {cfg['max_active']}",
        ]
        rows = [[act("Открыть вклад", "deposit")]]
        if bank.level < cfg["max_level"]:
            lines.append(
                f"Улучшение → ур. {bank.level + 1}:\n"
                + cost(bank_upgrade_cost(rules, bank.level), rules)
                + f"\nНовый максимум: {money(bank_limit(rules, bank.level + 1))}"
            )
            rows.append([act("Улучшить банк", "bankup")])
        lines.append(
            "Сроки: " + " · ".join(f"{hours} ч. +{number(rate * 100)}%" for hours, rate in cfg["plans"].items())
        )
        lines.append(
            f"Досрочное снятие: потеря {number(cfg['early_withdraw_loss'] * 100)}% суммы без процентов. Ставка потери фиксируется при открытии."
        )
        for deposit in await session.scalars(
            select(BankDeposit)
            .where(BankDeposit.country_id == c.id, BankDeposit.claimed_at.is_(None))
            .order_by(BankDeposit.id)
        ):
            lines.append(
                f"№{deposit.id}: {money(deposit.principal)} → {money(deposit.payout)}\n" + remaining(deposit.matures_at)
            )
            if aware(deposit.matures_at) <= utcnow():
                rows.append([act(f"Забрать №{deposit.id}", "depclaim", str(deposit.id))])
            else:
                payment, _early = deposit_return(deposit, utcnow())
                rows.append([act(f"Снять №{deposit.id} досрочно · {money(payment)}", "depearly", str(deposit.id))])
        return "\n\n".join(lines), rows + nav()
    if page == "other.mining":
        cfg = rules["mining"]
        energy = e.mining_cards * cfg["energy_per_card"]
        coins = math.floor(
            e.mining_cards * cfg["microcoins_per_card"] * (1 + (e.mining_level - 1) * cfg["level_bonus"])
        )
        text = f"<b>⛏ Майнинг-ферма</b>\n\nВидеокарты: {number(e.mining_cards)}/{number(mining_card_limit(rules, e.mining_level))}\nУровень: {e.mining_level}/{cfg['max_level']}\nСостояние: {'▶️' if e.mining_enabled else '⏸️'}\n\nПотребность: {number(energy)} кВт⋅ч/энергоцикл\nПри полном питании: {coin_amount(coins, rules['crypto']['scale'])} {rules['crypto']['name']}/цикл\n"
        rows = [[act("Купить карты", "cards")]]
        if e.mining_level < cfg["max_level"]:
            text += "\nСледующее улучшение: " + cost(
                {
                    "money": cfg["upgrade_money"] * e.mining_level,
                    "cost": {k: n * e.mining_level for k, n in cfg["upgrade_cost"].items()},
                },
                rules,
            )
            text += f"\nВместимость после улучшения: {number(mining_card_limit(rules, e.mining_level + 1))} карт."
            rows[0].append(act("Улучшить", "mup"))
        return text, rows + [
            [act("Включить/пауза", "mtoggle")],
            [("Биржа", "p", "other.crypto")],
        ] + nav()
    if page == "other.residence":
        cfg = rules["residence"]["levels"]
        current = cfg[e.residence_level - 1]["name"] if e.residence_level else "Не построена"
        text = f"<b>🏰 Президентская резиденция</b>\nУровень {e.residence_level}/{len(cfg)} · {escape(current)}\nВсе прежние улучшения сохраняются. Престижная коллекция, без дохода."
        if e.residence_level < len(cfg):
            nxt = cfg[e.residence_level]
            text += f"\nСледующий: {escape(nxt['name'])} · {money(nxt['price'])}"
        text += await image_placeholder(cfg[e.residence_level - 1] if e.residence_level else None)
        return text, ([[act("Улучшить резиденцию", "resup")]] if e.residence_level < len(cfg) else []) + [
            [("Все 20 уровней", "p", "other.reslevels")]
        ] + nav()
    if page == "other.reslevels":
        return "<b>Уровни резиденции</b>\n" + "\n".join(
            f"{i}. {x['name']} · {money(x['price'])}" for i, x in enumerate(rules["residence"]["levels"], 1)
        ), nav("other.residence")
    if page == "other.military":
        status = await military_status(session, rules, c)
        cfg = rules["military_economy"]
        needed = math.ceil(cfg["contract_hours"] * 3600 / rules["jobs"]["production_seconds"])
        reward = min(
            cfg["contract_max_reward"],
            max(cfg["contract_min_reward"], status["production"] * cfg["contract_reward_cycles"]),
        )
        minutes = math.ceil(max(0, needed - e.contract_ticks) * rules["jobs"]["production_seconds"] / 60)
        paid = e.contract_day == utcnow().date().isoformat()
        text = f"<b>🪖 Боеготовность</b>\n\nМощь: {number(status['power'])} / {number(status['required'])}\n\nСнабжение: сытость от {cfg['hunger_min']}% (сейчас {number(c.army_hunger)}%)\nОбеспеченность обороной: {number(status['readiness'] * 100)}%\nОхрана заводов: до +{number(cfg['production_bonus'] * 100)}% выпуска\nОхрана экспорта: до +{number(cfg['export_bonus'] * 100)}% выручки\nКосмодром: до −{number(cfg['rocket_risk_reduction'] * 100)} п.п. риска\n\nКонтракт: {e.contract_ticks}/{needed} последовательных циклов готовности."
        text += f"\nПри полной готовности осталось около {minutes // 60} ч. {minutes % 60} мин.\nНаграда сейчас: {money(reward)}.\nСегодня: {'уже оплачено' if paid else 'ещё не оплачено'}."
        return text, [[act("Получить оплату контракта", "contract")]] + nav()
    return "Раздел не найден.", nav()
