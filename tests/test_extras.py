"""Economy invariants and integration of optional systems."""

import math
from datetime import timedelta
from types import SimpleNamespace
import random
import pytest
from sqlalchemy import select
from test_gameplay import create, rich
from game.models import (
    Building,
    Collection,
    BankDeposit,
    CasinoBet,
    Country,
    Inventory,
    utcnow,
)
from game.core import GameError
from game.config import RULES
from game.services.extras import ExtraService, extra_state, market_state
from game.services.casino import CasinoService
from game.calculator import calculate
from game.crypto_tick import crypto_tick
from game.ticks import production_tick, income_tick
from game.notifications import deliver
from game.services.market import MarketService
from game.services.intelligence import IntelligenceService
from game.bot.views import render_page
from game.bot.presentation import keyboard
from game.bot.router import catalog
from game.bot.actions import ACTIONS


async def test_daily_reward_once_and_next_day(game_session):
    c = await create(game_session)
    service = ExtraService(game_session, RULES)
    initial = c.money
    await service.daily(101)
    assert c.money > initial
    case = await game_session.get(Collection, (c.id, "case", RULES["daily_bonus"]["case"]))
    assert case.amount == 1
    with pytest.raises(GameError):
        await service.daily(101)
    (await extra_state(game_session, c.id)).daily_day = "2020-01-01"
    await service.daily(101)
    assert case.amount == 2


async def test_crypto_spread_volume_and_cooldown(game_session):
    c = await create(game_session)
    c.money = 1000000
    service = ExtraService(game_session, RULES)
    initial = c.money
    await service.crypto_buy(101, 10)
    e = await extra_state(game_session, c.id)
    assert e.crypto == 10 * RULES["crypto"]["scale"]
    with pytest.raises(GameError):
        await service.crypto_sell(101, 10)
    e.crypto_ready_at = utcnow() - timedelta(seconds=1)
    await service.crypto_sell(101, 10)
    assert e.crypto == 0 and c.money < initial
    e.crypto_ready_at = utcnow() - timedelta(seconds=1)
    e.crypto_volume = 2**63 - 1
    await service.crypto_buy(101, 1)
    assert e.crypto == RULES["crypto"]["scale"]


async def test_property_roundtrip_is_money_sink(game_session):
    c = await create(game_session)
    c.money = 10**9
    svc = ExtraService(game_session, RULES)
    initial = c.money
    await svc.property_buy(101, "yacht")
    row = await game_session.get(Collection, (c.id, "property", "yacht"))
    assert row.amount == 1
    await svc.property_sell(101, "yacht")
    assert row.amount == 0 and c.money < initial
    with pytest.raises(GameError):
        await svc.property_sell(101, "yacht")


async def test_cases_batch_and_single_property(game_session):
    c = await create(game_session)
    c.money = 10**9

    class Fixed:
        calls = 0

        def choices(self, items, weights, k):
            self.calls += 1
            return [items[0]] * k

    rng = Fixed()
    svc = ExtraService(game_session, RULES, rng)
    await svc.buy_case(101, "supply", 10)
    before = (await game_session.get(Inventory, (c.id, "wood"))).amount
    await svc.open_case(101, "supply", 10)
    assert rng.calls == 1
    assert (await game_session.get(Inventory, (c.id, "wood"))).amount == before + 10 * RULES["cases"]["supply"][
        "drops"
    ][0]["resources"]["wood"]
    await svc.buy_case(101, "property", 2)
    with pytest.raises(GameError):
        await svc.open_case(101, "property", 2)
    await svc.open_property_case(101)
    assert (await game_session.get(Collection, (c.id, "case", "property"))).amount == 1
    assert (await game_session.get(Collection, (c.id, "property", "sportcar"))).amount == 1


async def test_bank_locked_and_claim_only_once(game_session):
    c = await create(game_session)
    await rich(game_session, c)
    (await game_session.get(Building, (c.id, "bank"))).amount = 1
    svc = ExtraService(game_session, RULES)
    initial = c.money
    await svc.deposit(101, "24", 10000)
    d = await game_session.scalar(select(BankDeposit))
    assert c.money == initial - 10000
    with pytest.raises(GameError):
        await svc.claim_deposit(101, d.id)
    d.matures_at = utcnow() - timedelta(seconds=1)
    await svc.claim_deposit(101, d.id)
    assert c.money == initial - 10000 + d.payout
    with pytest.raises(GameError):
        await svc.claim_deposit(101, d.id)


