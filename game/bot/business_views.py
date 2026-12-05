"""Business panels and exact, shared-cost confirmation previews."""

from decimal import Decimal
from html import escape
import math
from sqlalchemy import select
from game.business import (
    rates,
    changed,
    staff_required,
    slots,
    warehouse_capacity,
    training_price,
    level_cost,
    department_cost,
    warehouse_cost,
    equipment_cost,
    equipment_upgrade_cost,
    dec,
    delivery_seconds,
    wage_per_worker,
)
from game.core import GameError, aware
from game.models import Business, Country
from game.services.business import BusinessService, STATUS, current_status
from game.formatting import remaining
from game.business_formatting import number, money, price_text, duration_hours


def equipment_copy(item):
    from types import SimpleNamespace

    return SimpleNamespace(**{k: getattr(item, k) for k in ("kind", "amount", "production_level", "efficiency_level")})


def act(text, code, value=""):
    return text, "a", code + ("~" + str(value) if value != "" else "")


def nav(back="biz"):
    return [[("‹ Назад", "p", back), ("⌂ Главная", "p", "home")]]


def pct(value):
    return number(dec(value) * 100) + "%"


def dep_effect(key, cfg):
    effect = cfg["departments"][key]["effect"]
    if key == "marketing":
        return "+" + pct(effect) + " к выручке"
    if key == "finance":
        return "Налог " + pct(cfg["tax_rate"]) + " → " + pct(dec(cfg["tax_rate"]) * (1 - dec(effect)))
    if key == "hr":
        return "−" + pct(effect) + " к зарплатам"
    if key == "security":
        return "Полная защита кассы и работы бизнеса при поражении в войне"
    return "Зарплатный резерв до " + number(cfg["salary_extended_hours"]) + " ч."


def hours_left(b, r):
    return b.salary_reserve / r["wages"] if r["wages"] else Decimal(0)


def comparison(b, eq, after, after_eq, rules, spec=None):
    a, z = rates(b, eq, rules), rates(after, after_eq, rules)
    text = f"📈 Выручка: {money(a['gross'])} → {money(z['gross'])}/ч.\n💵 Зарплаты: {money(a['wages'])} → {money(z['wages'])}/ч.\n⚡ Потребление: {number(a['energy'])} → {number(z['energy'])} кВт⋅ч/ч.\n🧾 Налог: {pct(a['tax_rate'])} → {pct(z['tax_rate'])}\n💰 Чистая прибыль при полном импорте энергии: {money(a['grid_net'])} → {money(z['grid_net'])}/ч."
    if spec:
        delta = z["grid_net"] - a["grid_net"]
        investment = spec.get("money", 0) + sum(
            n * rules["resources"][k]["price"] for k, n in spec.get("cost", {}).items()
        )
        if delta > 0:
            text += "\n⏳ Окупаемость вложения с оценкой ресурсов: ≈ " + duration_hours(Decimal(investment) / delta)
    return (
        text
        + "\nПрогноз при текущем штате и снабжении. Своя энергия уменьшает импорт, но могла быть продана станциями."
    )


