"""Shared battle rules applied to alliance equipment and attributable losses."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import math
from sqlalchemy import case, func, select, Numeric, cast
from game.combat import (
    formation_sql,
    new_battle,
    advance_round,
    winner_side,
    supply_topup,
    reinforce,
    alliance_action_cost,
    raw,
    balanced_alliance_force,
)
from game.core import country, GameError, aware
from game.formatting import money, number
from game.models import AllianceMember, AllianceUnit, War, utcnow, Country
from game.notifications import enqueue


class AllianceBattleMixin:
    def _formation_expression(self):
        values = {"soldiers": 0}
        for key, spec in self.rules["units"].items():
            values[key] = func.coalesce(
                func.sum(case((AllianceUnit.kind == key, cast(AllianceUnit.amount, Numeric) * spec["power"]), else_=0)),
                0,
            )
        return formation_sql(values, self.rules, True)

    async def _roster(self, alliance_id):
        rows = (
            await self.session.execute(
                select(AllianceUnit.kind, func.sum(AllianceUnit.amount))
                .where(AllianceUnit.alliance_id == alliance_id)
                .group_by(AllianceUnit.kind)
            )
        ).all()
        return {key: int(amount) for key, amount in rows}

    async def _make_battle(self, attacker, defender, duration):
        a = await self._roster(attacker.id)
        b = await self._roster(defender.id) if defender else balanced_alliance_force(a, self.rules)
        battle = new_battle(a, b, self.rules, duration, True)
        battle["values"] = {
            "a": sum(a.get(k, 0) * v for k, v in self.rules["market"]["unit_prices"].items()),
            "b": sum(b.get(k, 0) * v for k, v in self.rules["market"]["unit_prices"].items()),
        }
        battle["reward_rules"] = {
            k: self.cfg[k] for k in ("npc_reward_fraction", "real_loot_fraction", "real_loot_equipment_cap")
        }
        if defender is None:
            battle["npc_orders"] = [self.rng.choice(list(battle["cfg"]["tactics"])) for _ in range(battle["rounds"])]
        return battle

    async def _battle_notice(self, ids, text):
        await self._notify(ids, text)
        for tg in await self.session.scalars(
            select(Country.telegram_id)
            .join(AllianceMember, AllianceMember.country_id == Country.id)
            .where(AllianceMember.alliance_id.in_(ids))
        ):
            enqueue(self.session, tg, text)

    async def _alliance_losses(self, aid, losses):
        rows = list(
            await self.session.scalars(
                select(AllianceUnit)
                .where(AllianceUnit.alliance_id == aid)
                .order_by(AllianceUnit.contributor_country_id, AllianceUnit.kind)
            )
        )
        for role, lost in losses.items():
            candidates = [r for r in rows if r.kind == role and r.amount > 0]
            total = sum(r.amount for r in candidates)
            lost = min(lost, total)
            if not lost:
                continue
            portions = {r.contributor_country_id: lost * r.amount // total for r in candidates}
            remaining = lost - sum(portions.values())
            order = sorted(candidates, key=lambda r: (-(lost * r.amount % total), r.contributor_country_id))
            for row in order[:remaining]:
                portions[row.contributor_country_id] += 1
            for row in candidates:
                row.amount -= portions[row.contributor_country_id]

    async def _advance_alliance(self, war, alliances, now):
        battle = deepcopy(war.battle)
        advanced = 0
        while battle["round"] < battle["rounds"] and (
            aware(war.started_at) + timedelta(seconds=battle["seconds"] * (battle["round"] + 1)) <= now
            or now >= aware(war.ends_at)
        ):
            for side, aid in [("a", war.attacker_id), ("b", war.defender_id)]:
                if aid is None:
                    npc = battle["sides"][side]
                    npc["order"] = battle["npc_orders"][battle["round"]]
                    for key, n in supply_topup(npc, battle).items():
                        npc["supplies"][key] = npc["supplies"].get(key, 0) + n
                else:
                    live = await self._roster(aid)
                    for key in battle["sides"][side]["force"]:
                        battle["sides"][side]["force"][key] = min(battle["sides"][side]["force"][key], live.get(key, 0))
            losses = advance_round(battle)
            for side, aid in [("a", war.attacker_id), ("b", war.defender_id)]:
                if aid is not None:
                    await self._alliance_losses(aid, losses[side])
            advanced += 1
        war.battle = battle
        if battle["round"] >= battle["rounds"]:
            await self._finish_alliance(war, alliances, now)
            return True
        war.next_tick_at = aware(war.started_at) + timedelta(seconds=battle["seconds"] * (battle["round"] + 1))
        if advanced and battle["cfg"]["notify_rounds"]:
            await self._battle_notice(
                [aid for aid in (war.attacker_id, war.defender_id) if aid is not None],
                f"Война союза №{war.id}: этап {battle['round']}/{battle['rounds']} завершён. Очки {number(battle['sides']['a']['score'])} / {number(battle['sides']['b']['score'])}. Приказы и снабжение доступны главе.",
            )
        return False

    async def _finish_alliance(self, war, alliances, now):
        side = winner_side(war.battle)
        winner = alliances.get(war.attacker_id if side == "a" else war.defender_id) if side else None
        reward = 0
        if winner:
            cfg = war.battle["reward_rules"]
            cap = math.floor(Decimal(war.battle["values"][side]) * Decimal(str(cfg["real_loot_equipment_cap"])))
            if war.defender_id is None:
                reward = math.floor(Decimal(war.battle["values"][side]) * Decimal(str(cfg["npc_reward_fraction"])))
            else:
                loser = alliances[war.defender_id if side == "a" else war.attacker_id]
                reward = min(cap, math.floor(Decimal(loser.money) * Decimal(str(cfg["real_loot_fraction"]))))
                reward = min(reward, 2**63 - 1 - winner.money)
                loser.money -= reward
            reward = min(reward, 2**63 - 1 - winner.money)
            winner.money += reward
        war.reward = reward
        war.status = "resolved"
        war.resolved_at = now
        war.next_tick_at = None
        war.winner_id = winner.id if winner else None
        winner_name = winner.name if winner else (war.opponent_name if side else "ничья")
        score = f"{number(war.battle['sides']['a']['score'])} / {number(war.battle['sides']['b']['score'])}"
        war.report = f"Война завершена: {winner_name}. Очки {score}. Награда в общак {money(reward)}. Техника теряется только в этапах; полное списание армии победителя отменено."
        await self._battle_notice([aid for aid in (war.attacker_id, war.defender_id) if aid is not None], war.report)

    async def battle_command(self, tg, war_id, phase, action, now=None):
        now = aware(now) if now else utcnow()
        nation = await country(self.session, tg)
        member = await self._membership(nation.id)
        preliminary = await self.session.get(War, war_id)
        if preliminary is None or member.alliance_id not in {preliminary.attacker_id, preliminary.defender_id}:
            raise GameError("Это не война вашего союза.")
        ids = [aid for aid in (preliminary.attacker_id, preliminary.defender_id) if aid is not None]
        alliances = await self._lock_alliances(ids)
        own = alliances[member.alliance_id]
        if own.leader_country_id != nation.id:
            raise GameError("Боевые приказы союза отдаёт глава.")
        war = await self.session.get(War, war_id, with_for_update=True, populate_existing=True)
        if war.status != "active" or war.battle.get("version") != 2:
            raise GameError("Война не принимает действия.")
        await self._advance_alliance(war, alliances, now)
        if war.status != "active":
            return war.report
        if phase != war.battle["round"]:
            return "Этап уже сменился. Действие не применено задним числом."
        battle = deepcopy(war.battle)
        side = "a" if own.id == war.attacker_id else "b"
        state = battle["sides"][side]
        cost = 0
        if action in battle["cfg"]["tactics"]:
            state["order"] = action
            result = "Приказ союза: " + battle["cfg"]["tactics"][action]["name"] + "."
        elif action == "supply":
            resources = supply_topup(state, battle)
            if not resources:
                raise GameError("Запас фронта уже достаточен.")
            cost = alliance_action_cost(state, battle, "supply")
            for key, n in resources.items():
                state["supplies"][key] = state["supplies"].get(key, 0) + n
            result = "Снабжение союза подготовлено."
        elif action == "repair":
            if state["repair_for"] == phase:
                raise GameError("Ремонт на этот этап уже подготовлен.")
            if raw(state["force"], battle["powers"]) <= 0:
                raise GameError("На фронте нет техники.")
            cost = alliance_action_cost(state, battle, "repair")
            state["repair_for"] = phase
            result = "Ремонт на ближайший этап подготовлен."
        elif action == "reinforce":
            added = reinforce(state, battle, await self._roster(own.id))
            if not added:
                raise GameError("Нет новой переданной техники либо исчерпан резерв подкреплений.")
            result = "Новая переданная техника отправлена на фронт."
        else:
            raise GameError("Неизвестное действие.")
        if own.money < cost:
            raise GameError("В общаке недостаточно денег: нужно " + money(cost) + ".")
        own.money -= cost
        war.battle = battle
        return result + (" Расход общака: " + money(cost) + "." if cost else "")