async def test_new_buildings_inherit_level_at_base_price(game_session):
    c = await create(game_session)
    await rich(game_session, c)
    c.money = 10**10
    c.land = 10000
    svc = ExtraService(game_session, RULES)
    await svc.upgrade_factory(101, "lumber")
    b = await game_session.get(Building, (c.id, "lumber"))
    assert b.level == 2
    initial = c.money
    from game.services.country import GameService

    await GameService(game_session, RULES).build(101, "lumber", 1)
    assert c.money == initial - RULES["buildings"]["lumber"]["money"]
    assert b.level == 2


async def test_independence_gates_and_residence_twenty_levels(game_session):
    c = await create(game_session)
    c.money = 10**15
    svc = ExtraService(game_session, RULES)
    with pytest.raises(GameError):
        await svc.residence_upgrade(101)
    with pytest.raises(GameError):
        await svc.mining_cards(101, 1)
    c.independent = True
    for _ in range(20):
        await svc.residence_upgrade(101)
    assert (await extra_state(game_session, c.id)).residence_level == 20
    with pytest.raises(GameError):
        await svc.residence_upgrade(101)


async def test_casino_reserved_and_idempotent(game_session):
    c = await create(game_session)
    c.money = 100000
    svc = CasinoService(game_session, RULES)
    await svc.play(101, "dice", 1000)
    b = await game_session.scalar(select(CasinoBet))
    assert c.money == 99000
    await svc.play(101, "dice", 1000)
    assert c.money == 98000
    await svc.settle(101, b.id, 2)
    expected = 98000 + 1900
    assert c.money == expected
    await svc.settle(101, b.id, 6)
    assert c.money == expected
    assert not await svc.refund(101, b.id)
    assert sum(svc.multiplier("dice", n) for n in range(1, 7)) / 6 < 1
    assert sum(svc.multiplier("slots", n) for n in range(1, 65)) / 64 < 1
    assert sum(svc.multiplier("darts", n) for n in range(1, 7)) / 6 < 1


async def test_casino_outbox_real_dice_path(ui_db):
    class Bot:
        rolls = 0
        messages = []

        async def send_dice(self, **kwargs):
            self.rolls += 1
            return SimpleNamespace(dice=SimpleNamespace(value=6), message_id=123)

        async def send_message(self, **kwargs):
            self.messages.append(kwargs)

    async with ui_db.sessions() as s, s.begin():
        await CasinoService(s, RULES).play(1001, "darts", 100)
    bot = Bot()
    await deliver(ui_db, bot, RULES)
    await deliver(ui_db, bot, RULES)
    assert bot.rolls == 1 and bot.messages
    assert bot.messages[0]["reply_parameters"].message_id == 123
    async with ui_db.sessions() as s:
        assert (await s.scalar(select(CasinoBet))).status == "settled"


async def test_new_views_and_all_actions_reachable(ui_db):
    import inspect
    from game.services.country import GameService
    from game.services.space import SpaceService
    from game.services.alliance import AllianceService
    from game.services.country_war import CountryWarService
    from game.services.business import BusinessService
    from game.services.small_business import SmallBusinessService

    services = {
        "extra": ExtraService,
        "casino": CasinoService,
        "game": GameService,
        "market": MarketService,
        "intel": IntelligenceService,
        "space": SpaceService,
        "alliance": AllianceService,
        "countrywar": CountryWarService,
        "business": BusinessService,
        "small": SmallBusinessService,
    }
    async with ui_db.sessions() as s, s.begin():
        c = await s.scalar(select(Country).where(Country.telegram_id == 1001))
        c.independent = True
        for page in (
            "other",
            "other.small",
            "other.crypto",
            "other.properties",
            "property.yacht",
            "other.daily",
            "other.cases",
            "other.odds",
            "other.casino",
            "other.upgrades",
            "other.bank",
            "other.mining",
            "other.residence",
            "other.reslevels",
            "other.military",
        ):
            text, rows = await render_page(s, RULES, 1001, page)
            assert text and rows
            keyboard(1001, 123, rows)
        for _code, action in ACTIONS.items():
            args = []
            for field in action.fields:
                args.append(
                    1
                    if field.kind in {"int", "id", "transfer", "trade", "funds"}
                    else "Aurora"
                    if field.kind == "name"
                    else next(iter(catalog(field.kind, RULES)))
                )
            inspect.signature(getattr(services[action.service], action.method)).bind(None, 1001, *args)


def test_config_calculator_no_database():
    answer = calculate("лесопилок 100", RULES)
    assert "50.000" in answer and "8.000" in answer
    assert "90.000" in calculate("аэс 5", RULES) or "500.000" in calculate("аэс 5", RULES)
    assert "уровень 1" in calculate("улучшение лесопилка 2", RULES)
    with pytest.raises(GameError):
        calculate("лесопилка -1", RULES)


