"""Existing-record editing, signed form snapshots and conflict-safe field updates."""

from datetime import datetime
from decimal import Decimal
import json
import re

from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import Boolean, DateTime, Float, Integer, Numeric, String, Text, inspect, or_, select, func
from sqlalchemy.exc import IntegrityError
from sqladmin import ModelView
from sqladmin.fields import TimezoneAwareDateTimeField
from sqladmin.helpers import get_object_identifier
from starlette.exceptions import HTTPException
from wtforms import HiddenField, IntegerField, DecimalField
from wtforms.validators import InputRequired, NumberRange, Optional

from game import models as m
from game.admin_filters import scalar_type
from game.config import RULES
from game.core import aware


def catalog_names():
    entries = {}
    for section in ("resources", "units", "buildings", "properties", "cases"):
        entries.update({k: v["name"] for k, v in RULES[section].items()})
    for section in ("departments", "equipment", "deliveries"):
        entries.update({k: v["name"] for k, v in RULES["business"][section].items()})
    return entries


def canonical(value, shown=False):
    if isinstance(value, datetime):
        value = aware(value)
        return (value.replace(microsecond=0) if shown else value).isoformat()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float, Decimal)):
        return format(Decimal(str(value)).normalize(), "f")
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


def form_fields(model, columns):
    overrides, args = {}, {}
    for column in inspect(model).columns:
        if column.key not in columns:
            continue
        datatype = scalar_type(column)
        validators = [Optional()] if column.nullable else [InputRequired()]
        if isinstance(datatype, DateTime):
            overrides[column.key] = TimezoneAwareDateTimeField
            args[column.key] = {"display_timezone": m.MOSCOW, "validators": validators}
        elif isinstance(datatype, Integer):
            overrides[column.key] = IntegerField
            args[column.key] = {
                "validators": validators
                + [NumberRange(min=0, max=2**63 - 1 if isinstance(datatype, m.BigInteger) else 2**31 - 1)]
            }
        elif isinstance(datatype, Numeric):
            overrides[column.key] = DecimalField
            args[column.key] = {"places": datatype.scale, "validators": validators + [NumberRange(min=0)]}
    return overrides, args


