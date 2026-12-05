"""Shared ceiling checks for menus, quotes and old inline upgrade buttons."""

from sqlalchemy import select
from game.models import Building, Country
from game.services.extras import extra_state


async def upgrade_ceiling(session, rules, telegram_id, code, args=()):
    state = await session.scalar(select(Country).where(Country.telegram_id == telegram_id))
    if state is None:
        return False
    if code == "smup":
        from game.models import SmallBusiness

        row = await session.get(SmallBusiness, state.id)
        return row is not None and row.level >= rules["small_business"]["max_level"]
    if code in {"sup", "hup", "eup"}:
        field, section = {
            "sup": ("spy_level", "intelligence"),
            "hup": ("hacker_level", "intelligence"),
            "eup": ("energy_level", "energy"),
        }[code]
        return getattr(state, field) >= rules[section]["max_level"]
    if code in {"mup", "resup"}:
        extra = await extra_state(session, state.id)
        return (
            extra.mining_level >= rules["mining"]["max_level"]
            if code == "mup"
            else extra.residence_level >= len(rules["residence"]["levels"])
        )
    if code == "bankup" or code == "fup" and args:
        row = await session.get(Building, (state.id, "bank" if code == "bankup" else args[0]))
        return row is not None and row.level >= rules["banking" if code == "bankup" else "industry"]["max_level"]
    return False
