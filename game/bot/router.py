"""Transactional inline controller with persistent forms and stale-button protection."""

from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary
from datetime import timedelta
from html import escape

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select

from game.bot.actions import ACTIONS
from game.bot.presentation import Callback, chunks, keyboard, label, number, ordered
from game.bot.views import format_cost, nav, render_page, warehouse_summary
from game.core import GameError, country
from game.models import Building, Country, MarketOrder, PendingInput, CaseOpening, Business, utcnow
from dataclasses import dataclass
from secrets import randbits
from game.core import aware
from game.services.alliance import AllianceService
from game.services.country import GameService
from game.services.intelligence import IntelligenceService
from game.services.market import MarketService
from game.services.space import SpaceService
from game.services.country_war import CountryWarService
from game.services.extras import ExtraService
from game.services.casino import CasinoService
from game.services.business import BusinessService
from game.services.small_business import SmallBusinessService
from game.bot.publishing import publish_menu as _publish
from game.bot.photo_cache import PhotoCache

log = logging.getLogger(__name__)


def valid_owner(payload: Callback, user_id: int) -> bool:
    return payload.owner == user_id


@dataclass
class MenuContext:
    telegram_id: int
    chat_id: int
    message_id: int
    nonce: int = 0
    page: str = "home"
    photo_file_id: str | None = None
    thread_id: int | None = None
    private_chat: bool = True


def parse_input(raw: str, kind: str, rules: dict):
    raw = raw.strip()
    if len(raw) > rules["ui"]["max_input_length"]:
        raise GameError("Введённое значение слишком длинное.")
    if kind in {"int", "id", "transfer", "trade", "funds"}:
        if not raw.isascii() or not raw.isdecimal():
            raise GameError("Нужно целое положительное число без пробелов и знаков.")
        value = int(raw)
        if kind == "funds":
            if not 0 < value <= 2**63 - 1:
                raise GameError("Введите положительную целую сумму в пределах баланса.")
            return value
        maximum = (
            rules["market"]["transfer_daily_absolute"]
            if kind == "transfer"
            else rules["ui"]["max_input_id"]
            if kind == "id"
            else 2**63 - 1
        )
        if not 0 < value <= maximum:
            raise GameError(f"Введите число от 1 до {maximum}.")
        return value
    if not raw:
        raise GameError("Введите непустое название.")
    return raw


def catalog(kind: str, rules: dict) -> dict:
    if kind.startswith("business_"):
        if kind == "business_pay":
            return {
                str(h): {"name": f"{h} ч."}
                for h in sorted(set(rules["business"]["salary_options"]) | {rules["business"]["salary_extended_hours"]})
            }
        return rules["business"][
            {
                "business_department": "departments",
                "business_equipment": "equipment",
                "business_delivery": "deliveries",
            }[kind]
        ]
    if kind == "expedition":
        return rules["space"]["modes"]
    if kind in {"property", "case", "open_case", "game", "plan", "factory"}:
        if kind == "property":
            return rules["properties"]
        if kind == "case":
            return rules["cases"]
        if kind == "open_case":
            return {k: v for k, v in rules["cases"].items() if k != "property"}
        if kind == "game":
            return rules["casino"]["games"]
        if kind == "plan":
            return {k: {"name": f"{k} ч. (+{number(v * 100)}%)"} for k, v in rules["banking"]["plans"].items()}
        return {k: v for k, v in rules["buildings"].items() if v.get("resource")}
    if kind == "item":
        return rules["space"]["items"]
    if kind == "asset":
        return {**{k: v for k, v in rules["resources"].items() if v.get("tradable")}, **rules["units"]}
    if kind == "resource":
        return {key: value for key, value in rules["resources"].items() if value.get("tradable", True)}
    if kind == "building":
        return {key: value for key, value in rules["buildings"].items() if key != "bank"}
    return rules[{"building": "buildings", "unit": "units"}[kind]]


