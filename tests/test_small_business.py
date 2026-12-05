"""Beginner business accrual, caps, concurrent claims and inline confirmations."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import pytest
from game.config import RULES, validate_rules
from game.core import GameError
from game.models import SmallBusiness, Country, Inventory, Business, PendingInput, utcnow
from game.small_business import settle, capacity, income, upgrade_cost
from game.services.small_business import SmallBusinessService
from game.bot.views import render_page
from game.bot.router import make_router
from game.bot.presentation import Callback
from game.calculator import calculate
from game.ticks import income_tick
from test_ui import FakeBot, callback, get_handler
from html_helpers import ValidHTML


async def test_small_business_affordable_immediately_and_keeps_population(ui_db):
    at = utcnow()
    async with ui_db.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        before = c.money
        pop = c.population
        land = c.land
        wood = (await s.get(Inventory, (1, "wood"))).amount
        svc = SmallBusinessService(s, RULES, now=at)
        await svc.open(1001)
        assert (await s.get(SmallBusiness, 1)).level == 1
        assert c.money == before - RULES["small_business"]["open_money"]
        assert (await s.get(Inventory, (1, "wood"))).amount == wood - RULES["small_business"]["open_cost"]["wood"]
        assert c.population == pop and c.land == land and not c.independent
        assert await s.get(Business, 1) is None
        with pytest.raises(GameError):
            await svc.open(1001)
        with pytest.raises(GameError):
            await svc.claim(1001)


async def test_accrual_at_old_rate_before_upgrade_and_exact_new_rate(ui_db):
    at = utcnow()
    async with ui_db.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = 10**7
        await SmallBusinessService(s, RULES, now=at).open(1001)
        await SmallBusinessService(s, RULES, now=at + timedelta(seconds=75)).upgrade(1001)
        b = await s.get(SmallBusiness, 1)
        assert b.level == 2 and b.cash == 300
        await SmallBusinessService(s, RULES, now=at + timedelta(seconds=375)).context(1001)
        assert b.cash == 1900


async def test_full_cash_cap_discards_overflow_and_claim_keeps_fraction(ui_db):
    at = utcnow()
    cfg = RULES["small_business"]
    async with ui_db.sessions() as s, s.begin():
        await SmallBusinessService(s, RULES, now=at).open(1001)
        future = at + timedelta(days=3)
        _, b = await SmallBusinessService(s, RULES, now=future).context(1001)
        assert b.cash == capacity(1, cfg)
        await SmallBusinessService(s, RULES, now=future).claim(1001)
        with pytest.raises(GameError):
            await SmallBusinessService(s, RULES, now=future).claim(1001)
        _, b = await SmallBusinessService(s, RULES, now=future + timedelta(seconds=1)).context(1001)
        assert b.cash == 4
        b.cash = Decimal("4.5")
        await SmallBusinessService(s, RULES, now=future + timedelta(seconds=1)).claim(1001)
        assert b.cash == Decimal(".5")


async def test_pg_bulk_accrual_matches_opening_times_and_income_job(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        await SmallBusinessService(s, RULES, now=at).open(101)
        await SmallBusinessService(s, RULES, now=at + timedelta(seconds=150)).open(102)
        await income_tick(s, RULES, at + timedelta(seconds=300))
        assert (await s.get(SmallBusiness, 1, populate_existing=True)).cash == 1200
        assert (await s.get(SmallBusiness, 2, populate_existing=True)).cash == 600
        await settle(s, RULES, at + timedelta(seconds=300))
        assert (await s.get(SmallBusiness, 1, populate_existing=True)).cash == 1200


async def test_pg_concurrent_claims_cannot_spend_same_cash_twice(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        await SmallBusinessService(s, RULES, now=at).open(101)
        initial = (await s.get(Country, 1)).money

    async def claim():
        async with world.sessions() as s, s.begin():
            try:
                await SmallBusinessService(s, RULES, now=at + timedelta(seconds=300)).claim(101)
                return 1
            except GameError:
                return 0

    assert sum(await asyncio.gather(claim(), claim())) == 1
    async with world.sessions() as s:
        assert (await s.get(Country, 1)).money == initial + 1200
        assert (await s.get(SmallBusiness, 1)).cash == 0


async def test_inline_one_use_confirmation_and_max_level_view(ui_db):
    bot = FakeBot()
    router = make_router(ui_db, RULES)
    handler = get_handler(router, "handle_callback")
    await handler(callback(bot, Callback(1001, 0, "a", "smopen").pack()), bot)
    async with ui_db.sessions() as s:
        p = await s.get(PendingInput, 1001)
        nonce = p.payload["nonce"]
        assert p.payload["small_level"] == 0
    await handler(callback(bot, Callback(1001, nonce, "yes", "").pack()), bot)
    await handler(callback(bot, Callback(1001, nonce, "yes", "").pack()), bot)
    async with ui_db.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        assert c.money == RULES["initial"]["money"] - RULES["small_business"]["open_money"]
        b = await s.get(SmallBusiness, 1)
        b.level = RULES["small_business"]["max_level"]
        text, rows = await render_page(s, RULES, 1001, "other.small")
        assert not any("smup" in button[2] for row in rows for button in row)
        assert "Цена:" not in text and "максимальный" in text
        parser = ValidHTML()
        parser.feed(text)
        assert not parser.stack
        with pytest.raises(GameError):
            await SmallBusinessService(s, RULES).upgrade(1001)


async def test_stale_level_quote_and_balance_overflow_are_safe(ui_db):
    at = utcnow()
    async with ui_db.sessions() as s, s.begin():
        await SmallBusinessService(s, RULES, now=at).open(1001)
        (await s.get(SmallBusiness, 1)).level = 2
        with pytest.raises(GameError, match="изменился"):
            await SmallBusinessService(s, RULES, now=at, expected_level=1).upgrade(1001)
        c = await s.get(Country, 1)
        c.money = 2**63 - 1
        b = await s.get(SmallBusiness, 1)
        b.cash = 100
        with pytest.raises(GameError):
            await SmallBusinessService(s, RULES, now=at).claim(1001)
        assert b.cash == 100 and c.money == 2**63 - 1


def test_small_business_calculator_and_validation():
    assert "5.000" in calculate("малое дело 1", RULES)
    assert "50.000" in calculate("улучшение малое дело 2", RULES)
    with pytest.raises(GameError):
        calculate("малое дело 2", RULES)
    changed = deepcopy(RULES)
    changed["small_business"]["cycle_seconds"] = 0
    with pytest.raises(ValueError):
        validate_rules(changed)
    assert upgrade_cost(2, RULES["small_business"])["money"] == 40000
    assert income(10, RULES["small_business"]) < RULES["business"]["base_revenue"]
