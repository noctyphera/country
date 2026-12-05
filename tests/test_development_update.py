"""Manual progression, frozen expeditions, real case profits, and projections."""

import asyncio
from copy import deepcopy
from datetime import timedelta
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import select, text
from alembic.migration import MigrationContext
from alembic.operations import Operations

from game.config import RULES
from game.config import validate_rules
from game.core import GameError, inventory
from game.effects import economy_state, production, energy
from game.models import Building, Country, Inventory, CaseOpening, Collection, Expedition, utcnow
from game.stages import advance_stage, stage_status
from game.services.extras import ExtraService, collection_add, extra_state
from game.services.space import SpaceService
from game.bot.router import current_quote, make_router
from game.bot.views import render_page
from game.bot.publishing import text_units, message_numbers
from game.bot.presentation import Callback, keyboard
from game.ticks import production_tick, income_tick
from test_gameplay import create, rich
from test_ui import FakeBot, callback, get_handler
from html_helpers import ValidHTML


class Fixed:
    def __init__(self, chance=0.9):
        self.chance = chance

    def random(self):
        return self.chance

    def randint(self, low, high):
        return low

    def choices(self, items, weights, k):
        return [items[1]] * k

    def randrange(self, n):
        return 0


async def strong(session, state):
    state.money = 10**12
    state.population = 10**7
    state.soldiers = 10**9
    state.independent = True
    (await session.get(Building, (state.id, "lumber"))).amount = 10**7


async def test_stage_view_never_changes_stage_and_manual_jump_checks_every_step(game_session):
    c = await create(game_session)
    await strong(game_session, c)
    assert c.stage == 0
    status = await stage_status(game_session, RULES, c)
    assert status["eligible"] == len(RULES["stages"]["levels"]) - 1
    view, rows = await render_page(game_session, RULES, 101, "stages")
    assert c.stage == 0 and "нескольких стадий" in view
    before = c.money
    await advance_stage(game_session, RULES, 101, 0, status["eligible"])
    assert c.stage == status["eligible"] and c.money == before
    c.population = 0
    c.money = 0
    assert (await stage_status(game_session, RULES, c))["current"] == status["eligible"]
    home, _ = await render_page(game_session, RULES, 101, "home")
    assert RULES["stages"]["levels"][-1]["name"] in home
    with pytest.raises(GameError, match="уже изменилась"):
        await advance_stage(game_session, RULES, 101, 0, status["eligible"])


async def test_stage_cannot_skip_independence_or_accept_missing_metrics(game_session):
    c = await create(game_session)
    await strong(game_session, c)
    c.independent = False
    status = await stage_status(game_session, RULES, c)
    assert status["eligible"] == 1
    with pytest.raises(GameError):
        await advance_stage(game_session, RULES, 101, 0, 5)
    assert c.stage == 0
    c.population = 0
    assert (await stage_status(game_session, RULES, c))["eligible"] == 0
    with pytest.raises(GameError):
        await advance_stage(game_session, RULES, 101, 0, 1)


@pytest.mark.parametrize("mode", ["standard", "dangerous"])
async def test_expedition_selection_persists_frozen_loot_and_cooldown(game_session, mode):
    rules = deepcopy(RULES)
    c = await create(game_session)
    c.independent = True
    (await game_session.get(Inventory, (c.id, "rocket"))).amount = 1
    rules["space"]["modes"][mode]["rare_loot"] = {"quantum_core": {"chance": 1, "amount": 1}}
    service = SpaceService(game_session, rules, Fixed())
    await service.launch(101, mode)
    e = await game_session.get(Expedition, c.id)
    assert e.details["mode"] == mode
    assert e.details["risk"] == pytest.approx(
        rules["space"]["explosion_chance"] + rules["space"]["modes"][mode]["risk_addition"]
    )
    frozen = dict(e.details["loot"])
    assert (
        frozen["stellarite"]
        == RULES["space"]["rewards"]["stellarite"][0] * RULES["space"]["modes"][mode]["reward_multiplier"]
    )
    assert frozen["quantum_core"] == 1
    with pytest.raises(GameError):
        await service.launch(101, mode)
    with pytest.raises(GameError):
        await service.claim(101)
    rules["space"]["rewards"]["stellarite"] = [999, 999]
    rules["space"]["cooldown_hours"] = 999
    e.returns_at = utcnow() - timedelta(seconds=1)
    before = await inventory(game_session, c.id)
    await service.claim(101)
    after = await inventory(game_session, c.id)
    for key, amount in frozen.items():
        assert after[key] - before[key] == amount
    assert 11.9 < (c.space_ready_at - utcnow()).total_seconds() / 3600 < 12.1
    with pytest.raises(GameError):
        await service.claim(101)