def operation_description(code: str, args: list, rules: dict) -> str:
    spec = ACTIONS[code]
    lines = [f"<b>{escape(spec.title)}</b>"]
    if args:
        chosen = []
        for index, value in enumerate(args):
            field = spec.fields[index] if index < len(spec.fields) else None
            if field and (field.kind == "id" or (index == 0 and code in {"buy", "cancel", "ajoin"})):
                chosen.append("<code>" + escape(str(value)) + "</code>")
            else:
                chosen.append(
                    escape(rules["space"]["modes"][value]["name"])
                    if field and field.kind == "expedition"
                    else label(value, rules)
                    if isinstance(value, str)
                    else number(value)
                )
        lines.append("Выбрано: " + ", ".join(chosen))
    if code in {"build", "craft", "aunit", "acraft", "item", "itemsell"} and args:
        section = "buildings" if code == "build" else "units"
        item = (
            rules["space"]["items"].get(str(args[0]))
            if code in {"item", "itemsell"}
            else rules[section].get(str(args[0]))
        )
        if item:
            if code == "itemsell":
                lines.append(f"Цена продажи за единицу: ¤ {number(item['sell_price'])}")
            elif code != "aunit":
                lines.append("Цена за единицу: " + format_cost(item, rules))
            if "power" in item:
                lines.append(f"Базовая мощь единицы: {item['power']}")
            if "land" in item:
                lines.append(f"Занимает территории: {item['land']}")
    if code in {"sell", "asell", "sysbuy", "syssell", "asysbuy", "asyssell"} and args:
        from math import ceil

        price = rules["market"]["unit_prices"].get(
            str(args[0]), rules["resources"].get(str(args[0]), {}).get("price", 0)
        )
        if "sysbuy" in code:
            price = ceil(
                price
                * rules["market"][
                    "unit_import_multiplier" if str(args[0]) in rules["units"] else "system_buy_multiplier"
                ]
            )
        if "syssell" in code:
            price = (
                price
                * rules["market"][
                    "unit_export_multiplier" if str(args[0]) in rules["units"] else "system_sell_multiplier"
                ]
            )
        lines.append(f"Цена единицы: ¤ {number(price)}")
    if code == "recruit":
        cfg = rules["recruitment"]
        lines.append(
            f"На солдата: ¤ {cfg['money_per_soldier']}, продовольствие {cfg['food_per_soldier']}. Лимит армии: {cfg['maximum_share']:.0%} всех жителей."
        )
    if code == "cards":
        lines.append(
            "Цена одной видеокарты: "
            + format_cost({"money": rules["mining"]["card_price"], "cost": rules["mining"]["card_cost"]}, rules)
        )
    if code == "feed":
        lines.append("Еда берётся со склада, повышает сытость; излишек остаётся в резерве.")
    if code == "expand":
        cfg = rules["expansion"]
        lines.append(
            f"Один участок: {cfg['land_per_purchase']} территории. Базовая цена: ¤ {cfg['money']}, дерево {cfg['wood']}, камень {cfg['stone']}. Цена растёт с площадью страны."
        )
    if code == "rocket":
        cfg = rules["space"]
        lines.append("Цена ракеты: " + format_cost({"money": cfg["rocket_money"], "cost": cfg["rocket_cost"]}, rules))
    if code == "launch":
        cfg = rules["space"]
        lines.append(
            f"Срок: {cfg['duration_hours']} ч. Риск и добыча зависят от выбранного маршрута и боеготовности. После возвращения: {cfg['cooldown_hours']} ч. до следующего запуска."
        )
    if code == "send":
        cfg = rules["market"]
        lines.append(
            f"Комиссия: {cfg['transfer_fee_share']:.0%} сверх суммы. За последние {cfg['transfer_window_hours']} ч. можно отправить и получить до ¤{number(cfg['transfer_daily_absolute'])}. Весь оставшийся суточный лимит доступен одним переводом. Население и доля баланса не учитываются."
        )
    if code == "indep":
        cfg = rules["independence"]
        lines.append(
            f"Необходимы: население {cfg['population']}, мощь {cfg['military_power']}, ВВП на жителя {cfg['gdp']}. Сбор: ¤ {cfg['money']}."
        )
    if code in {"sup", "hup", "spies"}:
        cfg = rules["intelligence"]
        if code == "spies":
            lines.append(
                f"На разведчика: один военнослужащий, ¤ {cfg['spy_training_money']}, еда {cfg['spy_training_food']}."
            )
        else:
            prefix = "spy" if code == "sup" else "hack"
            lines.append(
                "Базовая цена: "
                + format_cost({"money": cfg[prefix + "_research_money"], "cost": cfg[prefix + "_research_cost"]}, rules)
                + ". Стоимость растёт с уровнем."
            )
    if code in {"eup", "efix"}:
        cfg = rules["energy"]
        prefix = "upgrade" if code == "eup" else "maintenance"
        lines.append(
            "Базовая цена: " + format_cost({"money": cfg[prefix + "_money"], "cost": cfg[prefix + "_cost"]}, rules)
        )
        lines.append("Обслуживание учитывает число станций; модернизация — текущий уровень сети.")
    if code == "cwar":
        cfg = rules["country_war"]
        lines.append(
            f"Подбор только по базовой мощи ±{number(cfg['power_tolerance'] * 100)}%. Состав определяет эффективную мощь и преимущество в бою. Соперник должен принять вызов за {cfg['invitation_minutes']} мин. Бой {number(cfg['duration_hours'])} ч. проходит по этапам: приказы скрыты, снабжение и подкрепления ограничены правилами боя. Итог по очкам; возможна ничья. Добыча не больше {number(cfg['loot_army_value_share'] * 100)}% стоимости армии победителя на старте. Участие требует согласия соперника."
        )
    if code == "war":
        lines.append(
            "Глава принимает условия войны. Подходящий союз подбирается автоматически, при его отсутствии проводится бой с учебным соперником. Возможны потери техники."
        )
    return "\n\n".join(lines)


