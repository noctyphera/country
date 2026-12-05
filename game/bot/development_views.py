"""Manual stage progress and durable case-opening reports."""

from html import escape
from sqlalchemy import select
from game.core import GameError, inventory
from game.formatting import money, number, date_time
from game.models import CaseOpening
from game.progression import military_status, export_value
from game.stages import stage_status
from game.bot.presentation import label


NAMES = {
    "population": "Граждане",
    "money": "Казна",
    "military_power": "Военная мощь",
    "production": "Стоимость выпуска за цикл",
    "independent": "Независимость",
}


def navigation(back):
    return [[("‹ Назад", "p", back), ("⌂ Главная", "p", "home")]]


async def render_stages(session, rules, state, page):
    levels = rules["stages"]["levels"]
    if page == "stages.all":
        lines = ["<b>🏛 Все стадии страны</b>"]
        for index, spec in enumerate(levels):
            lines.append(f"<b>{index + 1}. {escape(spec['name'])}</b>" + (" ✓" if index <= state.stage else ""))
            lines.extend(
                f"{NAMES[key]}: {('нужна' if value else 'не требуется') if key == 'independent' else number(value)}"
                for key, value in spec["requirements"].items()
            )
        lines.append("Показатели проверяются при ручном переходе. Деньги не списываются, стадия не понижается.")
        return "\n".join(lines), navigation("stages")
    status = await stage_status(session, rules, state)
    lines = ["<b>🏛 Развитие страны</b>", "Текущая стадия: <b>" + escape(levels[state.stage]["name"]) + "</b>"]
    rows = []
    if status["next"] is None:
        lines.append("Достигнута последняя стадия.")
    else:
        nxt = levels[status["next"]]
        lines.append("Следующая: <b>" + escape(nxt["name"]) + "</b>")
        for key, needed in nxt["requirements"].items():
            value = status["values"][key]
            if key == "independent":
                lines.append(("✓" if value else "○") + " Независимость: " + ("признана" if value else "нужно получить"))
            else:
                lines.append(
                    f"{'✓' if value >= needed else '○'} {NAMES[key]}: {money(value) if key == 'money' else number(value)} / {money(needed) if key == 'money' else number(needed)}"
                    + (f" · осталось {number(needed - value)}" if value < needed else "")
                )
        if status["eligible"] > state.stage:
            target = status["eligible"]
            if target > state.stage + 1:
                lines.append("Выполнены требования нескольких стадий. Можно пройти их одним подтверждением.")
            rows.append([("Повысить: " + levels[target]["name"], "s", f"{state.stage}.{target}")])
        lines.append(
            "Переход только по кнопке. Казна не расходуется; прошлые достижения сохраняются при снижении показателей."
        )
    rows.append([("Все стадии и условия", "p", "stages.all")])
    return "\n\n".join(lines), rows + navigation("home")


async def render_case_report(session, rules, state, page):
    if page.startswith("case.history"):
        raw = page.rpartition(".")[2] if page.count(".") == 2 else "0"
        if not raw.isdecimal():
            raise GameError("Некорректная страница открытий.")
        index = int(raw)
        size = rules["ui"]["page_size"]
        receipts = list(
            await session.scalars(
                select(CaseOpening)
                .where(CaseOpening.country_id == state.id)
                .order_by(CaseOpening.id.desc())
                .offset(index * size)
                .limit(size + 1)
            )
        )
        rows = [
            [
                (
                    f"№{r.id} · {rules['cases'].get(r.case_kind, {}).get('name', r.case_kind)} × {number(r.quantity)}",
                    "p",
                    f"case.{r.id}",
                )
            ]
            for r in receipts[:size]
        ]
        if index:
            rows.append([("‹ Предыдущие", "p", f"case.history.{index - 1}")])
        if len(receipts) > size:
            rows.append([("Следующие ›", "p", f"case.history.{index + 1}")])
        return (
            "<b>📜 История открытий кейсов</b>\nВыберите открытие для просмотра результата и продажи оставшегося приза.",
            rows + navigation("other.cases"),
        )
    raw = page.partition(".")[2]
    if not raw.isdecimal() or not 0 < int(raw) <= 2**63 - 1:
        raise GameError("Открытие не найдено.")
    receipt = await session.get(CaseOpening, int(raw))
    if receipt is None or receipt.country_id != state.id:
        raise GameError("Открытие не найдено.")
    lines = [f"<b>📦 Открытие №{receipt.id}</b>", escape(receipt.report)]
    rows = []
    if receipt.cost_estimated:
        lines.append(
            "Историческая цена покупки этих кейсов неизвестна: разница считается по цене каталога на момент открытия."
        )
    if receipt.sold_at:
        revenue = receipt.sale_income
        lines.append(f"<b>Ресурсы проданы</b>\nВыручка: {money(revenue)}\nВремя: {date_time(receipt.sold_at)}")
    elif receipt.resources:
        readiness = (await military_status(session, rules, state))["readiness"]
        revenue = sum(export_value(rules, key, amount, readiness) for key, amount in receipt.resources.items())
        lines.append(
            f"Выкуп выпавших ресурсов сейчас: <b>{money(revenue)}</b>\nЦена будет пересчитана при продаже с учётом охраны экспорта."
        )
        rows.append([("💰 Продать выпавшие ресурсы", "a", f"casesell~{receipt.id}")])
        stock = await inventory(session, state.id)
        missing = {
            key: amount - stock.get(key, 0) for key, amount in receipt.resources.items() if amount > stock.get(key, 0)
        }
        if missing:
            lines.append(
                "Часть приза уже использована или продана. Для продажи всего набора не хватает: "
                + ", ".join(f"{label(key, rules)} × {number(amount)}" for key, amount in missing.items())
            )
    else:
        revenue = None
        lines.append(
            "Кнопка экспорта предназначена для ресурсных призов. Имущество, техника и монеты доступны в своих разделах."
        )
    if revenue is not None:
        net = revenue - int(receipt.case_cost)
        lines.append(
            ("Итог продажи: " if receipt.sold_at else "Прогноз итога: ")
            + f"<b>{'+' if net >= 0 else '−'}{money(abs(net))}</b>"
            + " относительно "
            + ("каталожной стоимости." if receipt.cost_estimated else "затрат на кейсы.")
        )
    return "\n\n".join(lines), rows + navigation("other.cases")
