"""Minute price updates are persisted globally, not driven by player clicks."""

import random
from sqlalchemy import select
from game.models import CryptoMarket
from game.services.extras import market_state


async def crypto_tick(session, rules, at, rng=None):
    rng = rng or random.SystemRandom()
    cfg = rules["crypto"]
    await market_state(session, rules)
    market = await session.scalar(select(CryptoMarket).where(CryptoMarket.id == 1).with_for_update())
    # Mean reverting price, bounded step; player trades cannot move the quote.
    drift = (cfg["start_price"] - market.price) / cfg["start_price"] * cfg["mean_reversion"]
    step = max(-cfg["max_step"], min(cfg["max_step"], rng.uniform(-cfg["max_step"], cfg["max_step"]) + drift))
    price = max(cfg["min_price"], min(cfg["max_price"], round(market.price * (1 + step))))
    market.previous_price = market.price
    market.price = price
    market.updated_at = at