async def test_production_upgrade_security_and_contract_ticks(world):
    async with world.sessions() as s, s.begin():
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        c.soldiers = 100000
        c.army_food = 10000000
        c.army_hunger = 100
        b = await s.get(Building, (c.id, "lumber"))
        b.level = 2
        before = (await s.get(Inventory, (c.id, "wood"))).amount
        await s.flush()
        await production_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        after = (await s.get(Inventory, (c.id, "wood"))).amount
        assert after - before == math.floor(
            500
            * (1 + RULES["industry"]["output_bonus_per_level"])
            * (1 + RULES["military_economy"]["production_bonus"])
        )
        assert (await extra_state(s, c.id)).contract_ticks == 1


async def test_mining_uses_energy_and_pausing_restores_sale(world):
    async with world.sessions() as s, s.begin():
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        c.independent = True
        (await s.get(Building, (c.id, "solar"))).amount = 1
        e = await extra_state(s, c.id)
        e.mining_cards = 2
        await s.flush()
        initial = c.money
        await income_tick(s, RULES, utcnow())
    async with world.sessions() as s, s.begin():
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        e = await extra_state(s, c.id)
        used = 2 * RULES["mining"]["energy_per_card"]
        assert e.last_mining_energy == used and e.crypto == 2 * RULES["mining"]["microcoins_per_card"]
        assert (
            c.money - initial
            == c.population * RULES["economy"]["tax_per_person"]
            + (RULES["energy"]["solar_kwh"] - used) * RULES["energy"]["price_per_kwh"]
        )
        e.mining_enabled = False
        await s.flush()
        await income_tick(s, RULES, utcnow())
    async with world.sessions() as s:
        e = await extra_state(s, c.id)
        assert e.last_mined == 0 and e.last_mining_energy == 0


async def test_crypto_minute_price_bounded_and_persisted(world):
    async with world.sessions() as s, s.begin():
        m = await market_state(s, RULES)
        initial = m.price
        await crypto_tick(s, RULES, utcnow(), random.Random(0))
        assert RULES["crypto"]["min_price"] <= m.price <= RULES["crypto"]["max_price"]
        assert abs(m.price - initial) <= math.ceil(initial * RULES["crypto"]["max_step"])


async def test_rocket_security_changes_risk_at_launch(game_session):
    from game.services.space import SpaceService
    from game.models import Expedition

    class Fixed:
        def randint(self, low, high):
            return low

        def random(self):
            return RULES["space"]["explosion_chance"] - RULES["military_economy"]["rocket_risk_reduction"] / 2

    for tg, name, soldiers in ((101, "Aurora", 0), (102, "Borealis", 100000)):
        c = await create(game_session, tg, name)
        c.independent = True
        c.soldiers = soldiers
        c.army_hunger = 100
        (await game_session.get(Inventory, (c.id, "rocket"))).amount = 1
        await SpaceService(game_session, RULES, Fixed()).launch(tg)
        assert (await game_session.get(Expedition, c.id)).destroyed == (soldiers == 0)


async def test_chosen_intelligence_target_requires_comparable_gdp(game_session):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    a.independent = True
    a.hacker_level = 1
    b.created_at = utcnow() - timedelta(days=100)
    b.population = 10**9
    with pytest.raises(GameError, match="ВВП"):
        await IntelligenceService(game_session, RULES).hack(101, 102)
    assert a.hack_ready_at is None


async def test_calculator_command_does_not_open_database():
    from aiogram.methods import SendMessage
    from test_ui import FakeBot, message, get_handler
    from game.bot.router import make_router

    class NoDatabase:
        def sessions(self):
            raise AssertionError("Calculator must not open a database")

    class Bot(FakeBot):
        async def __call__(self, method, **kwargs):
            if isinstance(method, SendMessage):
                self.answers.append(method.text)
            return True

    bot = Bot()
    handler = get_handler(make_router(NoDatabase(), RULES), "show_calculation")
    await handler(message(bot, text="расчитать лесопилок 100"))
    assert "50.000" in bot.answers[0]
    assert "Калькулятор" in bot.answers[0]


async def test_bank_rejects_foreign_claim_and_casino_timeout_refunds_once(game_session):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    d = BankDeposit(country_id=a.id, principal=1000, payout=1008, matures_at=utcnow() - timedelta(seconds=1))
    game_session.add(d)
    await game_session.flush()
    with pytest.raises(GameError):
        await ExtraService(game_session, RULES).claim_deposit(102, d.id)
    assert b.money == RULES["initial"]["money"]
    initial = a.money
    svc = CasinoService(game_session, RULES)
    await svc.play(101, "dice", 100)
    bet = await game_session.scalar(select(CasinoBet))
    bet.expires_at = utcnow() - timedelta(seconds=1)
    assert await svc.refund_due() == 1
    assert await svc.refund_due() == 0
    await svc.settle(101, bet.id, 6)
    assert a.money == initial


