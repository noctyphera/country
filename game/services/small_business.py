"""One owner lock guards opening, accrual, upgrades and cash collection."""

from sqlalchemy import select
from game.core import GameError, country, spend, checked_credit, aware
from game.formatting import money
from game.models import SmallBusiness, GameEvent, utcnow
from game.small_business import settle, upgrade_cost


class SmallBusinessService:
    def __init__(self, session, rules, now=None, expected_level=None):
        self.session, self.rules = session, rules
        self.cfg = rules["small_business"]
        self.now = aware(now or utcnow())
        self.expected_level = expected_level

    async def context(self, tg, required=True):
        owner = await country(self.session, tg)
        await settle(self.session, self.rules, self.now, owner.id)
        row = await self.session.scalar(
            select(SmallBusiness).where(SmallBusiness.country_id == owner.id).execution_options(populate_existing=True)
        )
        if row is None and required:
            raise GameError("Сначала откройте малое дело в разделе «Прочее».")
        if self.expected_level is not None and self.expected_level != (row.level if row else 0):
            raise GameError("Уровень малого дела изменился. Откройте действие заново.")
        return owner, row

    def event(self, owner, text):
        self.session.add(GameEvent(country_id=owner.id, text="🛍 Малое дело: " + text, created_at=self.now))

    async def open(self, tg):
        owner, row = await self.context(tg, False)
        if row:
            raise GameError("У страны уже есть малое дело.")
        await spend(self.session, owner, self.cfg["open_money"], self.cfg["open_cost"])
        self.session.add(
            SmallBusiness(country_id=owner.id, level=1, cash=0, last_settled_at=self.now, created_at=self.now)
        )
        self.event(owner, "открыто. Выручка уже накапливается в кассе.")
        return "🛍 Малое дело открыто! Забирайте выручку и улучшайте его."

    async def claim(self, tg):
        owner, row = await self.context(tg)
        payout = int(row.cash)
        if payout <= 0:
            raise GameError("В кассе пока нет целой денежной единицы. Доход постепенно накапливается.")
        checked_credit(owner, payout)
        row.cash -= payout
        self.event(owner, "получено " + money(payout) + ".")
        return "Выручка малого дела: " + money(payout) + "."

    async def upgrade(self, tg):
        owner, row = await self.context(tg)
        if row.level >= self.cfg["max_level"]:
            raise GameError("Малое дело достигло максимального уровня.")
        cost = upgrade_cost(row.level, self.cfg)
        await spend(self.session, owner, cost["money"], cost["cost"])
        row.level += 1
        self.event(owner, f"повышено до уровня {row.level}.")
        return f"Малое дело улучшено до уровня {row.level}."
