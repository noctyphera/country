"""Optional progression systems. Caller owns transaction; every mutation locks the country."""

from decimal import Decimal
from datetime import timedelta
import math
import random
from sqlalchemy import select, func, delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from game.models import (
    ExtraState,
    Collection,
    CryptoMarket,
    BankDeposit,
    Building,
    GameEvent,
    CryptoTrade,
    CaseOpening,
    utcnow,
)
from game.core import country, spend, add_resource, add_unit, positive_quantity, GameError, aware, checked_credit
from game.formatting import number, money, remaining, coin_amount
from game.progression import (
    military_status,
    mining_card_limit,
    economic_scale,
    factory_upgrade_cost,
    bank_limit,
    bank_upgrade_cost,
    deposit_return,
)
from game.services.country import require_independent


async def extra_state(session, country_id):
    row = await session.get(ExtraState, country_id, populate_existing=True)
    if row is None:
        insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
        await session.execute(
            insert(ExtraState).values(country_id=country_id).on_conflict_do_nothing(index_elements=["country_id"])
        )
        row = await session.get(ExtraState, country_id, populate_existing=True)
    return row


async def market_state(session, rules):
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(CryptoMarket)
        .values(
            id=1,
            price=rules["crypto"]["start_price"],
            previous_price=rules["crypto"]["start_price"],
            updated_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    return await session.get(CryptoMarket, 1, populate_existing=True)


async def collection_add(session, country_id, category, kind, amount, paid_cost=0):
    row = await session.get(Collection, (country_id, category, kind))
    if row is None:
        if amount < 0:
            raise GameError("В коллекции недостаточно предметов.")
        row = Collection(
            country_id=country_id, category=category, kind=kind, amount=0, cost_total=0, cost_estimated=False
        )
        session.add(row)
    if row.amount + amount < 0:
        raise GameError("Недостаточно предметов.")
    if row.amount + amount > 2**63 - 1:
        raise GameError("Слишком большое количество предметов.")
    if category == "property" and row.amount + amount > 1:
        raise GameError("Этот предмет уже есть в коллекции.")
    if category == "case":
        total = int(row.cost_total or 0)
        if amount < 0:
            row.cost_total = total - total * (-amount) // row.amount
        else:
            row.cost_total = total + paid_cost
        if row.amount + amount == 0:
            row.cost_total = 0
            row.cost_estimated = False
    row.amount += amount
    return row


class ExtraService:
    def __init__(self, session, rules, rng=None):
        self.session, self.rules = session, rules
        self.rng = rng or random.SystemRandom()

    async def state(self, tg, lock=True):
        c = await country(self.session, tg, lock=lock)
        return c, await extra_state(self.session, c.id)

    async def crypto_trade(self, tg, side, quantity):
        positive_quantity(quantity, self.rules)
        if side not in {"buy", "sell"}:
            raise GameError("Выберите покупку или продажу.")
        c, e = await self.state(tg)
        cfg = self.rules["crypto"]
        now = utcnow()
        if e.crypto_ready_at and aware(e.crypto_ready_at) > now:
            raise GameError("Следующая операция " + remaining(e.crypto_ready_at))
        m = await market_state(self.session, self.rules)
        unit = (
            math.ceil(Decimal(m.price) * (1 + Decimal(str(cfg["spread"]))))
            if side == "buy"
            else math.floor(Decimal(m.price) * (1 - Decimal(str(cfg["spread"]))))
        )
        volume = unit * quantity
        coins = quantity * cfg["scale"]
        if side == "buy":
            if e.crypto + coins > 2**63 - 1:
                raise GameError("Слишком большой криптокошелёк.")
            await spend(self.session, c, money=volume)
            e.crypto += coins
        else:
            if e.crypto < coins:
                raise GameError("Недостаточно монет.")
            checked_credit(c, volume)
            e.crypto -= coins
        e.crypto_ready_at = now + timedelta(seconds=cfg["cooldown_seconds"])
        self.session.add(
            CryptoTrade(country_id=c.id, side=side, quantity=quantity, price=unit, total=volume, created_at=now)
        )
        await self.session.flush()
        obsolete = (
            select(CryptoTrade.id)
            .where(CryptoTrade.country_id == c.id)
            .order_by(CryptoTrade.id.desc())
            .offset(cfg["history_size"])
        )
        await self.session.execute(
            delete(CryptoTrade).where(CryptoTrade.country_id == c.id, CryptoTrade.id.in_(obsolete))
        )
        return f"{'Куплено' if side == 'buy' else 'Продано'} {number(quantity)} монет по {money(unit)}. Итого {money(volume)}."

    async def property_trade(self, tg, side, kind):
        spec = self.rules["properties"].get(kind)
        if not spec or side not in {"buy", "sell"}:
            raise GameError("Неизвестное имущество или операция.")
        c, _e = await self.state(tg)
        row = await self.session.get(Collection, (c.id, "property", kind))
        owned = bool(row and row.amount)
        if side == "buy":
            if owned:
                raise GameError("Этот предмет уже есть в коллекции.")
            await spend(self.session, c, money=spec["price"])
            await collection_add(self.session, c.id, "property", kind, 1)
            return f"Приобретено: {spec['name']} за {money(spec['price'])}."
        if not owned:
            raise GameError("Этого предмета нет в коллекции.")
        proceeds = math.floor(Decimal(spec["price"]) * Decimal(str(spec["resale_share"])))
        checked_credit(c, proceeds)
        row.amount = 0
        return f"Продано: {spec['name']} за {money(proceeds)}."

    async def daily(self, tg):
        c, e = await self.state(tg)
        today = utcnow().date().isoformat()
        if e.daily_day == today:
            raise GameError("Бонус уже получен. Новый бонус после полуночи по МСК.")
        status = await military_status(self.session, self.rules, c)
        cfg = self.rules["daily_bonus"]
        scale = economic_scale(status["production"], self.rules)
        reward = min(
            cfg["maximum_money"], max(cfg["minimum_money"], math.floor(status["production"] * cfg["production_factor"]))
        )
        checked_credit(c, reward)
        gifts = []
        for key, base in cfg["resources"].items():
            await add_resource(self.session, c.id, key, base * scale)
            gifts.append(f"{self.rules['resources'][key]['name']}: {number(base * scale)}")
        await collection_add(self.session, c.id, "case", cfg["case"], 1)
        cases = [self.rules["cases"][cfg["case"]]["name"]]
        if status["production"] >= cfg["premium_threshold"]:
            await collection_add(self.session, c.id, "case", "premium", 1)
            cases.append(self.rules["cases"]["premium"]["name"])
        e.daily_day = today
        result = f"Ежедневный бонус: {money(reward)}.\n" + "\n".join(gifts) + "\nКейсы: " + ", ".join(cases)
        self.session.add(GameEvent(country_id=c.id, text=result))
        return result

    async def buy_case(self, tg, kind, quantity):
        positive_quantity(quantity, self.rules)
        spec = self.rules["cases"].get(kind)
        if not spec:
            raise GameError("Неизвестный кейс.")
        c, e = await self.state(tg)
        await spend(self.session, c, money=spec["price"] * quantity)
        await collection_add(self.session, c.id, "case", kind, quantity, paid_cost=spec["price"] * quantity)
        return f"Куплено {spec['name']} × {number(quantity)} за {money(spec['price'] * quantity)}."

    async def open_property_case(self, tg):
        return await self.open_case(tg, "property", 1)

    async def open_case(self, tg, kind, quantity):
        positive_quantity(quantity, self.rules)
        if kind == "property" and quantity != 1:
            raise GameError("Кейс имущества открывается только по одному.")
        spec = self.rules["cases"].get(kind)
        if not spec:
            raise GameError("Неизвестный кейс.")
        c, e = await self.state(tg)
        owned_cases = await self.session.get(Collection, (c.id, "case", kind))
        if owned_cases is None or owned_cases.amount < quantity:
            raise GameError("Недостаточно кейсов.")
        estimated = owned_cases.cost_estimated
        purchase_cost = (
            spec["price"] * quantity if estimated else int(owned_cases.cost_total) * quantity // owned_cases.amount
        )
        await collection_add(self.session, c.id, "case", kind, -quantity)
        cfg = self.rules["case_opening"]
        count = quantity if quantity <= cfg["individual_threshold"] else min(quantity, cfg["batch_samples"])
        drops = self.rng.choices(spec["drops"], weights=[d["weight"] for d in spec["drops"]], k=count)
        quotient, remainder = divmod(quantity, count)
        multiplicities = [quotient] * count
        if remainder:
            multiplicities[self.rng.randrange(count)] += remainder
        resources, units = {}, {}
        crypto_value = 0
        lines = []
        for drop, multiplier in zip(drops, multiplicities, strict=True):
            for target, category in ((resources, "resources"), (units, "units")):
                for key, amount in drop.get(category, {}).items():
                    target[key] = target.get(key, 0) + amount * multiplier
            crypto_value += drop.get("crypto_value", 0) * multiplier
            if "property" in drop:
                key = drop["property"]
                item = self.rules["properties"][key]
                title = f"{item['name']} · цена {money(item['price'])}"
                owned = await self.session.get(Collection, (c.id, "property", key))
                if owned and owned.amount:
                    compensation = math.floor(Decimal(item["price"]) * Decimal(str(item["resale_share"])))
                    checked_credit(c, compensation)
                    lines.append(f"{title}. Уже есть: компенсация {money(compensation)}.")
                else:
                    await collection_add(self.session, c.id, "property", key, 1)
                    lines.append(title)
        for amounts, category, add in ((resources, "resources", add_resource), (units, "units", add_unit)):
            for key, amount in amounts.items():
                await add(self.session, c.id, key, amount)
                lines.append(
                    f"{self.rules[category][key].get('emoji', '')} {self.rules[category][key]['name']}: {number(amount)}"
                )
        if crypto_value:
            market = await market_state(self.session, self.rules)
            coins = crypto_value * self.rules["crypto"]["scale"] // market.price
            if e.crypto + coins > 2**63 - 1:
                raise GameError("Слишком большой криптокошелёк.")
            e.crypto += coins
            lines.append(f"{self.rules['crypto']['name']}: {coin_amount(coins, self.rules['crypto']['scale'])}")
        result = f"Открыто {spec['name']} × {number(quantity)}.\n" + "\n".join(lines)
        result += (
            "\n\n"
            + ("Стоимость старых кейсов по каталогу: " if estimated else "Затраты на кейсы: ")
            + money(purchase_cost)
        )
        receipt = CaseOpening(
            country_id=c.id,
            case_kind=kind,
            quantity=quantity,
            resources=resources,
            report=result,
            case_cost=purchase_cost,
            cost_estimated=estimated,
        )
        self.session.add(receipt)
        self.session.add(GameEvent(country_id=c.id, text=result))
        return result

    async def sell_case_resources(self, tg, opening_id):
        from game.services.market import MarketService

        positive_quantity(opening_id, self.rules)
        c, _ = await self.state(tg)
        receipt = await self.session.get(CaseOpening, opening_id, with_for_update=True, populate_existing=True)
        if receipt is None or receipt.country_id != c.id:
            raise GameError("Открытие кейсов не найдено.")
        if receipt.sold_at is not None:
            raise GameError("Ресурсы этого открытия уже проданы.")
        if not receipt.resources:
            raise GameError("В этом открытии нет ресурсов для экспорта.")
        before = c.money
        market = MarketService(self.session, self.rules)
        for key, amount in receipt.resources.items():
            await market.system_sell(tg, key, amount)
        receipt.sale_income = c.money - before
        receipt.sold_at = utcnow()
        net = receipt.sale_income - int(receipt.case_cost)
        result = f"Проданы ресурсы открытия №{receipt.id}. Выручка {money(receipt.sale_income)}. Разница с затратами на кейсы: {'+' if net >= 0 else '−'}{money(abs(net))}."
        self.session.add(GameEvent(country_id=c.id, text=result))
        return result

    async def upgrade_factory(self, tg, kind, expected_level=None):
        spec = self.rules["buildings"].get(kind)
        if not spec or not spec.get("resource"):
            raise GameError("Улучшать можно только производственные предприятия.")
        c, _e = await self.state(tg)
        b = await self.session.get(Building, (c.id, kind))
        if not b or b.amount <= 0:
            raise GameError("Сначала постройте предприятие.")
        if expected_level is not None and b.level != expected_level:
            raise GameError("Уровень уже изменился. Меню обновлено — проверьте новую цену.")
        if b.level >= self.rules["industry"]["max_level"]:
            raise GameError("Достигнут максимальный уровень.")
        price = factory_upgrade_cost(self.rules, b.level)
        await spend(
            self.session,
            c,
            money=price["money"],
            resources=price["cost"],
        )
        b.level += 1
        return f"{spec.get('emoji', '🏭')} {spec['name']}: ур. {b.level}. Улучшено {number(b.amount)} шт."

    async def upgrade_bank(self, tg):
        c, _e = await self.state(tg)
        bank = await self.session.get(Building, (c.id, "bank"))
        if not bank or not bank.amount:
            raise GameError("Сначала постройте банк.")
        if bank.level >= self.rules["banking"]["max_level"]:
            raise GameError("Банк максимального уровня.")
        price = bank_upgrade_cost(self.rules, bank.level)
        await spend(self.session, c, money=price["money"], resources=price["cost"])
        bank.level += 1
        return f"🏦 Банк: ур. {bank.level}. Максимальный вклад теперь {money(bank_limit(self.rules, bank.level))}."

    async def deposit(self, tg, plan, amount):
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise GameError("Введите целую сумму.")
        cfg = self.rules["banking"]
        key = str(plan)
        if key not in cfg["plans"] or amount < cfg["minimum_deposit"]:
            raise GameError("Недоступный срок или сумма вклада.")
        c, e = await self.state(tg)
        bank = await self.session.get(Building, (c.id, "bank"))
        if not bank or bank.amount <= 0:
            raise GameError("Сначала постройте государственный банк.")
        if amount > bank_limit(self.rules, bank.level):
            raise GameError("Сумма превышает лимит текущего уровня банка.")
        active = await self.session.scalar(
            select(func.count())
            .select_from(BankDeposit)
            .where(BankDeposit.country_id == c.id, BankDeposit.claimed_at.is_(None))
        )
        if active >= cfg["max_active"]:
            raise GameError("Достигнут лимит вкладов. Заберите завершённые.")
        payout = amount + math.floor(Decimal(amount) * Decimal(str(cfg["plans"][key])))
        await spend(self.session, c, money=amount)
        d = BankDeposit(
            country_id=c.id,
            principal=amount,
            payout=payout,
            matures_at=utcnow() + timedelta(hours=int(plan)),
            early_loss_share=cfg["early_withdraw_loss"],
        )
        self.session.add(d)
        await self.session.flush()
        return (
            f"Вклад №{d.id}: {money(amount)} на {plan} ч. К получению {money(payout)}. До завершения деньги заморожены."
        )

    async def claim_deposit(self, tg, deposit_id):
        return await self._close_deposit(tg, deposit_id, allow_early=False)

    async def withdraw_deposit(self, tg, deposit_id):
        return await self._close_deposit(tg, deposit_id, allow_early=True)

    async def _close_deposit(self, tg, deposit_id, allow_early):
        c, _e = await self.state(tg)
        d = await self.session.get(BankDeposit, deposit_id)
        if not d or d.country_id != c.id or d.claimed_at:
            raise GameError("Ваш незавершённый вклад не найден.")
        now = utcnow()
        payment, early = deposit_return(d, now)
        if early and not allow_early:
            raise GameError("Вклад доступен " + remaining(d.matures_at))
        checked_credit(c, payment)
        d.claimed_at, d.paid_amount, d.closed_early = now, payment, early
        result = f"Получен вклад №{d.id}: {money(payment)}."
        if early:
            result += f" Досрочное снятие: потеря {money(d.principal - payment)}, проценты не выплачиваются."
        self.session.add(GameEvent(country_id=c.id, text=result))
        return result

    async def mining_cards(self, tg, quantity):
        positive_quantity(quantity, self.rules)
        c, e = await self.state(tg)
        require_independent(c)
        cfg = self.rules["mining"]
        if e.mining_cards + quantity > mining_card_limit(self.rules, e.mining_level):
            raise GameError("Превышен лимит видеокарт фермы.")
        await spend(
            self.session,
            c,
            money=cfg["card_price"] * quantity,
            resources={k: n * quantity for k, n in cfg["card_cost"].items()},
        )
        e.mining_cards += quantity
        return f"Установлено видеокарт: {number(e.mining_cards)}."

    async def mining_toggle(self, tg):
        c, e = await self.state(tg)
        require_independent(c)
        e.mining_enabled = not e.mining_enabled
        return "Майнинг включён." if e.mining_enabled else "Майнинг приостановлен: вся энергия продаётся."

    async def mining_upgrade(self, tg):
        c, e = await self.state(tg)
        require_independent(c)
        cfg = self.rules["mining"]
        if not e.mining_cards:
            raise GameError("Сначала установите видеокарты.")
        if e.mining_level >= cfg["max_level"]:
            raise GameError("Ферма максимального уровня.")
        await spend(
            self.session,
            c,
            money=cfg["upgrade_money"] * e.mining_level,
            resources={k: n * e.mining_level for k, n in cfg["upgrade_cost"].items()},
        )
        e.mining_level += 1
        return f"Уровень майнинг-фермы: {e.mining_level}."

    async def residence_upgrade(self, tg):
        c, e = await self.state(tg)
        require_independent(c)
        if e.residence_level >= len(self.rules["residence"]["levels"]):
            raise GameError("Достигнут последний уровень резиденции.")
        spec = self.rules["residence"]["levels"][e.residence_level]
        await spend(self.session, c, money=spec["price"])
        e.residence_level += 1
        return f"Резиденция, уровень {e.residence_level}: {spec['name']}."

    async def claim_contract(self, tg):
        c, e = await self.state(tg)
        cfg = self.rules["military_economy"]
        status = await military_status(self.session, self.rules, c)
        ticks = math.ceil(cfg["contract_hours"] * 3600 / self.rules["jobs"]["production_seconds"])
        if e.contract_ticks < ticks or status["readiness"] < 1:
            raise GameError("Удерживайте достаточную мощь и снабжение до завершения контракта.")
        day = utcnow().date().isoformat()
        if e.contract_day == day:
            raise GameError("Контракт сегодня уже оплачен. Следующая выплата после полуночи по МСК.")
        reward = min(
            cfg["contract_max_reward"],
            max(cfg["contract_min_reward"], status["production"] * cfg["contract_reward_cycles"]),
        )
        checked_credit(c, reward)
        e.contract_day = day
        return f"Контракт боеготовности выполнен: {money(reward)}."

    async def crypto_buy(self, tg, quantity):
        return await self.crypto_trade(tg, "buy", quantity)

    async def crypto_sell(self, tg, quantity):
        return await self.crypto_trade(tg, "sell", quantity)

    async def property_buy(self, tg, kind):
        return await self.property_trade(tg, "buy", kind)

    async def property_sell(self, tg, kind):
        return await self.property_trade(tg, "sell", kind)

    async def build_bank(self, tg):
        c, e = await self.state(tg)
        b = await self.session.get(Building, (c.id, "bank"))
        if b and b.amount:
            raise GameError("Банк уже построен.")
        from game.services.country import GameService

        return await GameService(self.session, self.rules).build(tg, "bank", 1)