def form_view(pending: PendingInput, rules: dict):
    action = ACTIONS[pending.action]
    args = pending.payload.get("args", [])
    text = operation_description(pending.action, args, rules)
    if pending.payload.get("quote"):
        text += "\n\n<b>Расчёт для вашей страны:</b>\n" + pending.payload["quote"]
    rows = []
    if len(args) < len(action.fields):
        field = action.fields[len(args)]
        text += "\n\n" + escape(field.prompt)
        if field.kind in {
            "resource",
            "asset",
            "building",
            "unit",
            "item",
            "property",
            "case",
            "open_case",
            "game",
            "plan",
            "factory",
            "expedition",
            "business_department",
            "business_equipment",
            "business_delivery",
            "business_pay",
        }:
            entries = catalog(field.kind, rules)
            if field.kind == "building":
                entries = {
                    k: v for k, v in entries.items() if not v.get("independent") or pending.payload.get("independent")
                }
            if field.kind == "factory":
                entries = {k: v for k, v in entries.items() if k in pending.payload.get("factories", [])}
            if field.kind == "business_pay":
                entries = {k: v for k, v in entries.items() if k in pending.payload.get("business_pay_options", [])}
            rows += chunks(
                [
                    (
                        label(key, rules)
                        if field.kind not in {"plan", "game", "expedition", "business_pay"}
                        else str(item.get("name", key)),
                        "v",
                        key,
                    )
                    for key in ordered(entries, rules)
                    for item in [entries[key]]
                ]
            )
    else:
        text += "\n\nПодтвердите действие."
        rows += [[("✓ Подтвердить", "yes", "")]]
    rows += nav(pending.payload.get("return_page", action.page))
    return text, rows


async def execute_action(
    session,
    rules: dict,
    telegram_id: int,
    code: str,
    args: list,
    *,
    business_revision=None,
    business_configuration=None,
    small_level=None,
) -> str:
    action = ACTIONS[code]
    if action.service == "business" and business_configuration is not None:
        from game.business import configuration_hash

        if business_configuration != configuration_hash(rules):
            raise GameError("Настройки бизнеса изменились. Откройте покупку заново для актуального расчёта.")
    services = {
        "game": GameService,
        "extra": ExtraService,
        "casino": CasinoService,
        "market": MarketService,
        "intel": IntelligenceService,
        "space": SpaceService,
        "countrywar": CountryWarService,
        "alliance": AllianceService,
        "business": BusinessService,
        "small": SmallBusinessService,
    }
    service = (
        BusinessService(session, rules, expected_revision=business_revision)
        if action.service == "business"
        else SmallBusinessService(session, rules, expected_level=small_level)
        if action.service == "small"
        else services[action.service](session, rules)
    )
    async with session.begin_nested():
        result = await getattr(service, action.method)(telegram_id, *args)
        await session.flush()
    return str(result)


async def _delete_prompt(session, telegram_id: int):
    await session.execute(delete(PendingInput).where(PendingInput.telegram_id == telegram_id))


async def _pending(session, panel):
    pending = await session.get(PendingInput, panel.telegram_id)
    if pending and aware(pending.expires_at) <= utcnow():
        await session.delete(pending)
        return None
    if pending and (
        pending.chat_id != panel.chat_id
        or pending.message_id != panel.message_id
        or pending.payload.get("nonce") != panel.nonce
    ):
        return None
    return pending


async def _new_prompt(session, rules: dict, panel: MenuContext, code: str, args: list):
    await _delete_prompt(session, panel.telegram_id)
    state = await session.scalar(select(Country).where(Country.telegram_id == panel.telegram_id))
    panel.nonce = randbits(32)
    pending = PendingInput(
        telegram_id=panel.telegram_id,
        action=code,
        payload={
            "nonce": panel.nonce,
            "args": args,
            "return_page": "energy"
            if code == "build" and args and args[0] in {"solar", "nuclear"}
            else "property." + args[0]
            if code in {"pbuy", "psell"} and args
            else "case." + str(args[0])
            if code == "casesell" and args
            else ACTIONS[code].page,
            "independent": bool(state and state.independent),
            "photo_file_id": panel.photo_file_id,
            "thread_id": panel.thread_id,
            "private_chat": panel.private_chat,
        },
        expires_at=utcnow() + timedelta(seconds=rules["ui"]["input_timeout_seconds"]),
        chat_id=panel.chat_id,
        message_id=panel.message_id,
    )
    if code == "fup" and state:
        eligible = list(
            await session.scalars(
                select(Building.kind).where(
                    Building.country_id == state.id,
                    Building.amount > 0,
                    Building.level < rules["industry"]["max_level"],
                )
            )
        )
        pending.payload = {**pending.payload, "factories": eligible}
    if code in {"feed", "civilfood"}:
        pending.payload = {**pending.payload, "quote": await current_quote(session, rules, panel.telegram_id, code, [])}
    if ACTIONS[code].service == "business" and state:
        from game.business import configuration_hash

        business = await session.get(Business, state.id)
        options = list(rules["business"]["salary_options"])
        if business and business.departments.get("operations"):
            options.append(rules["business"]["salary_extended_hours"])
        pending.payload = {
            **pending.payload,
            "business_revision": business.revision if business else 0,
            "business_configuration": configuration_hash(rules),
            "business_pay_options": [str(h) for h in options],
        }
    if ACTIONS[code].service == "small" and state:
        from game.models import SmallBusiness

        small = await session.get(SmallBusiness, state.id)
        pending.payload = {**pending.payload, "small_level": small.level if small else 0}
    session.add(pending)
    return pending


