"""Combined-arm balance, consent, phase cutoffs, conservation and concurrent workers."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import random
from sqlalchemy import select
import pytest

from game.combat import formation, new_battle, advance_round, winner_side, reinforce
from game.config import RULES
from game.config import validate_rules
from game.core import GameError, inventory, power_expression
from game.models import (
    Country,
    CountryWar,
    Unit,
    Inventory,
    War,
)
from game.services.country_war import CountryWarService
from game.services.alliance import AllianceService
from game.services.country import GameService
from game.bot.views import render_page
from game.bot.presentation import Callback, keyboard
from game.bot.battle_views import battle_panel
from game.bot.router import make_router
from game.bot.publishing import text_units, message_numbers
from test_gameplay import create
from test_ui import FakeBot, callback, get_handler
from html_helpers import ValidHTML


MIXED = {"soldiers": 2000, "tank": 145, "helicopter": 43, "fighter": 17}


async def pair(session, force=None):
    states = []
    for tg, name in [(101, "Aurora"), (102, "Borealis")]:
        c = await create(session, tg, name)
        c.money = 10**9
        c.army_hunger = 100
        c.army_food = 10**8
        c.soldiers = (force or MIXED)["soldiers"]
        for key in RULES["units"]:
            (await session.get(Unit, (c.id, key))).amount = (force or MIXED).get(key, 0)
        for stock in await session.scalars(select(Inventory).where(Inventory.country_id == c.id)):
            stock.amount = 1000000
        states.append(c)
    return states


async def begin(session, force=None):
    a, b = await pair(session, force)
    svc = CountryWarService(session, RULES)
    await svc.start(101)
    war = await session.scalar(select(CountryWar))
    await svc.respond(102, war.id, True)
    return a, b, svc, war


@pytest.mark.parametrize("role", ["soldiers", "tank", "helicopter", "fighter"])
def test_combination_outperforms_single_type_with_same_nominal_power(role):
    base = sum(MIXED.get(k, 0) * (1 if k == "soldiers" else RULES["units"][k]["power"]) for k in MIXED)
    mono = {role: base // (1 if role == "soldiers" else RULES["units"][role]["power"])}
    combined = formation(MIXED, RULES)
    single = formation(mono, RULES)
    assert combined["power"] > single["power"] * Decimal("1.7")
    missing = dict(MIXED)
    missing[role] = 0
    assert formation(missing, RULES)["efficiency"] < combined["efficiency"]


async def test_power_sql_agrees_with_python_for_mixed_and_huge_armies(game_session):
    c = await create(game_session)
    rng = random.Random(7)
    for scale in [0, 1, 100, 10**9]:
        for _ in range(10):
            force = {k: rng.randrange(1, 1000) * scale for k in MIXED}
            c.soldiers = force["soldiers"]
            for key in RULES["units"]:
                (await game_session.get(Unit, (c.id, key))).amount = force[key]
            result = await game_session.scalar(select(power_expression(RULES)).where(Country.id == c.id))
            assert int(result) == formation(force, RULES)["power"]
    c.soldiers = 0
    c.spies = 100000
    for key in RULES["units"]:
        (await game_session.get(Unit, (c.id, key))).amount = 0
    assert int(await game_session.scalar(select(power_expression(RULES)).where(Country.id == c.id))) == 0


async def test_matching_ignores_army_value_and_preserves_composition_advantage(game_session):
    a, b = await pair(game_session)
    b.soldiers = 0
    for key in RULES["units"]:
        (await game_session.get(Unit, (b.id, key))).amount = 416 if key == "tank" else 0
    rules = deepcopy(RULES)
    rules["market"]["unit_prices"]["fighter"] *= 100
    svc = CountryWarService(game_session, rules)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    assert war.attacker_power > war.defender_power * Decimal("1.7")
    assert war.attacker_army_value > war.defender_army_value * 10
    await svc.respond(102, war.id, True)
    assert war.status == "active"


def test_npc_mixes_roles_by_nominal_power_regardless_of_equipment_prices():
    from game.combat import balanced_alliance_force, raw

    original = {"tank": 500, "helicopter": 0, "fighter": 0}
    result = balanced_alliance_force(original, RULES)
    assert all(result[key] > 0 for key in RULES["units"])
    powers = {k: v["power"] for k, v in RULES["units"].items()}
    assert raw(result, powers) <= raw(original, powers)
    assert formation(result, RULES, True)["power"] > formation(original, RULES, True)["power"]
    rules = deepcopy(RULES)
    rules["market"]["unit_prices"]["fighter"] *= 100
    assert balanced_alliance_force(original, rules) == result
    assert balanced_alliance_force({"tank": 1}, RULES) == {"tank": 1}


def test_each_phase_emphasizes_its_corresponding_missing_role():
    cfg = RULES["combat"]
    phase_roles = ["fighter", "tank", "helicopter", "soldiers"]
    for phase, role in zip(cfg["phases"][:4], phase_roles, strict=True):
        values = dict(MIXED)
        values[role] = 0
        full = formation(MIXED, RULES, weights=phase["weights"])
        weak = formation(values, RULES, weights=phase["weights"])
        assert weak["efficiency"] < full["efficiency"]


def test_equal_sides_draw_and_counters_and_supply_change_round_scores():
    battle = new_battle(MIXED, MIXED, RULES, 3 * 3600)
    while battle["round"] < battle["rounds"]:
        advance_round(battle)
    assert winner_side(battle) is None
    for own, other in [("assault", "maneuver"), ("defend", "assault"), ("maneuver", "defend")]:
        battle = new_battle(MIXED, MIXED, RULES, 3 * 3600)
        battle["sides"]["a"]["order"] = own
        battle["sides"]["b"]["order"] = other
        advance_round(battle)
        assert battle["sides"]["a"]["score"] > battle["sides"]["b"]["score"]
    battle = new_battle(MIXED, MIXED, RULES, 3 * 3600)
    battle["sides"]["a"]["supplies"] = {}
    advance_round(battle)
    assert battle["sides"]["a"]["score"] < battle["sides"]["b"]["score"]
    assert battle["history"][0]["a"]["ration"] == "0"


def test_repair_reduces_losses_and_reinforcements_cannot_buy_a_win_unbounded():
    battle = new_battle(MIXED, MIXED, RULES, 3 * 3600)
    battle["sides"]["a"]["repair_for"] = 0
    losses = advance_round(battle)
    assert sum(losses["a"].values()) < sum(losses["b"].values())
    own = battle["sides"]["a"]
    cap = int(own["initial_raw"] * Decimal(str(RULES["combat"]["reinforcement_share"])))
    reserve = {key: 10**12 for key in MIXED}
    assert reinforce(own, battle, reserve)
    assert own["reinforced"] <= cap
    previous = own["reinforced"]
    reinforce(own, battle, reserve)
    assert own["reinforced"] <= cap and own["reinforced"] >= previous


async def test_challenge_requires_consent_and_repeated_response_cannot_restart(game_session):
    a, b = await pair(game_session)
    svc = CountryWarService(game_session, RULES)
    before = await inventory(game_session, a.id)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    assert war.status == "pending" and not war.battle.get("sides")
    assert await inventory(game_session, a.id) == before
    with pytest.raises(GameError):
        await svc.respond(101, war.id, True)
    await svc.respond(102, war.id, True)
    assert war.status == "active" and war.battle["round"] == 0
    with pytest.raises(GameError):
        await svc.respond(102, war.id, True)


@pytest.mark.parametrize("accept", [False, True])
async def test_changed_offered_force_cancels_instead_of_sneaking_in_extra_army(game_session, accept):
    a, b = await pair(game_session)
    svc = CountryWarService(game_session, RULES)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    a.soldiers += 1
    await svc.respond(102, war.id, accept)
    assert war.status in {"cancelled", "declined"} and war.resolved_at
    assert (await GameService(game_session, RULES).rankings("wars"))[0]["wars"] == 0
    text_, _ = await render_page(game_session, RULES, 101, "army")
    assert "Поражений: 0" in text_ and "Побед: 0" in text_
    _, rows = await render_page(game_session, RULES, 101, "army")
    assert all("Правила" not in button[0] for row in rows for button in row)


async def test_expired_challenge_has_no_losses_reward_or_war_statistics(game_session):
    a, b = await pair(game_session)
    svc = CountryWarService(game_session, RULES)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    before = (a.money, b.money, a.soldiers, b.soldiers)
    assert await svc.resolve(war.ends_at + timedelta(seconds=1)) == 1
    assert war.status == "expired" and (a.money, b.money, a.soldiers, b.soldiers) == before
    assert all(row["wars"] == 0 for row in await GameService(game_session, RULES).rankings("wars"))


async def test_matching_and_acceptance_ignore_different_and_changing_production(game_session):
    a, b = await pair(game_session)
    from game.models import Building

    (await game_session.get(Building, (b.id, "lumber"))).amount = 100000
    svc = CountryWarService(game_session, RULES)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    (await game_session.get(Building, (b.id, "lumber"))).amount *= 10
    await svc.respond(102, war.id, True)
    assert war.status == "active"


async def test_matching_still_rejects_large_nominal_power_difference(game_session):
    a, b = await pair(game_session)
    b.soldiers = 100
    for key in RULES["units"]:
        (await game_session.get(Unit, (b.id, key))).amount = 0
    with pytest.raises(GameError, match="сопоставимой базовой мощью"):
        await CountryWarService(game_session, RULES).start(101)


async def test_alliance_matching_ignores_equipment_value(game_session):
    a, b = await pair(game_session)
    a.independent = b.independent = True
    rules = deepcopy(RULES)
    rules["market"]["unit_prices"]["fighter"] *= 100
    svc = AllianceService(game_session, rules)
    await svc.create(101, "AuroraUnion")
    await svc.create(102, "BorealisUnion")
    for key in rules["units"]:
        await svc.contribute_units(101, key, MIXED[key])
        (await game_session.get(Unit, (b.id, key))).amount = 330 if key == "tank" else 0
    await svc.contribute_units(102, "tank", 330)
    await svc.start_war(101)
    war = await game_session.scalar(select(War))
    assert war.defender_id is not None
    assert war.battle["values"]["a"] > war.battle["values"]["b"] * 10


async def test_orders_are_hidden_until_resolved_and_old_actions_are_not_retroactive(game_session):
    a, b, svc, war = await begin(game_session)
    await svc.command(102, war.id, 0, "assault")
    before, _ = await render_page(game_session, RULES, 101, "army")
    assert "Прошлый приказ противника" not in before and "Ваш скрытый приказ: <b>Штурм" not in before
    cutoff = war.next_tick_at
    result = await svc.command(101, war.id, 0, "defend", now=cutoff + timedelta(seconds=1))
    assert "не применён задним числом" in result
    assert war.battle["history"][0]["a"]["order"] == "balanced"
    assert war.battle["sides"]["a"]["order"] == "balanced"
    after, _ = await render_page(game_session, RULES, 101, "army")
    assert "Прошлый приказ противника: Штурм" in after


async def test_support_is_charged_once_and_reinforcement_requires_actual_reserves(game_session):
    a, b, svc, war = await begin(game_session)
    await svc.command(101, war.id, 0, "repair")
    stock = await inventory(game_session, a.id)
    with pytest.raises(GameError, match="уже оплачены"):
        await svc.command(101, war.id, 0, "repair")
    assert await inventory(game_session, a.id) == stock
    with pytest.raises(GameError, match="Нет подходящего"):
        await svc.command(101, war.id, 0, "reinforce")
    a.soldiers += 100000
    await svc.command(101, war.id, 0, "reinforce")
    assert war.battle["sides"]["a"]["reinforced"] <= int(war.battle["sides"]["a"]["initial_raw"] * 0.25)
    assert war.attacker_army_value == sum(
        MIXED[k] * (16 if k == "soldiers" else RULES["market"]["unit_prices"][k]) for k in MIXED
    )


async def test_ending_is_deterministic_loot_cap_frozen_and_only_front_takes_casualties(game_session):
    a, b, svc, war = await begin(game_session)
    await svc.command(101, war.id, 0, "assault")
    await svc.command(102, war.id, 0, "maneuver")
    initial_value = war.attacker_army_value
    (await game_session.get(Unit, (a.id, "fighter"))).amount += 1000000
    before_money = a.money
    sum_money = a.money + b.money
    before = await inventory(game_session, a.id)
    combined = {k: v + (await game_session.get(Inventory, (b.id, k))).amount for k, v in before.items()}
    assert await svc.resolve(war.ends_at + timedelta(seconds=1)) == 1
    assert war.winner_id == a.id and war.status == "resolved"
    assert (await game_session.get(Unit, (a.id, "fighter"))).amount >= 1000000
    from game.war_loot import fraction_of

    loot = a.money - before_money
    for key, v in before.items():
        current = (await game_session.get(Inventory, (a.id, key))).amount
        assert current + (await game_session.get(Inventory, (b.id, key))).amount == combined[key]
        if RULES["resources"][key].get("tradable"):
            loot += (current - v) * RULES["resources"][key]["price"]
    assert loot <= fraction_of(initial_value, RULES["country_war"]["loot_army_value_share"])
    assert a.money + b.money == sum_money
    assert await svc.resolve(war.ends_at + timedelta(seconds=2)) == 0


async def test_new_battle_views_valid_and_callback_payloads_fit_worst_case_ids(game_session):
    a, b, svc, war = await begin(game_session)
    text_, rows = await render_page(game_session, RULES, 101, "army")
    ValidHTML().feed(text_)
    assert text_units(message_numbers(text_)) < RULES["ui"]["message_limit"]
    assert a.name in text_ and b.name in text_
    assert all("Правила" not in button[0] for row in rows for button in row)
    text_, rows = battle_panel(war.battle, "a", 2**31 - 1, war.next_tick_at, war.ends_at, RULES)
    keyboard(2**63 - 1, 2**32 - 1, rows)
    assert all(len(Callback(2**63 - 1, 2**32 - 1, b[1], b[2]).pack().encode()) <= 64 for row in rows for b in row)


async def test_foreign_battle_buttons_rejected_before_database_and_owner_actions_work(ui_db):
    async with ui_db.sessions() as s, s.begin():
        for c in await s.scalars(select(Country)):
            c.soldiers = 100
        svc = CountryWarService(s, RULES)
        await svc.start(1001)
        war = await s.scalar(select(CountryWar))
        wid = war.id
    bot = FakeBot()
    handler = get_handler(make_router(ui_db, RULES), "handle_callback")
    accept = Callback(1002, 0, "b", f"{wid}.0.y").pack()
    await handler(callback(bot, accept, 1001), bot)
    assert "не ваша" in bot.answers[-1].text
    await handler(callback(bot, accept, 1002), bot)
    assert "Этапы войны" in bot.edits[-1]["text"]
    await handler(callback(bot, Callback(1002, 0, "b", f"{wid}.0.1").pack(), 1002), bot)
    assert "Штурм" in bot.edits[-1]["text"]


async def seed_world(world):
    async with world.sessions() as s, s.begin():
        for c in await s.scalars(select(Country)):
            c.soldiers = 1000
            c.money = 10**9
            for row in await s.scalars(select(Inventory).where(Inventory.country_id == c.id)):
                row.amount = 1000000
        svc = CountryWarService(s, RULES)
        await svc.start(101)
        war = await s.scalar(select(CountryWar))
        await svc.respond(102, war.id, True)
        return war.id, war.ends_at


async def test_concurrent_new_phase_workers_settle_once(world):
    wid, end = await seed_world(world)

    async def resolve():
        async with world.sessions() as s, s.begin():
            return await CountryWarService(s, RULES).resolve(end + timedelta(seconds=1))

    assert sorted(await asyncio.gather(resolve(), resolve())) == [0, 1]
    async with world.sessions() as s:
        war = await s.get(CountryWar, wid)
        assert war.status == "draw" and war.battle["round"] == war.battle["rounds"]
        assert len(war.battle["history"]) == war.battle["rounds"]
        for c in await s.scalars(select(Country)):
            side = "a" if c.id == war.attacker_id else "b"
            assert c.soldiers == 1000 - war.battle["sides"][side]["losses"]["soldiers"]


async def test_concurrent_repair_and_acceptance_never_debit_twice(world):
    wid, end = await seed_world(world)

    async def repair():
        try:
            async with world.sessions() as s, s.begin():
                return await CountryWarService(s, RULES).command(101, wid, 0, "repair")
        except GameError:
            return "duplicate"

    result = await asyncio.gather(repair(), repair())
    assert result.count("duplicate") == 1
    async with world.sessions() as s:
        war = await s.get(CountryWar, wid)
        assert war.battle["sides"]["a"]["repair_for"] == 0
        food = (await s.get(Inventory, (1, "food"))).amount
        assert food == 1000000 - 3


async def test_postgres_power_uses_same_combined_formula(world):
    async with world.sessions() as s, s.begin():
        c = await s.get(Country, 1)
        c.soldiers = MIXED["soldiers"]
        for key in RULES["units"]:
            (await s.get(Unit, (1, key))).amount = MIXED[key]
        assert (
            int(await s.scalar(select(power_expression(RULES)).where(Country.id == 1)))
            == formation(MIXED, RULES)["power"]
        )


async def test_union_contributions_can_help_reserve_without_changing_front_automatically(game_session):
    a, b = await pair(game_session)
    a.independent = b.independent = True
    svc = AllianceService(game_session, RULES)
    await svc.create(101, "Union")
    await svc.contribute_units(101, "tank", 100)
    await svc.start_war(101)
    war = await game_session.scalar(select(War))
    before = war.battle["sides"]["a"]["force"]["tank"]
    (await game_session.get(Unit, (a.id, "tank"))).amount = 100000
    await svc.contribute_units(101, "tank", 100)
    assert war.battle["sides"]["a"]["force"]["tank"] == before
    await svc.battle_command(101, war.id, 0, "reinforce")
    assert war.battle["sides"]["a"]["force"]["tank"] > before
    assert war.battle["sides"]["a"]["reinforced"] <= int(war.battle["sides"]["a"]["initial_raw"] * 0.25)
    view, rows = await render_page(game_session, RULES, 101, "alliance.battle")
    assert "Этапы войны" in view
    keyboard(2**63 - 1, 2**32 - 1, rows)
    ValidHTML().feed(view)


@pytest.mark.parametrize(
    "field,value", [("phase_seconds", 0), ("reinforcement_share", 2), ("base_efficiency", 1), ("counter_bonus", 1)]
)
def test_invalid_combat_configuration_is_rejected(field, value):
    rules = deepcopy(RULES)
    rules["combat"][field] = value
    with pytest.raises(ValueError):
        validate_rules(rules)


async def test_union_real_win_transfers_treasury_preserves_contributors_and_equipment(game_session):
    from game.models import Alliance, AllianceUnit

    a, b = await pair(game_session)
    a.independent = b.independent = True
    svc = AllianceService(game_session, RULES)
    for tg, name in [(101, "West"), (102, "East")]:
        await svc.create(tg, name)
        for key in RULES["units"]:
            await svc.contribute_units(tg, key, MIXED[key])
        state = await svc.snapshot(tg)
        (await game_session.get(Alliance, state["id"])).money = 10000
    await svc.start_war(101)
    war = await game_session.scalar(select(War))
    assert war.defender_id is not None
    await svc.battle_command(101, war.id, 0, "assault")
    await svc.battle_command(102, war.id, 0, "maneuver")
    assert await svc.resolve_due_wars(war.ends_at + timedelta(seconds=1)) == 1
    assert war.winner_id == war.attacker_id and 0 < war.reward <= 1200
    assert sum(a.money for a in await game_session.scalars(select(Alliance))) == 20000
    remaining = list(
        await game_session.scalars(select(AllianceUnit).where(AllianceUnit.alliance_id == war.attacker_id))
    )
    assert all(row.amount > 0 and row.contributor_country_id == a.id for row in remaining)
    assert await svc.resolve_due_wars(war.ends_at + timedelta(seconds=2)) == 0


async def test_union_npc_can_be_beaten_by_maintaining_supply_and_counterorders(game_session):
    from game.models import Alliance
    from game.combat import supply_topup

    a, b = await pair(game_session)
    a.independent = True
    svc = AllianceService(game_session, RULES)
    await svc.create(101, "Union")
    for key in RULES["units"]:
        await svc.contribute_units(101, key, MIXED[key])
    own = await svc.snapshot(101)
    (await game_session.get(Alliance, own["id"])).money = 100000
    await svc.start_war(101)
    war = await game_session.scalar(select(War))
    state = deepcopy(war.battle)
    state["npc_orders"] = ["maneuver"] * state["rounds"]
    war.battle = state
    for index in range(war.battle["rounds"]):
        now = war.started_at + timedelta(seconds=war.battle["seconds"] * index)
        await svc.battle_command(101, war.id, index, "assault", now=now)
        if supply_topup(war.battle["sides"]["a"], war.battle):
            await svc.battle_command(101, war.id, index, "supply", now=now)
        await svc.resolve_due_wars(now + timedelta(seconds=war.battle["seconds"]))
    assert war.winner_id == war.attacker_id
    assert war.reward == int(
        Decimal(war.battle["values"]["a"]) * Decimal(str(RULES["alliance"]["npc_reward_fraction"]))
    )


def apply_migration10(connection, method):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "migrations/versions/0010_combined_arms_battles.py"
    spec = importlib.util.spec_from_file_location("combat_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, method)()


async def test_migration_retains_active_old_wars_and_their_legacy_settlement(world):
    from sqlalchemy import text

    engine = world.sessions.kw["bind"]
    async with engine.begin() as c:
        await c.run_sync(lambda conn: apply_migration10(conn, "downgrade"))
        await c.execute(text("UPDATE countries SET soldiers=100"))
        await c.execute(
            text(
                "INSERT INTO country_wars(attacker_id,defender_id,attacker_power,defender_power,attacker_army_value,defender_army_value,started_at,ends_at,report) VALUES(1,2,100,100,1600,1600,now()-interval '4 hours',now()-interval '1 hour','')"
            )
        )
        await c.run_sync(lambda conn: apply_migration10(conn, "upgrade"))
    async with world.sessions() as s, s.begin():
        war = await s.scalar(select(CountryWar))
        assert war.battle == {} and war.status == "active" and war.next_tick_at is None
        assert await CountryWarService(s, RULES, random.Random(1)).resolve() == 1
        assert war.winner_id == 1 and war.status == "resolved"


async def test_initiator_can_withdraw_but_opponent_cannot_withdraw_for_them(game_session):
    await pair(game_session)
    svc = CountryWarService(game_session, RULES)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    with pytest.raises(GameError):
        await svc.withdraw(102, war.id)
    await svc.withdraw(101, war.id)
    assert war.status == "cancelled" and war.resolved_at
    assert all(r["wars"] == 0 for r in await GameService(game_session, RULES).rankings("wars"))


def test_large_reserve_reinforcement_preserves_a_balanced_composition():
    battle = new_battle(MIXED, MIXED, RULES, 3 * 3600)
    own = battle["sides"]["a"]
    before = formation(own["force"], RULES)["efficiency"]
    added = reinforce(own, battle, {key: 10**9 for key in MIXED})
    assert set(added) == set(MIXED)
    assert formation(own["force"], RULES)["efficiency"] >= before - Decimal(".02")


async def test_group_views_do_not_disclose_hidden_orders(game_session):
    a, b, svc, war = await begin(game_session)
    await svc.command(101, war.id, 0, "assault")
    text_, rows = await render_page(game_session, RULES, 101, "army", private_chat=False)
    assert "личной переписке" in text_ and "Штурм" not in text_
    assert not any(b[1] == "b" for row in rows for b in row)


async def test_group_callbacks_cannot_execute_private_combat_actions(ui_db):
    from aiogram.types import Chat

    async with ui_db.sessions() as s, s.begin():
        for c in await s.scalars(select(Country)):
            c.soldiers = 100
        svc = CountryWarService(s, RULES)
        await svc.start(1001)
        war = await s.scalar(select(CountryWar))
        await svc.respond(1002, war.id, True)
        wid = war.id
    bot = FakeBot()
    event = callback(bot, Callback(1001, 0, "b", f"{wid}.0.1").pack())
    event = event.model_copy(
        update={
            "message": event.message.model_copy(update={"chat": Chat(id=-100123, type="supergroup", title="Players")})
        }
    )
    await get_handler(make_router(ui_db, RULES), "handle_callback")(event, bot)
    assert "личной переписке" in bot.edits[-1]["text"]
    async with ui_db.sessions() as s:
        assert (await s.get(CountryWar, wid)).battle["sides"]["a"]["order"] == "balanced"