async def test_skipped_cycles_reset_continuous_contract(world):
    from game.worker import seed_jobs, run_once
    from game.models import Job

    now = utcnow()
    await seed_jobs(world, RULES, now)
    async with world.sessions() as s, s.begin():
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        c.created_at = now - timedelta(days=2)
        c.soldiers = 100000
        c.army_food = 10**9
        (await extra_state(s, c.id)).contract_ticks = 1000
        for job in await s.scalars(select(Job)):
            job.next_run = now + timedelta(days=1)
        (await s.get(Job, "production")).next_run = now - timedelta(days=1)
    await run_once(world, RULES, now)
    async with world.sessions() as s:
        c = await s.scalar(select(Country).where(Country.telegram_id == 101))
        assert (await extra_state(s, c.id)).contract_ticks == RULES["jobs"]["max_catchup_ticks"]


def test_crypto_wallet_does_not_round_up_to_unsellable_whole_coin():
    from game.formatting import coin_amount

    assert coin_amount(999999, 1000000) == "0,999999"
    assert coin_amount(1000000000, 1000000) == "1.000"


async def test_image_placeholders_and_paths(monkeypatch, tmp_path):
    import game.bot.assets as assets
    from game.bot.extra_views import image_placeholder

    monkeypatch.setattr(assets, "ROOT", tmp_path / "assets")
    assets.ROOT.mkdir()
    spec = {"image": "villa.jpg"}
    assert "недоступна" in await image_placeholder(spec)
    path = assets.ROOT / spec["image"]
    path.touch()
    assert assets.available_image(spec["image"]) is None
    path.write_bytes(b"test image supplied by owner")
    assert await image_placeholder(spec) == ""
    assert assets.available_image("../outside.jpg") is None


@pytest.mark.parametrize("code,choice", [("cbuy", None), ("casebuy", "supply")])
async def test_new_purchase_forms_confirm_once(ui_db, code, choice):
    from test_ui import FakeBot, callback, message, get_handler
    from game.bot.router import make_router
    from game.bot.presentation import Callback
    from game.models import PendingInput

    bot = FakeBot()
    router = make_router(ui_db, RULES)
    click = get_handler(router, "handle_callback")
    await click(callback(bot, Callback(1001, 0, "a", code).pack()), bot)
    async with ui_db.sessions() as s:
        nonce = (await s.get(PendingInput, 1001)).payload["nonce"]
    if choice:
        await click(callback(bot, Callback(1001, nonce, "v", choice).pack()), bot)
    await get_handler(router, "handle_text")(message(bot, text="1"), bot)
    assert "Подтвердите" in bot.edits[-1]["text"]
    for _ in range(2):
        await click(callback(bot, Callback(1001, nonce, "yes").pack()), bot)
    async with ui_db.sessions() as s:
        c = await s.scalar(select(Country).where(Country.telegram_id == 1001))
        if choice:
            assert (await s.get(Collection, (c.id, "case", choice))).amount == 1
        else:
            assert (await extra_state(s, c.id)).crypto == RULES["crypto"]["scale"]
        assert await s.get(PendingInput, 1001) is None


@pytest.mark.parametrize(
    "microcoins,expected",
    [
        (35605459962, "35.605,459962"),
        (999999, "0,999999"),
        (1234567123456, "1.234.567,123456"),
    ],
)
def test_coin_fraction_survives_final_message_formatting(microcoins, expected):
    from game.formatting import coin_amount, message_numbers

    text = "Монет: " + coin_amount(microcoins, 1000000)
    assert text == "Монет: " + expected
    assert message_numbers(text) == text
    assert message_numbers(message_numbers(text)) == text


async def test_published_crypto_menu_preserves_fractional_wallet(ui_db):
    from game.bot.views import render_page
    from game.bot.publishing import publish_menu
    from test_ui import FakeBot

    async with ui_db.sessions() as session, session.begin():
        state = await extra_state(session, 1)
        state.crypto = 35605459962
        text, rows = await render_page(session, RULES, 1001, "other.crypto")
    bot = FakeBot()
    await publish_menu(bot, ui_db, RULES, (1001, 1001, 20, 0), text, rows)
    assert "Монет: 35.605,459962" in bot.edits[-1]["text"]
    assert "459.962" not in bot.edits[-1]["text"]