async def current_quote(session, rules: dict, telegram_id: int, code: str, args: list) -> str:
    base = await _base_quote(session, rules, telegram_id, code, args)
    if base == "Достигнут максимальный уровень.":
        return base
    state = await session.scalar(select(Country).where(Country.telegram_id == telegram_id))
    if state is None:
        return base
    from game.bot.forecasts import action_effect

    effect = await action_effect(session, rules, state, code, args)
    return "\n\n".join(part for part in (base, effect) if part)


async def _base_quote(session, rules: dict, telegram_id: int, code: str, args: list) -> str:
    """Read-only preview; domain services revalidate funds at confirmation."""
    state = await session.scalar(select(Country).where(Country.telegram_id == telegram_id))
    if state is None:
        return ""
    if ACTIONS[code].service == "business":
        from game.bot.business_views import quote

        return await quote(session, rules, telegram_id, code, args)
    if ACTIONS[code].service == "small":
        from game.bot.small_business_views import quote

        return await quote(session, rules, telegram_id, code)
    from game.bot.upgrades import upgrade_ceiling

    if await upgrade_ceiling(session, rules, telegram_id, code, args):
        return "Достигнут максимальный уровень."
    if ACTIONS[code].service in {"extra", "casino"}:
        from game.bot.extra_quotes import quote

        return await quote(session, rules, telegram_id, code, args)
    if code == "launch" and args:
        from game.progression import military_status

        cfg = rules["space"]
        mode = cfg["modes"][args[0]]
        protection = await military_status(session, rules, state)
        risk = min(
            1,
            max(
                0,
                cfg["explosion_chance"]
                + mode["risk_addition"]
                - rules["military_economy"]["rocket_risk_reduction"] * protection["readiness"],
            ),
        )
        text = f"{escape(mode['name'])}: риск {number(risk * 100)}%, ресурсы ×{number(mode['reward_multiplier'])}. Срок {number(cfg['duration_hours'])} ч., отдых {number(cfg['cooldown_hours'])} ч."
        if mode["rare_loot"]:
            text += "\nРедкий груз: " + "; ".join(
                f"{label(key, rules)} × {number(value['amount'])}, шанс {number(value['chance'] * 100)}% при успешном возвращении"
                for key, value in mode["rare_loot"].items()
            )
        return text
    cost, money = {}, None
    if code == "build" and len(args) == 2:
        from game.progression import building_cost

        b = await session.get(Building, (state.id, args[0]))
        spec = building_cost(rules, args[0], args[1])
        return (
            format_cost(spec, rules)
            + f"\nТерритория: {number(rules['buildings'][args[0]]['land'] * args[1])}. Уровень зданий: {b.level if b else 1}."
        )
    if code in {"sup", "hup"}:
        cfg = rules["intelligence"]
        prefix = "spy" if code == "sup" else "hack"
        factor = state.spy_level if code == "sup" else state.hacker_level + 1
        money = cfg[prefix + "_research_money"] * factor
        cost = {key: amount * factor for key, amount in cfg[prefix + "_research_cost"].items()}
    elif code in {"eup", "efix"}:
        cfg = rules["energy"]
        if code == "eup":
            factor = state.energy_level
        else:
            plants = (
                await session.execute(select(Building.kind, Building.amount).where(Building.country_id == state.id))
            ).all()
            factor = sum(cfg["maintenance_station_weights"].get(kind, 0) * count for kind, count in plants)
        prefix = "upgrade" if code == "eup" else "maintenance"
        money = cfg[prefix + "_money"] * factor
        cost = {key: amount * factor for key, amount in cfg[prefix + "_cost"].items()}
    elif code == "expand" and args:
        from game.core import positive_quantity

        positive_quantity(args[0], rules)
        cfg = rules["expansion"]
        from game.progression import expansion_factor

        factor = expansion_factor(rules, state.land, args[0])
        money = cfg["money"] * factor
        cost = {key: cfg[key] * factor for key in ("wood", "stone")}
    elif code == "buy" and args:
        order = await session.get(MarketOrder, args[0])
        if order:
            if order.amount <= 0 or not order.country_id:
                raise GameError("Лот закрыт.")
            return f"Лот №{order.id}: {label(order.resource, rules)} × {number(order.amount)}. Цена {number(order.price)} за ед. Итого: ¤{number(order.price * order.amount)}."
    elif code == "send" and len(args) == 2:
        from math import ceil
        from decimal import Decimal

        money = args[1] + ceil(Decimal(args[1]) * Decimal(str(rules["market"]["transfer_fee_share"])))
    elif code == "acreate":
        money = rules["alliance"]["creation_money"]
    if code in {"feed", "civilfood"}:
        import math

        people = state.soldiers + state.spies if code == "feed" else state.population
        rate = rules["economy"]["food_per_percent_army" if code == "feed" else "food_per_percent_civilian"]
        return (
            f"Для +1% сытости нужно {number(max(1, math.ceil(people * rate)))} ед. еды. Излишек сохраняется в резерве."
        )
    if code == "eup":
        return (
            "Цена: "
            + format_cost({"money": money, "cost": cost}, rules)
            + f"\nУровень {state.energy_level} → {state.energy_level + 1}; выработка +{number(rules['energy']['level_bonus'] * 100)}% базовой мощности."
        )
    if money is None:
        return ""
    return "Итого: " + format_cost({"money": money, "cost": cost}, rules)


