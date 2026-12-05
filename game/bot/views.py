"""Player-facing views with shared ordering, numbers and local dates."""

from html import escape
import math
from sqlalchemy import select, or_, func
from game.bot.presentation import inventory_lines, label, number, money, date_time, ordered
from game.models import Country, Expedition, GameEvent, CountryWar, utcnow
from game.services.country import GameService
from game.services.alliance import AllianceService
from game.services.market import MarketService
from game.formatting import remaining
from game.core import aware, country, inventory, GameError
from game.progression import military_status
from game.formatting import price_text

Row = list[tuple[str, str, str]]


async def warehouse_summary(session, rules, telegram_id):
    state = await country(session, telegram_id, lock=False)
    resources = await inventory(session, state.id)
    return "<b>📦 Склад</b>\n\n" + inventory_lines(resources, rules), [[("⟳ Обновить", "w", "")]]


def nav(back="home"):
    return [[("‹ Назад", "p", back), ("⌂ Главная", "p", "home")]]


def action(text, code, value=""):
    return text, "a", code + ("~" + value if value else "")


def format_cost(spec, rules):
    return price_text(spec, rules)


def format_stats(data, rules):
    return (
        f"<b>🏛 {escape(data['name'])} [<code>{data['telegram_id']}</code>]</b>\n\n"
        f"  🏦Казна: {money(data['money'])}\n  🫂Население: {number(data['population'])}\n"
        f"  📊ВВП: {number(data['gdp'])}\n  🏛Стадия: {escape(rules['stages']['levels'][data['stage']]['name'])}\n  🔑Независимость: {'✓' if data['independent'] else '✗'}"
    )