class ExistingRecordView(ModelView):
    can_create = False
    can_delete = False
    can_import = False
    save_as = False
    can_export = True
    can_view_details = True
    export_types = ["csv", "json"]
    export_max_rows = 10000
    page_size = 25
    page_size_options = [25, 50, 100]
    token_secret = ""

    def signer(self):
        return URLSafeTimedSerializer(self.token_secret, salt="admin-edit:" + self.model.__tablename__)

    async def scaffold_form(self, rules=None):
        base = await super().scaffold_form(rules)
        return type("ProtectedForm", (base,), {"edit_token": HiddenField(validators=[InputRequired()])})

    async def get_form_data_for_edit(self, obj):
        data = await super().get_form_data_for_edit(obj)
        values = {k: canonical(getattr(obj, k)) for k in self.form_columns}
        shown = {k: canonical(getattr(obj, k), shown=True) for k in self.form_columns}
        data["edit_token"] = self.signer().dumps(
            {"pk": str(get_object_identifier(obj)), "values": values, "shown": shown}
        )
        return data

    async def insert_model(self, request, data):
        raise HTTPException(403)

    async def delete_model(self, request, pk):
        raise HTTPException(403)

    def search_query(self, stmt, term):
        model = self.model
        country_columns = (
            [model.id]
            if model is m.Country
            else [
                getattr(model, c.key)
                for c in inspect(model).columns
                if any(f.column.table.name == "countries" for f in c.foreign_keys)
            ]
        )
        for word in term[:256].split()[:8]:
            conditions = []
            for col in inspect(model).columns:
                attr = getattr(model, col.key)
                datatype = scalar_type(col)
                if isinstance(datatype, (String, Text)) and col.key not in {"name_key", "text", "report"}:
                    conditions.append(func.lower(attr).contains(word.casefold(), autoescape=True))
                    if col.key in {"kind", "resource"}:
                        matched = [
                            k
                            for k, v in catalog_names().items()
                            if word.casefold() in v.casefold() or word.casefold() in k.casefold()
                        ]
                        if matched:
                            conditions.append(attr.in_(matched))
                elif isinstance(datatype, Integer) and word.isascii() and word.isdecimal() and int(word) <= 2**63 - 1:
                    conditions.append(attr == int(word))
            owner = select(m.Country.id).where(
                or_(
                    func.lower(m.Country.name).contains(word.casefold(), autoescape=True),
                    m.Country.telegram_id == int(word)
                    if word.isascii() and word.isdecimal() and int(word) <= 2**63 - 1
                    else False,
                )
            )
            conditions.extend(col.in_(owner) for col in country_columns)
            stmt = stmt.where(or_(*conditions))
        return stmt

    async def update_model(self, request, pk, data):
        try:
            token = self.signer().loads(data.get("edit_token", ""), max_age=3600)
        except (BadSignature, SignatureExpired) as exc:
            raise ValueError("Форма недействительна или устарела. Обновите страницу.") from exc
        if token.get("pk") != str(pk):
            raise ValueError("Форма относится к другой записи.")
        nullable = {column.key for column in inspect(self.model).columns if column.nullable}
        data = {k: None if k in nullable and value == "" else value for k, value in data.items()}
        changes = {
            k: v
            for k, v in data.items()
            if k in self.form_columns and canonical(v, shown=True) != token["shown"].get(k)
        }
        async with self.session_maker() as session, session.begin():
            lookup = self._stmt_by_identifier(pk)
            found = await session.scalar(lookup)
            if found is None:
                raise ValueError("Запись уже отсутствует.")
            # Match the game's parent-before-assets lock order.
            aid = getattr(found, "alliance_id", None)
            if aid:
                await session.execute(select(m.Alliance.id).where(m.Alliance.id == aid).with_for_update())
            cid = found.id if self.model is m.Country else getattr(found, "country_id", None)
            if cid:
                await session.execute(select(m.Country.id).where(m.Country.id == cid).with_for_update(key_share=True))
            current = await session.scalar(
                lookup.with_for_update(key_share=self.model is m.Country).execution_options(populate_existing=True)
            )
            if current is None:
                raise ValueError("Запись уже отсутствует.")
            for key, value in changes.items():
                if canonical(getattr(current, key)) != token["values"].get(key):
                    raise ValueError("Поле изменилось параллельно. Обновите форму.")
                setattr(current, key, value)
            self.validate_record(current)
            if isinstance(current, (m.Country, m.Alliance)) and "name" in changes:
                current.name_key = current.name.lower()
            try:
                await session.flush()
            except IntegrityError as exc:
                raise ValueError("Изменение нарушает ограничения или уникальность записи.") from exc
            if changes:
                session.add(
                    m.GameEvent(
                        country_id=None,
                        text=f"Веб-администратор: {self.model.__tablename__} [{pk}], поля: {', '.join(sorted(changes))}",
                    )
                )
            return current

    def validate_record(self, row):
        for column in inspect(self.model).columns:
            value = getattr(row, column.key)
            datatype = scalar_type(column)
            if value is None:
                if not column.nullable:
                    raise ValueError("Обязательное поле не заполнено: " + column.key)
                continue
            if isinstance(datatype, (Integer, Float, Numeric)) and not isinstance(datatype, Boolean):
                if not Decimal(str(value)).is_finite() or value < 0:
                    raise ValueError("Число должно быть конечным и неотрицательным: " + column.key)
                maximum = (
                    2**63 - 1
                    if isinstance(datatype, m.BigInteger)
                    else 2**31 - 1
                    if isinstance(datatype, Integer)
                    else Decimal(10) ** 26 - 1
                )
                if value > maximum:
                    raise ValueError("Число превышает диапазон поля: " + column.key)
        if isinstance(row, m.Country):
            if (
                not re.fullmatch(r"[A-Za-z]+", row.name)
                or not RULES["country"]["name_min"] <= len(row.name) <= RULES["country"]["name_max"]
            ):
                raise ValueError("Название страны должно содержать латинские буквы допустимой длины.")
            if row.stage >= len(RULES["stages"]["levels"]):
                raise ValueError("Неизвестная стадия страны.")
            for field in ("hunger", "army_hunger", "energy_condition"):
                if not 0 <= getattr(row, field) <= 100:
                    raise ValueError("Состояние должно быть от 0 до 100.")
            for field, section in [
                ("spy_level", "intelligence"),
                ("hacker_level", "intelligence"),
                ("energy_level", "energy"),
            ]:
                if getattr(row, field) > RULES[section]["max_level"]:
                    raise ValueError("Уровень превышает максимум.")
                if field != "hacker_level" and getattr(row, field) < 1:
                    raise ValueError("Начальный уровень должен быть не меньше 1.")
        if isinstance(row, m.SmallBusiness) and not 1 <= row.level <= RULES["small_business"]["max_level"]:
            raise ValueError("Недопустимый уровень малого дела.")
        if isinstance(row, m.ExtraState):
            if not 1 <= row.mining_level <= RULES["mining"]["max_level"] or not 0 <= row.residence_level <= len(
                RULES["residence"]["levels"]
            ):
                raise ValueError("Недопустимый уровень фермы или резиденции.")
        if isinstance(row, m.Building):
            limit = RULES["banking"]["max_level"] if row.kind == "bank" else RULES["industry"]["max_level"]
            if not 1 <= row.level <= limit:
                raise ValueError("Недопустимый уровень здания.")
        if isinstance(row, m.Business):
            if (
                not isinstance(row.departments, dict)
                or set(row.departments) - set(RULES["business"]["departments"])
                or not all(type(v) is bool for v in row.departments.values())
            ):
                raise ValueError("Отделы должны быть объектом с известными ключами и значениями true/false.")
        if isinstance(row, m.Disaster) and not 0 <= row.damage < 1:
            raise ValueError("Ущерб катаклизма должен быть от 0 до 1.")
        if isinstance(row, m.BankDeposit) and not 0 <= row.early_loss_share < 1:
            raise ValueError("Штраф должен быть от 0 до 1.")
