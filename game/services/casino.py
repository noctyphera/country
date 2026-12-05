"""Reserved wagers, real Telegram dice, and idempotent settlements/refunds."""

from datetime import timedelta
from decimal import Decimal
import math
from sqlalchemy import select
from game.models import CasinoBet, Country, Notification, GameEvent, utcnow
from game.core import country, GameError, spend
from game.services.extras import checked_credit
from game.formatting import money


class CasinoService:
    def __init__(self, session, rules):
        self.session, self.rules = session, rules

    async def play(self, tg, game, stake):
        cfg = self.rules["casino"]
        spec = cfg["games"].get(game)
        if not spec or isinstance(stake, bool) or not isinstance(stake, int) or stake <= 0:
            raise GameError("Выберите игру и положительную целую ставку.")
        c = await country(self.session, tg)
        now = utcnow()
        highest = Decimal(
            str(max(spec["triple"], spec["jackpot"], spec["pair"]) if game == "slots" else spec["payout"])
        )
        if c.money - stake + math.floor(Decimal(stake) * highest) > 2**63 - 1:
            raise GameError("Возможная выплата выходит за диапазон чисел базы данных.")
        await spend(self.session, c, money=stake)
        bet = CasinoBet(
            country_id=c.id, game=game, stake=stake, expires_at=now + timedelta(seconds=cfg["timeout_seconds"])
        )
        self.session.add(bet)
        await self.session.flush()
        self.session.add(Notification(telegram_id=tg, text="Бросок", payload={"casino_bet": bet.id}))
        return f"Ставка №{bet.id} на {money(stake)} принята. Бот отправит {spec['emoji']} и результат в личный чат. Выплаты включают ставку."

    def multiplier(self, game, value):
        spec = self.rules["casino"]["games"][game]
        if game in {"dice", "darts"}:
            if not 1 <= value <= 6:
                raise GameError("Некорректный результат Telegram.")
            return spec["payout"] if (value % 2 == 0 if game == "dice" else value == 6) else 0
        if not 1 <= value <= 64:
            raise GameError("Некорректный результат Telegram.")
        v = value - 1
        reels = [v % 4, (v // 4) % 4, (v // 16) % 4]
        if value == 64:
            return spec["jackpot"]
        if len(set(reels)) == 1:
            return spec["triple"]
        if len(set(reels)) == 2:
            return spec["pair"]
        return 0

    async def settle(self, tg, bet_id, value, dice_message_id=None):
        c = await country(self.session, tg)
        bet = await self.session.get(CasinoBet, bet_id, with_for_update=True, populate_existing=True)
        if not bet or bet.country_id != c.id:
            raise GameError("Ставка не найдена.")
        if bet.status != "pending":
            return "Ставка уже обработана."
        payout = math.floor(Decimal(bet.stake) * Decimal(str(self.multiplier(bet.game, value))))
        checked_credit(c, payout)
        bet.status = "settled"
        bet.value = value
        bet.payout = payout
        text = f"{self.rules['casino']['games'][bet.game]['name']} · ставка №{bet.id}: результат {value}. Сумма {money(bet.stake)}, выплата {money(payout)}, итог {money(payout - bet.stake)}."
        self.session.add(GameEvent(country_id=c.id, text=text))
        self.session.add(
            Notification(telegram_id=tg, text=text, payload={"reply_to": dice_message_id} if dice_message_id else {})
        )
        return text

    async def refund(self, tg, bet_id):
        c = await country(self.session, tg)
        bet = await self.session.get(CasinoBet, bet_id, with_for_update=True, populate_existing=True)
        if not bet or bet.country_id != c.id or bet.status != "pending":
            return False
        checked_credit(c, bet.stake)
        bet.status = "refunded"
        self.session.add(
            Notification(telegram_id=tg, text=f"Бросок не завершён. Ставка {money(bet.stake)} возвращена.")
        )
        return True

    async def refund_due(self, now=None):
        now = now or utcnow()
        rows = (
            await self.session.execute(
                select(CasinoBet.id, CasinoBet.country_id, Country.telegram_id)
                .join(Country, Country.id == CasinoBet.country_id)
                .where(CasinoBet.status == "pending", CasinoBet.expires_at <= now)
                .order_by(CasinoBet.country_id, CasinoBet.id)
                .limit(self.rules["notifications"]["batch_size"])
            )
        ).all()
        for bet_id, _cid, tg in rows:
            await self.refund(tg, bet_id)
        return len(rows)
