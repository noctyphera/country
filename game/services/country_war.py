"""Persistent bilateral country wars, resolved once by the world worker."""

from game.formatting import number
from game.notifications import enqueue
from game.war_loot import personnel_prices, plan_loot
from game.formatting import money

from datetime import timedelta
from sqlalchemy import select, exists, or_, func, case, cast, Numeric
from game.core import GameError, country, power_expression, raw_power_expression, aware
from game.models import Country, CountryWar, Inventory, Unit, GameEvent, AllianceMember, utcnow


from game.services.legacy_country_war import LegacyCountryWarService


async def ensure_equipment_available(session, country_id):
    busy = await session.scalar(
        select(CountryWar.id)
        .where(
            CountryWar.resolved_at.is_(None),
            CountryWar.status == "active",
            or_(CountryWar.attacker_id == country_id, CountryWar.defender_id == country_id),
        )
        .limit(1)
    )
    if busy:
        raise GameError("Во время войны страны нельзя продавать или передавать её технику.")


class CountryWarService(LegacyCountryWarService):
    """Consensual battles; lock countries in ID order before war and inventory rows."""

    async def _force(self, state):
        return {
            "soldiers": state.soldiers,
            **dict(
                (await self.session.execute(select(Unit.kind, Unit.amount).where(Unit.country_id == state.id))).all()
            ),
        }

    def _value_expression(self):
        soldier, _ = personnel_prices(self.rules)
        price = case(
            *[(Unit.kind == key, value) for key, value in self.rules["market"]["unit_prices"].items()], else_=0
        )
        return (
            cast(Country.soldiers, Numeric) * soldier
            + select(func.coalesce(func.sum(cast(Unit.amount, Numeric) * price), 0))
            .where(Unit.country_id == Country.id)
            .correlate(Country)
            .scalar_subquery()
        )

    async def _match_values(self, state):
        p, v, nominal = (
            await self.session.execute(
                select(
                    power_expression(self.rules),
                    self._value_expression(),
                    raw_power_expression(self.rules),
                ).where(Country.id == state.id)
            )
        ).one()
        return int(p), int(v), int(nominal)

    async def _compatible(self, a, b):
        cfg = self.rules["country_war"]
        av = await self._match_values(a)
        bv = await self._match_values(b)
        tolerance = cfg["power_tolerance"]
        return av[2] * (1 - tolerance) <= bv[2] <= av[2] * (1 + tolerance) and min(av[0], bv[0]) >= cfg["minimum_power"]

    async def start(self, tg):
        from game.models import utcnow
        from game.bot.presentation import Callback

        actor = await country(self.session, tg, lock=False)
        now = utcnow()
        cfg = self.rules["country_war"]
        if aware(actor.created_at) > now - timedelta(hours=cfg["new_player_protection_hours"]):
            raise GameError("Страна пока под защитой новичка; вызовы откроются после её окончания.")
        p, _, nominal = await self._match_values(actor)
        if p < cfg["minimum_power"]:
            raise GameError(f"Для вызова нужна эффективная мощь {cfg['minimum_power']}.")
        busy = exists(
            select(CountryWar.id).where(
                CountryWar.resolved_at.is_(None),
                or_(CountryWar.attacker_id == Country.id, CountryWar.defender_id == Country.id),
            )
        )
        own = await self.session.scalar(select(AllianceMember.alliance_id).where(AllianceMember.country_id == actor.id))
        allies = (
            select(AllianceMember.country_id).where(AllianceMember.alliance_id == own)
            if own
            else select(Country.id).where(Country.id == actor.id)
        )
        target_id = await self.session.scalar(
            select(Country.id)
            .where(
                Country.id != actor.id,
                Country.id.not_in(allies),
                ~busy,
                Country.created_at <= now - timedelta(hours=cfg["new_player_protection_hours"]),
                or_(Country.shield_until.is_(None), Country.shield_until <= now),
                or_(Country.war_ready_at.is_(None), Country.war_ready_at <= now),
                power_expression(self.rules) >= cfg["minimum_power"],
                raw_power_expression(self.rules).between(
                    nominal * (1 - cfg["power_tolerance"]), nominal * (1 + cfg["power_tolerance"])
                ),
            )
            .order_by(func.random())
            .limit(1)
        )
        if target_id is None:
            raise GameError("Нет свободного соперника с сопоставимой базовой мощью. Повторите позже.")
        states = {
            s.id: s
            for s in await self.session.scalars(
                select(Country)
                .where(Country.id.in_(sorted([actor.id, target_id])))
                .order_by(Country.id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        }
        actor, target = states[actor.id], states[target_id]
        for state in (actor, target):
            current = await self.session.scalar(
                select(CountryWar.id)
                .where(
                    CountryWar.resolved_at.is_(None),
                    or_(CountryWar.attacker_id == state.id, CountryWar.defender_id == state.id),
                )
                .limit(1)
            )
            if (
                current
                or state.shield_until
                and aware(state.shield_until) > now
                or state.war_ready_at
                and aware(state.war_ready_at) > now
            ):
                raise GameError("Страна сейчас недоступна для вызова.")
        if not await self._compatible(actor, target):
            raise GameError("Армия соперника изменилась. Повторите поиск.")
        memberships = list(
            await self.session.scalars(select(AllianceMember.alliance_id).where(AllianceMember.country_id.in_(states)))
        )
        if len(memberships) == 2 and memberships[0] == memberships[1]:
            raise GameError("Нельзя вызвать участника своего союза.")
        values = {s.id: await self._match_values(s) for s in (actor, target)}
        if max(n for pair in values.values() for n in pair) > 2**63 - 1:
            raise GameError("Статистика армии превышает диапазон БД.")
        expires = now + timedelta(minutes=cfg["invitation_minutes"])
        war = CountryWar(
            attacker_id=actor.id,
            defender_id=target.id,
            attacker_power=values[actor.id][0],
            defender_power=values[target.id][0],
            attacker_army_value=values[actor.id][1],
            defender_army_value=values[target.id][1],
            started_at=now,
            ends_at=expires,
            next_tick_at=expires,
            status="pending",
            battle={
                "version": 2,
                "pending": True,
                "offered_forces": {"a": await self._force(actor), "b": await self._force(target)},
            },
        )
        self.session.add(war)
        await self.session.flush()
        actor.war_ready_at = now + timedelta(minutes=cfg["challenge_cooldown_minutes"])
        text = f"{actor.name} предлагает войну. Мощь: {number(war.attacker_power)} / {number(war.defender_power)}. Бой {cfg['duration_hours']} ч., с приказами и снабжением по этапам. Для начала нужно ваше согласие в течение {cfg['invitation_minutes']} мин."
        buttons = [
            [
                {"text": "Принять вызов", "data": Callback(target.telegram_id, 0, "b", f"{war.id}.0.y").pack()},
                {"text": "Отклонить", "data": Callback(target.telegram_id, 0, "b", f"{war.id}.0.n").pack()},
            ]
        ]
        enqueue(self.session, target.telegram_id, text, buttons)
        for s in (actor, target):
            self.session.add(GameEvent(country_id=s.id, text=text))
        return f"Вызов отправлен стране {target.name}. Ожидаем согласия; армия ещё не участвует в бою."

    async def _locked(self, tg, war_id):
        preliminary = await self.session.get(CountryWar, war_id)
        actor = await country(self.session, tg, lock=False)
        if preliminary is None or actor.id not in {preliminary.attacker_id, preliminary.defender_id}:
            raise GameError("Это не ваша война.")
        ids = sorted([preliminary.attacker_id, preliminary.defender_id])
        states = {
            s.id: s
            for s in await self.session.scalars(
                select(Country)
                .where(Country.id.in_(ids))
                .order_by(Country.id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        }
        war = await self.session.get(CountryWar, war_id, with_for_update=True, populate_existing=True)
        return war, states, ("a" if actor.id == war.attacker_id else "b")

    async def _close_challenge(self, war, states, status, text, now):
        war.status = status
        war.resolved_at = now
        war.next_tick_at = None
        war.report = text
        for s in states.values():
            self.session.add(GameEvent(country_id=s.id, text=text))
            enqueue(self.session, s.telegram_id, text)

    async def withdraw(self, tg, war_id, now=None):
        now = aware(now) if now else utcnow()
        war, states, side = await self._locked(tg, war_id)
        if side != "a":
            raise GameError("Отозвать вызов может только его инициатор.")
        if war.status != "pending" or war.resolved_at:
            raise GameError("Вызов уже обработан.")
        await self._close_challenge(war, states, "cancelled", "Инициатор отозвал вызов. Боя, потерь и добычи нет.", now)
        return war.report

    async def respond(self, tg, war_id, accept, now=None):
        from game.combat import new_battle

        now = aware(now) if now else utcnow()
        war, states, side = await self._locked(tg, war_id)
        if side != "b":
            raise GameError("Ответить на вызов может только приглашённая страна.")
        if war.status != "pending" or war.resolved_at:
            raise GameError("Вызов уже обработан.")
        if aware(war.ends_at) <= now:
            await self._close_challenge(war, states, "expired", "Срок вызова истёк. Война не началась.", now)
            return war.report
        if not accept:
            await self._close_challenge(war, states, "declined", "Вызов отклонён. Потерь и добычи нет.", now)
            return war.report
        a, b = states[war.attacker_id], states[war.defender_id]
        offered = war.battle.get("offered_forces", {})
        current_a, current_b = await self._force(a), await self._force(b)
        if offered and (current_a != offered["a"] or current_b != offered["b"]):
            await self._close_challenge(
                war,
                states,
                "cancelled",
                "Состав армии изменился после вызова. Нужен новый вызов с актуальными условиями.",
                now,
            )
            return war.report
        current_values = [await self._match_values(a), await self._match_values(b)]
        if current_values[0][:2] != (war.attacker_power, war.attacker_army_value) or current_values[1][:2] != (
            war.defender_power,
            war.defender_army_value,
        ):
            await self._close_challenge(
                war, states, "cancelled", "Показатели армии изменились после вызова; нужны актуальные условия.", now
            )
            return war.report
        memberships = list(
            await self.session.scalars(select(AllianceMember.alliance_id).where(AllianceMember.country_id.in_(states)))
        )
        if not await self._compatible(a, b) or len(memberships) == 2 and memberships[0] == memberships[1]:
            await self._close_challenge(
                war, states, "cancelled", "Состав или союз стран изменился; вызов отменён.", now
            )
            return war.report
        cfg = self.rules["country_war"]
        battle = new_battle(await self._force(a), await self._force(b), self.rules, cfg["duration_hours"] * 3600)
        from copy import deepcopy

        battle["settlement"] = deepcopy(cfg)
        battle["loot_rules"] = {
            "country_war": deepcopy(cfg),
            "resources": {
                k: {"price": v["price"], "tradable": v.get("tradable", False)}
                for k, v in self.rules["resources"].items()
            },
        }
        if max(s["initial_raw"] for s in battle["sides"].values()) > 2**63 - 1:
            raise GameError("Армия слишком велика для диапазона БД.")
        war.battle = battle
        war.status = "active"
        war.started_at = now
        war.ends_at = now + timedelta(hours=cfg["duration_hours"])
        war.next_tick_at = now + timedelta(seconds=battle["seconds"])
        for s in (a, b):
            power, value, _ = await self._match_values(s)
            if s.id == a.id:
                war.attacker_power = power
                war.attacker_army_value = value
            else:
                war.defender_power = power
                war.defender_army_value = value
            s.war_ready_at = None
            text = f"Война {a.name} — {b.name} началась по взаимному согласию. Первый этап через {number(battle['seconds'] / 60)} мин. Выберите приказ и подготовьте снабжение в армии."
            self.session.add(GameEvent(country_id=s.id, text=text))
            enqueue(self.session, s.telegram_id, text)
        return "Вызов принят. Началась подготовка первого этапа."

    async def _apply_front_losses(self, state, losses):
        state.soldiers = max(0, state.soldiers - losses.get("soldiers", 0))
        for row in await self.session.scalars(select(Unit).where(Unit.country_id == state.id)):
            row.amount = max(0, row.amount - losses.get(row.kind, 0))

    async def _advance(self, war, states, now):
        from copy import deepcopy
        from game.combat import advance_round, winner_side
        from game.formatting import remaining

        if war.resolved_at or war.status != "active":
            return False
        battle = deepcopy(war.battle)
        advanced = 0
        while battle["round"] < battle["rounds"] and (
            aware(war.started_at) + timedelta(seconds=battle["seconds"] * (battle["round"] + 1)) <= now
            or now >= aware(war.ends_at)
        ):
            for side, cid in [("a", war.attacker_id), ("b", war.defender_id)]:
                live = await self._force(states[cid])
                for key in battle["sides"][side]["force"]:
                    battle["sides"][side]["force"][key] = min(battle["sides"][side]["force"][key], live.get(key, 0))
            losses = advance_round(battle)
            for side, cid in [("a", war.attacker_id), ("b", war.defender_id)]:
                await self._apply_front_losses(states[cid], losses[side])
            advanced += 1
        war.battle = battle
        if battle["round"] >= battle["rounds"]:
            winner = winner_side(battle)
            await self._finish_new(war, states, winner, now)
            return True
        war.next_tick_at = aware(war.started_at) + timedelta(seconds=battle["seconds"] * (battle["round"] + 1))
        if advanced:
            text = f"Война №{war.id}: завершён этап {battle['round']}/{battle['rounds']}. Очки {number(battle['sides']['a']['score'])} / {number(battle['sides']['b']['score'])}. Следующий этап {remaining(war.next_tick_at, now)}."
            for s in states.values():
                self.session.add(GameEvent(country_id=s.id, text=text))
                if battle["cfg"]["notify_rounds"]:
                    enqueue(self.session, s.telegram_id, text)
        return False

    async def _finish_new(self, war, states, side, now):
        battle = war.battle
        cfg = battle.get("settlement", self.rules["country_war"])
        loot_rules = battle.get("loot_rules", self.rules)
        score = f"{number(battle['sides']['a']['score'])} / {number(battle['sides']['b']['score'])}"
        if side is None:
            for s in states.values():
                s.war_ready_at = now + timedelta(hours=cfg["cooldown_hours"])
                s.shield_until = now + timedelta(hours=cfg["draw_shield_hours"])
            war.status = "draw"
            war.report = f"Война №{war.id}: ничья. Очки {score}. Добычи нет; потери этапов сохранены."
        else:
            winner = states[war.attacker_id if side == "a" else war.defender_id]
            loser = states[war.defender_id if side == "a" else war.attacker_id]
            rows = list(
                await self.session.scalars(
                    select(Inventory)
                    .where(Inventory.country_id.in_(states))
                    .order_by(Inventory.country_id, Inventory.resource)
                    .execution_options(populate_existing=True)
                )
            )
            bykey = {(r.country_id, r.resource): r for r in rows}
            value = war.attacker_army_value if side == "a" else war.defender_army_value
            cash, loot, total, cap = plan_loot(
                loser.money, {r.resource: r.amount for r in rows if r.country_id == loser.id}, value, loot_rules
            )
            cash = min(cash, 2**63 - 1 - winner.money)
            winner.money += cash
            loser.money -= cash
            for key, n in list(loot.items()):
                target = bykey.get((winner.id, key))
                n = min(n, 2**63 - 1 - (target.amount if target else 0))
                loot[key] = n
                bykey[(loser.id, key)].amount -= n
                if target:
                    target.amount += n
                elif n:
                    self.session.add(Inventory(country_id=winner.id, resource=key, amount=n))
            total = cash + sum(n * loot_rules["resources"][key]["price"] for key, n in loot.items())
            winner.war_ready_at = now + timedelta(hours=cfg["cooldown_hours"])
            loser.shield_until = now + timedelta(hours=cfg["shield_hours"])
            war.winner_id = winner.id
            war.status = "resolved"
            war.report = f"Победа: {winner.name}. Очки {score}. Добыча {money(cash)} и ресурсы; общая стоимость {money(total)}. Потолок по армии на начало боя: {money(cap)}. Итог определён составом, приказами и снабжением, без финального броска."
            from game.services.business import damage_business

            war.report += await damage_business(self.session, self.rules, loser, now)
        loss_lines = []
        for key, cid in (("a", war.attacker_id), ("b", war.defender_id)):
            loss_lines.append(
                states[cid].name
                + ": "
                + ", ".join(
                    war.battle["cfg"]["roles"][role]["name"] + " −" + number(n)
                    for role, n in war.battle["sides"][key]["losses"].items()
                )
            )
        war.report += "\nПотери: " + "; ".join(loss_lines) + "."
        war.resolved_at = now
        war.next_tick_at = None
        for s in states.values():
            self.session.add(GameEvent(country_id=s.id, text=war.report))
            enqueue(self.session, s.telegram_id, war.report)

    async def command(self, tg, war_id, phase, action, now=None):
        from copy import deepcopy
        from game.combat import supply_topup, repair_cost, reinforce
        from game.core import spend
        from game.formatting import price_text

        now = aware(now) if now else utcnow()
        war, states, side = await self._locked(tg, war_id)
        if war.status != "active" or war.battle.get("version") != 2:
            raise GameError("Эта война не принимает боевые действия.")
        await self._advance(war, states, now)
        if war.resolved_at:
            return "Война уже завершилась. " + war.report
        if phase != war.battle["round"]:
            return "Этап уже сменился. Приказ не применён задним числом; проверьте новое меню."
        battle = deepcopy(war.battle)
        own = battle["sides"][side]
        actor = states[war.attacker_id if side == "a" else war.defender_id]
        if action in battle["cfg"]["tactics"]:
            own["order"] = action
            result = (
                "Приказ для ближайшего этапа: "
                + battle["cfg"]["tactics"][action]["name"]
                + ". Противник увидит его только после этапа."
            )
        elif action == "supply":
            resources = supply_topup(own, battle)
            if not resources:
                raise GameError("Фронт уже снабжён на ближайшие этапы.")
            await spend(self.session, actor, resources=resources)
            for k, n in resources.items():
                own["supplies"][k] = own["supplies"].get(k, 0) + n
            result = "Снабжение отправлено: " + price_text({"cost": resources}, self.rules) + "."
        elif action == "repair":
            if own["repair_for"] == phase:
                raise GameError("Ремонт и медпомощь на этот этап уже оплачены.")
            resources = repair_cost(own, battle)
            if not resources:
                raise GameError("На фронте больше нет войск.")
            await spend(self.session, actor, resources=resources)
            own["repair_for"] = phase
            result = "Ремонт и медпомощь подготовлены: потери ближайшего этапа уменьшатся."
        elif action == "reinforce":
            added = reinforce(own, battle, await self._force(actor))
            if not added:
                raise GameError(
                    "Нет подходящего резерва или исчерпан лимит подкреплений. Сначала наберите солдат или создайте технику."
                )
            result = (
                "Подкрепление включено в фронт: "
                + ", ".join(f"{self.rules['combat']['roles'][k]['name']} × {number(n)}" for k, n in added.items())
                + "."
            )
        else:
            raise GameError("Неизвестное боевое действие.")
        war.battle = battle
        return result

    async def resolve(self, now=None):
        now = aware(now) if now else utcnow()
        # Legacy and new fights share one transaction: acquire the complete owner
        # set first, so an old battle cannot invert the order of a new battle.
        due_ids = (
            select(CountryWar.attacker_id)
            .where(CountryWar.resolved_at.is_(None), or_(CountryWar.ends_at <= now, CountryWar.next_tick_at <= now))
            .union(
                select(CountryWar.defender_id).where(
                    CountryWar.resolved_at.is_(None), or_(CountryWar.ends_at <= now, CountryWar.next_tick_at <= now)
                )
            )
        )
        await self.session.execute(
            select(Country.id).where(Country.id.in_(due_ids)).order_by(Country.id).with_for_update(key_share=True)
        )
        count = await super().resolve(now)
        due = list(
            await self.session.scalars(
                select(CountryWar)
                .where(
                    CountryWar.resolved_at.is_(None),
                    CountryWar.battle["version"].as_integer() == 2,
                    or_(CountryWar.next_tick_at <= now, CountryWar.ends_at <= now),
                )
                .order_by(CountryWar.next_tick_at, CountryWar.id)
                .limit(self.rules["country_war"]["batch_size"])
            )
        )
        ids = sorted({cid for w in due for cid in (w.attacker_id, w.defender_id)})
        states = (
            {
                s.id: s
                for s in await self.session.scalars(
                    select(Country)
                    .where(Country.id.in_(ids))
                    .order_by(Country.id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            }
            if ids
            else {}
        )
        for pending in due:
            war = await self.session.get(CountryWar, pending.id, with_for_update=True, populate_existing=True)
            if war.resolved_at:
                continue
            pair = {cid: states[cid] for cid in (war.attacker_id, war.defender_id)}
            if war.status == "pending" and aware(war.ends_at) <= now:
                await self._close_challenge(war, pair, "expired", "Срок вызова истёк. Война не началась.", now)
                count += 1
            elif war.status == "active":
                count += int(await self._advance(war, pair, now))
        return count
