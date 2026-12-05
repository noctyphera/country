"""Web administration of existing records: uvicorn game.admin:app --host 127.0.0.1 --port 8000."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
import secrets
from types import new_class

from sqlalchemy import Boolean, DateTime, Float, Integer, JSON, Numeric, String, inspect, select
from sqladmin import Admin
from sqladmin.authentication import AuthenticationBackend
from sqladmin.filters import BooleanFilter, StaticValuesFilter
from sqladmin.i18n import I18nConfig
from starlette.applications import Starlette

from game import models as m
from game.admin_filters import ValueFilter, TextFilter, scalar_type
from game.admin_support import ExistingRecordView, form_fields, catalog_names
from game.config import RULES, Settings
from game.db import Database
from game.formatting import date_time, configure_log_clock


@dataclass(frozen=True)
class AdminSettings:
    database_url: str
    username: str
    password: str
    secret_key: str
    secure_cookie: bool = False

    @classmethod
    def from_env(cls):
        settings = Settings.from_env()
        return cls(
            settings.database_url,
            os.getenv("ADMIN_USERNAME", os.getenv("POSTGRES_USER", "admin")),
            os.getenv("ADMIN_PASSWORD", os.getenv("POSTGRES_PASSWORD", "")),
            os.getenv("ADMIN_SECRET_KEY", ""),
            os.getenv("ADMIN_COOKIE_SECURE", "").lower() in {"1", "true", "yes"},
        )

    def validate(self):
        if not self.username or not self.password or len(self.secret_key) < 32:
            raise RuntimeError(
                "Задайте ADMIN_USERNAME, ADMIN_PASSWORD и ADMIN_SECRET_KEY (не менее 32 символов) в .env."
            )


class AdminAuth(AuthenticationBackend):
    def __init__(self, settings):
        super().__init__(
            settings.secret_key or secrets.token_urlsafe(48), https_only=settings.secure_cookie, same_site="lax"
        )
        self.settings = settings

    async def login(self, request):
        form = await request.form()
        valid = bool(self.settings.username and self.settings.password and len(self.settings.secret_key) >= 32)
        user = secrets.compare_digest(str(form.get("username", "")).encode(), self.settings.username.encode())
        password = secrets.compare_digest(str(form.get("password", "")).encode(), self.settings.password.encode())
        if valid and user and password:
            request.session.clear()
            request.session.update({"admin": True, "user": self.settings.username})
            return True
        return False

    async def logout(self, request):
        request.session.clear()
        return True

    async def authenticate(self, request):
        return bool(
            self.settings.secret_key
            and request.session.get("admin")
            and request.session.get("user") == self.settings.username
        )


MODEL_TITLES = {
    m.Country: ("Страны", "Страны"),
    m.Inventory: ("Ресурсы", "Страны"),
    m.Building: ("Постройки", "Страны"),
    m.Unit: ("Военная техника", "Страны"),
    m.SmallBusiness: ("Малые дела", "Экономика"),
    m.Business: ("Бизнесы", "Экономика"),
    m.BusinessEquipment: ("Оборудование бизнеса", "Экономика"),
    m.BusinessShipment: ("Поставки бизнеса", "Экономика"),
    m.ExtraState: ("Развитие и криптокошельки", "Экономика"),
    m.Collection: ("Имущество и кейсы", "Экономика"),
    m.CryptoMarket: ("Криптокурс", "Экономика"),
    m.CryptoTrade: ("История криптосделок", "Экономика"),
    m.BankDeposit: ("Банковские вклады", "Экономика"),
    m.CasinoBet: ("Ставки казино", "Экономика"),
    m.CaseOpening: ("Открытия кейсов", "Экономика"),
    m.MarketOrder: ("Рыночные лоты", "Экономика"),
    m.TransferLog: ("Переводы", "Экономика"),
    m.Alliance: ("Союзы", "Союзы"),
    m.AllianceMember: ("Участники союзов", "Союзы"),
    m.AllianceInventory: ("Ресурсы союзов", "Союзы"),
    m.AllianceUnit: ("Техника союзов", "Союзы"),
    m.AllianceInvitation: ("Приглашения", "Союзы"),
    m.War: ("Войны союзов", "Войны"),
    m.CountryWar: ("Войны стран", "Войны"),
    m.Expedition: ("Космические экспедиции", "Мир"),
    m.Disaster: ("Катаклизмы", "Мир"),
    m.GameEvent: ("События", "Система"),
    m.Job: ("Фоновые задания", "Система"),
    m.PendingInput: ("Формы ввода", "Система"),
    m.Notification: ("Уведомления", "Система"),
    m.TelegramPhoto: ("Кэш фотографий", "Система"),
}
LABELS = {
    "id": "ID",
    "country_id": "Страна",
    "telegram_id": "Telegram ID",
    "name": "Название",
    "money": "Деньги",
    "population": "Граждане",
    "land": "Территория",
    "hunger": "Сытость граждан",
    "army_hunger": "Сытость армии",
    "soldiers": "Солдаты",
    "civilian_food": "Резерв еды граждан",
    "army_food": "Резерв еды армии",
    "spies": "Разведчики",
    "spy_level": "Разведка: уровень",
    "hacker_level": "Киберцентр: уровень",
    "independent": "Независимость",
    "stage": "Стадия",
    "energy_level": "Энергосеть: уровень",
    "energy_condition": "Состояние энергосети",
    "created_at": "Создано (МСК)",
    "war_ready_at": "Готовность к войне (МСК)",
    "spy_ready_at": "Готовность разведки (МСК)",
    "hack_ready_at": "Готовность киберцентра (МСК)",
    "space_ready_at": "Готовность к космосу (МСК)",
    "shield_until": "Щит до (МСК)",
    "amount": "Количество",
    "kind": "Вид",
    "resource": "Ресурс",
    "level": "Уровень",
    "cash": "Касса",
    "workers": "Работники",
    "revision": "Версия",
    "land_reserved": "Занятая земля",
    "salary_reserve": "Зарплатный резерв",
    "tax_reserve": "Налоговый резерв",
    "total_profit": "Прибыль за всё время",
    "kits": "Комплекты снабжения",
    "energy_stock": "Запас энергии",
    "last_settled_at": "Рассчитано до (МСК)",
    "status": "Состояние",
    "tax_due_at": "Налог до (МСК)",
    "blocked_until": "Простой до (МСК)",
    "warehouse_level": "Склад: уровень",
    "departments": "Отделы JSON",
    "production_level": "Производительность",
    "efficiency_level": "Энергоэффективность",
    "invested_total": "Вложено в оборудование",
    "alliance_id": "Союз",
    "leader_country_id": "Глава союза",
    "disbanded": "Распущен",
    "money_contributed": "Взнос денег",
    "contribution_credit": "Военный вклад",
    "category": "Категория",
    "cost_total": "Стоимость приобретения",
    "cost_estimated": "Стоимость оценочная",
    "crypto": "Микромонеты",
    "crypto_ready_at": "Готовность сделки (МСК)",
    "daily_day": "День ежедневного бонуса",
    "contract_day": "День армейского контракта",
    "contract_ticks": "Прогресс контракта",
    "mining_enabled": "Майнинг включён",
    "mining_cards": "Видеокарты",
    "mining_level": "Уровень фермы",
    "residence_level": "Уровень резиденции",
    "price": "Цена",
    "previous_price": "Прежняя цена",
    "updated_at": "Изменено (МСК)",
    "side": "Операция",
    "quantity": "Количество",
    "total": "Сумма",
    "principal": "Сумма вклада",
    "payout": "Выплата",
    "matures_at": "Окончание (МСК)",
    "claimed_at": "Получено (МСК)",
    "early_loss_share": "Штраф досрочного снятия",
    "closed_early": "Досрочно закрыт",
    "paid_amount": "Фактическая выплата",
    "next_run": "Следующий запуск (МСК)",
    "runs": "Выполнено циклов",
    "text": "Текст",
    "day": "День МСК",
    "damage": "Доля ущерба",
    "scheduled_at": "Запланировано (МСК)",
    "applied_at": "Применено (МСК)",
    "expires_at": "Истекает (МСК)",
    "starts_at": "Начало (МСК)",
    "started_at": "Начало (МСК)",
    "ends_at": "Окончание (МСК)",
    "resolved_at": "Завершено (МСК)",
    "arrives_at": "Доставка (МСК)",
    "delivered_at": "Доставлено (МСК)",
    "sent_at": "Отправлено (МСК)",
    "next_attempt": "Повтор отправки (МСК)",
}


class GameView(ExistingRecordView):
    async def list(self, request):
        result = await super().list(request)
        ids = {getattr(row, "country_id", None) for row in result.rows} - {None}
        if ids:
            async with self.session_maker() as session:
                owners = {
                    cid: f"{name} · #{cid} · TG {tg}"
                    for cid, name, tg in await session.execute(
                        select(m.Country.id, m.Country.name, m.Country.telegram_id).where(m.Country.id.in_(ids))
                    )
                }
            for row in result.rows:
                row._owner_labels = owners
        return result


def make_view(model, settings):
    title, category = MODEL_TITLES.get(model, (model.__name__, "Система"))
    columns = list(inspect(model).columns)
    editable = [
        c.key
        for c in columns
        if not c.primary_key
        and not c.foreign_keys
        and c.key not in {"name_key", "created_at", "telegram_id"}
        and (not isinstance(scalar_type(c), JSON) or model is m.Business and c.key == "departments")
    ]
    overrides, args = form_fields(model, editable)
    filters = []
    for col in columns:
        datatype = scalar_type(col)
        attr = getattr(model, col.key)
        if isinstance(datatype, Boolean):
            filters.append(BooleanFilter(attr, title=LABELS.get(col.key, col.key)))
        elif isinstance(datatype, (Integer, Float, Numeric, DateTime)):
            filters.append(ValueFilter(attr, title=LABELS.get(col.key, col.key)))
        elif isinstance(datatype, String) and col.key != "name_key":
            filters.append(TextFilter(attr, title=LABELS.get(col.key, col.key)))
            if col.key in {"kind", "resource"}:
                filters.append(
                    StaticValuesFilter(
                        attr,
                        list(catalog_names().items()),
                        title="Каталог: " + LABELS.get(col.key, col.key),
                        parameter_name=col.key + "_catalog",
                    )
                )
    formatters = {
        col.key: (lambda row, attr: date_time(getattr(row, attr)))
        for col in columns
        if isinstance(scalar_type(col), DateTime)
    }
    if hasattr(model, "country_id"):
        formatters["country_id"] = lambda row, attr: getattr(row, "_owner_labels", {}).get(
            row.country_id, str(row.country_id) if row.country_id is not None else "—"
        )
    if model is m.ExtraState:
        args["crypto"] = {
            **args.get("crypto", {}),
            "description": f"Баланс в микромонетах. 1 монета = {RULES['crypto']['scale']} единиц.",
        }
    compact = [c.key for c in columns if c.key != "name_key"][:9]
    if model is m.Country:
        compact = ["id", "name", "telegram_id", "money", "population", "stage", "independent", "land", "soldiers"]
    values = {
        "__module__": __name__,
        "name": title,
        "name_plural": title,
        "category": category,
        "icon": "fa-solid fa-table",
        "column_list": compact,
        "column_labels": {c.key: LABELS.get(c.key, c.key) for c in columns},
        "column_searchable_list": [
            c.key for c in columns if isinstance(scalar_type(c), (String, Integer)) and c.key != "name_key"
        ],
        "column_sortable_list": [
            c.key for c in columns if isinstance(scalar_type(c), (Integer, Float, Numeric, String, DateTime))
        ],
        "column_filters": filters,
        "column_default_sort": [(inspect(model).primary_key[0].key, True)],
        "form_columns": editable,
        "form_overrides": overrides,
        "form_args": args,
        "column_formatters": formatters,
        "column_formatters_detail": formatters,
        "token_secret": settings.secret_key,
    }
    return new_class(model.__name__ + "Admin", (GameView,), {"model": model}, lambda ns: ns.update(values))


def create_app(settings=None, engine=None):
    configure_log_clock()
    settings = settings or AdminSettings.from_env()
    database = Database(settings.database_url) if engine is None else None
    db_engine = engine if engine is not None else database.engine

    @asynccontextmanager
    async def lifespan(app):
        settings.validate()
        if database:
            await database.check_schema()
        try:
            yield
        finally:
            if database:
                await database.close()

    app = Starlette(lifespan=lifespan)
    admin = Admin(
        app,
        db_engine,
        title="President · управление",
        authentication_backend=AdminAuth(settings),
        i18n_config=I18nConfig(default_locale="ru", language_header_name=None, language_cookie_name=None),
    )
    admin.session_maker.configure(expire_on_commit=False)
    for mapper in sorted(m.Base.registry.mappers, key=lambda x: x.class_.__name__):
        admin.add_view(make_view(mapper.class_, settings))
    app.state.admin = admin
    return app


app = create_app()
