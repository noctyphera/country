"""System trade has no gameplay quantity cap, while funds and stock remain enforced."""

from copy import deepcopy
from decimal import Decimal
import math
import pytest
from test_gameplay import create
from game.config import RULES
from game.core import GameError
from game.models import Inventory, Unit
from game.services.market import MarketService
from game.bot.router import parse_input
from game.bot.actions import ACTIONS


@pytest.mark.parametrize("asset", ["wood", "tank"])
async def test_large_system_trade_ignores_gameplay_input_caps(game_session, asset):
    owner = await create(game_session)
    owner.money = 10**15
    rules = deepcopy(RULES)
    rules["military_economy"]["export_bonus"] = 0
    rules["limits"]["quantity"] = 1
    rules["ui"]["max_input_integer"] = 1
    quantity = 2_000_000_001
    assert parse_input(str(quantity), "trade", rules) == quantity
    assert ACTIONS["sysbuy"].fields[1].kind == ACTIONS["syssell"].fields[1].kind == "trade"
    service = MarketService(game_session, rules)
    cfg = service._resource(asset)
    row = await game_session.get(Unit if asset == "tank" else Inventory, (owner.id, asset))
    stock_before = row.amount
    money_before = owner.money
    buy_multiplier = rules["market"]["unit_import_multiplier" if asset == "tank" else "system_buy_multiplier"]
    sell_multiplier = rules["market"]["unit_export_multiplier" if asset == "tank" else "system_sell_multiplier"]
    await service.system_buy(101, asset, quantity)
    price = math.ceil(Decimal(cfg["price"]) * Decimal(str(buy_multiplier)))
    assert row.amount == stock_before + quantity
    assert owner.money == money_before - price * quantity
    await service.system_sell(101, asset, quantity)
    revenue = math.floor(Decimal(cfg["price"]) * quantity * Decimal(str(sell_multiplier)))
    assert row.amount == stock_before
    assert owner.money == money_before - price * quantity + revenue


async def test_trade_still_checks_funds_and_inventory(game_session):
    owner = await create(game_session)
    owner.money = 0
    service = MarketService(game_session, RULES)
    stock = await game_session.get(Inventory, (owner.id, "wood"))
    before = stock.amount
    with pytest.raises(GameError):
        await service.system_buy(101, "wood", 2_000_000)
    with pytest.raises(GameError):
        await service.system_sell(101, "wood", before + 2_000_000)
    assert owner.money == 0 and stock.amount == before


@pytest.mark.parametrize("quantity", [0, -1, True, 1.5, "100"])
async def test_trade_rejects_invalid_quantity(game_session, quantity):
    service = MarketService(game_session, RULES)
    with pytest.raises(GameError):
        await service.system_buy(101, "wood", quantity)
    with pytest.raises(GameError):
        await service.system_sell(101, "wood", quantity)
