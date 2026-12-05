"""Shared prices and capped accrual for the beginner enterprise."""

from decimal import Decimal
from sqlalchemy import select
from game.core import aware
from game.models import Country, SmallBusiness


def income(level, cfg):
    return cfg["income_base"] + (level - 1) * cfg["income_per_level"]


def capacity(level, cfg):
    return income(level, cfg) * cfg["storage_cycles"]


def upgrade_cost(level, cfg):
    return {"money": cfg["upgrade_money"] * level**2, "cost": {k: n * level for k, n in cfg["upgrade_cost"].items()}}


async def settle(session, rules, at, country_id=None):
    """Exact elapsed-time accrual; production uses a single set-based UPDATE."""
    at = aware(at)
    owners = (
        select(Country.id)
        .join(SmallBusiness, SmallBusiness.country_id == Country.id)
        .where(SmallBusiness.last_settled_at < at)
    )
    if country_id is not None:
        owners = owners.where(Country.id == country_id)
    await session.execute(owners.order_by(Country.id).with_for_update(key_share=True))
    cfg = rules["small_business"]
    if session.bind.dialect.name == "postgresql":
        from game.ticks import execute_sql

        result = await execute_sql(
            session,
            """
          UPDATE small_businesses SET cash=LEAST(
            cash + (:base + (level::numeric-1)*:bonus)*EXTRACT(EPOCH FROM (:at-last_settled_at))/:cycle,
            (:base + (level::numeric-1)*:bonus)*:storage
          ),last_settled_at=:at
          WHERE last_settled_at<:at AND (:owner=0 OR country_id=:owner)
        """,
            {
                "base": cfg["income_base"],
                "bonus": cfg["income_per_level"],
                "cycle": cfg["cycle_seconds"],
                "storage": cfg["storage_cycles"],
                "at": at,
                "owner": country_id or 0,
            },
        )
        return result.rowcount
    # SQLite is used only by service/UI tests, not the production worker.
    stmt = select(SmallBusiness).where(SmallBusiness.last_settled_at < at)
    if country_id is not None:
        stmt = stmt.where(SmallBusiness.country_id == country_id)
    rows = list(await session.scalars(stmt))
    for row in rows:
        elapsed = Decimal(str((at - aware(row.last_settled_at)).total_seconds()))
        row.cash = min(
            Decimal(capacity(row.level, cfg)), row.cash + income(row.level, cfg) * elapsed / cfg["cycle_seconds"]
        )
        row.last_settled_at = at
    return len(rows)
