"""Regression checks for quantity limits, upgrade ceilings and the public manual."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import math
import random

import pytest
from sqlalchemy import select

from game.bot.actions import ACTIONS
from game.bot.presentation import Callback
from game.bot.router import current_quote, make_router, operation_description, parse_input
from game.bot.views import render_page
from game.config import RULES
from game.core import GameError, inventory, positive_quantity
from game.models import Building, Country, Inventory, PendingInput, utcnow
from game.progression import expansion_factor, mining_card_limit
from game.services.country import GameService
from game.services.extras import ExtraService, extra_state
from game.services.intelligence import IntelligenceService
from game.services.market import MarketService
from test_gameplay import create, rich
from test_ui import FakeBot, callback, get_handler
from html_helpers import ValidHTML


@pytest.mark.parametrize("kind", ["int", "trade", "funds"])
def test_input_has_no_arbitrary_quantity_cap(kind):
    rules = deepcopy(RULES)
    rules["ui"]["max_input_integer"] = 1
    rules["limits"]["quantity"] = 1
    assert parse_input("2000000001", kind, rules) == 2_000_000_001
    assert positive_quantity(2_000_000_001, rules) == 2_000_000_001
    with pytest.raises(GameError):
        parse_input(str(2**63), kind, rules)


async def test_big_lot_purchase_and_food_have_no_quantity_cap(game_session):
    seller = await create(game_session)
    buyer = await create(game_session, 102, "Borealis")
    quantity = 2_000_000_001
    buyer.money = 10**15
    stock = await game_session.get(Inventory, (seller.id, "wood"))
    stock.amount = quantity
    market = MarketService(game_session, RULES)
    await market.create_order(101, "wood", quantity)
    from game.models import MarketOrder

    lot = await game_session.scalar(select(MarketOrder))
    await market.buy_order(102, lot.id)
    assert lot.amount == 0
    assert (await game_session.get(Inventory, (buyer.id, "wood"))).amount == RULES["initial"]["resources"][
        "wood"
    ] + quantity
    seller.soldiers = 10
    for army in (False, True):
        (await game_session.get(Inventory, (seller.id, "food"))).amount = quantity
        await GameService(game_session, RULES).allocate_food(101, quantity, army)
        assert getattr(seller, "army_food" if army else "civilian_food") == quantity


async def test_crypto_unlimited_volume_and_ten_minute_cooldown(game_session):
    c = await create(game_session)
    c.money = 10**15
    extra = await extra_state(game_session, c.id)
    extra.crypto_volume = 2**63 - 1  # Legacy counters must not affect new deals.
    service = ExtraService(game_session, RULES)
    before = utcnow()
    quantity = 2_000_001
    await service.crypto_buy(101, quantity)
    assert extra.crypto == quantity * RULES["crypto"]["scale"]
    assert 599 <= (extra.crypto_ready_at - before).total_seconds() <= 602
    with pytest.raises(GameError):
        await service.crypto_sell(101, quantity)
    extra.crypto_ready_at = utcnow() - timedelta(seconds=1)
    await service.crypto_sell(101, quantity)
    assert extra.crypto == 0 and extra.crypto_volume == 2**63 - 1
    view, _ = await render_page(game_session, RULES, 101, "other.crypto")
    assert "Лимит операции" not in view and "дневного оборота" not in view


async def test_mining_capacity_grows_and_card_prompt_shows_unit_price(game_session):
    c = await create(game_session)
    await rich(game_session, c)
    c.money = 10**12
    extra = await extra_state(game_session, c.id)
    extra.mining_cards = mining_card_limit(RULES, 1)
    service = ExtraService(game_session, RULES)
    with pytest.raises(GameError):
        await service.mining_cards(101, 1)
    await service.mining_upgrade(101)
    assert mining_card_limit(RULES, 2) == 2 * mining_card_limit(RULES, 1)
    await service.mining_cards(101, 1)
    assert extra.mining_cards == RULES["mining"]["cards_per_level"] + 1
    prompt = operation_description("cards", [], RULES)
    assert "Цена одной видеокарты" in prompt and "¤20.000" in prompt and "🔌 50" in prompt


@pytest.mark.parametrize(
    "code,page",
    [
        ("mup", "other.mining"),
        ("bankup", "other.bank"),
        ("sup", "intel"),
        ("hup", "intel"),
        ("eup", "energy"),
        ("resup", "other.residence"),
    ],
)
async def test_all_max_upgrade_menus_and_stale_buttons_hide_prices(ui_db, code, page):
    async with ui_db.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.independent = True
        c.spy_level = c.hacker_level = RULES["intelligence"]["max_level"]
        c.energy_level = RULES["energy"]["max_level"]
        e = await extra_state(s, c.id)
        e.mining_cards = 1
        e.mining_level = RULES["mining"]["max_level"]
        e.residence_level = len(RULES["residence"]["levels"])
        bank = await s.get(Building, (c.id, "bank"))
        bank.amount = 1
        bank.level = RULES["banking"]["max_level"]
        text, rows = await render_page(s, RULES, 1001, page)
        assert code not in [b[2] for row in rows for b in row if b[1] == "a"]
        assert await current_quote(s, RULES, 1001, code, []) == "Достигнут максимальный уровень."
        if code == "mup":
            assert "Следующее улучшение" not in text and "после улучшения" not in text
    bot = FakeBot()
    await get_handler(make_router(ui_db, RULES), "handle_callback")(
        callback(bot, Callback(1001, 0, "a", code).pack()), bot
    )
    assert "максимальный уровень" in bot.edits[-1]["text"]
    assert not any(
        Callback.unpack(b.callback_data).operation == "yes"
        for row in bot.edits[-1]["reply_markup"].inline_keyboard
        for b in row
    )
    async with ui_db.sessions() as s:
        assert await s.get(PendingInput, 1001) is None


async def test_factory_ceiling_disappears_from_text_and_both_selectors(ui_db):
    async with ui_db.sessions() as s, s.begin():
        b = await s.get(Building, (1, "lumber"))
        b.level = RULES["industry"]["max_level"]
        text, rows = await render_page(s, RULES, 1001, "other.upgrades")
        assert "Лесопилка" not in text
        assert not any("lumber" in item[2] for row in rows for item in row)
    bot = FakeBot()
    handler = get_handler(make_router(ui_db, RULES), "handle_callback")
    await handler(callback(bot, Callback(1001, 0, "a", "fup").pack()), bot)
    assert not any(
        Callback.unpack(b.callback_data).argument == "lumber"
        for row in bot.edits[-1]["reply_markup"].inline_keyboard
        for b in row
    )


async def test_theft_five_unique_resources_preserves_old_per_resource_amount(game_session):
    attacker = await create(game_session)
    target = await create(game_session, 102, "Borealis")
    target.created_at = utcnow() - timedelta(days=2)
    attacker.spies = 10
    for row in await game_session.scalars(select(Inventory).where(Inventory.country_id == target.id)):
        if RULES["resources"][row.resource].get("tradable"):
            row.amount = 10000
    own_before = await inventory(game_session, attacker.id)
    target_before = await inventory(game_session, target.id)
    result = await IntelligenceService(game_session, RULES, random.Random(1)).spy(101)
    own_after = await inventory(game_session, attacker.id)
    target_after = await inventory(game_session, target.id)
    changed = [k for k in own_before if own_after[k] > own_before[k]]
    assert len(changed) == 5 and "доставила" in result
    for key in changed:
        expected = min(
            math.floor(Decimal(target_before[key]) * Decimal(str(RULES["intelligence"]["spy_theft_share"]))),
            10 * RULES["intelligence"]["spy_capacity_per_agent"],
        )
        assert own_after[key] - own_before[key] == expected
        assert own_after[key] + target_after[key] == own_before[key] + target_before[key]
    assert ACTIONS["spy"].fields == ()


def test_expansion_formula_is_exact_and_constant_work_for_large_requests():
    rng = random.Random(7)
    for _ in range(100):
        r = deepcopy(RULES)
        x = r["expansion"]
        x["scaling_land"] = rng.randrange(1, 1000)
        x["land_per_purchase"] = rng.randrange(1, 100)
        land = rng.randrange(10000)
        count = rng.randrange(1, 1000)
        expected = sum(1 + (land + n * x["land_per_purchase"]) // x["scaling_land"] for n in range(count))
        assert expansion_factor(r, land, count) == expected
    assert expansion_factor(RULES, 100, 10**15) > 10**15


async def test_space_header_without_expedition(game_session):
    c = await create(game_session)
    c.independent = True
    text, _ = await render_page(game_session, RULES, 101, "space")
    assert "🚀 Космос" in text and "Риск" in text and "Запуск доступен" in text


async def test_world_ticks_widen_arithmetic_and_saturate_without_aborting(world):
    from game.ticks import production_tick, income_tick

    maximum = 2**63 - 1
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = maximum - 1
        c.population = maximum - 1
        c.soldiers = maximum - 5
        c.spies = 10
        c.independent = True
        c.hunger = 100
        c.army_hunger = 100
        wood = await s.get(Inventory, (1, "wood"))
        wood.amount = maximum - 1
        mill = await s.get(Building, (1, "lumber"))
        mill.amount = 100_000_000
        solar = await s.get(Building, (1, "solar"))
        solar.amount = 2**31 - 1
        e = await extra_state(s, 1)
        e.crypto = maximum - 1
        e.mining_cards = 1000
        await s.flush()
        await production_tick(s, RULES, utcnow())
        await income_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        c = await s.get(Country, 1)
        wood = await s.get(Inventory, (1, "wood"))
        e = await extra_state(s, 1)
        assert c.money == maximum and wood.amount == maximum and e.crypto == maximum
        assert e.last_mined == 1
        other = await s.get(Country, 2)
        assert other.money > RULES["initial"]["money"]


async def test_transfer_refreshes_preloaded_recipient_after_concurrent_income(world):
    async with world.sessions() as s, s.begin():
        for state in await s.scalars(select(Country)):
            state.created_at = utcnow() - timedelta(days=2)
    async with world.sessions() as s, s.begin():
        target = await s.get(Country, 2)
        before = target.money
        async with world.sessions() as other, other.begin():
            updated = await other.get(Country, 2)
            updated.money += 1234
        await MarketService(s, RULES).transfer(101, 102, 100)
        assert target.money == before + 1234 + 100


async def test_malformed_owned_callback_does_not_crash(ui_db):
    bot = FakeBot()
    handler = get_handler(make_router(ui_db, RULES), "handle_callback")
    for op, arg in [("a", "mup~invalid"), ("p", "offers.invalid")]:
        await handler(callback(bot, Callback(1001, 0, op, arg).pack()), bot)
        assert bot.edits[-1]["reply_markup"]


async def test_cancel_lot_at_storage_capacity_is_safe_and_does_not_close_it(game_session):
    owner = await create(game_session)
    service = MarketService(game_session, RULES)
    await service.create_order(101, "wood", 1)
    from game.models import MarketOrder

    lot = await game_session.scalar(select(MarketOrder))
    stock = await game_session.get(Inventory, (owner.id, "wood"))
    stock.amount = 2**63 - 1
    with pytest.raises(GameError):
        await service.cancel_order(101, lot.id)
    assert stock.amount == 2**63 - 1 and lot.amount == 1


def test_help_markup_check_rejects_unescaped_numeric_tag():
    with pytest.raises(AssertionError):
        ValidHTML().feed("<b>Боеготовность</b> сытость <70% = 0")
