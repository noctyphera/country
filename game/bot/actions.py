"""Declarative forms keep every game action reachable from the inline panel."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    kind: str
    prompt: str


@dataclass(frozen=True)
class Action:
    service: str
    method: str
    title: str
    page: str
    fields: tuple[Field, ...] = ()
    confirm: bool = False


QTY = Field("int", "Введите количество целым положительным числом.")
MONEY = Field("funds", "Введите сумму целым положительным числом.")
TARGET = Field("id", "Введите Telegram ID игрока (его можно узнать в панели страны).")
RESOURCE = Field("resource", "Выберите ресурс.")
UNIT = Field("unit", "Выберите военную технику.")
ITEM = Field("item", "Выберите космический артефакт.")

ACTIONS = {
    "create": Action(
        service="game",
        method="create",
        title="Основание страны",
        page="home",
        fields=(Field(kind="name", prompt="Введите уникальное название страны: только латинские буквы без пробелов."),),
        confirm=False,
    ),
    "build": Action(
        service="game",
        method="build",
        title="Строительство",
        page="production",
        fields=(
            Field(kind="building", prompt="Выберите предприятие или дома."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=True,
    ),
    "expand": Action(
        service="game",
        method="expand",
        title="Расширение территории",
        page="production",
        fields=(Field(kind="int", prompt="Введите количество целым положительным числом."),),
        confirm=True,
    ),
    "recruit": Action(
        service="game",
        method="recruit",
        title="Набор военнослужащих",
        page="army",
        fields=(Field(kind="int", prompt="Введите количество целым положительным числом."),),
        confirm=False,
    ),
    "craft": Action(
        service="game",
        method="craft",
        title="Сборка военной техники",
        page="army",
        fields=(
            Field(kind="unit", prompt="Выберите военную технику."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "feed": Action(
        service="game",
        method="feed",
        title="Снабжение армии",
        page="army",
        fields=(Field(kind="int", prompt="Введите количество целым положительным числом."),),
        confirm=False,
    ),
    "indep": Action(service="game", method="independence", title="Независимость", page="home", fields=(), confirm=True),
    "eup": Action(
        service="game", method="energy_upgrade", title="Модернизация энергосети", page="energy", fields=(), confirm=True
    ),
    "efix": Action(
        service="game",
        method="energy_maintain",
        title="Обслуживание энергосети",
        page="energy",
        fields=(),
        confirm=True,
    ),
    "sell": Action(
        service="market",
        method="create_order",
        title="Лот на рынке",
        page="market",
        fields=(
            Field(kind="asset", prompt="Выберите ресурс или технику."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "buy": Action(
        service="market",
        method="buy_order",
        title="Покупка лота по номеру",
        page="market",
        fields=(Field(kind="int", prompt="Введите номер лота."),),
        confirm=True,
    ),
    "cancel": Action(
        service="market",
        method="cancel_order",
        title="Снятие лота",
        page="market",
        fields=(Field(kind="int", prompt="Введите ID своего лота."),),
        confirm=True,
    ),
    "sysbuy": Action(
        service="market",
        method="system_buy",
        title="Импорт у Торговой палаты",
        page="market",
        fields=(
            Field(kind="asset", prompt="Выберите ресурс или технику."),
            Field(kind="trade", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "syssell": Action(
        service="market",
        method="system_sell",
        title="Экспорт Торговой палате",
        page="market",
        fields=(
            Field(kind="asset", prompt="Выберите ресурс или технику."),
            Field(kind="trade", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "send": Action(
        service="market",
        method="transfer",
        title="Денежный перевод",
        page="market",
        fields=(
            Field(kind="id", prompt="Введите Telegram ID игрока (его можно узнать в панели страны)."),
            Field(kind="transfer", prompt="Введите сумму перевода целым положительным числом."),
        ),
        confirm=True,
    ),
    "spies": Action(
        service="intel",
        method="train_spies",
        title="Подготовка разведчиков",
        page="intel",
        fields=(Field(kind="int", prompt="Введите количество целым положительным числом."),),
        confirm=False,
    ),
    "sup": Action(
        service="intel", method="research_spies", title="Школа разведки", page="intel", fields=(), confirm=True
    ),
    "hup": Action(
        service="intel",
        method="research_hackers",
        title="Киберцентр: открыть / улучшить",
        page="intel",
        fields=(),
        confirm=True,
    ),
    "spy": Action(
        service="intel",
        method="spy",
        title="Поиск цели для кражи",
        page="intel",
        fields=(),
        confirm=True,
    ),
    "hack": Action(
        service="intel",
        method="hack",
        title="Разведсводка выбранной страны",
        page="intel",
        fields=(TARGET,),
        confirm=True,
    ),
    "rocket": Action(
        service="space", method="craft_rocket", title="Постройка ракеты", page="space", fields=(), confirm=True
    ),
    "launch": Action(
        service="space",
        method="launch",
        title="Запуск экспедиции",
        page="space",
        fields=(Field("expedition", "Выберите тип экспедиции."),),
        confirm=True,
    ),
    "claim": Action(
        service="space", method="claim", title="Возвращение экспедиции", page="space", fields=(), confirm=False
    ),
    "item": Action(
        service="space",
        method="craft_item",
        title="Космическая мастерская",
        page="space",
        fields=(
            Field(kind="item", prompt="Выберите космический артефакт."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "itemsell": Action(
        service="space",
        method="sell_item",
        title="Продажа артефактов",
        page="space",
        fields=(
            Field(kind="item", prompt="Выберите космический артефакт."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=False,
    ),
    "acreate": Action(
        service="alliance",
        method="create",
        title="Создание союза",
        page="alliance",
        fields=(Field(kind="name", prompt="Введите название союза: латинские буквы, цифры или _, первая — буква."),),
        confirm=True,
    ),
    "ajoin": Action(
        service="alliance",
        method="join",
        title="Вступление в союз",
        page="alliance",
        fields=(Field(kind="int", prompt="Введите ID союза из рейтинга."),),
        confirm=True,
    ),
    "aleave": Action(
        service="alliance",
        method="leave",
        title="Выход из союза — переданная техника будет уничтожена",
        page="alliance",
        fields=(),
        confirm=True,
    ),
    "alead": Action(
        service="alliance",
        method="transfer_leadership",
        title="Передача руководства",
        page="alliance",
        fields=(Field(kind="id", prompt="Введите Telegram ID игрока (его можно узнать в панели страны)."),),
        confirm=True,
    ),
    "aunit": Action(
        service="alliance",
        method="contribute_units",
        title="Передача техники союзу",
        page="alliance",
        fields=(
            Field(kind="unit", prompt="Выберите военную технику."),
            Field(kind="int", prompt="Введите количество целым положительным числом."),
        ),
        confirm=True,
    ),
    "apay": Action(
        service="alliance",
        method="payout",
        title="Выплата участнику",
        page="alliance",
        fields=(
            Field(kind="id", prompt="Введите Telegram ID игрока (его можно узнать в панели страны)."),
            Field(kind="int", prompt="Введите сумму целым положительным числом."),
        ),
        confirm=True,
    ),
    "war": Action(
        service="alliance", method="start_war", title="Начало войны союза", page="alliance", fields=(), confirm=True
    ),
    "civilfood": Action(
        service="game",
        method="feed_population",
        title="Выделить еду населению",
        page="population",
        fields=(Field(kind="int", prompt="Введите количество целым положительным числом."),),
        confirm=False,
    ),
    "cwar": Action(
        service="countrywar", method="start", title="Начать войну страны", page="army", fields=(), confirm=True
    ),
}

ACTIONS.pop("ajoin", None)
ACTIONS["ainvite"] = Action("alliance", "invite", "Пригласить в союз", "alliance", (TARGET,), True)

# Optional progression section.
ACTIONS.update(
    {
        "cbuy": Action("extra", "crypto_buy", "Купить OrbitCoin", "other.crypto", (QTY,), True),
        "csell": Action("extra", "crypto_sell", "Продать OrbitCoin", "other.crypto", (QTY,), True),
        "pbuy": Action(
            "extra",
            "property_buy",
            "Купить имущество",
            "other.properties",
            (Field("property", "Выберите имущество."),),
            True,
        ),
        "psell": Action(
            "extra",
            "property_sell",
            "Продать имущество",
            "other.properties",
            (Field("property", "Выберите имущество."),),
            True,
        ),
        "daily": Action("extra", "daily", "Ежедневный бонус", "other.daily", confirm=True),
        "casebuy": Action(
            "extra", "buy_case", "Купить кейсы", "other.cases", (Field("case", "Выберите кейс."), QTY), True
        ),
        "caseopen": Action(
            "extra",
            "open_case",
            "Открыть пакет кейсов",
            "other.cases",
            (Field("open_case", "Выберите кейс (имущество — отдельной кнопкой)."), QTY),
            True,
        ),
        "propopen": Action("extra", "open_property_case", "Открыть один кейс имущества", "other.cases", confirm=True),
        "fup": Action(
            "extra",
            "upgrade_factory",
            "Улучшить предприятия на один уровень",
            "other.upgrades",
            (Field("factory", "Выберите производственное здание."),),
            False,
        ),
        "bankup": Action("extra", "upgrade_bank", "Улучшить банк", "other.bank", confirm=True),
        "depearly": Action(
            "extra",
            "withdraw_deposit",
            "Досрочное снятие вклада",
            "other.bank",
            (Field("int", "Введите номер вклада."),),
            True,
        ),
        "bankbuild": Action("extra", "build_bank", "Постройка банка", "other.bank", confirm=True),
        "deposit": Action(
            "extra", "deposit", "Открыть вклад", "other.bank", (Field("plan", "Выберите срок."), MONEY), True
        ),
        "depclaim": Action(
            "extra", "claim_deposit", "Забрать вклад", "other.bank", (Field("int", "Введите номер вклада."),), True
        ),
        "cards": Action("extra", "mining_cards", "Купить видеокарты", "other.mining", (QTY,), True),
        "mup": Action("extra", "mining_upgrade", "Улучшить майнинг", "other.mining", confirm=True),
        "mtoggle": Action("extra", "mining_toggle", "Режим майнинга", "other.mining", confirm=True),
        "resup": Action("extra", "residence_upgrade", "Улучшить резиденцию", "other.residence", confirm=True),
        "contract": Action("extra", "claim_contract", "Получить оплату", "other.military", confirm=True),
        "bet": Action(
            "casino", "play", "Сделать ставку", "other.casino", (Field("game", "Выберите игру."), MONEY), True
        ),
    }
)

ACTIONS["casesell"] = Action(
    "extra",
    "sell_case_resources",
    "Продать ресурсы открытия",
    "other.cases",
    (Field("int", "Введите номер открытия."),),
    False,
)

# Business actions use the same one-use confirmation forms as the other economy sections.
ACTIONS.update(
    {
        "bopen": Action("business", "open", "📜 Лицензия бизнеса", "biz", confirm=True),
        "bclaim": Action("business", "claim", "💰 Получение выручки", "biz", confirm=True),
        "bhire": Action("business", "hire", "🎓 Обучение работников", "biz.staff", (QTY,), True),
        "bfire": Action("business", "fire", "👥 Освобождение работников", "biz.staff", (QTY,), True),
        "bpay": Action(
            "business",
            "payroll",
            "💵 Зарплатный резерв",
            "biz.pay",
            (Field("business_pay", "На сколько часов пополнить зарплатный резерв?"),),
            True,
        ),
        "btax": Action("business", "taxes", "🧾 Оплата налогов бизнеса", "biz.tax", confirm=True),
        "bdept": Action(
            "business",
            "department",
            "🏬 Открытие отдела",
            "biz.depts",
            (Field("business_department", "Выберите отдел."),),
            True,
        ),
        "bcore": Action("business", "core_departments", "🏬 Обязательные отделы", "biz.depts", confirm=True),
        "bup": Action("business", "upgrade", "🏗 Повышение бизнеса", "biz", confirm=True),
        "bkit": Action("business", "craft_kits", "📦 Изготовление комплектов", "biz.supply", (QTY,), True),
        "border": Action(
            "business",
            "order",
            "🚚 Заказ снабжения",
            "biz.supply",
            (Field("business_delivery", "Выберите доставку."), QTY),
            True,
        ),
        "bwh": Action("business", "warehouse_upgrade", "🏗 Расширение склада бизнеса", "biz.wh", confirm=True),
        "bmachine": Action(
            "business",
            "buy_equipment",
            "⚙ Покупка оборудования",
            "biz.eq",
            (Field("business_equipment", "Выберите тип оборудования."), QTY),
            True,
        ),
        "bprod": Action(
            "business",
            "production",
            "📈 Производительность оборудования",
            "biz.eq",
            (Field("business_equipment", "Выберите оборудование."),),
            True,
        ),
        "beff": Action(
            "business",
            "efficiency",
            "⚡ Энергоэффективность оборудования",
            "biz.eq",
            (Field("business_equipment", "Выберите оборудование."),),
            True,
        ),
    }
)

ACTIONS["bmsell"] = Action(
    "business",
    "sell_equipment",
    "♻ Замена оборудования",
    "biz.eq",
    (Field("business_equipment", "Выберите оборудование."), QTY),
    True,
)

ACTIONS.update(
    {
        "smopen": Action("small", "open", "🛍 Открытие малого дела", "other.small", confirm=True),
        "smclaim": Action("small", "claim", "💰 Выручка малого дела", "other.small", confirm=True),
        "smup": Action("small", "upgrade", "⬆️ Улучшение малого дела", "other.small", confirm=True),
    }
)