async def render_page(session, rules, telegram_id, page, *, private_chat=True):
    c = await session.scalar(select(Country).where(Country.telegram_id == telegram_id))
    if c is None:
        return "<b>🌍 Основать страну</b>\nНазвание — уникальные латинские буквы.", [
            [action("Создать страну", "create")],
        ]
    if page.startswith("stages"):
        from game.bot.development_views import render_stages

        return await render_stages(session, rules, c, page)
    if page.startswith("case."):
        from game.bot.development_views import render_case_report

        return await render_case_report(session, rules, c, page)
    if page == "biz" or page.startswith("biz."):
        from game.bot.business_views import render_business

        return await render_business(session, rules, telegram_id, page)
    if page.startswith("other") or page.startswith("property."):
        from game.bot.extra_views import render_extra

        return await render_extra(session, rules, telegram_id, page)
    data = await GameService(session, rules).snapshot(telegram_id)
    home = [
        [("🏭 Производство", "p", "production"), ("📦 Склад", "p", "warehouse")],
        [("👥 Население", "p", "population"), ("🪖 Армия", "p", "army")],
        [("📜 События", "p", "events"), ("✨ Прочее", "p", "other")],
        [("🏛 Развитие", "p", "stages")],
    ]
    if c.independent:
        home.insert(2, [("🤝 Союзы", "p", "alliance"), ("⚡ Энергетика", "p", "energy")])
        home.insert(3, [("🚀 Космос", "p", "space")])
    else:
        home.append([action("🗽 Независимость", "indep")])
    if page in ("energy", "space", "alliance") and not c.independent:
        return "Раздел откроется после получения независимости.", nav()
    if page == "home":
        return format_stats(data, rules), home
    if page == "warehouse":
        return "<b>📦 Склад</b>\n" + inventory_lines(data["resources"], rules), [[("⚖ Рынок", "p", "market")]] + nav()
    if page == "production":
        protection = await military_status(session, rules, c)
        bonus = protection["readiness"] * rules["military_economy"]["production_bonus"]
        from game.effects import economy_state, production

        projected = production(await economy_state(session, rules, c), rules)
        lines = [
            "<b>🏭 Производство</b>",
            f"Территория: {number(data['used_land'])} / {number(c.land)} (<b>{number(data['free_land'])}</b>)",
            f"Охрана армией: +{number(bonus * 100)}%\n",
        ]
        for key in ordered(rules["resources"], rules):
            factories = [(k, v) for k, v in rules["buildings"].items() if v.get("resource") == key]
            for k, v in factories:
                if v.get("independent") and not c.independent:
                    continue
                n = data["buildings"].get(k, 0)
                level = data["building_levels"].get(k, 1)
                output = projected["kinds"].get(k, 0)
                lines.append(f"{label(k, rules)}[{level}]: <b>+{number(output)}</b> · {number(n)} шт.")
        return "\n".join(lines), [[action("Построить", "build"), action("Расширить", "expand")]] + nav()
    if page == "population":
        text = f"<b>👥 Население</b>\nГраждане: {number(c.population)} чел. \nРаботают в бизнесе: {number(data['employed'])} · свободны: {number(data['free_population'])}\nЖильё: {number(data['housing_capacity'])} мест\n\nСытость: {number(c.hunger)}%\nРезерв еды: {number(c.civilian_food)}\nПотребление:\n · Еда: {number(c.population * rules['economy']['food_per_civilian'])}/цикл\n · Вода: {number(c.population * rules['economy']['water_per_civilian'])}/цикл\n\nНалоги: {money(data['tax_income'])}/цикл"
        return text, [[action("Выделить еду", "civilfood"), action("Построить дома", "build", "house")]] + nav()
    if page == "army":
        active = await session.scalar(
            select(CountryWar)
            .where(
                CountryWar.resolved_at.is_(None), or_(CountryWar.attacker_id == c.id, CountryWar.defender_id == c.id)
            )
            .order_by(CountryWar.id.desc())
            .limit(1)
        )
        if active and active.battle.get("version") == 2 and not private_chat:
            return (
                "<b>⚔ Боевая панель</b>\nСкрытые приказы доступны только в личной переписке с ботом. Откройте /menu в личных сообщениях.",
                nav(),
            )
        if active and active.battle.get("version") == 2:
            if active.status == "pending":
                names = dict(
                    (
                        await session.execute(
                            select(Country.id, Country.name).where(
                                Country.id.in_([active.attacker_id, active.defender_id])
                            )
                        )
                    ).all()
                )
                text = f"<b>⚔ Вызов на войну</b>\n{escape(names[active.attacker_id])} — {escape(names[active.defender_id])}\nЭффективная мощь {number(active.attacker_power)} / {number(active.defender_power)}\nСтоимость армий {money(active.attacker_army_value)} / {money(active.defender_army_value)}\nОтвет ожидается {remaining(active.ends_at)}. До принятия вызова боя и потерь нет."
                for side, cid in (("a", active.attacker_id), ("b", active.defender_id)):
                    force = active.battle.get("offered_forces", {}).get(side, {})
                    text += (
                        "\n\n"
                        + escape(names[cid])
                        + ": "
                        + ", ".join(
                            escape(role["name"]) + " × " + number(force.get(key, 0))
                            for key, role in rules["combat"]["roles"].items()
                        )
                    )
                rows = (
                    [[("Принять вызов", "b", f"{active.id}.0.y"), ("Отклонить", "b", f"{active.id}.0.n")]]
                    if c.id == active.defender_id
                    else [[("Отозвать вызов", "b", f"{active.id}.0.x")]]
                )
                return text, rows + [[("⟳ Обновить", "p", "army")]] + nav()
            from game.bot.battle_views import battle_panel

            text, rows = battle_panel(
                active.battle,
                "a" if c.id == active.attacker_id else "b",
                active.id,
                active.next_tick_at,
                active.ends_at,
                rules,
            )
            names = dict(
                (
                    await session.execute(
                        select(Country.id, Country.name).where(Country.id.in_([active.attacker_id, active.defender_id]))
                    )
                ).all()
            )
            text = f"<b>{escape(names[active.attacker_id])} — {escape(names[active.defender_id])}</b>\n\n" + text
            text += f"\n\nОбычное питание: сытость {number(c.army_hunger)}%, резерв 🍞 {number(c.army_food)}. Расход {number((c.soldiers + c.spies) * rules['economy']['food_per_soldier'])}/производственный цикл. Фронтовые пайки — отдельный запас."
            rows += [
                [action("Набрать резерв", "recruit"), action("Создать технику", "craft")],
                [action("Кормить армию", "feed"), ("Разведка", "p", "intel")],
                [("⟳ Обновить", "p", "army")],
            ]
            return text, rows + nav()
        if active:
            start = aware(active.started_at)
            end = aware(active.ends_at)
            fraction = max(0, min(1, (utcnow() - start).total_seconds() / max(1, (end - start).total_seconds())))
            filled = int(fraction * 10)
            bar = "▰" * filled + "▱" * (10 - filled)
            names = dict(
                (
                    await session.execute(
                        select(Country.id, Country.name).where(Country.id.in_([active.attacker_id, active.defender_id]))
                    )
                ).all()
            )
            text = f"<b>⚔ Война</b>\n{escape(names[active.attacker_id])}: {number(active.attacker_power)}\n{escape(names[active.defender_id])}: {number(active.defender_power)}\n{bar} {number(fraction * 100)}%"
            return text, [[("⟳ Обновить", "p", "army")]] + nav()
        total, wins = (
            await session.execute(
                select(func.count(CountryWar.id), func.count(CountryWar.id).filter(CountryWar.winner_id == c.id)).where(
                    CountryWar.resolved_at.is_not(None),
                    or_(CountryWar.winner_id.is_not(None), CountryWar.status == "draw"),
                    or_(CountryWar.attacker_id == c.id, CountryWar.defender_id == c.id),
                )
            )
        ).one()
        from game.combat import formation

        form = formation({"soldiers": c.soldiers, **data["units"]}, rules)
        draws = await session.scalar(
            select(func.count(CountryWar.id)).where(
                CountryWar.status == "draw", or_(CountryWar.attacker_id == c.id, CountryWar.defender_id == c.id)
            )
        )
        text = (
            f"<b>🪖 Армия</b>\n\nМощь: {number(data['military_power'])}\nПобед: {number(wins)}  |  Поражений: {number(total - wins - draws)} · ничьих: {number(draws)}\nСлаженность: {number(form['efficiency'] * 100)}% · базовая мощь: {number(form['raw'])}\n\n💂‍♀️Солдаты: {number(c.soldiers)} чел.\n🥷Разведчики: {number(c.spies)} чел.\n\nСытость: {number(c.army_hunger)}%\nЗапас еды: {number(c.army_food)}\nРасход за цикл: {number((c.soldiers + c.spies) * rules['economy']['food_per_soldier'])}\n\nВоенная техника:\n"
            + inventory_lines(data["units"], rules)
        )
        text += "\nПокрытие ролей: " + " · ".join(
            escape(rules["combat"]["roles"][key]["name"]) + " " + number(value * 100) + "%"
            for key, value in form["coverage"].items()
        )
        text += "\nОриентир по базовой мощи: " + " · ".join(
            escape(role["name"]) + " " + number(role["share"] * 100) + "%" for role in rules["combat"]["roles"].values()
        )
        text += "\n\nПехота удерживает позиции; танки — прорыв, вертолёты — манёвр, истребители — воздух. Разведчики занимаются разведкой и кражами, на фронт не отправляются."
        latest = await session.scalar(
            select(CountryWar)
            .where(
                CountryWar.resolved_at.is_not(None), or_(CountryWar.attacker_id == c.id, CountryWar.defender_id == c.id)
            )
            .order_by(CountryWar.id.desc())
            .limit(1)
        )
        if latest:
            text += "\n\n" + escape(latest.report)
        if c.shield_until and aware(c.shield_until) > utcnow():
            text += "\nЩит закончится " + remaining(c.shield_until)
        if c.war_ready_at and aware(c.war_ready_at) > utcnow():
            text += "\nСледующая война " + remaining(c.war_ready_at)
        return text, [
            [action("Мобилизация", "recruit"), action("Собрать технику", "craft")],
            [action("Выделить еду", "feed"), ("🕵 Разведка", "p", "intel")],
            [action("⚔ Вызвать соперника", "cwar")],
        ] + nav()
    if page == "intel":
        cfg = rules["intelligence"]
        text = f"<b>🕵 Разведка</b>\n\nРазведчики: {number(c.spies)}  чел.\nУровень: {number(c.spy_level)}\nКиберцентр: {number(c.hacker_level)}\n\nКража доступна: {remaining(c.spy_ready_at)}\nКибероперация: {remaining(c.hack_ready_at)}"
        rows = [
            [action("Обучить разведчиков", "spies")]
            + ([action("Улучшить разведку", "sup")] if c.spy_level < cfg["max_level"] else []),
            [action("Кража ресурсов", "spy")],
        ]
        if c.independent:
            rows.append(
                ([action("Киберцентр ↑", "hup")] if c.hacker_level < cfg["max_level"] else [])
                + [action("Разведсводка", "hack")]
            )
        return text, rows + nav("army")
    if page == "energy":
        cfg = rules["energy"]
        s = data["buildings"].get("solar", 0)
        n = data["buildings"].get("nuclear", 0)
        powered = (
            min(n, data["resources"].get("uranium", 0) // cfg["uranium_per_nuclear"]) if c.energy_condition > 0 else 0
        )
        from game.effects import economy_state, energy
        from dataclasses import replace

        economy = await economy_state(session, rules, c)
        projected = energy(economy, rules)
        gross = energy(replace(economy, condition=cfg["condition_max"]), rules)["energy"] * cfg["price_per_kwh"]
        generated = projected["energy"]
        consumed = projected["consumed"]
        net = projected["income"]
        text = f"<b>⚡ Энергетика</b>\n\n☀️Солнечная станция: {number(s)} шт.\n⚛️АЭС: {number(n)}  шт. (запитано {number(powered)})\n\nУровень: {number(c.energy_level)}\nСостояние: {number(c.energy_condition)}%\nВыработка: {number(generated)} кВт⋅ч/цикл\nМайнинг: {number(consumed)} кВт⋅ч\nБизнес: {number(projected['business'])} кВт⋅ч\n\nК продаже: {number(generated - consumed - projected['business'])} кВт⋅ч\nТариф: {money(cfg['price_per_kwh'])}/кВт⋅ч\nВыручка: {money(net)}\n\nИзнос уменьшает потенциальную выручку на {money(math.floor(gross) - generated * cfg['price_per_kwh'])}."
        return text, [
            [action("☀ Солнечная", "build", "solar"), action("☢ АЭС", "build", "nuclear")],
            [action("Ремонт", "efix")] + ([action("Модернизация", "eup")] if c.energy_level < cfg["max_level"] else []),
            [("⛏ Майнинг", "p", "other.mining")],
        ] + nav()
    if page == "space":
        e = await session.get(Expedition, c.id)
        cfg = rules["space"]
        protection = await military_status(session, rules, c)
        lines = ["<b>🚀 Космос</b>"]
        if e:
            details = e.details or {}
            lines.append(
                escape(details.get("name", "Обычная экспедиция"))
                + "\nВозвращение: "
                + remaining(e.returns_at)
                + ("\nРиск при запуске: " + number(details["risk"] * 100) + "%" if "risk" in details else "")
            )
            rows = [[action("Приземлить", "claim")]]
        else:
            lines.append("Запуск доступен: " + remaining(c.space_ready_at))
            for mode in cfg["modes"].values():
                mode_risk = min(
                    1,
                    max(
                        0,
                        cfg["explosion_chance"]
                        + mode["risk_addition"]
                        - rules["military_economy"]["rocket_risk_reduction"] * protection["readiness"],
                    ),
                )
                lines.append(
                    f"<b>{escape(mode['name'])}</b>\nРиск: {number(mode_risk * 100)}% · ресурсы ×{number(mode['reward_multiplier'])}"
                )
            rows = [[action("Выбрать экспедицию", "launch"), action("Ракета", "rocket")]]
        return "\n\n".join(lines), rows + [
            [action("Создать предмет", "item"), action("Продать предмет", "itemsell")]
        ] + nav()
    if page.startswith("market") or page.startswith("offers"):
        if page.startswith("offers"):
            try:
                index = int(page.split(".")[1]) if "." in page else 0
            except ValueError:
                raise GameError("Некорректная страница лотов.") from None
            orders = await MarketService(session, rules).orders(telegram_id, index)
            text = "<b>Мои лоты</b>\n" + (
                "\n".join(
                    f"№{r['id']} · {label(r['resource'], rules)} × {number(r['amount'])} · {money(r['price'] * r['amount'])} всего"
                    for r in orders
                )
                or "Открытых лотов нет."
            )
            rows = []
            if index:
                rows.append([("‹ Предыдущие", "p", f"offers.{index - 1}")])
            if len(orders) == rules["market"]["page_size"]:
                rows.append([("Следующие ›", "p", f"offers.{index + 1}")])
            return text, rows + [[action("Снять лот", "cancel")]] + nav("market")
        return (
            "<b>⚖ Рынок</b>\nЛоты доступны по номеру. После ввода номера проверьте товар и подтвердите покупку.\nМаксимум открытых лотов: "
            + number(rules["market"]["max_open_orders"]),
            [
                [("Мои лоты", "p", "offers"), action("Купить по номеру", "buy")],
                [action("Выставить лот", "sell")],
                [action("Импорт", "sysbuy"), action("Экспорт", "syssell")],
                [action("Перевод денег", "send")],
            ]
            + nav("warehouse"),
        )
    if page in {"alliance", "alliance.members", "alliance.battle"}:
        svc = AllianceService(session, rules)
        a = await svc.snapshot(telegram_id)
        if not a:
            return "<b>🤝 Союзы</b>\nВступление — только по приглашению главы. Передавайте технику в армию союза.", [
                [action("Создать", "acreate")],
                [("Топ-10 союзов", "p", "rank.alliance")],
            ] + nav()
        if page == "alliance.members":
            text = "<b>Участники и вклад в мощь</b>\n" + "\n".join(
                f"{escape(m['name'])} · ID <code>{m['telegram_id']}</code> · {number(m['power_percent'])}%"
                for m in a["members"]
            )
            return text, nav("alliance")
        if page == "alliance.battle":
            if not private_chat:
                return (
                    "Боевые приказы союза доступны только в личной переписке с ботом. Откройте /menu в личных сообщениях.",
                    nav("alliance"),
                )
            war = a.get("war")
            if not war or war["status"] != "active" or war["battle"].get("version") != 2:
                return "Нет активной войны нового формата.", nav("alliance")
            from game.bot.battle_views import battle_panel

            text, rows = battle_panel(
                war["battle"],
                war["own_side"],
                war["id"],
                war["next_tick_at"],
                war["ends_at"],
                rules,
                True,
                a["leader_telegram_id"] == telegram_id,
            )
            return text, rows + [
                [action("Передать технику в резерв", "aunit"), ("⟳ Обновить", "p", "alliance.battle")]
            ] + nav("alliance")
        text = (
            f"<b>🤝 {escape(a['name'])}</b> · №{a['id']}\nКазна: {money(a['money'])}\nМощь: {number(a['power'])}\nУчастников: {len(a['members'])}/{rules['alliance']['max_members']}\n"
            + inventory_lines(a["units"], rules)
        )
        w = a.get("war")
        if w:
            text += "\n\n<b>⚔ Война</b>\n" + (
                f"Противник: {escape(w['opponent'])}\nСилы: {number(w['attacker_power'])} / {number(w['defender_power'])}\nЗавершится {remaining(w['ends_at'])}"
                if w["status"] == "active"
                else escape(w["report"])
            )
        if w and w["battle"].get("version") == 2:
            text += "\nЭтапы, скрытые приказы и снабжение — в боевой панели. Потери техники происходят по этапам; полное списание армии победителя отменено."
        elif w:
            text += "\nЭта война завершается по прежним правилам."
        rows = [[action("Передать технику", "aunit"), ("Участники и вклады", "p", "alliance.members")]]
        if w and w["status"] == "active" and w["battle"].get("version") == 2:
            rows.append([("⚔ Боевая панель", "p", "alliance.battle")])
        if a["leader_telegram_id"] == telegram_id:
            rows.extend(
                [
                    [action("Пригласить игрока", "ainvite")],
                    [action("Начать войну", "war"), action("Выплатить", "apay")],
                    [action("Передать главу", "alead")],
                ]
            )
        return text, rows + [[action("Покинуть", "aleave"), ("Топ-10 союзов", "p", "rank.alliance")]] + nav()
    if page == "rank":
        return "<b>🏆 Рейтинг</b>\nВыберите показатель.", [
            [("Деньги", "p", "rank.money"), ("ВВП", "p", "rank.gdp")],
            [("Военная мощь", "p", "rank.power"), ("Прошедшие войны", "p", "rank.wars")],
        ] + nav()
    if page.startswith("rank"):
        metric = page.split(".")[1] if "." in page else "money"
        if metric == "rating":
            metric = "money"
        result = (
            await AllianceService(session, rules).rankings()
            if metric == "alliance"
            else await GameService(session, rules).rankings(metric)
        )
        text = "<b>🏆 Рейтинг</b>\n" + "\n".join(
            f"{i}. {escape(r['name'])} · {number(r.get('power' if metric == 'alliance' else 'military_power' if metric == 'power' else metric, 0))}"
            + (f" · №{r['id']}" if metric == "alliance" else "")
            for i, r in enumerate(result, 1)
        )
        return text, nav("alliance" if metric == "alliance" else "rank")
    if page == "events":
        events = await session.scalars(
            select(GameEvent)
            .where(or_(GameEvent.country_id == c.id, GameEvent.country_id.is_(None)))
            .order_by(GameEvent.id.desc())
            .limit(rules["ui"]["events_limit"])
        )
        return "<b>📜 События</b>\n" + "\n\n".join(
            date_time(e.created_at) + "\n" + escape(e.text) for e in events
        ), nav()
    return format_stats(data, rules), home
