"""Flat technology prices stay linear and do not depend on the country's size."""

from sqlalchemy import select

from game.config import RULES
from game.models import Building, Country, Inventory
from game.progression import factory_upgrade_cost
from game.services.extras import ExtraService
from game.services.country import GameService
from game.bot.views import render_page
from game.bot.router import make_router
from game.bot.presentation import Callback
from game.bot.extra_quotes import quote
from game.calculator import calculate
from game.formatting import money
from test_gameplay import create, rich
from test_ui import FakeBot, callback, get_handler


def test_factory_price_grows_linearly_from_common_base():
    base = RULES["industry"]
    assert [factory_upgrade_cost(RULES, level)["money"] for level in (1, 2, 3)] == [15000, 30000, 45000]
    for level in (1, 3, 9):
        assert factory_upgrade_cost(RULES, level)["cost"] == {
            key: count * level for key, count in base["upgrade_cost"].items()
        }
    for kind in ("lumber", "diamond_mine", "electronics_factory"):
        output = calculate(f"улучшение {kind} 2", RULES)
        assert money(45000) in output
        assert "Единая цена за весь тип" in output


async def test_price_same_for_small_and_large_countries_and_different_factories(game_session):
    small = await create(game_session)
    large = await create(game_session, 102, "Borealis")
    for state in (small, large):
        await rich(game_session, state)
    large.money = 10**9
    large.population = 100000
    large.land = 1000000
    (await game_session.get(Building, (small.id, "lumber"))).amount = 1
    (await game_session.get(Building, (large.id, "diamond_mine"))).amount = 1000
    wallets, stocks = {}, {}
    for state in (small, large):
        wallets[state.id] = state.money
        stocks[state.id] = {
            row.resource: row.amount
            for row in await game_session.scalars(select(Inventory).where(Inventory.country_id == state.id))
        }
    service = ExtraService(game_session, RULES)
    await service.upgrade_factory(101, "lumber")
    await service.upgrade_factory(102, "diamond_mine")
    for state in (small, large):
        assert wallets[state.id] - state.money == RULES["industry"]["upgrade_money"]
        for key, count in RULES["industry"]["upgrade_cost"].items():
            assert stocks[state.id][key] - (await game_session.get(Inventory, (state.id, key))).amount == count
    small_quote = await quote(game_session, RULES, 101, "fup", ["lumber"])
    large_quote = await quote(game_session, RULES, 102, "fup", ["diamond_mine"])
    assert money(30000) in small_quote and money(30000) in large_quote


async def test_construction_order_does_not_change_technology_cost(game_session):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    for state in (a, b):
        await rich(game_session, state)
        state.land = 100000
        (await game_session.get(Building, (state.id, "lumber"))).amount = 1
    game, extra = GameService(game_session, RULES), ExtraService(game_session, RULES)
    await game.build(101, "lumber", 10)
    await extra.upgrade_factory(101, "lumber")
    await extra.upgrade_factory(102, "lumber")
    await game.build(102, "lumber", 10)
    assert a.money == b.money
    for kind in ("wood", "stone", "iron"):
        assert (await game_session.get(Inventory, (a.id, kind))).amount == (
            await game_session.get(Inventory, (b.id, kind))
        ).amount
    for state in (a, b):
        buildings = await game_session.get(Building, (state.id, "lumber"))
        assert buildings.amount == 11 and buildings.level == 2


async def test_factory_text_buttons_and_build_selector_share_global_order(ui_db):
    expected = [
        "lumber",
        "quarry",
        "iron_mine",
        "gold_mine",
        "diamond_mine",
        "farm",
        "well",
        "oil_rig",
        "uranium_mine",
        "electronics_factory",
    ]
    async with ui_db.sessions() as s, s.begin():
        country = await s.get(Country, 1)
        country.independent = True
        for building in await s.scalars(select(Building).where(Building.country_id == 1)):
            if RULES["buildings"][building.kind].get("resource"):
                building.amount = 1
        text, rows = await render_page(s, RULES, 1001, "other.upgrades")
        names = [RULES["buildings"][kind]["name"] for kind in expected]
        assert [text.index(name) for name in names] == sorted(text.index(name) for name in names)
        assert [button[2].rpartition(".")[0] for row in rows for button in row if button[1] == "u"] == expected
        production, _ = await render_page(s, RULES, 1001, "production")
        assert [production.index(name) for name in names] == sorted(production.index(name) for name in names)
    bot = FakeBot()
    await get_handler(make_router(ui_db, RULES), "handle_callback")(
        callback(bot, Callback(1001, 0, "a", "build").pack()), bot
    )
    choices = [
        Callback.unpack(button.callback_data).argument
        for row in bot.edits[-1]["reply_markup"].inline_keyboard
        for button in row
        if Callback.unpack(button.callback_data).operation == "v"
    ]
    assert choices[: len(expected)] == expected
