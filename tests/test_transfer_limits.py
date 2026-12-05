"""Daily transfer caps are independent of population and per-action quantity caps."""

from copy import deepcopy
from datetime import timedelta
import pytest
from sqlalchemy import select
from test_gameplay import create
from game.config import RULES
from game.core import GameError
from game.models import TransferLog, utcnow
from game.services.market import MarketService
from game.bot.router import parse_input


async def ready(session):
    a = await create(session)
    b = await create(session, 102, "Borealis")
    a.created_at = b.created_at = utcnow() - timedelta(hours=RULES["market"]["transfer_min_age_hours"] + 1)
    return a, b


@pytest.mark.parametrize("population", [0, 1, 100000])
async def test_whole_balance_with_zero_fee_and_any_population(game_session, population):
    a, b = await ready(game_session)
    a.population = b.population = population
    a.money = 9000
    rules = deepcopy(RULES)
    rules["market"].update(transfer_daily_absolute=9000, transfer_fee_share=0)
    initial = b.money
    await MarketService(game_session, rules).transfer(101, 102, 9000)
    assert a.money == 0 and b.money == initial + 9000


async def test_large_single_transfer_is_not_limited_by_quantity(game_session):
    a, b = await ready(game_session)
    a.money = 2000000
    rules = deepcopy(RULES)
    rules["limits"]["quantity"] = 10
    rules["market"].update(transfer_daily_absolute=3000000, transfer_fee_share=0)
    assert parse_input("2000000", "transfer", rules) == 2000000
    await MarketService(game_session, rules).transfer(101, 102, 2000000)
    assert a.money == 0


async def test_fee_is_still_charged_on_top(game_session):
    a, b = await ready(game_session)
    a.money = 1030
    rules = deepcopy(RULES)
    rules["market"].update(transfer_daily_absolute=1000, transfer_fee_share=0.03)
    initial = b.money
    await MarketService(game_session, rules).transfer(101, 102, 1000)
    assert a.money == 0 and b.money == initial + 1000


@pytest.mark.parametrize("incoming", [False, True])
async def test_remaining_daily_cap_on_each_side(game_session, incoming):
    a, b = await ready(game_session)
    a.money = 10000
    rules = deepcopy(RULES)
    rules["market"].update(transfer_daily_absolute=1000, transfer_fee_share=0)
    other = await create(game_session, 103, "Cygnus")
    game_session.add(
        TransferLog(sender_id=other.id if incoming else a.id, recipient_id=b.id if incoming else other.id, amount=950)
    )
    await game_session.flush()
    service = MarketService(game_session, rules)
    with pytest.raises(GameError, match="50"):
        await service.transfer(101, 102, 51)
    await service.transfer(101, 102, 50)
    with pytest.raises(GameError, match="0"):
        await service.transfer(101, 102, 1)
    assert (await game_session.scalars(select(TransferLog))).all()


async def test_old_transfers_do_not_reduce_current_cap(game_session):
    a, b = await ready(game_session)
    a.money = 1000
    rules = deepcopy(RULES)
    rules["market"].update(transfer_daily_absolute=1000, transfer_fee_share=0)
    game_session.add(
        TransferLog(
            sender_id=a.id,
            recipient_id=b.id,
            amount=1000,
            created_at=utcnow() - timedelta(hours=rules["market"]["transfer_window_hours"] + 1),
        )
    )
    await MarketService(game_session, rules).transfer(101, 102, 1000)
    assert a.money == 0
