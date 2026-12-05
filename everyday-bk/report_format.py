"""Единое форматирование показателей отчёта БК."""

from decimal import Decimal


def format_money(amount: Decimal | None) -> str:
    if amount is None:
        return "нет данных"
    formatted = format(amount, ",.2f").replace(",", " ").replace(".", ",")
    return f"{formatted} ₽"


def format_count(amount: Decimal | None) -> str:
    if amount is None:
        return "нет данных"
    if amount != amount.to_integral_value():
        return f"{format(amount, '.2f').replace('.', ',')} шт."
    return f"{amount:,.0f}".replace(",", " ") + " шт."


def format_percent(amount: Decimal | None) -> str:
    if amount is None:
        return "нет данных"
    return f"{amount:.1f}".replace(".", ",") + " %"


def format_date(value: str) -> str:
    year, month, day = value.split("-")
    return f"{day}.{month}.{year}"
