"""Beginner enterprise panel and read-only price previews."""

from html import escape
from game.core import country
from game.models import SmallBusiness
from game.formatting import money, number, price_text
from game.services.small_business import SmallBusinessService
from game.small_business import income, capacity, upgrade_cost


async def render(session, rules, tg):
    c, b = await SmallBusinessService(session, rules).context(tg, False)
    cfg = rules["small_business"]
    nav = [[("‹ Назад", "p", "other"), ("⌂ Главная", "p", "home")]]
    title = f"<b>🛍 {escape(cfg['name'])}</b>\n\n"
    if b is None:
        text = title + "Откройте небольшое дело: улучшайте его и забирайте накопленную выручку.\n\n"
        text += "Открытие: " + price_text({"money": cfg["open_money"], "cost": cfg["open_cost"]}, rules)
        text += f"\nДоход первого уровня: {money(income(1, cfg))} за {number(cfg['cycle_seconds'] / 60)} мин.\nЗапас кассы: {number(cfg['storage_cycles'] * cfg['cycle_seconds'] / 3600)} ч.\nУровней: {cfg['max_level']}.\n\nВаша казна: {money(c.money)}"
        return text, [[("🛍 Открыть малое дело", "a", "smopen")]] + nav
    rate, cap = income(b.level, cfg), capacity(b.level, cfg)
    text = (
        title
        + f"Уровень: <b>{b.level}/{cfg['max_level']}</b>\nКасса: <b>{money(int(b.cash))}</b> / {money(cap)}\nДоход: {money(rate)} за {number(cfg['cycle_seconds'] / 60)} мин. · {money(rate * 3600 // cfg['cycle_seconds'])}/ч.\n\nДоход накапливается автоматически. Полная касса приостанавливает накопление — забирайте выручку."
    )
    rows = []
    if int(b.cash):
        rows.append([("💰 Забрать выручку", "a", "smclaim")])
    if b.level < cfg["max_level"]:
        cost = upgrade_cost(b.level, cfg)
        text += f"\n\n⬆️ Уровень {b.level + 1}\nЦена: {price_text(cost, rules)}\nДоход: {money(rate)} → {money(income(b.level + 1, cfg))} за цикл."
        rows.append([("⬆️ Улучшить", "a", "smup")])
    else:
        text += "\n\n🏆 Достигнут максимальный уровень."
    rows.append([("⟳ Обновить", "p", "other.small")])
    return text, rows + nav


async def quote(session, rules, tg, code):
    c = await country(session, tg, lock=False)
    b = await session.get(SmallBusiness, c.id)
    cfg = rules["small_business"]
    if code == "smopen":
        return price_text({"money": cfg["open_money"], "cost": cfg["open_cost"]}, rules)
    if code == "smup" and b and b.level < cfg["max_level"]:
        return (
            price_text(upgrade_cost(b.level, cfg), rules)
            + f"\nДоход за цикл: {money(income(b.level, cfg))} → {money(income(b.level + 1, cfg))}."
        )
    return "Будет получена вся доступная выручка из кассы."