async def _finish_or_prompt(session, rules: dict, panel: MenuContext, pending: PendingInput, *, confirm: bool = False):
    action = ACTIONS[pending.action]
    args = pending.payload["args"]
    from game.bot.upgrades import upgrade_ceiling

    if await upgrade_ceiling(session, rules, panel.telegram_id, pending.action, args):
        await _delete_prompt(session, panel.telegram_id)
        panel.page = action.page
        return (
            *await render_page(session, rules, panel.telegram_id, action.page, private_chat=panel.private_chat),
            "Достигнут максимальный уровень.",
        )
    if len(args) < len(action.fields) or (action.confirm and not confirm):
        if len(args) == len(action.fields) or action.service == "business":
            quote = await current_quote(session, rules, panel.telegram_id, pending.action, args)
            pending.payload = {**pending.payload, "args": args, "quote": quote}
        return (*form_view(pending, rules), "")
    success = False
    try:
        notice = await execute_action(
            session,
            rules,
            panel.telegram_id,
            pending.action,
            args,
            business_revision=pending.payload.get("business_revision"),
            business_configuration=pending.payload.get("business_configuration"),
            small_level=pending.payload.get("small_level"),
        )
        success = True
    except GameError as exc:
        notice = str(exc)
    await _delete_prompt(session, panel.telegram_id)
    panel.page = pending.payload.get("return_page", action.page)
    if success and pending.action in {"caseopen", "propopen"}:
        receipt = await session.scalar(
            select(CaseOpening)
            .join(Country, Country.id == CaseOpening.country_id)
            .where(Country.telegram_id == panel.telegram_id)
            .order_by(CaseOpening.id.desc())
            .limit(1)
        )
        if receipt:
            panel.page = f"case.{receipt.id}"
            notice = ""
    if success and pending.action == "casesell":
        notice = ""
    text, rows = await render_page(session, rules, panel.telegram_id, panel.page, private_chat=panel.private_chat)
    return text, rows, notice


async def acknowledge_menu(query):
    try:
        await query.answer()
    except TelegramBadRequest:
        # A delayed/duplicated update can outlive Telegram's callback TTL.
        log.debug("Menu callback acknowledgement expired")


class UserSerialMiddleware(BaseMiddleware):
    def __init__(self):
        self.locks = WeakValueDictionary()

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("c:"):
            try:
                payload = Callback.unpack(event.data)
            except (ValueError, TypeError):
                pass
            else:
                if valid_owner(payload, user.id) and isinstance(event.message, Message):
                    await acknowledge_menu(event)
                    data["menu_acknowledged"] = True
        lock = self.locks.setdefault(user.id, asyncio.Lock())
        async with lock:
            return await handler(event, data)


def context_data(c):
    return c.telegram_id, c.chat_id, c.message_id, c.nonce