async def render_business(session, rules, tg, page):
    service = BusinessService(session, rules)
    view = await service.view(tg)
    c, b, eq, r, now = (view[k] for k in ("country", "business", "equipment", "rates", "now"))
    cfg = rules["business"]
    if not b:
        stage = rules["stages"]["levels"][cfg["license_stage"]]["name"]
        free = await service.free_land(c)
        text = f"<b>🏢 Бизнес страны</b>\n\nОдин бизнес, неограниченное развитие. Доход поступает в отдельную кассу.\n\n<b>📜 Лицензия</b>\n{'✅' if c.stage >= cfg['license_stage'] else '🔒'} Стадия: {escape(stage)}\n{'✅' if free >= cfg['license_land'] else '🔒'} Свободная земля: {number(free)} / {number(cfg['license_land'])}\n💵 Цена: {money(cfg['license_money'])}\n\nУчасток закрепляется за бизнесом. После открытия нужны сотрудники и оплата зарплат.\n👥 Первый штат: {number(staff_required(1, cfg))}\n📈 Базовая выручка: {money(cfg['base_revenue'])}/ч.\n\nКазна: {money(c.money)}"
        return text, [[act("📜 Купить лицензию", "bopen")]] + nav("other")
    pending = sum(s.amount for s in view["deliveries"])
    capacity = warehouse_capacity(b.warehouse_level, cfg)
    status = current_status(b, now)
    if page == "biz":
        result = r["net"] if status == "running" else -min(r["wages"], b.salary_reserve)
        text = f"<b>🏢 Бизнес · уровень {b.level}</b>\n{STATUS[status]}\n\n💰 Касса: <b>{money(b.cash)}</b>\n🧾 Налоговый резерв: {money(b.tax_reserve)}\n👥 Штат: {number(b.workers)} / {number(r['required'])} · {pct(r['staffing'])}\n\n📈 Выручка при работе: {money(r['gross'])}/ч.\n💵 Зарплаты: {money(r['wages'])}/ч.\n⚡ Импорт энергии: {money(r['energy_cost'])}/ч.\n🧾 Налог при работе: {money(r['taxes'])}/ч.\n<b>💎 Чистый результат сейчас: {money(result)}/ч.</b>\n\n💵 Зарплатный резерв: {duration_hours(hours_left(b, r))}\n🧾 Налоги: {remaining(b.tax_due_at)}\n📦 Снабжение: {number(b.kits)} / {number(capacity)} · в пути {number(pending)}\n⚙ Установки: {number(sum(x.amount for x in eq))}/{number(slots(b.level, cfg))}\n🗺 Занято бизнесом: {number(b.land_reserved)}\n\n📊 Операционная прибыль за всё время: {money(b.total_profit)}"
        if status == "war":
            text += "\n🛠 Восстановление " + remaining(b.blocked_until)
        if b.kits <= 0:
            text += "\n⚠ Без комплектов выручка составляет " + pct(cfg["unsupplied_revenue"]) + "."
        return text, [
            [act("💰 Забрать кассу", "bclaim"), ("🏗 Повысить уровень", "p", "biz.up")],
            [("👥 Работники", "p", "biz.staff"), ("💵 Зарплата", "p", "biz.pay")],
            [("🧾 Налоги", "p", "biz.tax"), ("🏬 Отделы", "p", "biz.depts")],
            [("⚙ Оборудование", "p", "biz.eq"), ("📦 Снабжение", "p", "biz.supply")],
            [("🏆 Рейтинг", "p", "biz.rank"), ("⟳ Обновить", "p", "biz")],
        ] + nav("other")
    if page == "biz.staff":
        next_need = staff_required(b.level + 1, cfg)
        text = f"<b>👥 Персонал бизнеса</b>\n\nГраждане: {number(c.population)}\nСвободные: {number(max(0, c.population - b.workers))}\nРаботают в бизнесе: {number(b.workers)}\n\nТекущий штат: {number(r['required'])}\nДля следующего уровня: {number(next_need)}\n🎓 Обучение одного: {money(training_price(cfg))}\n💵 Зарплата одного: {money(wage_per_worker(b, cfg))}/ч.\n\nРаботники остаются гражданами: едят, занимают жильё и платят обычные налоги. Их нельзя одновременно призвать в армию. Резерв сверх текущего штата тоже получает зарплату, но не увеличивает выпуск выше 100%."
        rows = [[act("🎓 Нанять работников", "bhire")]]
        shortage = max(0, r["required"] - b.workers)
        if shortage:
            rows.append([act("👥 Укомплектовать штат · " + number(shortage), "bhire", shortage)])
        if b.workers:
            rows.append([act("Освободить работников", "bfire")])
        return text, rows + nav()
    if page == "biz.pay":
        left = hours_left(b, r)
        limit = cfg["salary_extended_hours"] if b.departments.get("operations") else cfg["salary_advance_hours"]
        text = f"<b>💵 Зарплатный фонд</b>\n\n👥 Сотрудников: {number(b.workers)}\nРасход: {money(r['wages'])}/ч.\nРезерв: {money(b.salary_reserve)}\nХватит на: {duration_hours(left)}\n\nМаксимум оплаты вперёд: {limit} ч.\nПри изменении штата или кадрового отдела срок пересчитывается по новому расходу.\n\nКогда резерв кончится, доход остановится. Через {cfg['resignation_grace_hours']} ч. начнут увольняться {pct(cfg['resignation_share'])} работников каждые {cfg['resignation_interval_hours']} ч. Зарплаты продолжают расходоваться при налоговой или военной остановке."
        if b.next_resign_at:
            text += "\nБлижайшее увольнение " + remaining(b.next_resign_at)
        options = list(cfg["salary_options"])
        if b.departments.get("operations") and cfg["salary_extended_hours"] not in options:
            options.append(cfg["salary_extended_hours"])
        buttons = [
            act(f"+{h} ч. · {money(math.ceil(r['wages'] * h))}", "bpay", h)
            for h in options
            if r["wages"] > 0 and left + h <= limit + Decimal("0.001")
        ]
        return text, [buttons[i : i + 2] for i in range(0, len(buttons), 2)] + nav()
    if page == "biz.tax":
        text = f"<b>🧾 Налог на прибыль</b>\n\nСтавка: {pct(r['tax_rate'])}\nК оплате из резерва: <b>{money(b.tax_reserve)}</b>\nСрок: {remaining(b.tax_due_at)}\n\nНалог резервируется с выручки после импорта энергии и зарплаты за отработанное время. При убытке налог не начисляется. Резерв нельзя забрать в казну.\n\nПлатёж открывает следующие {cfg['tax_period_hours']} ч. работы. При просрочке новая выручка не начисляется; прошлую кассу можно забрать."
        return text, (
            [[act("🧾 Оплатить из резерва", "btax")]] if b.tax_reserve > 0 or aware(b.tax_due_at) <= now else []
        ) + nav()
    if page == "biz.up":
        return "<b>🏗 Следующий уровень</b>\n\n" + await quote(session, rules, tg, "bup", [], view), [
            [act("🏗 Повысить на один уровень", "bup")],
            [("🏬 Открыть отделы", "p", "biz.depts")],
        ] + nav()
    if page == "biz.depts":
        required = [k for k, s in cfg["departments"].items() if s["required"]]
        opened = sum(bool(b.departments.get(k)) for k in required)
        lines = [
            f"<b>🏬 Отделы · уровень {b.level}</b>",
            f"Обязательные: {opened}/{len(required)}",
            "После повышения бизнеса отделы нужно открыть заново. Оборудование и склад сохраняются.",
        ]
        buttons = []
        for key, spec in cfg["departments"].items():
            yes = bool(b.departments.get(key))
            lines.append(
                f"{'✅' if yes else spec['emoji']} <b>{escape(spec['name'])}</b> · {'обязательный' if spec['required'] else 'дополнительный'}\n{dep_effect(key, cfg)}"
                + ("" if yes else "\n" + money(department_cost(b.level, key, cfg)["money"]))
            )
            if not yes:
                buttons.append(act(spec["emoji"] + " " + spec["name"], "bdept", key))
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        if opened < len(required):
            rows.append([act("✅ Все обязательные одним платежом", "bcore")])
        return "\n\n".join(lines), rows + nav()
    if page == "biz.eq":
        text = f"<b>⚙ Оборудование</b>\n\nЗанято мест: {sum(x.amount for x in eq)}/{slots(b.level, cfg)}\nПотребление при текущем штате: {number(r['energy'])} кВт⋅ч/ч.\nСвой резерв: {number(b.energy_stock)} кВт⋅ч\nИмпорт: {money(cfg['energy_import_price'])}/кВт⋅ч\n\nЭнергия станций сначала питает майнинг, затем резерв бизнеса, остаток продаётся. Недостающее электричество оплачивается из выручки бизнеса.\n\nОборудование сохраняется при повышении. Производительность и энергоэффективность улучшаются отдельно для всех установок выбранного типа."
        rows = []
        for key, spec in cfg["equipment"].items():
            item = next((x for x in eq if x.kind == key), None)
            rows.append(
                [
                    (
                        spec["emoji"] + " " + spec["name"] + " · " + number(item.amount if item else 0),
                        "p",
                        "biz.machine." + key,
                    )
                ]
            )
        return text, rows + nav()
    if page.startswith("biz.machine."):
        key = page.rpartition(".")[2]
        if key not in cfg["equipment"]:
            raise GameError("Оборудование не найдено.")
        spec = cfg["equipment"][key]
        item = next((x for x in eq if x.kind == key), None)
        maximum = b.level + cfg["equipment_level_offset"]
        text = f"<b>{spec['emoji']} {escape(spec['name'])}</b>\n\nУстановок: {number(item.amount if item else 0)}\n📈 Добавляет {pct(spec['income_share'])} базовой выручки бизнеса за установку до технологий и отдела маркетинга.\n⚡ Базовый расход: {number(spec['energy'])} кВт⋅ч/ч., масштабируется с уровнем бизнеса.\n\nТекущий предел технологий: {maximum}\nПосле повышения бизнеса предел растёт."
        rows = []
        if sum(x.amount for x in eq) < slots(b.level, cfg):
            try:
                price = equipment_cost(
                    b.level, key, 1, cfg, item.production_level if item else 1, item.efficiency_level if item else 1
                )
                text += "\n\nЦена одной на текущей технологии:\n" + price_text(price, rules)
                rows.append([act("🛒 Купить установки", "bmachine", key)])
            except GameError as exc:
                text += "\n\n⚠ " + escape(str(exc))
        if item and item.amount:
            rows.append([act("♻ Продать и освободить места", "bmsell", key)])
            text += (
                f"\n\nПроизводительность: {item.production_level} ур.\nЭнергоэффективность: {item.efficiency_level} ур."
            )
            for axis, code, title in (
                ("production", "bprod", "📈 Производительность"),
                ("efficiency", "beff", "⚡ Энергоэффективность"),
            ):
                if getattr(item, axis + "_level") < maximum:
                    try:
                        price = equipment_upgrade_cost(b.level, item, axis, cfg)
                        text += "\n\n" + title + " · следующий уровень:\n" + price_text(price, rules)
                        rows.append([act(title + " +1", code, key)])
                    except GameError as exc:
                        text += "\n\n⚠ " + title + ": " + escape(str(exc))
        return text, rows + nav("biz.eq")
    if page == "biz.supply":
        text = f"<b>📦 Снабжение бизнеса</b>\n\nКомплекты: {number(b.kits)} / {number(capacity)}\nВ пути: {number(pending)}\nСвободно с учётом заказов: {number(max(0, capacity - b.kits - pending))}\nРасход: {number(r['kits'])}/ч. работы\nХватит на: {duration_hours(b.kits / r['kits'] if r['kits'] else 0)}\n\nБез комплектов остаётся {pct(cfg['unsupplied_revenue'])} выручки. Зарплаты не уменьшаются. Комплекты расходуются только во время работы.\n\nИзготовление одного:\n{price_text({'cost': cfg['kit_craft_cost']}, rules)}"
        rows = [[act("🛠 Изготовить комплекты", "bkit")]]
        for key, spec in cfg["deliveries"].items():
            text += f"\n\n{spec['emoji']} {escape(spec['name'])}: {money(spec['price'])}/шт.\n{'Сразу' if not delivery_seconds(spec) else 'Через ' + duration_hours(Decimal(delivery_seconds(spec)) / 3600)} · от {number(spec['minimum'])} шт."
            rows.append([act(spec["emoji"] + " " + spec["name"], "border", key)])
        rows += [[("🚚 Поставки в пути", "p", "biz.ship"), ("🏗 Расширить склад", "p", "biz.wh")]]
        return text, rows + nav()
    if page == "biz.ship":
        lines = [
            "<b>🚚 Поставки в пути</b>",
            "Места под заказ резервируются сразу. Доставка не пропадает при остановке бизнеса.",
        ]
        for shipment in view["deliveries"]:
            lines.append(
                f"📦 №{shipment.id} · {number(shipment.amount)} комплектов\nОплачено: {money(shipment.price)}\nПрибытие {remaining(shipment.arrives_at)}"
            )
        if not view["deliveries"]:
            lines.append("Все заказы доставлены.")
        return "\n\n".join(lines), [[("⟳ Обновить", "p", page)]] + nav("biz.supply")
    if page == "biz.wh":
        return "<b>🏗 Склад бизнеса</b>\n\n" + await quote(session, rules, tg, "bwh", [], view), [
            [act("🏗 Расширить на один уровень", "bwh")]
        ] + nav("biz.supply")
    if page == "biz.rank":
        rows = await session.execute(
            select(Country.name, Business.level, Business.total_profit)
            .join(Business, Business.country_id == Country.id)
            .order_by(Business.level.desc(), Business.total_profit.desc(), Country.id)
            .limit(cfg["ranking_limit"])
        )
        lines = ["<b>🏆 Бизнесы стран</b>", "По уровню, затем по накопленной операционной прибыли."]
        for index, (name, level, profit) in enumerate(rows, 1):
            lines.append(f"{index}. {escape(name)} · {level} ур. · {money(profit)}")
        return "\n\n".join(lines), nav()
    raise GameError("Раздел бизнеса не найден.")


