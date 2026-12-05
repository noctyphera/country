"""Regression coverage for unique collectibles, sampled cases and unlimited casino bets."""

from copy import deepcopy
from datetime import timedelta
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from alembic.migration import MigrationContext
from alembic.operations import Operations

from game.config import RULES
from game.core import GameError
from game.models import BankDeposit, Building, CasinoBet, Collection, Country, CryptoTrade, Inventory, utcnow
from game.services.extras import ExtraService, extra_state, market_state
from game.services.casino import CasinoService
from game.bot.views import render_page, format_cost
from game.bot.router import make_router, parse_input
from game.bot.presentation import Callback, keyboard
from game.progression import bank_limit, bank_upgrade_cost, factory_upgrade_cost
from test_gameplay import create, rich
from test_ui import FakeBot, callback, get_handler


async def test_crypto_delta_and_last_thirty_actual_trades(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = 1000000
        e = await extra_state(s, c.id)
        service = ExtraService(s, RULES)
        for _ in range(34):
            e.crypto_ready_at = utcnow() - timedelta(seconds=1)
            await service.crypto_buy(101, 1)
        e.crypto_ready_at = utcnow() - timedelta(seconds=1)
        await service.crypto_sell(101, 1)
        m = await market_state(s, RULES)
        m.previous_price, m.price = 988, 1000
        await s.flush()
        trades = list(await s.scalars(select(CryptoTrade).where(CryptoTrade.country_id == 1).order_by(CryptoTrade.id)))
        assert len(trades) == 30 and trades[-1].side == "sell"
        assert trades[0].id == 6
        assert trades[-1].total == trades[-1].quantity * trades[-1].price
        assert trades[-1].created_at.utcoffset() == timedelta(hours=3)
        view, _rows = await render_page(s, RULES, 101, "other.crypto")
        assert "(+12)" in view and "ранее" not in view
        m.previous_price = 1006
        await s.flush()
        assert "(-6)" in (await render_page(s, RULES, 101, "other.crypto"))[0]
        history, _ = await render_page(s, RULES, 101, "other.crypto.history")
        assert history.count("Куплено") == 29 and history.count("Продано") == 1
        assert len(history) < RULES["ui"]["message_limit"]


def test_catalog_has_ten_unique_increasing_items_per_category():
    assert len(RULES["properties"]) == 70
    for category in RULES["property_categories"]:
        items = [spec for spec in RULES["properties"].values() if spec["category"] == category]
        assert len(items) == len({spec["name"] for spec in items}) == 10
        assert [item["price"] for item in items] == sorted({item["price"] for item in items})
    drops = sorted(RULES["cases"]["property"]["drops"], key=lambda drop: RULES["properties"][drop["property"]]["price"])
    assert all(a["weight"] >= b["weight"] for a, b in zip(drops, drops[1:], strict=False))
    resale_ev = sum(
        drop["weight"]
        * RULES["properties"][drop["property"]]["price"]
        * RULES["properties"][drop["property"]]["resale_share"]
        for drop in drops
    ) / sum(drop["weight"] for drop in drops)
    assert resale_ev < RULES["cases"]["property"]["price"]


async def test_unique_property_purchase_and_duplicate_case_compensation(game_session):
    c = await create(game_session)
    c.money = 10**10
    key = "sportcar_02"
    spec = RULES["properties"][key]
    service = ExtraService(game_session, RULES)
    await service.property_buy(101, key)
    before = c.money
    with pytest.raises(GameError, match="уже есть"):
        await service.property_buy(101, key)
    assert c.money == before

    class Fixed:
        def choices(self, items, weights, k):
            return [{"property": key}] * k

    service.rng = Fixed()
    await service.buy_case(101, "property", 1)
    before = c.money
    result = await service.open_property_case(101)
    assert "компенсация" in result
    assert c.money - before == int(spec["price"] * spec["resale_share"])
    assert (await game_session.get(Collection, (c.id, "property", key))).amount == 1
    await service.property_sell(101, key)
    assert (await game_session.get(Collection, (c.id, "property", key))).amount == 0


@pytest.mark.parametrize("quantity", [1, 5, 6, 10, 13, 100, 1000000])
async def test_case_sample_count_and_remainder_preserve_total(game_session, quantity):
    c = await create(game_session)
    c.money = 10**15

    class Rolls:
        size = 0

        def choices(self, items, weights, k):
            self.size = k
            return [{"resources": {"wood": i + 1}} for i in range(k)]

        def randrange(self, count):
            return count - 1

    rng = Rolls()
    service = ExtraService(game_session, RULES, rng)
    await service.buy_case(101, "supply", quantity)
    stock = await game_session.get(Inventory, (c.id, "wood"))
    before = stock.amount
    result = await service.open_case(101, "supply", quantity)
    count = quantity if quantity <= 10 else 5
    q, remainder = divmod(quantity, count)
    assert rng.size == count
    assert stock.amount - before == q * sum(range(1, count + 1)) + remainder * count
    assert result.count("Доски") == 1
    assert (await game_session.get(Collection, (c.id, "case", "supply"))).amount == 0


async def test_casino_all_balance_repeated_bets_and_lifetime_total(game_session):
    c = await create(game_session)
    c.money = 3000000
    service = CasinoService(game_session, RULES)
    await service.play(101, "dice", 1)
    await service.play(101, "dice", 1000000)
    await service.play(101, "slots", c.money)
    assert c.money == 0
    bets = list(await game_session.scalars(select(CasinoBet).order_by(CasinoBet.id)))
    assert len(bets) == 3
    casino, _ = await render_page(game_session, RULES, 101, "other.casino")
    assert "Всего поставлено: ¤3.000.000" in casino
    await service.refund(101, bets[1].id)
    casino, _ = await render_page(game_session, RULES, 101, "other.casino")
    assert "Всего поставлено: ¤2.000.000" in casino
    for invalid in (0, -1):
        with pytest.raises(GameError):
            await service.play(101, "dice", invalid)
    assert parse_input("2500000000", "funds", RULES) == 2500000000
    for bet in bets:
        if bet.status == "pending":
            bet.expires_at = utcnow() - timedelta(seconds=1)
    assert await service.refund_due() == 2
    assert c.money == 3000000


async def test_factory_one_click_two_columns_and_stale_button(ui_db):
    async with ui_db.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        await rich(s, c)
        c.money = 10**10
        page, rows = await render_page(s, RULES, 1001, "other.upgrades")
        buttons = [row for row in rows if row[0][1] == "u"]
        assert len(buttons[0]) == 2
        assert "\n\n" in page and "🪵" in page
        payload = next(button for row in buttons for button in row if button[2] == "lumber.1")
        keyboard(9223372036854775807, 2**32 - 1, rows)
        before = c.money
        price = factory_upgrade_cost(RULES, 1)["money"]
    bot = FakeBot()
    handler = get_handler(make_router(ui_db, RULES), "handle_callback")
    packed = Callback(1001, 1, payload[1], payload[2]).pack()
    await handler(callback(bot, packed), bot)
    await handler(callback(bot, packed), bot)
    async with ui_db.sessions() as s:
        assert (await s.get(Building, (1, "lumber"))).level == 2
        assert (await s.get(Country, 1)).money == before - price
    assert "уже изменился" in bot.edits[-1]["text"]


async def test_bank_upgrade_increases_limit_and_early_loss_is_frozen(game_session):
    rules = deepcopy(RULES)
    c = await create(game_session)
    await rich(game_session, c)
    c.money = 10**12
    bank = await game_session.get(Building, (c.id, "bank"))
    bank.amount = 1
    service = ExtraService(game_session, rules)
    with pytest.raises(GameError, match="лимит"):
        await service.deposit(101, "24", rules["banking"]["maximum_deposit"] + 1)
    initial = c.money
    upgrade_price = bank_upgrade_cost(rules, 1)["money"]
    await service.upgrade_bank(101)
    assert bank.level == 2 and c.money == initial - upgrade_price
    amount = bank_limit(rules, 1) + 1
    await service.deposit(101, "24", amount)
    deposit = await game_session.scalar(select(BankDeposit))
    rules["banking"]["early_withdraw_loss"] = 0.99
    before = c.money
    await service.withdraw_deposit(101, deposit.id)
    assert deposit.closed_early
    assert deposit.paid_amount == amount - (amount + 19) // 20  # floor 95%, loss rounded up
    assert c.money - before == deposit.paid_amount
    with pytest.raises(GameError):
        await service.withdraw_deposit(101, deposit.id)
    await service.deposit(101, "12", 1000)
    matured = await game_session.scalar(select(BankDeposit).where(BankDeposit.claimed_at.is_(None)))
    matured.matures_at = utcnow() - timedelta(seconds=1)
    await service.withdraw_deposit(101, matured.id)
    assert not matured.closed_early and matured.paid_amount == matured.payout


def test_costs_use_resource_icons_only():
    result = format_cost({"money": 100, "cost": {"wood": 10, "stone": 4}}, RULES)
    assert "🪵 10" in result and "🪨 4" in result
    assert "Доски" not in result and "Камень" not in result


async def test_property_groups_and_odds_fit_telegram(ui_db):
    async with ui_db.sessions() as session:
        for category in RULES["property_categories"]:
            view, rows = await render_page(session, RULES, 1001, "other.props." + category)
            assert len([button for row in rows for button in row if button[2].startswith("property.")]) == 10
            assert len(view) < RULES["ui"]["message_limit"]
            keyboard(9223372036854775807, 2**32 - 1, rows)
        for page in ("property.sportcar_10", "other.crypto.history", "other.odds.10", "other.bank"):
            view, rows = await render_page(session, RULES, 1001, page)
            assert len(view) < RULES["ui"]["message_limit"]
            keyboard(9223372036854775807, 2**32 - 1, rows)


async def test_concurrent_early_withdrawal_pays_once(world):
    import asyncio

    async with world.sessions() as session, session.begin():
        (await session.get(Building, (1, "bank"))).amount = 1
        (await session.get(Country, 1)).money = 100000
        await ExtraService(session, RULES).deposit(101, "24", 10000)
        deposit_id = await session.scalar(select(BankDeposit.id))

    async def withdraw():
        try:
            async with world.sessions() as session, session.begin():
                await ExtraService(session, RULES).withdraw_deposit(101, deposit_id)
            return True
        except GameError:
            return False

    assert sum(await asyncio.gather(withdraw(), withdraw())) == 1
    async with world.sessions() as session:
        assert (await session.get(Country, 1)).money == 99500
        assert (await session.get(BankDeposit, deposit_id)).paid_amount == 9500


async def prepare_old_schema(connection, money=10000):
    await connection.execute(text("DROP TABLE crypto_trades"))
    await connection.execute(
        text(
            "ALTER TABLE bank_deposits DROP COLUMN early_loss_share, DROP COLUMN paid_amount, DROP COLUMN closed_early"
        )
    )
    await connection.execute(text("ALTER TABLE collections DROP CONSTRAINT property_unique_item"))
    await connection.execute(
        text(
            "INSERT INTO collections(country_id,category,kind,amount,cost_total,cost_estimated) VALUES (1,'property','sportcar',3,0,false)"
        )
    )
    await connection.execute(text("UPDATE countries SET money=:money WHERE id=1"), {"money": money})


def run_upgrade(connection):
    path = Path(__file__).resolve().parents[1] / "migrations/versions/0007_market_history_unique_properties_bank.py"
    spec = importlib.util.spec_from_file_location("economy_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


async def test_migration_compensates_old_duplicates_without_losing_wealth(world):
    engine = world.sessions.kw["bind"]
    async with engine.begin() as connection:
        await prepare_old_schema(connection)
        await connection.run_sync(run_upgrade)
    async with world.sessions() as s:
        assert (await s.get(Country, 1)).money == 10000 + 2 * 112500
        assert (await s.get(Collection, (1, "property", "sportcar"))).amount == 1
        assert await s.scalar(select(func.count()).select_from(CryptoTrade)) == 0


async def test_migration_overflow_rolls_back_without_losing_property(world):
    engine = world.sessions.kw["bind"]
    async with engine.begin() as connection:
        await prepare_old_schema(connection, 2**63 - 1)
    with pytest.raises(RuntimeError, match="Компенсация"):
        async with engine.begin() as connection:
            await connection.run_sync(run_upgrade)
    async with engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT amount FROM collections WHERE country_id=1 AND kind='sportcar'")) == 3
        )
        assert await connection.scalar(text("SELECT money FROM countries WHERE id=1")) == 2**63 - 1