async def test_dangerous_route_can_destroy_rocket_when_standard_would_survive(game_session):
    for tg, name, mode in [(101, "Arcadia", "standard"), (102, "Borealis", "dangerous")]:
        c = await create(game_session, tg, name)
        c.independent = True
        (await game_session.get(Inventory, (c.id, "rocket"))).amount = 1
        await SpaceService(game_session, RULES, Fixed(0.25)).launch(tg, mode)
        e = await game_session.get(Expedition, c.id)
        assert e.destroyed == (mode == "dangerous")
        if e.destroyed:
            assert e.details["loot"] == {}


async def test_old_expedition_without_snapshot_still_returns(game_session):
    c = await create(game_session)
    game_session.add(
        Expedition(
            country_id=c.id,
            launched_at=utcnow() - timedelta(days=2),
            returns_at=utcnow() - timedelta(days=1),
            destroyed=False,
            details={},
        )
    )
    await SpaceService(game_session, RULES, Fixed()).claim(101)
    assert (await game_session.get(Inventory, (c.id, "rocket"))).amount == 1


async def test_receipt_uses_actual_purchase_cost_and_can_only_be_sold_once(game_session):
    rules = deepcopy(RULES)
    c = await create(game_session)
    await rich(game_session, c)
    service = ExtraService(game_session, rules, Fixed())
    initial = c.money
    await service.buy_case(101, "supply", 2)
    rules["cases"]["supply"]["price"] = 9999
    await service.open_case(101, "supply", 2)
    receipt = await game_session.scalar(select(CaseOpening))
    assert int(receipt.case_cost) == 2 * RULES["cases"]["supply"]["price"] and not receipt.cost_estimated
    before = c.money
    await service.sell_case_resources(101, receipt.id)
    assert receipt.sale_income == c.money - before
    assert c.money - initial == receipt.sale_income - int(receipt.case_cost)
    assert receipt.sold_at.utcoffset() == timedelta(hours=3)
    with pytest.raises(GameError, match="уже проданы"):
        await service.sell_case_resources(101, receipt.id)
    assert c.money == before + receipt.sale_income
    view, rows = await render_page(game_session, rules, 101, f"case.{receipt.id}")
    assert "Итог продажи" in view
    assert not any("casesell" in b[2] for row in rows for b in row)


async def test_free_and_paid_cases_share_exact_remaining_cost(game_session):
    c = await create(game_session)
    service = ExtraService(game_session, RULES, Fixed())
    await service.buy_case(101, "supply", 2)
    await collection_add(game_session, c.id, "case", "supply", 1)
    costs = []
    for _ in range(3):
        await service.open_case(101, "supply", 1)
        receipt = await game_session.scalar(select(CaseOpening).order_by(CaseOpening.id.desc()))
        costs.append(int(receipt.case_cost))
    assert costs == [666, 667, 667] and sum(costs) == 2000
    row = await game_session.get(Collection, (c.id, "case", "supply"))
    assert row.amount == row.cost_total == 0
    await collection_add(game_session, c.id, "case", "supply", 1)
    await service.open_case(101, "supply", 1)
    assert int((await game_session.scalar(select(CaseOpening).order_by(CaseOpening.id.desc()))).case_cost) == 0


async def test_unknown_historical_case_cost_is_clearly_marked(game_session):
    c = await create(game_session)
    await collection_add(game_session, c.id, "case", "supply", 1)
    row = await game_session.get(Collection, (c.id, "case", "supply"))
    row.cost_estimated = True
    await ExtraService(game_session, RULES, Fixed()).open_case(101, "supply", 1)
    receipt = await game_session.scalar(select(CaseOpening))
    assert receipt.cost_estimated and int(receipt.case_cost) == RULES["cases"]["supply"]["price"]
    view, _ = await render_page(game_session, RULES, 101, f"case.{receipt.id}")
    assert "неизвестна" in view and "каталог" in view


async def test_receipt_sale_enforces_owner_and_rolls_back_partial_inventory(game_session):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    service = ExtraService(game_session, RULES, Fixed())
    await service.buy_case(101, "supply", 1)
    await service.open_case(101, "supply", 1)
    receipt = await game_session.scalar(select(CaseOpening))
    with pytest.raises(GameError):
        await service.sell_case_resources(102, receipt.id)
    key = list(receipt.resources)[-1]
    (await game_session.get(Inventory, (a.id, key))).amount = 0
    before = await inventory(game_session, a.id)
    balance = a.money
    with pytest.raises(GameError):
        async with game_session.begin_nested():
            await service.sell_case_resources(101, receipt.id)
    await game_session.refresh(a)
    await game_session.refresh(receipt)
    assert a.money == balance and await inventory(game_session, a.id) == before and receipt.sold_at is None
    assert b.money == RULES["initial"]["money"]


