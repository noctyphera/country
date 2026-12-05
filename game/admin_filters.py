"""Typed SQLAdmin filters with exact numbers and Moscow date boundaries."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import re
from sqlalchemy import DateTime, Integer, false, func
from sqladmin.filters import OperationColumnFilter
from game.models import MOSCOW


def scalar_type(column):
    datatype = column.type
    while hasattr(datatype, "impl"):
        datatype = datatype.impl
    return datatype


def date_value(raw):
    text = str(raw).strip()
    day = bool(re.fullmatch(r"(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})", text))
    if re.match(r"\d{2}\.\d{2}\.\d{4}", text):
        value = datetime.strptime(text, "%d.%m.%Y" if day else "%d.%m.%Y %H:%M:%S")
    else:
        value = datetime.fromisoformat(text)
    return value.replace(tzinfo=MOSCOW) if value.tzinfo is None else value.astimezone(MOSCOW), day


class ValueFilter(OperationColumnFilter):
    def get_operation_options(self, column_obj):
        return [("equals", "Равно"), ("greater_than", "Больше"), ("less_than", "Меньше"), ("range", "Диапазон: от..до")]

    async def get_filtered_query(self, query, operation, value, model):
        if value in (None, "", "__all"):
            return query
        attr = getattr(model, self.column) if isinstance(self.column, str) else self.column
        datatype = scalar_type(attr)
        try:
            if operation == "range":
                lower, upper = str(value).split("..", 1)
                if not lower and not upper:
                    raise ValueError()
                bounds = [("greater_than", lower), ("less_than", upper)]
            else:
                bounds = [(operation, str(value))]
            for op, text in bounds:
                if not text:
                    continue
                if isinstance(datatype, DateTime):
                    converted, day = date_value(text)
                    if operation == "range":
                        query = (
                            query.where(attr >= converted)
                            if op == "greater_than"
                            else query.where(attr < (converted + timedelta(days=1)) if day else attr <= converted)
                        )
                    elif op == "equals" and day:
                        query = query.where(attr >= converted, attr < converted + timedelta(days=1))
                    elif op == "equals":
                        query = query.where(attr == converted)
                    elif op == "greater_than":
                        query = query.where(attr > converted)
                    else:
                        query = query.where(attr < converted)
                else:
                    converted = int(text) if isinstance(datatype, Integer) else Decimal(text)
                    if isinstance(converted, Decimal) and not converted.is_finite():
                        raise ValueError()
                    if operation == "range":
                        query = (
                            query.where(attr >= converted) if op == "greater_than" else query.where(attr <= converted)
                        )
                    elif op == "equals":
                        query = query.where(attr == converted)
                    elif op == "greater_than":
                        query = query.where(attr > converted)
                    else:
                        query = query.where(attr < converted)
            return query
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            return query.where(false())


class TextFilter(OperationColumnFilter):
    def get_operation_options(self, column_obj):
        return [("contains", "Содержит"), ("equals", "Равно")]

    async def get_filtered_query(self, query, operation, value, model):
        if value in (None, "", "__all"):
            return query
        attr = getattr(model, self.column) if isinstance(self.column, str) else self.column
        text = str(value).strip()
        return (
            query.where(attr == text)
            if operation == "equals"
            else query.where(func.lower(attr).contains(text.casefold(), autoescape=True))
        )
