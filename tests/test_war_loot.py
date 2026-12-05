"""Country loot caps include all assets and use each winner's pre-war army value."""

from copy import deepcopy
from datetime import timedelta
import random
import pytest
from sqlalchemy import select
from test_gameplay import create
from game.config import RULES
from game.models import CountryWar, Inventory, Unit, utcnow
from game.services.country_war import CountryWarService
from legacy_wars import old_war
from game.war_loot import plan_loot, personnel_prices, fraction_of


@pytest.mark.parametrize(
    "balance,resources,army_value",
    [
        (100_000_000, {}, 200_000),
        (0, {"diamond": 10_000_000}, 200_000),
        (100_000_000, {"wood": 10_000_000, "diamond": 10_000_000}, 200_000),
        (0, {"diamond": 25}, 1),
        (0, {}, 200_000),
        (100_000_000, {"wood": 10_000_000}, 0),
        (123456789012345678, {"wood": 123456789012345}, 123456789012345),
    ],
)
def test_shared_cap_is_exact_and_conservative(balance, resources, army_value):
    cash, loot, total, cap = plan_loot(balance, resources, army_value, RULES)
    assert cap == fraction_of(army_value, RULES["country_war"]["loot_army_value_share"])
    assert total == cash + sum(RULES["resources"][k]["price"] * n for k, n in loot.items())
    assert 0 <= total <= cap
    assert 0 <= cash <= fraction_of(balance, RULES["country_war"]["loot_share"])
    for key, amount in loot.items():
        assert 0 <= amount <= fraction_of(resources[key], RULES["country_war"]["loot_share"])


def test_small_loot_remains_unchanged_and_rare_resources_excluded():
    cash, loot, total, cap = plan_loot(1000, {"wood": 100, "rocket": 1000}, 1_000_000, RULES)
    assert cash == fraction_of(1000, RULES["country_war"]["loot_share"])
    assert loot == {"wood": fraction_of(100, RULES["country_war"]["loot_share"])}
    assert total < cap


@pytest.mark.parametrize("rng_seed,defender_wins", [(1, False), (0, True)])
async def test_actual_winner_uses_own_frozen_value_and_assets_are_conserved(game_session, rng_seed, defender_wins):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    a.soldiers = 100
    b.spies = 100
    a.money = b.money = 100_000_000
    service = CountryWarService(game_session, RULES, random.Random(rng_seed))
    war = await old_war(game_session, RULES, a, b)
    soldier, spy = personnel_prices(RULES)
    assert war.attacker_army_value == 100 * soldier
    assert war.defender_army_value == 100 * spy
    army_value = war.defender_army_value if defender_wins else war.attacker_army_value
    winner, loser = (b, a) if defender_wins else (a, b)
    initial_money = winner.money
    before = {
        r.resource: r.amount
        for r in await game_session.scalars(select(Inventory).where(Inventory.country_id == winner.id))
    }
    combined = {k: before[k] + (await game_session.get(Inventory, (loser.id, k))).amount for k in before}
    # Extra troops/equipment or later price changes cannot inflate the frozen cap.
    winner.soldiers += 100000
    (await game_session.get(Unit, (winner.id, "tank"))).amount = 100000
    war.ends_at = utcnow() - timedelta(seconds=1)
    assert await service.resolve() == 1
    assert war.winner_id == winner.id
    money_loot = winner.money - initial_money
    loot_value = money_loot
    for key, amount in before.items():
        now = (await game_session.get(Inventory, (winner.id, key))).amount
        assert now + (await game_session.get(Inventory, (loser.id, key))).amount == combined[key]
        if RULES["resources"][key]["tradable"]:
            loot_value += (now - amount) * RULES["resources"][key]["price"]
    assert loot_value <= fraction_of(army_value, RULES["country_war"]["loot_army_value_share"])
    assert a.money + b.money == 200_000_000
    assert await service.resolve() == 0
    assert winner.money == initial_money + money_loot


async def test_equipment_market_value_is_frozen_at_start(game_session):
    a = await create(game_session)
    b = await create(game_session, 102, "Borealis")
    for c in (a, b):
        c.soldiers = 100
        (await game_session.get(Unit, (c.id, "tank"))).amount = 10
    rules = deepcopy(RULES)
    svc = CountryWarService(game_session, rules)
    await svc.start(101)
    war = await game_session.scalar(select(CountryWar))
    await svc.respond(102, war.id, True)
    expected = 100 * personnel_prices(rules)[0] + 10 * rules["market"]["unit_prices"]["tank"]
    assert war.attacker_army_value == war.defender_army_value == expected
    rules["market"]["unit_prices"]["tank"] *= 100
    assert war.attacker_army_value == expected