async def test_case_buttons_open_report_then_sell_and_reject_other_user(ui_db):
    async with ui_db.sessions() as s, s.begin():
        service = ExtraService(s, RULES, Fixed())
        await service.buy_case(1001, "supply", 1)
    bot = FakeBot()
    router = make_router(ui_db, RULES)
    handler = get_handler(router, "handle_callback")
    await handler(callback(bot, Callback(1001, 0, "a", "caseopen~supply").pack()), bot)
    await get_handler(router, "handle_text")(__import__("test_ui").message(bot, text="1"), bot)
    confirm = next(
        b
        for row in bot.edits[-1]["reply_markup"].inline_keyboard
        for b in row
        if Callback.unpack(b.callback_data).operation == "yes"
    )
    await handler(callback(bot, confirm.callback_data), bot)
    text = bot.edits[-1]["text"]
    assert "Открытие №" in text and "Прогноз итога" in text
    button = next(
        b for row in bot.edits[-1]["reply_markup"].inline_keyboard for b in row if "Продать выпавшие" in b.text
    )
    await handler(callback(bot, button.callback_data, 1002), bot)
    assert "не ваша" in bot.answers[-1].text
    await handler(callback(bot, button.callback_data), bot)
    assert "Ресурсы проданы" in bot.edits[-1]["text"] and "Итог продажи" in bot.edits[-1]["text"]
    await handler(callback(bot, button.callback_data), bot)
    assert "уже проданы" in bot.edits[-1]["text"]


async def test_stage_callback_is_versioned_and_owner_protected(ui_db):
    async with ui_db.sessions() as s, s.begin():
        await strong(s, await s.get(Country, 1))
    bot = FakeBot()
    handler = get_handler(make_router(ui_db, RULES), "handle_callback")
    packed = Callback(1001, 0, "s", "0.5").pack()
    await handler(callback(bot, packed, 1002), bot)
    assert "не ваша" in bot.answers[-1].text
    await handler(callback(bot, packed), bot)
    assert "Сверхдержава" in bot.edits[-1]["text"]
    await handler(callback(bot, packed), bot)
    assert "уже изменилась" in bot.edits[-1]["text"]


async def test_upgrade_and_gpu_previews_explain_real_results(game_session):
    c = await create(game_session)
    await rich(game_session, c)
    for code, args, expected in [
        ("build", ["lumber", 10], "Выпуск:"),
        ("build", ["house", 10], "Жильё:"),
        ("fup", ["lumber"], "Выпуск:"),
        ("cards", [2], "Потребность всей фермы"),
        ("mup", [], "Вместимость:"),
        ("eup", [], "Выработка:"),
        ("hup", [], "Шанс кибероперации"),
        ("sup", [], "защиты цели"),
    ]:
        quote = await current_quote(game_session, RULES, 101, code, args)
        assert expected in quote, (code, quote)
    quote = await current_quote(game_session, RULES, 101, "cards", [2])
    assert "Активные карты: 0 → 0" in quote
    (await game_session.get(Building, (c.id, "solar"))).amount = 1
    quote = await current_quote(game_session, RULES, 101, "cards", [2])
    assert "Активные карты: 0 → 2" in quote and "0 → 0,6" in quote


async def test_every_new_view_fits_and_preserves_valid_html(game_session):
    c = await create(game_session)
    await rich(game_session, c)
    for b in await game_session.scalars(select(Building).where(Building.country_id == c.id)):
        b.amount = 1
    for page in ["home", "stages", "stages.all", "space", "case.history", "other.upgrades"]:
        text_, rows = await render_page(game_session, RULES, 101, page)
        assert text_units(message_numbers(text_)) <= RULES["ui"]["message_limit"], page
        ValidHTML().feed(text_)
        keyboard(2**63 - 1, 2**32 - 1, rows)


