"""Case economics use realizable NPC proceeds, rather than shop sticker prices."""

from fractions import Fraction
from math import floor

import pytest

from game.config import RULES
from game.core import inventory
from game.models import Collection
from game.services.extras import ExtraService, extra_state
from game.services.market import MarketService
from test_gameplay import create


def proceeds(drop, protection=False):
    total = Fraction(0)
    for category, multiplier in (
        ("resources", RULES["market"]["system_sell_multiplier"]),
        ("units", RULES["market"]["unit_export_multiplier"]),
    ):
        for key, amount in drop.get(category, {}).items():
            price = RULES["market"]["unit_prices"][key] if category == "units" else RULES["resources"][key]["price"]
            value = floor(price * amount * Fraction(str(multiplier)))
            if protection:
                value = floor(value * (1 + Fraction(str(RULES["military_economy"]["export_bonus"]))))
            total += value
    if "property" in drop:
        item = RULES["properties"][drop["property"]]
        total += floor(item["price"] * Fraction(str(item["resale_share"])))
    if "crypto_value" in drop:
        cfg = RULES["crypto"]
        microcoins = drop["crypto_value"] * cfg["scale"] // cfg["start_price"]
        sale = floor(cfg["start_price"] * (1 - Fraction(str(cfg["spread"]))))
        total += Fraction(microcoins * sale, cfg["scale"])
    return total


@pytest.mark.parametrize("kind", list(RULES["cases"]))
def test_case_offers_meaningful_profit_chance_without_positive_average_npc_loop(kind):
    case = RULES["cases"][kind]
    price = case["price"]
    weights = sum(Fraction(str(drop["weight"])) for drop in case["drops"])
    assert all(drop["weight"] > 0 for drop in case["drops"])
    expected = sum(Fraction(str(drop["weight"])) * proceeds(drop) for drop in case["drops"]) / weights
    best_expected = sum(Fraction(str(drop["weight"])) * proceeds(drop, True) for drop in case["drops"]) / weights
    win_chance = sum(Fraction(str(drop["weight"])) for drop in case["drops"] if proceeds(drop) > price) / weights
    assert Fraction(90, 100) <= expected / price <= Fraction(95, 100)
    assert best_expected < price
    assert win_chance >= (Fraction(30, 100) if kind == "property" else Fraction(45, 100))
    assert min(proceeds(drop) for drop in case["drops"]) < price
    assert max(proceeds(drop) for drop in case["drops"]) > 3 * price


@pytest.mark.parametrize("kind", list(RULES["cases"]))
async def test_winning_drop_can_actually_be_sold_for_more_than_case_cost(game_session, kind):
    country = await create(game_session)
    country.money = 10**10
    case = RULES["cases"][kind]
    winning = next(drop for drop in case["drops"] if proceeds(drop) > case["price"])

    class FixedDrop:
        def choices(self, items, weights, k):
            return [winning] * k

    initial_money = country.money
    before = await inventory(game_session, country.id)
    service = ExtraService(game_session, RULES, FixedDrop())
    await service.buy_case(101, kind, 1)
    await service.open_case(101, kind, 1)
    market = MarketService(game_session, RULES)
    for key, amount in winning.get("resources", {}).items():
        after = await inventory(game_session, country.id)
        assert after[key] - before[key] == amount
        await market.system_sell(101, key, amount)
    for key, amount in winning.get("units", {}).items():
        await market.system_sell(101, key, amount)
    if "property" in winning:
        await service.property_sell(101, winning["property"])
    if "crypto_value" in winning:
        wallet = await extra_state(game_session, country.id)
        await service.crypto_sell(101, wallet.crypto // RULES["crypto"]["scale"])
    assert country.money > initial_money
    assert (await game_session.get(Collection, (country.id, "case", kind))).amount == 0