def make_router(db, rules):
    router = Router(name="country-menu")
    photo_cache = PhotoCache(db, rules)
    serial = UserSerialMiddleware()
    router.message.outer_middleware(serial)
    router.callback_query.outer_middleware(serial)

    @router.message(Command("calculate", "расчитать", "рассчитать"))
    @router.message(F.text.strip().casefold().startswith("расчитать "))
    @router.message(F.text.strip().casefold().startswith("рассчитать "))
    @router.message(F.text.strip().casefold().in_({"расчитать", "рассчитать"}))
    async def show_calculation(message: Message):
        from game.calculator import calculate

        request = (message.text or "").split(maxsplit=1)
        try:
            text = calculate(request[1] if len(request) > 1 else "", rules)
        except GameError as exc:
            text = str(exc)
        await message.answer(escape(text), reply_markup=None)

    @router.message(Command("daily", "ежедневный_бонус"))
    @router.message(F.text.strip().casefold().in_({"ежедневный бонус", "/ежедневный бонус"}))
    async def claim_daily(message: Message):
        if not message.from_user:
            return
        try:
            async with db.sessions() as session, session.begin():
                async with session.begin_nested():
                    text = await ExtraService(session, rules).daily(message.from_user.id)
        except GameError as exc:
            text = str(exc)
        await message.answer(escape(text), reply_markup=None)

    @router.message(Command("warehouse", "склад"))
    @router.message(F.text.strip().casefold().in_({"склад", "/склад"}))
    async def show_warehouse(message: Message):
        if not message.from_user:
            return
        markup = None
        try:
            async with db.sessions() as session:
                text, rows = await warehouse_summary(session, rules, message.from_user.id)
            markup = keyboard(message.from_user.id, 0, rows)
        except GameError as exc:
            text = escape(str(exc))
        await message.answer(text, reply_markup=markup)

    @router.message(Command("birthrate", "рождаемость"))
    @router.message(F.text.strip().casefold().in_({"рождаемость", "/рождаемость"}))
    async def show_birthrate(message: Message):
        if not message.from_user:
            return
        import math

        try:
            async with db.sessions() as session:
                state = await country(session, message.from_user.id, lock=False)
                buildings = dict(
                    (
                        await session.execute(
                            select(Building.kind, Building.amount).where(Building.country_id == state.id)
                        )
                    ).all()
                )
            houses = buildings.get("house", 0)
            factories = sum(amount for kind, amount in buildings.items() if rules["buildings"][kind].get("resource"))
            cfg = rules["economy"]
            base = math.floor(
                cfg["births_base"] + houses * cfg["births_per_house"] + factories * cfg["births_per_factory"]
            )
            text = (
                f"<b>👶 Рождаемость</b>\n\nБазовый прирост: <b>+{number(base)} граждан за цикл</b>.\n"
                f"Цикл: {number(rules['jobs']['production_seconds'] / 60)} мин.\n\n"
                f"Максимум {number(cfg['births_max'])} граждан за цикл. Рост доступен при сытости от "
                f"{number(cfg['births_hunger_min'])}%."
            )
        except GameError as exc:
            text = escape(str(exc))
        await message.answer(text, reply_markup=None)

    @router.message(CommandStart())
    @router.message(Command("panel", "menu", "create", "cancel", "launch", "land", "rank", "unlist"))
    @router.message(F.text.strip().casefold().in_({"рейтинг", "/рейтинг"}))
    async def open_panel(message: Message, bot: Bot):
        if not message.from_user:
            return
        owner = message.from_user.id
        placeholder = await message.answer("🌍 Меню страны")
        ctx = MenuContext(
            owner,
            message.chat.id,
            placeholder.message_id,
            thread_id=message.message_thread_id,
            private_chat=message.chat.type == "private",
        )
        command = (message.text or "").split(maxsplit=1)
        name = command[0].split("@")[0].lstrip("/").casefold()
        notice = ""
        async with db.sessions() as session, session.begin():
            if name == "cancel":
                await _delete_prompt(session, owner)
            if name in {"rank", "рейтинг"}:
                text, rows = await render_page(session, rules, owner, "rank", private_chat=ctx.private_chat)
            elif name == "create":
                if len(command) > 1:
                    try:
                        notice = await execute_action(session, rules, owner, "create", [command[1]])
                    except GameError as exc:
                        notice = str(exc)
                    text, rows = await render_page(session, rules, owner, "home", private_chat=ctx.private_chat)
                else:
                    pending = await _new_prompt(session, rules, ctx, "create", [])
                    text, rows = form_view(pending, rules)
            elif name in {"launch", "land"}:
                pending = await _new_prompt(session, rules, ctx, "launch" if name == "launch" else "claim", [])
                text, rows, notice = await _finish_or_prompt(session, rules, ctx, pending)
            elif name == "unlist":
                try:
                    notice = await execute_action(
                        session,
                        rules,
                        owner,
                        "cancel",
                        [parse_input(command[1] if len(command) > 1 else "", "int", rules)],
                    )
                except GameError as exc:
                    notice = str(exc)
                text, rows = await render_page(session, rules, owner, "market", private_chat=ctx.private_chat)
            else:
                text, rows = await render_page(session, rules, owner, "home", private_chat=ctx.private_chat)
        await _publish(
            bot, db, rules, context_data(ctx), text, rows, notice, photo_cache=photo_cache, thread_id=ctx.thread_id
        )

    @router.callback_query(F.data.startswith("i:"))
    async def invitation_callback(query: CallbackQuery, bot: Bot):
        try:
            _, owner, invitation, choice = query.data.split(":")
            if int(owner) != query.from_user.id:
                await query.answer("Это не ваше приглашение.", show_alert=True)
                return
            if choice not in {"yes", "no"}:
                raise ValueError
            async with db.sessions() as session, session.begin():
                notice = await AllianceService(session, rules).respond(
                    query.from_user.id, int(invitation), choice == "yes"
                )
        except (ValueError, GameError) as exc:
            await query.answer(str(exc) or "Недействительное приглашение.", show_alert=True)
            return
        await query.answer(notice, show_alert=True)
        if isinstance(query.message, Message):
            try:
                await bot.edit_message_reply_markup(
                    chat_id=query.message.chat.id, message_id=query.message.message_id, reply_markup=None
                )
            except TelegramBadRequest:
                pass

    @router.callback_query(F.data.startswith("c:"))
    async def handle_callback(query: CallbackQuery, bot: Bot, menu_acknowledged: bool = False):
        try:
            payload = Callback.unpack(query.data or "")
        except (ValueError, TypeError):
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
        if not valid_owner(payload, query.from_user.id):
            await query.answer("Это не ваша кнопка.", show_alert=True)
            return
        if not isinstance(query.message, Message):
            await query.answer("Откройте /menu.", show_alert=True)
            return
        if not menu_acknowledged:
            await acknowledge_menu(query)
        ctx = MenuContext(
            payload.owner,
            query.message.chat.id,
            query.message.message_id,
            payload.nonce,
            photo_file_id=query.message.photo[-1].file_id if query.message.photo else None,
            thread_id=query.message.message_thread_id,
            private_chat=query.message.chat.type == "private",
        )
        notice = ""
        image_preview = None
        async with db.sessions() as session, session.begin():
            try:
                if payload.operation == "w":
                    text, rows = await warehouse_summary(session, rules, ctx.telegram_id)
                elif payload.operation == "p":
                    pending = await session.get(PendingInput, ctx.telegram_id)
                    if pending and pending.chat_id == ctx.chat_id and pending.message_id == ctx.message_id:
                        await _delete_prompt(session, ctx.telegram_id)
                    ctx.page = payload.argument
                    text, rows = await render_page(
                        session, rules, ctx.telegram_id, payload.argument, private_chat=ctx.private_chat
                    )
                elif payload.operation in {"b", "g"}:
                    from game.bot.battle_views import CODE_ACTIONS

                    if not ctx.private_chat:
                        raise GameError(
                            "Боевые приказы доступны только в личной переписке с ботом. Откройте /menu в личных сообщениях."
                        )
                    pending = await session.get(PendingInput, ctx.telegram_id)
                    if pending and pending.chat_id == ctx.chat_id and pending.message_id == ctx.message_id:
                        await _delete_prompt(session, ctx.telegram_id)
                    parts = payload.argument.split(".")
                    if (
                        len(parts) != 3
                        or not all(value.isascii() and value.isdecimal() for value in parts[:2])
                        or not 0 < int(parts[0]) <= 2**31 - 1
                        or not 0 <= int(parts[1]) <= rules["combat"]["max_rounds"]
                        or parts[2] not in CODE_ACTIONS
                    ):
                        raise GameError("Некорректная боевая кнопка.")
                    war_id, phase, code = int(parts[0]), int(parts[1]), CODE_ACTIONS[parts[2]]
                    ctx.page = "army" if payload.operation == "b" else "alliance.battle"
                    try:
                        async with session.begin_nested():
                            if payload.operation == "b":
                                service = CountryWarService(session, rules)
                                if code == "withdraw":
                                    notice = await service.withdraw(ctx.telegram_id, war_id)
                                else:
                                    notice = (
                                        await service.respond(ctx.telegram_id, war_id, code == "accept")
                                        if code in {"accept", "decline"}
                                        else await service.command(ctx.telegram_id, war_id, phase, code)
                                    )
                            else:
                                notice = await AllianceService(session, rules).battle_command(
                                    ctx.telegram_id, war_id, phase, code
                                )
                            await session.flush()
                    except GameError as exc:
                        notice = str(exc)
                    text, rows = await render_page(
                        session, rules, ctx.telegram_id, ctx.page, private_chat=ctx.private_chat
                    )
                elif payload.operation == "s":
                    from game.stages import advance_stage

                    values = payload.argument.split(".")
                    if len(values) != 2 or not all(value.isdecimal() for value in values):
                        raise GameError("Некорректная кнопка стадии.")
                    ctx.page = "stages"
                    try:
                        async with session.begin_nested():
                            notice = await advance_stage(
                                session, rules, ctx.telegram_id, int(values[0]), int(values[1])
                            )
                            await session.flush()
                    except GameError as exc:
                        notice = str(exc)
                    text, rows = await render_page(
                        session, rules, ctx.telegram_id, ctx.page, private_chat=ctx.private_chat
                    )
                elif payload.operation == "u":
                    kind, separator, level = payload.argument.rpartition(".")
                    if not separator or not level.isdecimal():
                        raise GameError("Некорректная кнопка улучшения.")
                    ctx.page = "other.upgrades"
                    try:
                        async with session.begin_nested():
                            notice = await ExtraService(session, rules).upgrade_factory(
                                ctx.telegram_id, kind, int(level)
                            )
                            await session.flush()
                    except GameError as exc:
                        notice = str(exc)
                    text, rows = await render_page(
                        session, rules, ctx.telegram_id, ctx.page, private_chat=ctx.private_chat
                    )
                elif payload.operation == "a":
                    code, _, preset = payload.argument.partition("~")
                    if code not in ACTIONS:
                        raise GameError("Действие недоступно.")
                    args = []
                    if preset:
                        if not ACTIONS[code].fields:
                            raise GameError("Это действие не принимает параметров.")
                        field = ACTIONS[code].fields[0]
                        if field.kind in {"int", "id"}:
                            args = [parse_input(preset, field.kind, rules)]
                        elif preset in catalog(field.kind, rules):
                            args = [preset]
                        else:
                            raise GameError("Неизвестный вариант.")
                    pending = await _new_prompt(session, rules, ctx, code, args)
                    text, rows, notice = await _finish_or_prompt(session, rules, ctx, pending)
                elif payload.operation in {"v", "yes"}:
                    pending = await _pending(session, ctx)
                    if not pending:
                        raise GameError("Действие уже выполнено, отменено или истекло.")
                    args = list(pending.payload["args"])
                    spec = ACTIONS[pending.action]
                    if payload.operation == "v":
                        if len(args) >= len(spec.fields):
                            raise GameError("Выбор уже завершён.")
                        kind = spec.fields[len(args)].kind
                        if kind not in {
                            "resource",
                            "asset",
                            "building",
                            "unit",
                            "item",
                            "property",
                            "case",
                            "open_case",
                            "game",
                            "plan",
                            "factory",
                            "expedition",
                            "business_department",
                            "business_equipment",
                            "business_delivery",
                            "business_pay",
                        } or payload.argument not in catalog(kind, rules):
                            raise GameError("Неизвестный вариант.")
                        args.append(payload.argument)
                        pending.payload = {**pending.payload, "args": args}
                    elif len(args) != len(spec.fields):
                        raise GameError("Сначала заполните значения.")
                    text, rows, notice = await _finish_or_prompt(
                        session, rules, ctx, pending, confirm=payload.operation == "yes"
                    )
                else:
                    raise GameError("Неизвестная кнопка.")
            except GameError as exc:
                notice = str(exc)
                text, rows = await render_page(session, rules, ctx.telegram_id, "home", private_chat=ctx.private_chat)
            from game.bot.assets import preview

            image_preview = await preview(session, rules, ctx.telegram_id, ctx.page)
            keep_photo = await _pending(session, ctx) is not None
        await _publish(
            bot,
            db,
            rules,
            context_data(ctx),
            text,
            rows,
            notice,
            photo_cache=photo_cache,
            image_path=image_preview[0] if image_preview else None,
            current_photo_id=ctx.photo_file_id,
            keep_photo=keep_photo,
            thread_id=ctx.thread_id,
        )

    @router.message(F.text)
    async def handle_text(message: Message, bot: Bot):
        if not message.from_user or (message.text or "").startswith("/"):
            return
        async with db.sessions() as session, session.begin():
            pending = await session.get(PendingInput, message.from_user.id, with_for_update=True)
            if not pending or pending.chat_id != message.chat.id:
                return
            if (
                pending.payload.get("thread_id") is not None
                and pending.payload["thread_id"] != message.message_thread_id
            ):
                return
            if aware(pending.expires_at) <= utcnow():
                await session.delete(pending)
                return
            spec = ACTIONS.get(pending.action)
            if not spec:
                await session.delete(pending)
                return
            args = list(pending.payload["args"])
            if len(args) >= len(spec.fields):
                return
            ctx = MenuContext(
                message.from_user.id,
                pending.chat_id,
                pending.message_id,
                pending.payload["nonce"],
                photo_file_id=pending.payload.get("photo_file_id"),
                thread_id=pending.payload.get("thread_id"),
                private_chat=pending.payload.get("private_chat", message.chat.type == "private"),
            )
            try:
                field = spec.fields[len(args)]
                if field.kind not in {"int", "id", "name", "transfer", "trade", "funds"}:
                    raise GameError("Выберите вариант кнопкой.")
                args.append(parse_input(message.text, field.kind, rules))
                pending.payload = {**pending.payload, "args": args}
                text, rows, notice = await _finish_or_prompt(session, rules, ctx, pending)
            except GameError as exc:
                text, rows = form_view(pending, rules)
                notice = str(exc)
            from game.bot.assets import preview

            image_preview = await preview(session, rules, ctx.telegram_id, ctx.page)
            keep_photo = await _pending(session, ctx) is not None
        await _publish(
            bot,
            db,
            rules,
            context_data(ctx),
            text,
            rows,
            notice,
            photo_cache=photo_cache,
            image_path=image_preview[0] if image_preview else None,
            current_photo_id=ctx.photo_file_id,
            keep_photo=keep_photo,
            thread_id=ctx.thread_id,
        )
        try:
            await message.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            pass

    return router
