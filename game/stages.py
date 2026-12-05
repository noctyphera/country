"""Country stages advance only through an explicit, versioned player action."""

from sqlalchemy import select
from game.core import GameError, country, power_expression, production_expression
from game.models import GameEvent


async def stage_status(session, rules, state):
    power, production = (
        await session.execute(
            select(power_expression(rules), production_expression(rules)).where(type(state).id == state.id)
        )
    ).one()
    values = {
        "population": state.population,
        "money": state.money,
        "military_power": int(power),
        "production": int(production),
        "independent": state.independent,
    }
    levels = rules["stages"]["levels"]
    eligible = state.stage
    for index in range(state.stage + 1, len(levels)):
        if not all(values[key] >= amount for key, amount in levels[index]["requirements"].items()):
            break
        eligible = index
    return {
        "values": values,
        "eligible": eligible,
        "current": state.stage,
        "next": state.stage + 1 if state.stage + 1 < len(levels) else None,
    }


async def advance_stage(session, rules, telegram_id, expected, target):
    state = await country(session, telegram_id)
    if state.stage != expected:
        raise GameError("Стадия уже изменилась. Обновите раздел развития.")
    if (
        isinstance(target, bool)
        or not isinstance(target, int)
        or not state.stage < target < len(rules["stages"]["levels"])
    ):
        raise GameError("Недопустимая стадия развития.")
    status = await stage_status(session, rules, state)
    if target > status["eligible"]:
        raise GameError("Для перехода пока выполнены не все требования. Проверьте показатели.")
    state.stage = target
    text = "Новая стадия страны: " + rules["stages"]["levels"][target]["name"] + "."
    session.add(GameEvent(country_id=state.id, text=text))
    return text