async def quote(session, rules, tg, code, args, view=None):
    service = BusinessService(session, rules)
    view = view or await service.view(tg)
    c, b, eq, r = (view[k] for k in ("country", "business", "equipment", "rates"))
    cfg = rules["business"]
    if code == "bopen":
        return (
            price_text({"money": cfg["license_money"]}, rules)
            + f"\n🗺 Закрепить территории: {number(cfg['license_land'])}\n👥 Нужен штат: {number(staff_required(1, cfg))}\nЛицензия не включает обучение и зарплатный фонд."
        )
    if not b:
        return "Сначала приобретите лицензию."
    try:
        spec = {"money": 0, "cost": {}}
        details = []
        after = b
        after_eq = eq
        if code == "bmsell":
            if not args:
                return "Выберите тип оборудования."
            item = next((x for x in eq if x.kind == args[0]), None)
            if not item or not item.amount:
                return "Установок этого типа нет."
            if len(args) < 2:
                return (
                    "Установок: "
                    + number(item.amount)
                    + ". Возврат "
                    + pct(cfg["equipment_resale_share"])
                    + " фактически оплаченных денег; ресурсы не возвращаются."
                )
            if args[1] > item.amount:
                return "Недостаточно установок."
            basis = int(item.invested_total) * args[1] // item.amount
            payment = math.floor(basis * dec(cfg["equipment_resale_share"]))
            new = equipment_copy(item)
            new.amount -= args[1]
            after_eq = [x for x in eq if x.kind != item.kind] + [new]
            return (
                "♻ Освободить мест: "
                + number(args[1])
                + "\n💵 Возврат в казну: "
                + money(payment)
                + "\nТехнологии типа сохраняются, новые установки снова оплачиваются с их учётом.\n\n"
                + comparison(b, eq, b, after_eq, rules)
            )
        if code in {"bhire", "bfire"}:
            details = [
                "🎓 Обучение одного: " + money(training_price(cfg)),
                "Свободных граждан: " + number(max(0, c.population - b.workers - cfg["minimum_free_civilians"])),
                "Можно нанять до штата следующего уровня: " + number(staff_required(b.level + 1, cfg)),
            ]
            if not args:
                return "\n".join(details)
            qty = args[0]
            spec["money"] = qty * training_price(cfg) if code == "bhire" else 0
            after = changed(b, workers=b.workers + qty if code == "bhire" else max(0, b.workers - qty))
            details.append("Штат: " + number(b.workers) + " → " + number(after.workers))
            if code == "bfire":
                details.append("Обучение не возвращается. Зарплатный резерв остаётся в бизнесе.")
        elif code == "bpay":
            if not args:
                return "Выберите оплачиваемый срок. Расход сейчас: " + money(r["wages"]) + "/ч."
            h = int(args[0])
            spec["money"] = math.ceil(r["wages"] * h)
            details = [
                f"💵 Пополнить зарплатный резерв на {h} ч. при текущем штате.",
                "Сумма остаётся в фонде до расходования; забрать её в казну нельзя.",
                "Хватит после пополнения: "
                + duration_hours((b.salary_reserve + spec["money"]) / r["wages"] if r["wages"] else 0),
            ]
        elif code == "btax":
            return (
                "🧾 Из налогового резерва: "
                + money(b.tax_reserve)
                + f"\nСледующий срок через {cfg['tax_period_hours']} ч. Дополнительного списания из казны нет."
            )
        elif code == "bclaim":
            return "💰 В казну: " + money(math.floor(b.cash)) + "\nНалоговый и зарплатный резервы не затрагиваются."
        elif code in {"bdept", "bcore"}:
            if code == "bdept" and not args:
                return "Выберите отдел. Эффект действует до повышения уровня бизнеса."
            keys = (
                [args[0]]
                if code == "bdept"
                else [k for k, s in cfg["departments"].items() if s["required"] and not b.departments.get(k)]
            )
            spec["money"] = sum(department_cost(b.level, k, cfg)["money"] for k in keys)
            after = changed(b, departments={**b.departments, **dict.fromkeys(keys, True)})
            details = [
                cfg["departments"][k]["emoji"] + " " + cfg["departments"][k]["name"] + ": " + dep_effect(k, cfg)
                for k in keys
            ]
            details.append("Отделы открываются заново после повышения бизнеса.")
        elif code == "bup":
            spec = level_cost(b.level, cfg)
            needed = staff_required(b.level + 1, cfg)
            hired = max(0, needed - b.workers)
            training = hired * training_price(cfg)
            spec["money"] += training
            missing = [s["name"] for k, s in cfg["departments"].items() if s["required"] and not b.departments.get(k)]
            after = changed(b, level=b.level + 1, workers=max(b.workers, needed), departments={})
            details = [
                f"🏢 Уровень {b.level} → {b.level + 1}",
                f"👥 Штат {number(b.workers)} → {number(after.workers)} · обучение новых: {money(training)}",
                f"🗺 Дополнительная земля: {number(spec['land'])}; свободно {number(await service.free_land(c))}",
                "⚙ Места оборудования: " + number(slots(b.level, cfg)) + " → " + number(slots(b.level + 1, cfg)),
                "Отделы сбрасываются. Склад, оборудование и его технологии сохраняются.",
            ]
            details.append(
                "❌ Не открыты обязательные отделы: " + ", ".join(missing)
                if missing
                else "✅ Обязательные отделы открыты"
            )
            ar = rates(after, eq, rules)
            details.append(
                "💵 Текущего зарплатного фонда после повышения хватит на "
                + duration_hours(b.salary_reserve / ar["wages"] if ar["wages"] else 0)
            )
        elif code == "bkit":
            details = ["Один комплект: " + price_text({"cost": cfg["kit_craft_cost"]}, rules)]
            if not args:
                return "\n".join(details)
            spec["cost"] = {k: v * args[0] for k, v in cfg["kit_craft_cost"].items()}
            details.append("📦 Комплектов после изготовления: " + number(b.kits + args[0]))
            after = changed(b, kits=b.kits + args[0])
        elif code == "border":
            if not args:
                return "Выберите способ поставки."
            s = cfg["deliveries"][args[0]]
            details = [
                s["emoji"] + " " + s["name"],
                "Цена одного: " + money(s["price"]),
                f"Доставка: {duration_hours(Decimal(delivery_seconds(s)) / 3600)} · минимум {s['minimum']} шт.",
            ]
            if len(args) < 2:
                return "\n".join(details)
            spec["money"] = s["price"] * args[1]
            details.append(
                "Под заказ резервируется "
                + number(args[1])
                + " мест на складе. Оплата сразу, списание комплектов — только после прибытия и во время работы."
            )
            if not delivery_seconds(s):
                after = changed(b, kits=b.kits + args[1])
        elif code == "bwh":
            spec = warehouse_cost(b.warehouse_level, cfg)
            details = [
                f"🏗 Склад: {b.warehouse_level} → {b.warehouse_level + 1} ур.",
                "📦 Вместимость: "
                + number(warehouse_capacity(b.warehouse_level, cfg))
                + " → "
                + number(warehouse_capacity(b.warehouse_level + 1, cfg)),
                "🗺 Дополнительная земля: " + number(spec["land"]) + "; свободно " + number(await service.free_land(c)),
                "Запасы и зарезервированные места поставок сохраняются.",
            ]
        elif code in {"bmachine", "bprod", "beff"}:
            if not args:
                return "Выберите тип оборудования."
            key = args[0]
            item = next((x for x in eq if x.kind == key), None)
            if code == "bmachine":
                spec = equipment_cost(
                    b.level,
                    key,
                    args[1] if len(args) > 1 else 1,
                    cfg,
                    item.production_level if item else 1,
                    item.efficiency_level if item else 1,
                )
                if len(args) < 2:
                    return (
                        "Цена одной установки с текущими технологиями:\n"
                        + price_text(spec, rules)
                        + "\nСвободно мест: "
                        + number(slots(b.level, cfg) - sum(x.amount for x in eq))
                    )
                if item:
                    new = equipment_copy(item)
                    new.amount += args[1]
                else:
                    from types import SimpleNamespace

                    new = SimpleNamespace(kind=key, amount=args[1], production_level=1, efficiency_level=1)
                after_eq = [x for x in eq if x.kind != key] + [new]
                details = [
                    "⚙ Установок этого типа: " + number(item.amount if item else 0) + " → " + number(new.amount),
                    "Новые установки получают текущую оплаченную технологию; её стоимость включена.",
                ]
            else:
                if not item:
                    return "Сначала купите оборудование."
                axis = "production" if code == "bprod" else "efficiency"
                spec = equipment_upgrade_cost(b.level, item, axis, cfg)
                new = equipment_copy(item)
                setattr(new, axis + "_level", getattr(item, axis + "_level") + 1)
                after_eq = [x for x in eq if x.kind != key] + [new]
                details = [
                    ("📈 Производительность" if axis == "production" else "⚡ Энергоэффективность")
                    + ": "
                    + str(getattr(item, axis + "_level"))
                    + " → "
                    + str(getattr(new, axis + "_level")),
                    "Оплата за все " + number(item.amount) + " установок этого типа.",
                ]
        else:
            return ""
        text = "<b>💳 Полная стоимость</b>\n" + price_text(spec, rules)
        if details:
            text += "\n\n" + "\n".join(details)
        if after is not b or after_eq is not eq:
            text += "\n\n<b>📊 Изменение экономики</b>\n" + comparison(b, eq, after, after_eq, rules, spec)
        return text
    except GameError as exc:
        return "⚠ " + escape(str(exc))
