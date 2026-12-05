"""Construct an already-started old battle to verify migration compatibility."""

from datetime import timedelta
from sqlalchemy import select
from game.models import CountryWar, Unit, utcnow
from game.services.country_war import CountryWarService


async def old_war(session, rules, a, b):
    values = await CountryWarService(session, rules).army_values({a.id: a, b.id: b})
    powers = {}
    for c in (a, b):
        units = list(await session.scalars(select(Unit).where(Unit.country_id == c.id)))
        powers[c.id] = c.soldiers + c.spies + sum(u.amount * rules["units"][u.kind]["power"] for u in units)
    war = CountryWar(
        attacker_id=a.id,
        defender_id=b.id,
        attacker_power=powers[a.id],
        defender_power=powers[b.id],
        attacker_army_value=values[a.id],
        defender_army_value=values[b.id],
        started_at=utcnow(),
        ends_at=utcnow() + timedelta(hours=rules["country_war"]["duration_hours"]),
        battle={},
    )
    session.add(war)
    await session.flush()
    return war
