"""Business accounting, deadlines and cross-system invariants on real PostgreSQL."""

from datetime import timedelta
from decimal import Decimal
from sqlalchemy import select
import pytest
from game.config import RULES
from game.models import Business, Country, Inventory, utcnow
from game.services.business import BusinessService
from game.business_tick import settle_businesses


async def seed(session, at, tg=101):
    c = await session.scalar(select(Country).where(Country.telegram_id == tg))
    c.money = 10**12
    c.population = 10000
    c.land = 100000
    c.stage = RULES["business"]["license_stage"]
    c.independent = True
    for row in await session.scalars(select(Inventory).where(Inventory.country_id == c.id)):
        row.amount = 10**8
    await session.flush()
    svc = BusinessService(session, RULES, now=at)
    await svc.open(tg)
    await svc.hire(tg, 150)
    await svc.payroll(tg, "24")
    await svc.craft_kits(tg, 100)
    return c, await session.get(Business, c.id)


async def test_hour_of_profit_and_separate_reserves(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        await settle_businesses(s, RULES, at + timedelta(hours=1))
        await s.refresh(b)
        assert b.cash == Decimal(615000)
        assert b.tax_reserve == Decimal(135000)
        assert b.salary_reserve == Decimal(1725000)
        assert b.total_profit == Decimal(540000)
        assert b.kits == Decimal(92)
        assert b.workers == 150 and b.status == "running"
        assert await settle_businesses(s, RULES, at + timedelta(hours=1)) == 0


async def test_license_requires_actual_stage_and_unoccupied_land(world):
    from game.core import GameError, used_land_expression

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.money = 10**12
        c.land = 100000
        service = BusinessService(s, RULES, now=at)
        with pytest.raises(GameError, match="стадия"):
            await service.open(101)
        c.stage = RULES["business"]["license_stage"]
        used = int(await s.scalar(select(used_land_expression(RULES)).where(Country.id == 1)))
        c.land = used + RULES["business"]["license_land"] - 1
        before = c.money
        with pytest.raises(GameError, match="территории"):
            await service.open(101)
        assert c.money == before and await s.get(Business, 1) is None
        c.land += 1
        await service.open(101)
        assert await service.free_land(c) == 0
        from game.services.country import GameService

        with pytest.raises(GameError, match="территории"):
            await GameService(s, RULES).build(101, "house", 1)
        with pytest.raises(GameError, match="уже есть"):
            await service.open(101)


async def test_employees_remain_civilians_but_cannot_be_recruited_twice(world):
    from game.services.country import GameService
    from game.core import GameError

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        assert c.population == 10000
        b.workers = 190
        c.population = 200
        await s.flush()
        with pytest.raises(GameError):
            await GameService(s, RULES).recruit(101, 11)
        await GameService(s, RULES).recruit(101, 10)
        assert c.population == 190 and c.soldiers == 10
        await s.refresh(b)
        assert b.workers == 190


async def test_payroll_ends_exactly_then_grace_and_gradual_resignations(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        b.salary_reserve = Decimal(450000)
        await s.flush()
        await settle_businesses(s, RULES, at + timedelta(hours=7))
        await s.refresh(b)
        assert b.status == "salary" and b.workers == 150 and b.salary_reserve == 0
        before = b.cash
        await settle_businesses(s, RULES, at + timedelta(hours=8))
        await s.refresh(b)
        assert b.workers == 148 and b.cash == before
        assert b.resignation_carry == Decimal(".5")
        await settle_businesses(s, RULES, at + timedelta(hours=9))
        await s.refresh(b)
        assert b.workers == 147 and b.resignation_carry == Decimal(".015")
        svc = BusinessService(s, RULES, now=at + timedelta(hours=9))
        await svc.payroll(101, "6")
        assert b.status == "running" and b.next_resign_at is None
        await settle_businesses(s, RULES, at + timedelta(hours=10))
        await s.refresh(b)
        assert b.workers == 147 and b.cash > before


async def test_tax_expiry_stops_revenue_but_not_paid_salaries(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        b.salary_reserve = Decimal(3600000)
        b.kits = Decimal(200)
        await s.flush()
        await settle_businesses(s, RULES, at + timedelta(hours=24))
        await s.refresh(b)
        cash, tax = b.cash, b.tax_reserve
        assert b.status == "tax" and tax > 0
        await settle_businesses(s, RULES, at + timedelta(hours=26))
        await s.refresh(b)
        assert b.cash == cash and b.tax_reserve == tax and b.salary_reserve == Decimal(1650000)
        assert b.total_profit == cash - Decimal(1950000)
        svc = BusinessService(s, RULES, now=at + timedelta(hours=26))
        await svc.taxes(101)
        assert b.tax_reserve == 0 and b.tax_due_at == at + timedelta(hours=50)
        await settle_businesses(s, RULES, at + timedelta(hours=27))
        await s.refresh(b)
        assert b.cash > cash


async def test_delivery_time_shortage_and_split_settlement_agree(world):
    from game.models import BusinessShipment

    at = utcnow()
    async with world.sessions() as s, s.begin():
        for tg in (101, 102):
            c, b = await seed(s, at, tg)
            b.kits = Decimal(5)
            await BusinessService(s, RULES, now=at).order(tg, "regular", 90)
        await settle_businesses(s, RULES, at + timedelta(hours=12), 1)
        for hour in range(1, 13):
            await settle_businesses(s, RULES, at + timedelta(hours=hour), 2)
        a = await s.get(Business, 1, populate_existing=True)
        b = await s.get(Business, 2, populate_existing=True)
        for field in ("cash", "salary_reserve", "tax_reserve", "total_profit", "kits"):
            assert abs(getattr(a, field) - getattr(b, field)) < Decimal(".000001"), field
        assert a.kits == Decimal(10)
        assert all(x.delivered_at is not None for x in await s.scalars(select(BusinessShipment)))
        # Repeated calls cannot deliver or credit twice.
        cash = a.cash
        assert await settle_businesses(s, RULES, at + timedelta(hours=12)) == 0
        await s.refresh(a)
        assert a.cash == cash


async def test_resignation_rounding_independent_of_number_of_ticks(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        for tg in (101, 102):
            c, b = await seed(s, at, tg)
            b.salary_reserve = Decimal(450000)
        await s.flush()
        await settle_businesses(s, RULES, at + timedelta(hours=100), 1)
        for hour in range(1, 101):
            await settle_businesses(s, RULES, at + timedelta(hours=hour), 2)
        a = await s.get(Business, 1, populate_existing=True)
        b = await s.get(Business, 2, populate_existing=True)
        assert a.workers == b.workers
        assert abs(a.resignation_carry - b.resignation_carry) < Decimal(".000001")


async def test_reserved_delivery_capacity_and_wholesale_minimum(world):
    from game.core import GameError

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        await svc.order(101, "regular", 100)
        with pytest.raises(GameError, match="места"):
            await svc.order(101, "urgent", 1)
        with pytest.raises(GameError, match="Минимальный"):
            await svc.order(101, "wholesale", 1)
        await svc.warehouse_upgrade(101)
        assert b.warehouse_level == 2
        await svc.order(101, "urgent", 100)
        assert b.kits == 200
        await settle_businesses(s, RULES, at + timedelta(hours=2))
        await s.refresh(b)
        assert b.kits == 284


async def test_departments_affect_only_future_tax_and_upgrade_resets_them(world):
    from game.models import BusinessEquipment
    from game.business import staff_required
    from game.core import GameError

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        await svc.buy_equipment(101, "standard", 1)
        await svc.production(101, "standard")
        with pytest.raises(GameError, match="предела"):
            await svc.production(101, "standard")
        await svc.core_departments(101)
        await svc.warehouse_upgrade(101)
        old_land = b.land_reserved
        before = c.money
        from game.business import level_cost, training_price

        expected = level_cost(1, RULES["business"])["money"] + (
            staff_required(2, RULES["business"]) - b.workers
        ) * training_price(RULES["business"])
        await svc.upgrade(101)
        assert c.money == before - expected
        assert b.level == 2 and b.workers == staff_required(2, RULES["business"])
        assert b.departments == {} and b.warehouse_level == 2 and b.kits == 100
        assert b.land_reserved == old_land + 1000
        item = await s.get(BusinessEquipment, (1, "standard"))
        assert item.amount == 1 and item.production_level == 2
        await svc.production(101, "standard")
        assert item.production_level == 3


async def test_financial_department_does_not_reduce_existing_tax_reserve(world):
    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at + timedelta(hours=1))
        await svc.department(101, "finance")
        assert b.tax_reserve == Decimal(135000)
        await settle_businesses(s, RULES, at + timedelta(hours=2))
        await s.refresh(b)
        assert b.tax_reserve == Decimal(236250)


async def test_equipment_preview_is_read_only_and_prices_include_technology(world):
    from game.models import BusinessEquipment
    from game.bot.business_views import quote
    from game.business import equipment_cost

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        await svc.buy_equipment(101, "modern", 1)
        await svc.production(101, "modern")
        before = await s.get(BusinessEquipment, (1, "modern"))
        v = await svc.view(101)
        text = await quote(s, RULES, 101, "bmachine", ["modern", 1], v)
        await s.flush()
        await s.refresh(before)
        assert before.amount == 1 and before.production_level == 2
        assert "Окупаемость" in text
        price = equipment_cost(1, "modern", 1, RULES["business"], 2, 1)["money"]
        money_before = c.money
        await svc.buy_equipment(101, "modern", 1)
        assert c.money == money_before - price
        paid = int(before.invested_total)
        await svc.sell_equipment(101, "modern", 1)
        assert before.amount == 1 and int(before.invested_total) == paid - paid // 2
        with pytest.raises(Exception) as caught:
            await svc.buy_equipment(101, "unknown", 1)
        from game.core import GameError

        assert isinstance(caught.value, GameError)


async def test_equipment_sql_hourly_projection_and_own_energy_allocation(world):
    from game.business import rates
    from game.effects import economy_state, energy
    from game.ticks import income_tick
    from game.models import Building

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        await svc.buy_equipment(101, "standard", 1)
        await svc.efficiency(101, "standard")
        equipment = await svc.equipment(1)
        r = rates(b, equipment, RULES)
        cash_before = b.cash
        await settle_businesses(s, RULES, at + timedelta(hours=1))
        await s.refresh(b)
        assert abs(b.cash - cash_before - r["cash"]) < Decimal(".000001")
        (await s.get(Building, (1, "solar"))).amount = 1
        await s.flush()
        projected = energy(await economy_state(s, RULES, c), RULES)
        before = c.money
        await income_tick(s, RULES, at + timedelta(hours=1))
        await s.refresh(b)
        await s.refresh(c)
        assert abs(b.energy_stock - projected["business"]) < Decimal(".000001")
        assert c.money - before == c.population * RULES["economy"]["tax_per_person"] + projected["income"]
        r2 = rates(b, equipment, RULES)
        before_cash = b.cash
        await settle_businesses(s, RULES, at + timedelta(hours=2))
        await s.refresh(b)
        assert abs(b.cash - before_cash - r2["cash"]) < Decimal(".000001")
        assert r2["cash"] > r["cash"]


async def test_security_protects_business_from_country_war_damage(world):
    from game.services.business import damage_business

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        b.cash = Decimal(100000)
        before_money = c.money
        report = await damage_business(s, RULES, c, at)
        assert b.cash == 95000 and b.blocked_until == at + timedelta(hours=2)
        assert b.tax_reserve == 0 and c.money == before_money and "5.000" in report
        await BusinessService(s, RULES, now=at).department(101, "security")
        before = b.cash
        report = await damage_business(s, RULES, c, at)
        assert b.cash == before and "полностью" in report


async def test_business_pages_valid_owned_and_all_upgrade_previews(world):
    from game.bot.business_views import quote
    from game.bot.views import render_page
    from game.bot.presentation import keyboard
    from game.bot.publishing import text_units, message_numbers
    from html_helpers import ValidHTML

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        await svc.buy_equipment(101, "standard", 1)
        await svc.production(101, "standard")
        for page in (
            "biz",
            "biz.staff",
            "biz.pay",
            "biz.tax",
            "biz.up",
            "biz.depts",
            "biz.eq",
            "biz.machine.standard",
            "biz.machine.modern",
            "biz.supply",
            "biz.ship",
            "biz.wh",
            "biz.rank",
        ):
            text, rows = await render_page(s, RULES, 101, page)
            ValidHTML().feed(text)
            assert text_units(message_numbers(text)) < RULES["ui"]["message_limit"], page
            keyboard(2**63 - 1, 2**32 - 1, rows)
            if page == "biz.machine.standard":
                assert not any(x[2].startswith("bprod") for row in rows for x in row)
        for code, args in [
            ("bup", []),
            ("bcore", []),
            ("bdept", ["hr"]),
            ("bwh", []),
            ("bmachine", ["modern", 1]),
            ("beff", ["standard"]),
            ("border", ["regular", 10]),
            ("bpay", ["6"]),
            ("bhire", [10]),
            ("bkit", [10]),
        ]:
            text = await quote(s, RULES, 101, code, args)
            ValidHTML().feed(text)
            assert text and text_units(message_numbers(text)) < RULES["ui"]["message_limit"]


async def test_concurrent_workers_and_cash_claims_cannot_double_credit(world):
    import asyncio
    from game.core import GameError

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        baseline = c.money

    async def advance():
        async with world.sessions() as s, s.begin():
            return await settle_businesses(s, RULES, at + timedelta(hours=1))

    assert sorted(await asyncio.gather(advance(), advance())) == [0, 1]

    async def claim():
        try:
            async with world.sessions() as s, s.begin():
                return await BusinessService(s, RULES, now=at + timedelta(hours=1)).claim(101)
        except GameError:
            return "empty"

    results = await asyncio.gather(claim(), claim())
    assert results.count("empty") == 1
    async with world.sessions() as s:
        assert (await s.get(Country, 1)).money == baseline + 615000
        b = await s.get(Business, 1)
        assert b.cash == 0 and b.tax_reserve == 135000


async def test_stale_confirmation_and_changed_configuration_do_not_spend(world):
    from copy import deepcopy
    from game.core import GameError
    from game.business import configuration_hash
    from game.bot.router import execute_action

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        revision = b.revision
        await BusinessService(s, RULES, now=at).department(101, "finance")
        before = c.money
        with pytest.raises(GameError, match="изменился"):
            await execute_action(s, RULES, 101, "bdept", ["marketing"], business_revision=revision)
        assert c.money == before and not b.departments.get("marketing")
        changed = deepcopy(RULES)
        changed["business"]["training_money"] *= 2
        with pytest.raises(GameError, match="Настройки"):
            await execute_action(s, changed, 101, "bhire", [1], business_configuration=configuration_hash(RULES))
        assert c.money == before


async def test_business_inline_confirmation_is_owned_and_single_use(world):
    from game.bot.router import make_router
    from game.bot.presentation import Callback
    from game.models import PendingInput
    from test_ui import FakeBot, callback, get_handler

    at = utcnow()
    async with world.sessions() as s, s.begin():
        await seed(s, at)
    bot = FakeBot()
    handler = get_handler(make_router(world, RULES), "handle_callback")
    await handler(callback(bot, Callback(101, 0, "a", "bdept~marketing").pack(), 102), bot)
    assert "не ваша" in bot.answers[-1].text
    await handler(callback(bot, Callback(101, 0, "a", "bdept~marketing").pack(), 101), bot)
    assert "Полная стоимость" in bot.edits[-1]["text"]
    async with world.sessions() as s:
        pending = await s.get(PendingInput, 101)
        confirm = Callback(101, pending.payload["nonce"], "yes", "").pack()
        before = (await s.get(Country, 1)).money
    await handler(callback(bot, confirm, 101), bot)
    await handler(callback(bot, confirm, 101), bot)
    async with world.sessions() as s:
        assert (await s.get(Business, 1)).departments.get("marketing") is True
        assert (await s.get(Country, 1)).money == before - 15000000
        assert await s.get(PendingInput, 101) is None


async def test_payroll_limit_and_optional_operations_department(world):
    from game.core import GameError

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        before = c.money
        with pytest.raises(GameError, match="превысит"):
            await svc.payroll(101, "48")
        assert c.money == before
        await svc.department(101, "operations")
        await svc.payroll(101, "48")
        assert b.salary_reserve == 5400000
        with pytest.raises(GameError, match="превысит"):
            await svc.payroll(101, "6")


async def test_worker_business_failure_rolls_back_accounting_and_deadline(world, monkeypatch):
    import game.worker as worker
    from game.models import Job
    from sqlalchemy import update

    at = utcnow()
    async with world.sessions() as s, s.begin():
        await seed(s, at)
    await worker.seed_jobs(world, RULES, at)
    async with world.sessions() as s, s.begin():
        await s.execute(update(Job).values(next_run=at + timedelta(days=2)))
        (await s.get(Job, "business")).next_run = at + timedelta(hours=1)
    original = worker.business_tick

    async def broken(session, rules, now):
        await original(session, rules, now)
        raise RuntimeError("rollback check")

    monkeypatch.setattr(worker, "business_tick", broken)
    with pytest.raises(RuntimeError):
        await worker.run_once(world, RULES, at + timedelta(hours=1))
    async with world.sessions() as s:
        assert (await s.get(Business, 1)).cash == 0
        assert (await s.get(Job, "business")).runs == 0
    monkeypatch.setattr(worker, "business_tick", original)
    await worker.run_once(world, RULES, at + timedelta(hours=1))
    async with world.sessions() as s:
        assert (await s.get(Business, 1)).cash == 615000


def business_migration(connection, operation):
    import importlib.util
    from pathlib import Path
    from alembic.operations import Operations
    from alembic.migration import MigrationContext

    path = Path(__file__).parents[1] / "migrations/versions/0011_business_economy.py"
    spec = importlib.util.spec_from_file_location("business_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(connection))
    getattr(module, operation)()


async def test_business_migration_upgrade_downgrade_preserves_countries(world):
    async with world.sessions() as s, s.begin():
        baseline = (await s.get(Country, 1)).money
        conn = await s.connection()
        await conn.run_sync(business_migration, "downgrade")
        await conn.run_sync(business_migration, "upgrade")
        assert (await s.get(Country, 1, populate_existing=True)).money == baseline
        assert await s.get(Business, 1) is None
        await seed(s, utcnow())


def test_business_config_calculator_and_configuration_guards():
    from copy import deepcopy
    from game.config import validate_rules
    from game.calculator import calculate

    for text in (
        "бизнес 1",
        "улучшение бизнес 2",
        "комплекты 100",
        "современное оборудование 2",
        'улучшение "склад бизнеса" 2',
    ):
        assert calculate(text, RULES)
    for key, value in [
        ("license_stage", 100),
        ("salary_per_worker", 0),
        ("tax_rate", 1),
        ("resignation_share", 0),
        ("equipment_resale_share", 1),
        ("energy_buffer_hours", 0),
    ]:
        changed = deepcopy(RULES)
        changed["business"][key] = value
        with pytest.raises(ValueError):
            validate_rules(changed)


async def test_business_menus_and_receipts_show_only_whole_numbers(world):
    import re
    from game.bot.views import render_page
    from game.bot.business_views import quote

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        await BusinessService(s, RULES, now=at).buy_equipment(101, "standard", 1)
        b.cash = Decimal("1234567.89123")
        b.kits = Decimal("13.47123")
        b.energy_stock = Decimal("77.81234")
        b.tax_reserve = Decimal("76543.21987")
        b.salary_reserve = Decimal("234567.89123")
        b.last_settled_at = at + timedelta(hours=1)
        await s.flush()
        for page in (
            "biz",
            "biz.staff",
            "biz.pay",
            "biz.tax",
            "biz.up",
            "biz.depts",
            "biz.eq",
            "biz.machine.standard",
            "biz.supply",
            "biz.ship",
            "biz.wh",
            "biz.rank",
        ):
            text, rows = await render_page(s, RULES, 101, page)
            assert not re.search(r"\d,\d", text), page
            assert not any(re.search(r"\d,\d", button[0]) for row in rows for button in row), page
        for code, args in [
            ("bup", []),
            ("bclaim", []),
            ("btax", []),
            ("bpay", ["6"]),
            ("bhire", [1]),
            ("bmachine", ["standard", 1]),
            ("beff", ["standard"]),
        ]:
            text = await quote(s, RULES, 101, code, args)
            assert not re.search(r"\d[,.]\d{1,2}(?![\d.])", text), (code, text)


def test_business_balance_is_scaled_for_developed_countries():
    from game.business import scaled, level_cost

    b = RULES["business"]
    assert b["license_money"] == 100000000
    assert b["base_revenue"] == 750000
    assert b["revenue_growth"] == 1.8
    assert b["upgrade_money_growth"] > b["revenue_growth"]
    assert [int(scaled(b["base_revenue"], b["revenue_growth"], n, b)) for n in range(3)] == [750000, 1350000, 2430000]
    assert level_cost(1, b)["money"] == 100000000


@pytest.mark.parametrize("workers", [1, 42, 137, 149, 150, 188])
async def test_integer_hourly_demand_and_projection_match_bulk_sql_at_partial_staff(world, workers):
    from game.business import rates

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        service = BusinessService(s, RULES, now=at)
        await service.buy_equipment(101, "standard", 1)
        await service.efficiency(101, "standard")
        b.workers = workers
        b.salary_reserve = Decimal(24 * workers * 500)
        await s.flush()
        r = rates(b, await service.equipment(1), RULES)
        assert all(isinstance(r[k], int) for k in ("gross", "wages", "energy", "kits", "cash", "net", "grid_net"))
        before = b.cash
        await settle_businesses(s, RULES, at + timedelta(hours=1))
        await s.refresh(b)
        assert int(b.cash - before) == r["cash"]
        assert b.kits == 100 - r["kits"]


async def test_removed_training_department_is_unavailable_and_cannot_discount_hiring(world):
    from game.core import GameError
    from game.bot.business_views import quote
    from game.bot.views import render_page
    from game.bot.router import catalog

    at = utcnow()
    async with world.sessions() as s, s.begin():
        c, b = await seed(s, at)
        svc = BusinessService(s, RULES, now=at)
        assert "training" not in catalog("business_department", RULES)
        with pytest.raises(GameError, match="Неизвестный отдел"):
            await svc.department(101, "training")
        # A legacy flag cannot restore the removed discount.
        b.departments = {"training": True}
        before = c.money
        await svc.hire(101, 1)
        assert c.money == before - RULES["business"]["training_money"]
        for page in ("biz.depts", "biz.staff", "biz.up"):
            text, rows = await render_page(s, RULES, 101, page)
            assert "Учебный" not in text and "учебного отдела" not in text
            assert not any("training" in button[2] for row in rows for button in row)
        text = await quote(s, RULES, 101, "bhire", [1])
        assert "скидк" not in text
