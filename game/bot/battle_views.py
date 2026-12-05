"""Combat controls expose own intentions; enemy orders stay secret until the round ends."""

from html import escape
from decimal import Decimal
from game.combat import formation_values, points, supply_need, supply_topup, repair_cost, alliance_action_cost
from game.formatting import number, money, remaining, price_text
from game.core import aware
from game.models import utcnow


def battle_panel(battle, side, war_id, next_tick, ends_at, rules, alliance=False, can_control=True):
    cfg = battle["cfg"]
    own = battle["sides"][side]
    other = battle["sides"]["b" if side == "a" else "a"]
    index = battle["round"]
    phase = cfg["phases"][index % len(cfg["phases"])]
    form = formation_values(points(own["force"], battle["powers"]), cfg, alliance, phase["weights"])
    enemy_form = formation_values(points(other["force"], battle["powers"]), cfg, alliance, phase["weights"])
    lines = [
        f"<b>⚔ Этапы войны · {index}/{battle['rounds']}</b>",
        f"Очки: {number(own['score'])} / {number(other['score'])} (вы / противник)",
        f"Ближайший этап: <b>{escape(phase['name'])}</b>\nИтог этапа {remaining(next_tick)} · конец войны {remaining(ends_at)}",
        f"Мощь по составу: {number(form['power'])} / {number(enemy_form['power'])} (вы / противник)\nВаша слаженность на этом этапе: {number(form['efficiency'] * 100)}%",
    ]
    lines.append(
        "Состав вашего фронта:\n"
        + "\n".join(f"{escape(cfg['roles'][k]['name'])}: {number(n)}" for k, n in own["force"].items())
    )
    lines.append(
        "Состав противника:\n"
        + "\n".join(f"{escape(cfg['roles'][k]['name'])}: {number(n)}" for k, n in other["force"].items())
    )
    lines.append("Ваш скрытый приказ: <b>" + escape(cfg["tactics"][own["order"]]["name"]) + "</b>")
    if battle["history"]:
        last = battle["history"][-1]
        lines.append(
            "Прошлый приказ противника: " + escape(cfg["tactics"][last["b" if side == "a" else "a"]["order"]]["name"])
        )
    else:
        lines.append("Приказ противника станет известен после этапа.")
    need = supply_need(own, battle)
    lines.append(
        "Запас / расход на этап: "
        + (
            " · ".join(
                f"{rules['resources'][key].get('emoji', '📦')} {number(own['supplies'].get(key, 0))}/{number(n)}"
                for key, n in need.items()
            )
            or "войск нет"
        )
    )
    cap = int(Decimal(own["initial_raw"]) * Decimal(str(cfg["reinforcement_share"])))
    lines.append(
        f"Подкрепления: {number(own['reinforced'])}/{number(cap)} базовой мощи за всю войну. Новые солдаты/техника сначала идут в резерв."
    )
    duration = battle["seconds"] * battle["rounds"]
    fraction = max(0, min(1, 1 - (aware(ends_at) - utcnow()).total_seconds() / max(1, duration)))
    filled = int(fraction * 10)
    lines.insert(1, "▰" * filled + "▱" * (10 - filled) + " " + number(fraction * 100) + "% времени")
    counters = [
        escape(tactic["name"]) + " → " + ", ".join(escape(cfg["tactics"][key]["name"]) for key in tactic["beats"])
        for tactic in cfg["tactics"].values()
        if tactic["beats"]
    ]
    lines.append("Контрприказы: " + "; ".join(counters) + ". Сбалансированный нейтрален.")
    lines.append(
        "При нехватке пайков/топлива сила снижается вплоть до " + number(cfg["unsupplied_strength"] * 100) + "%."
    )
    rows = []
    op = "g" if alliance else "b"
    if can_control:
        tactics = [(item["name"], op, f"{war_id}.{index}.{ACTION_CODES[key]}") for key, item in cfg["tactics"].items()]
        rows.extend([tactics[n : n + 2] for n in range(0, len(tactics), 2)])
        controls = []
        missing = supply_topup(own, battle)
        if missing:
            quote = (
                money(alliance_action_cost(own, battle, "supply")) if alliance else price_text({"cost": missing}, rules)
            )
            lines.append("Пополнить запас: " + quote)
            controls.append(("📦 Снабдить фронт", op, f"{war_id}.{index}.s"))
        if own["repair_for"] != index and form["raw"] > 0:
            quote = (
                money(alliance_action_cost(own, battle, "repair"))
                if alliance
                else price_text({"cost": repair_cost(own, battle)}, rules)
            )
            lines.append(
                "Ремонт и медпомощь: "
                + quote
                + " · −"
                + number((1 - Decimal(str(cfg["repair_loss_multiplier"]))) * 100)
                + "% потерь этапа"
            )
            controls.append(("🛠 Подготовить ремонт", op, f"{war_id}.{index}.r"))
        elif own["repair_for"] == index:
            lines.append("✓ Ремонт и медпомощь на этот этап готовы.")
        rows.extend([[control] for control in controls])
        if own["reinforced"] < cap:
            rows.append([("🚚 Ввести подкрепление", op, f"{war_id}.{index}.f")])
    lines.append(
        "Очки определяют исход без финальной случайности. Приказы скрыты до итога этапа; действия после его срока относятся только к следующим этапам."
    )
    return "\n\n".join(lines), rows


ACTION_CODES = {
    "balanced": "0",
    "assault": "1",
    "defend": "2",
    "maneuver": "3",
    "supply": "s",
    "repair": "r",
    "reinforce": "f",
    "accept": "y",
    "decline": "n",
    "withdraw": "x",
}
CODE_ACTIONS = {value: key for key, value in ACTION_CODES.items()}
