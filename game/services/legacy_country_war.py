"""Compatibility settlement for country wars already active before migration 0010."""

from game.war_loot import personnel_prices, plan_loot
from game.formatting import money

import random
import math
from datetime import timedelta
from sqlalchemy import select, func, case, cast, Numeric
from game.models import Country, CountryWar, Inventory, Unit, GameEvent, utcnow


class LegacyCountryWarService:
    def __init__(self, session, rules, rng=None):
        self.session, self.rules = session, rules
        self.rng = rng or random.SystemRandom()

    async def army_values(self, states):
        soldier, spy = personnel_prices(self.rules)
        unit_price = case(
            *[(Unit.kind == key, value) for key, value in self.rules["market"]["unit_prices"].items()], else_=0
        )
        equipment = dict(
            (
                await self.session.execute(
                    select(Unit.country_id, func.sum(cast(Unit.amount, Numeric) * unit_price))
                    .where(Unit.country_id.in_(states))
                    .group_by(Unit.country_id)
                )
            ).all()
        )
        return {cid: c.soldiers * soldier + c.spies * spy + int(equipment.get(cid, 0)) for cid, c in states.items()}

    async def resolve(self, now=None):
        now = now or utcnow()
        cfg = self.rules["country_war"]
        due = list(
            await self.session.scalars(
                select(CountryWar)
                .where(
                    CountryWar.resolved_at.is_(None),
                    CountryWar.ends_at <= now,
                    CountryWar.battle["version"].as_integer().is_(None),
                )
                .order_by(CountryWar.id)
                .limit(cfg["batch_size"])
            )
        )
        ids = sorted({cid for w in due for cid in (w.attacker_id, w.defender_id)})
        if not ids:
            return 0
        states = {
            c.id: c
            for c in await self.session.scalars(
                select(Country)
                .where(Country.id.in_(ids))
                .order_by(Country.id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        }
        count = 0
        for pending in due:
            w = await self.session.scalar(
                select(CountryWar)
                .where(CountryWar.id == pending.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if w.resolved_at:
                continue
            chance = 0.5 + cfg["strength_advantage"] * (w.attacker_power - w.defender_power) / max(
                1, w.attacker_power + w.defender_power
            )
            winner = states[w.attacker_id if self.rng.random() < chance else w.defender_id]
            loser = states[w.defender_id if winner.id == w.attacker_id else w.attacker_id]
            stocks = list(
                await self.session.scalars(
                    select(Inventory)
                    .where(Inventory.country_id.in_([winner.id, loser.id]))
                    .order_by(Inventory.country_id, Inventory.resource)
                )
            )
            bykey = {(r.country_id, r.resource): r for r in stocks}
            army_value = w.attacker_army_value if winner.id == w.attacker_id else w.defender_army_value
            loot, resource_loot, loot_value, loot_cap = plan_loot(
                loser.money, {r.resource: r.amount for r in stocks if r.country_id == loser.id}, army_value, self.rules
            )
            loot = min(loot, 2**63 - 1 - winner.money)
            resource_loot = {
                key: min(amount, 2**63 - 1 - (bykey[(winner.id, key)].amount if (winner.id, key) in bykey else 0))
                for key, amount in resource_loot.items()
            }
            loot_value = loot + sum(
                amount * self.rules["resources"][key]["price"] for key, amount in resource_loot.items()
            )
            loser.money -= loot
            winner.money += loot
            for key, amount in resource_loot.items():
                bykey[(loser.id, key)].amount -= amount
                target = bykey.get((winner.id, key))
                if target is None:
                    self.session.add(Inventory(country_id=winner.id, resource=key, amount=amount))
                else:
                    target.amount += amount
            for c in (winner, loser):
                for field in ("soldiers", "spies"):
                    amount = getattr(c, field)
                    setattr(
                        c,
                        field,
                        amount
                        - min(
                            amount,
                            math.floor(amount * cfg["loss_share"])
                            + int(self.rng.random() < (amount * cfg["loss_share"]) % 1),
                        ),
                    )
            for unit in await self.session.scalars(select(Unit).where(Unit.country_id.in_([winner.id, loser.id]))):
                exact = unit.amount * cfg["loss_share"]
                unit.amount -= min(unit.amount, math.floor(exact) + int(self.rng.random() < exact % 1))
            winner.war_ready_at = now + timedelta(hours=cfg["cooldown_hours"])
            loser.shield_until = now + timedelta(hours=cfg["shield_hours"])
            w.resolved_at = now
            w.status = "resolved"
            w.winner_id = winner.id
            w.report = f"Победа: {winner.name}. Денежная добыча {money(loot)}; ресурсы переданы на склад. Общая стоимость добычи: {money(loot_value)}. Потолок по армии на начало боя: {money(loot_cap)}. Потери обеих сторон около {cfg['loss_share']:.0%}."
            for c in (winner, loser):
                self.session.add(GameEvent(country_id=c.id, text=w.report))
            count += 1
        return count
