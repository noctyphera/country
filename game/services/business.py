"""Business operations. Country-first locks; settle old rates before every change."""

from datetime import timedelta
from decimal import Decimal
import math
from sqlalchemy import select, func
from game.models import Business, BusinessEquipment, BusinessShipment, Country, GameEvent, utcnow
from game.core import GameError, country, spend, checked_credit, positive_quantity, aware
from game.business import (
    dec,
    staff_required,
    slots,
    warehouse_capacity,
    level_cost,
    department_cost,
    warehouse_cost,
    equipment_cost,
    equipment_upgrade_cost,
    training_price,
    rates,
    MAX_AMOUNT,
    delivery_seconds,
)
from game.business_formatting import money, number, duration_hours


STATUS = {
    "running": "🟢 Работает",
    "staff": "👥 Нет работников",
    "salary": "💸 Не оплачена зарплата",
    "tax": "🧾 Просрочены налоги",
    "war": "🛠 Восстановление после войны",
}


def current_status(b, now):
    if b.blocked_until and aware(b.blocked_until) > now:
        return "war"
    if aware(b.tax_due_at) <= now:
        return "tax"
    if not b.workers:
        return "staff"
    if b.salary_reserve <= 0:
        return "salary"
    return "running"


class BusinessService:
    def __init__(self, session, rules, expected_revision=None, now=None):
        self.session, self.rules = session, rules
        self.cfg = rules["business"]
        self.expected_revision = expected_revision
        self.now = aware(now or utcnow())

    async def context(self, tg, required=True):
        c = await country(self.session, tg)
        b = await self.session.get(Business, c.id, populate_existing=True)
        if self.expected_revision is not None and (b.revision if b else 0) != self.expected_revision:
            raise GameError("Бизнес уже изменился. Откройте действие заново, чтобы увидеть актуальный расчёт.")
        if b:
            from game.business_tick import settle_businesses

            await self.session.flush()
            await settle_businesses(self.session, self.rules, self.now, c.id)
            b = await self.session.get(Business, c.id, with_for_update=True, populate_existing=True)
            if self.expected_revision is not None and b.revision != self.expected_revision:
                raise GameError("Штат бизнеса изменился. Откройте действие заново для актуальной стоимости.")
        elif required:
            raise GameError("Сначала купите лицензию в разделе «Прочее → Бизнес».")
        return c, b

    async def equipment(self, cid):
        return list(
            await self.session.scalars(
                select(BusinessEquipment).where(BusinessEquipment.country_id == cid).order_by(BusinessEquipment.kind)
            )
        )

    async def view(self, tg):
        c, b = await self.context(tg, False)
        eq = await self.equipment(c.id) if b else []
        deliveries = (
            list(
                await self.session.scalars(
                    select(BusinessShipment)
                    .where(BusinessShipment.country_id == c.id, BusinessShipment.delivered_at.is_(None))
                    .order_by(BusinessShipment.arrives_at, BusinessShipment.id)
                )
            )
            if b
            else []
        )
        return {
            "country": c,
            "business": b,
            "equipment": eq,
            "deliveries": deliveries,
            "rates": rates(b, eq, self.rules) if b else None,
            "now": self.now,
        }

    async def free_land(self, c):
        from game.core import used_land_expression

        return c.land - int(
            await self.session.scalar(select(used_land_expression(self.rules)).where(Country.id == c.id))
        )

    def touch(self, b):
        b.revision += 1
        b.status = current_status(b, self.now)
        if b.salary_reserve > 0:
            b.salary_exhausted_at = b.next_resign_at = None
            b.resignation_carry = 0

    async def pay(self, c, spec):
        if spec["money"] > MAX_AMOUNT or any(x > MAX_AMOUNT for x in spec.get("cost", {}).values()):
            raise GameError("Стоимость превышает поддерживаемый денежный диапазон.")
        if spec.get("land", 0) > await self.free_land(c):
            raise GameError(
                "Не хватает свободной территории. Нужно ещё " + number(spec["land"]) + ". Расширьте страну."
            )
        await spend(self.session, c, spec["money"], spec.get("cost", {}))

    async def open(self, tg):
        c, b = await self.context(tg, False)
        if b:
            raise GameError("У страны уже есть бизнес.")
        if c.stage < self.cfg["license_stage"]:
            stage = self.rules["stages"]["levels"][self.cfg["license_stage"]]["name"]
            raise GameError("Для лицензии нужна стадия «" + stage + "».")
        await self.pay(c, {"money": self.cfg["license_money"], "land": self.cfg["license_land"]})
        b = Business(
            country_id=c.id,
            land_reserved=self.cfg["license_land"],
            tax_due_at=self.now + timedelta(hours=self.cfg["tax_period_hours"]),
            last_settled_at=self.now,
            created_at=self.now,
        )
        self.session.add(b)
        await self.session.flush()
        self.session.add(
            GameEvent(
                country_id=c.id,
                text="🏢 Получена лицензия бизнеса. Выделены земля и участок под снабжение. Для начала работы нужны сотрудники и зарплатный резерв.",
            )
        )
        return "🏢 Лицензия куплена! Нанять штат и оплатить зарплату можно в меню бизнеса."

    async def hire(self, tg, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        maximum = staff_required(b.level + 1, self.cfg)
        if b.workers + quantity > maximum:
            raise GameError(
                "Можно подготовить штат не более чем для следующего уровня: " + number(maximum) + " человек."
            )
        if b.workers + quantity > c.population - self.cfg["minimum_free_civilians"]:
            raise GameError(
                "Недостаточно свободных граждан. Вне бизнеса должно оставаться не меньше "
                + number(self.cfg["minimum_free_civilians"])
                + "."
            )
        await spend(self.session, c, training_price(self.cfg) * quantity)
        b.workers += quantity
        self.touch(b)
        return (
            "🎓 Обучены и наняты: " + number(quantity) + ". Работники остаются гражданами, но недоступны для призыва."
        )

    async def fire(self, tg, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        if quantity > b.workers:
            raise GameError("В бизнесе меньше сотрудников.")
        b.workers -= quantity
        b.resignation_carry = 0
        self.touch(b)
        return (
            "👥 Освобождены: " + number(quantity) + ". Обучение не возвращается; зарплатный резерв остаётся в бизнесе."
        )

    async def payroll(self, tg, hours):
        hours = int(hours) if isinstance(hours, str) and hours.isdecimal() else hours
        c, b = await self.context(tg)
        maximum = (
            self.cfg["salary_extended_hours"] if b.departments.get("operations") else self.cfg["salary_advance_hours"]
        )
        options = set(self.cfg["salary_options"]) | (
            {self.cfg["salary_extended_hours"]} if b.departments.get("operations") else set()
        )
        if isinstance(hours, bool) or hours not in options:
            raise GameError("Выберите срок кнопкой из меню зарплат.")
        r = rates(b, await self.equipment(c.id), self.rules)
        if r["wages"] <= 0:
            raise GameError("Сначала наймите работников.")
        if b.salary_reserve / r["wages"] + hours > maximum + Decimal("0.001"):
            raise GameError(
                "Оплата превысит резерв на "
                + number(maximum)
                + " часов. Выберите меньший срок или дождитесь расхода резерва."
            )
        amount = math.ceil(r["wages"] * hours)
        await spend(self.session, c, amount)
        b.salary_reserve += amount
        self.touch(b)
        return (
            "💵 В зарплатный резерв внесено "
            + money(amount)
            + ". Из него оплачиваются все нанятые сотрудники, в том числе во время остановок."
        )

    async def taxes(self, tg):
        c, b = await self.context(tg)
        if b.tax_reserve <= 0 and aware(b.tax_due_at) > self.now:
            raise GameError("Налогов к оплате пока нет.")
        paid = b.tax_reserve
        b.tax_reserve = Decimal(0)
        b.tax_due_at = self.now + timedelta(hours=self.cfg["tax_period_hours"])
        self.touch(b)
        return (
            "🧾 Налоги оплачены из резерва: "
            + money(paid)
            + ". Следующий срок через "
            + number(self.cfg["tax_period_hours"])
            + " ч."
        )

    async def claim(self, tg):
        c, b = await self.context(tg)
        amount = math.floor(b.cash)
        if amount <= 0:
            raise GameError("Касса пока пуста. Дождитесь следующего начисления.")
        checked_credit(c, amount)
        b.cash -= amount
        self.touch(b)
        return "💰 Из кассы получено " + money(amount) + ". Налоговый и зарплатный резервы сохранены."

    async def department(self, tg, kind):
        c, b = await self.context(tg)
        if kind not in self.cfg["departments"]:
            raise GameError("Неизвестный отдел.")
        if b.departments.get(kind):
            raise GameError("Этот отдел на текущем уровне уже открыт.")
        await self.pay(c, department_cost(b.level, kind, self.cfg))
        b.departments = {**b.departments, kind: True}
        self.touch(b)
        return "✅ Открыт отдел: " + self.cfg["departments"][kind]["name"] + "."

    async def core_departments(self, tg):
        c, b = await self.context(tg)
        missing = [k for k, s in self.cfg["departments"].items() if s["required"] and not b.departments.get(k)]
        if not missing:
            raise GameError("Все обязательные отделы уже открыты.")
        await self.pay(c, {"money": sum(department_cost(b.level, k, self.cfg)["money"] for k in missing)})
        b.departments = {**b.departments, **dict.fromkeys(missing, True)}
        self.touch(b)
        return "✅ Открыты все недостающие обязательные отделы."

    async def upgrade(self, tg):
        c, b = await self.context(tg)
        missing = [s["name"] for k, s in self.cfg["departments"].items() if s["required"] and not b.departments.get(k)]
        if missing:
            raise GameError("Сначала откройте обязательные отделы: " + ", ".join(missing) + ".")
        needed = staff_required(b.level + 1, self.cfg)
        hired = max(0, needed - b.workers)
        if max(b.workers, needed) > c.population - self.cfg["minimum_free_civilians"]:
            raise GameError("Для нового штата не хватает свободного населения.")
        spec = level_cost(b.level, self.cfg)
        spec["money"] += hired * training_price(self.cfg)
        await self.pay(c, spec)
        b.workers += hired
        b.level += 1
        b.land_reserved += spec["land"]
        b.departments = {}
        self.touch(b)
        return f"🏢 Бизнес повышен до уровня {b.level}! Подготовлено новых работников: {number(hired)}. Оборудование, технологии, склад и запасы сохранены. Отделы нового уровня нужно открыть заново."

    async def capacity(self, b, quantity):
        pending = await self.session.scalar(
            select(func.coalesce(func.sum(BusinessShipment.amount), 0)).where(
                BusinessShipment.country_id == b.country_id, BusinessShipment.delivered_at.is_(None)
            )
        )
        if b.kits + int(pending) + quantity > warehouse_capacity(b.warehouse_level, self.cfg):
            raise GameError(
                "Не хватает места на складе бизнеса. Учтены комплекты в пути. Расширьте склад или уменьшите количество."
            )

    async def craft_kits(self, tg, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        await self.capacity(b, quantity)
        await self.pay(c, {"money": 0, "cost": {k: v * quantity for k, v in self.cfg["kit_craft_cost"].items()}})
        b.kits += quantity
        self.touch(b)
        return "📦 Изготовлено комплектов снабжения: " + number(quantity) + ". Они находятся на складе бизнеса."

    async def order(self, tg, kind, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        spec = self.cfg["deliveries"].get(kind)
        if not spec:
            raise GameError("Неизвестный способ поставки.")
        if quantity < spec["minimum"]:
            raise GameError("Минимальный заказ: " + number(spec["minimum"]) + " комплектов.")
        await self.capacity(b, quantity)
        pending = await self.session.scalar(
            select(func.count())
            .select_from(BusinessShipment)
            .where(BusinessShipment.country_id == c.id, BusinessShipment.delivered_at.is_(None))
        )
        seconds = delivery_seconds(spec)
        if seconds and pending >= self.cfg["pending_deliveries"]:
            raise GameError("Слишком много поставок в пути. Дождитесь ближайшей доставки.")
        price = spec["price"] * quantity
        if price > MAX_AMOUNT:
            raise GameError("Сумма заказа превышает денежный диапазон.")
        await spend(self.session, c, price)
        self.session.add(
            BusinessShipment(
                country_id=c.id,
                kind=kind,
                amount=quantity,
                price=price,
                created_at=self.now,
                arrives_at=self.now + timedelta(seconds=seconds),
                delivered_at=None if seconds else self.now,
            )
        )
        if not seconds:
            b.kits += quantity
        self.touch(b)
        return (
            "🚚 Заказано "
            + number(quantity)
            + " комплектов за "
            + money(price)
            + (". Доставка через " + duration_hours(Decimal(seconds) / 3600) if seconds else ". Уже на складе бизнеса.")
        )

    async def warehouse_upgrade(self, tg):
        c, b = await self.context(tg)
        spec = warehouse_cost(b.warehouse_level, self.cfg)
        await self.pay(c, spec)
        b.warehouse_level += 1
        b.land_reserved += spec["land"]
        self.touch(b)
        return (
            "🏗 Склад бизнеса расширен. Вместимость: "
            + number(warehouse_capacity(b.warehouse_level, self.cfg))
            + " комплектов."
        )

    async def buy_equipment(self, tg, kind, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        eq = await self.equipment(c.id)
        if sum(x.amount for x in eq) + quantity > slots(b.level, self.cfg):
            raise GameError("Не хватает мест для оборудования. Повышение бизнеса открывает новые места.")
        item = next((x for x in eq if x.kind == kind), None)
        spec = equipment_cost(
            b.level,
            kind,
            quantity,
            self.cfg,
            item.production_level if item else 1,
            item.efficiency_level if item else 1,
        )
        await self.pay(c, spec)
        if not item:
            item = BusinessEquipment(country_id=c.id, kind=kind, amount=0, invested_total=0)
            self.session.add(item)
        item.amount += quantity
        item.invested_total += spec["money"]
        self.touch(b)
        return "⚙ Оборудование куплено: " + number(quantity) + ". Доход и потребление энергии обновлены."

    async def upgrade_equipment(self, tg, kind, axis):
        c, b = await self.context(tg)
        item = await self.session.get(BusinessEquipment, (c.id, kind))
        if not item or item.amount <= 0:
            raise GameError("Сначала купите это оборудование.")
        if axis not in {"production", "efficiency"}:
            raise GameError("Неизвестная технология оборудования.")
        spec = equipment_upgrade_cost(b.level, item, axis, self.cfg)
        await self.pay(c, spec)
        item.invested_total += spec["money"]
        setattr(item, axis + "_level", getattr(item, axis + "_level") + 1)
        self.touch(b)
        return (
            "✅ Улучшена "
            + ("производительность" if axis == "production" else "энергоэффективность")
            + " всех установок этого типа."
        )

    async def production(self, tg, kind):
        return await self.upgrade_equipment(tg, kind, "production")

    async def sell_equipment(self, tg, kind, quantity):
        positive_quantity(quantity, self.rules)
        c, b = await self.context(tg)
        item = await self.session.get(BusinessEquipment, (c.id, kind))
        if not item or quantity > item.amount:
            raise GameError("Недостаточно установок этого типа.")
        basis = int(item.invested_total) * quantity // item.amount
        payment = math.floor(basis * dec(self.cfg["equipment_resale_share"]))
        checked_credit(c, payment)
        item.amount -= quantity
        item.invested_total -= basis
        self.touch(b)
        return (
            "♻ Освобождены места: "
            + number(quantity)
            + ". Возвращено "
            + money(payment)
            + " из фактически оплаченных денег; ресурсы не возвращаются."
        )

    async def efficiency(self, tg, kind):
        return await self.upgrade_equipment(tg, kind, "efficiency")


async def damage_business(session, rules, state, at):
    """Additional business damage; never increases an opponent's loot budget."""
    b = await session.get(Business, state.id)
    if not b:
        return ""
    from game.business_tick import settle_businesses

    await session.flush()
    await settle_businesses(session, rules, at, state.id)
    b = await session.get(Business, state.id, with_for_update=True, populate_existing=True)
    if b.departments.get("security"):
        return " 🛡 Отдел безопасности полностью защитил бизнес от дополнительного ущерба."
    cfg = rules["business"]
    loss = math.floor(
        min(b.cash * dec(cfg["war_cash_loss_share"]), rates(b, [], rules)["base"] * cfg["war_cash_loss_cap_hours"])
    )
    b.cash -= loss
    until = aware(at) + timedelta(hours=cfg["war_downtime_hours"])
    b.blocked_until = max(aware(b.blocked_until), until) if b.blocked_until else until
    b.revision += 1
    b.status = "war"
    return (
        " 🏢 Бизнес проигравшего потерял "
        + money(loss)
        + f" из кассы и остановлен на {cfg['war_downtime_hours']} ч.; налоговый и зарплатный резервы сохранены."
    )