async def test_forecasts_match_actual_postgres_ticks_after_factory_upgrade(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.soldiers = 600
        c.army_hunger = 100
        (await s.get(Building, (1, "lumber"))).level = 5
        projection = production(await economy_state(s, RULES, c), RULES)
        before = await inventory(s, 1)
        await production_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        after = await inventory(s, 1)
        for key in ("wood", "stone", "iron", "food"):
            assert after[key] - before[key] == projection["resources"][key]


async def test_forecasts_match_actual_energy_mining_and_money(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.independent = True
        c.energy_level = 3
        c.energy_condition = 73
        (await s.get(Building, (1, "solar"))).amount = 5
        (await s.get(Building, (1, "nuclear"))).amount = 3
        (await s.get(Inventory, (1, "uranium"))).amount = 5
        e = await extra_state(s, 1)
        e.mining_cards = 75
        e.mining_level = 4
        projected = energy(await economy_state(s, RULES, c), RULES)
        before = c.money
        tax = c.population * RULES["economy"]["tax_per_person"]
        await income_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        c = await s.get(Country, 1)
        e = await extra_state(s, 1)
        assert c.money - before - tax == projected["income"]
        assert e.last_mining_energy == projected["consumed"] and e.last_mined == projected["microcoins"]


async def test_concurrent_case_sale_only_credits_once(world):
    async with world.sessions() as s, s.begin():
        service = ExtraService(s, RULES, Fixed())
        await service.buy_case(101, "supply", 1)
        await service.open_case(101, "supply", 1)
        receipt = await s.scalar(select(CaseOpening))
        rid = receipt.id

    async def sell():
        try:
            async with world.sessions() as s, s.begin():
                return await ExtraService(s, RULES).sell_case_resources(101, rid)
        except GameError:
            return "duplicate"

    results = await asyncio.gather(sell(), sell())
    assert results.count("duplicate") == 1
    async with world.sessions() as s:
        receipt = await s.get(CaseOpening, rid)
        c = await s.get(Country, 1)
        assert c.money == RULES["initial"]["money"] - RULES["cases"]["supply"]["price"] + receipt.sale_income


@pytest.mark.parametrize("kind", ["stage", "mode"])
def test_invalid_stage_order_and_expedition_configuration_rejected(kind):
    rules = deepcopy(RULES)
    if kind == "stage":
        rules["stages"]["levels"][2]["requirements"]["population"] = 1
    else:
        rules["space"]["modes"]["dangerous"]["risk_addition"] = 1
    with pytest.raises(ValueError):
        validate_rules(rules)


def migrate9(connection, method):
    path = Path(__file__).resolve().parents[1] / "migrations/versions/0009_stages_expeditions_case_sales.py"
    spec = importlib.util.spec_from_file_location("development_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, method)()


async def test_migration_preserves_existing_assets_and_old_expeditions(world):
    engine = world.sessions.kw["bind"]
    async with engine.begin() as connection:
        await connection.run_sync(lambda c: migrate9(c, "downgrade"))
        await connection.execute(
            text("INSERT INTO collections(country_id,category,kind,amount) VALUES (1,'case','supply',7)")
        )
        await connection.execute(
            text("INSERT INTO expeditions(country_id,launched_at,returns_at,destroyed) VALUES (1,now(),now(),false)")
        )
        await connection.run_sync(lambda c: migrate9(c, "upgrade"))
    async with world.sessions() as s:
        assert (await s.get(Country, 1)).stage == 0
        row = await s.get(Collection, (1, "case", "supply"))
        assert row.amount == 7 and row.cost_estimated and row.cost_total == 0
        assert (await s.get(Expedition, 1)).details == {}
        assert (await s.get(Inventory, (1, "wood"))).amount == RULES["initial"]["resources"]["wood"]


async def test_projection_and_sql_agree_at_fractional_energy_boundary(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.independent = True
        c.energy_level = 2
        c.energy_condition = 100
        (await s.get(Building, (1, "solar"))).amount = 3
        before = c.money
        tax = c.population * RULES["economy"]["tax_per_person"]
        projected = energy(await economy_state(s, RULES, c), RULES)
        assert projected["energy"] == 3105
        await income_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        assert (await s.get(Country, 1)).money - before - tax == 3105 * RULES["energy"]["price_per_kwh"]


async def test_expedition_menu_uses_readable_names_and_shows_chosen_risk(ui_db):
    async with ui_db.sessions() as s, s.begin():
        (await s.get(Country, 1)).independent = True
    bot = FakeBot()
    router = make_router(ui_db, RULES)
    handler = get_handler(router, "handle_callback")
    await handler(callback(bot, Callback(1001, 0, "a", "launch").pack()), bot)
    labels = [b.text for row in bot.edits[-1]["reply_markup"].inline_keyboard for b in row]
    assert "Обычная экспедиция" in labels and "Опасная экспедиция" in labels
