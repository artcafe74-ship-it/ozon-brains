"""Создание визуальной карточки отчёта БК."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from report_format import format_count, format_date, format_money, format_percent

ROOT = Path(__file__).resolve().parent
WIDTH = 1080
HEIGHT = 1880
MARGIN = 45
CARD_GAP = 20
CARD_WIDTH = (WIDTH - MARGIN * 2 - CARD_GAP) // 2
CARD_HEIGHT = 215
FONT_MIN_SIZE = 25
FONT_DIR = ROOT / "assets"
BACKGROUND = "#f4f3ee"
WHITE = "#ffffff"
INK = "#25243a"
MUTED = "#8d8a97"
VIOLET = "#363148"
GREEN = "#b3e4c9"
ACCENT = "#a797c0"
GOLD = "#ddbe79"
MOSCOW = ZoneInfo("Europe/Moscow")


@lru_cache(maxsize=32)
def get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    filename = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(FONT_DIR / filename), size)


def get_fitted_font(
    draw: ImageDraw.ImageDraw, text: str, size: int, width: int, bold: bool = False
) -> ImageFont.FreeTypeFont:
    for candidate_size in range(size, FONT_MIN_SIZE - 1, -1):
        font = get_font(candidate_size, bold)
        if draw.textlength(text, font=font) <= width:
            return font
    raise ValueError("Текст показателя не помещается на карточке.")


def draw_text(
    draw: ImageDraw.ImageDraw, text: str, position: tuple[int, int],
    size: int, color: str, width: int, bold: bool = False,
) -> None:
    font = get_fitted_font(draw, text, size, width, bold)
    draw.text(position, text, font=font, fill=color, anchor="lt")


def draw_card(
    draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], color: str, radius: int = 30
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=color)


def get_fetched_time(report: dict[str, Any]) -> str:
    fetched = datetime.fromisoformat(report["fetched_at"]).astimezone(MOSCOW)
    return fetched.strftime("%d.%m.%Y %H:%M МСК")


def get_change_label(value: Decimal | None, suffix: str = "%") -> str:
    if value is None:
        return "Сравнение недоступно"
    sign = "+" if value > 0 else ""
    formatted = f"{value:.1f}".replace(".", ",")
    return f"{sign}{formatted} {suffix} к предыдущему дню"


def draw_header(draw: ImageDraw.ImageDraw, report: dict[str, Any]) -> None:
    draw_card(draw, (MARGIN, 40, MARGIN + 76, 116), VIOLET, 21)
    draw_text(draw, "e.", (MARGIN + 17, 49), 55, GOLD, 60, True)
    draw_text(draw, "everyday", (MARGIN + 100, 54), 46, INK, 360, True)
    draw_card(draw, (850, 48, 1035, 110), WHITE, 31)
    draw.ellipse((878, 72, 890, 84), fill="#4780e8")
    draw_text(draw, "OZON", (906, 64), 30, "#6e6c77", 110, True)
    draw_card(draw, (MARGIN, 145, WIDTH - MARGIN, 255), "#fffaf0", 22)
    draw.ellipse((70, 177, 82, 189), fill=GOLD)
    draw_text(draw, f"Получено из Nepsell {get_fetched_time(report)}", (100, 168), 31, "#8a7451", 900)
    status = "За часть периода данные отсутствуют" if report["current"]["missing_dates"] else "Полнота начислений Ozon не подтверждена"
    draw_text(draw, status, (100, 210), 29, "#8a7451", 900)
    draw_text(draw, "ВАШ БИЗНЕС, ЯСНО И ПО ДЕЛУ", (MARGIN, 290), 28, ACCENT, 900, True)
    draw_text(draw, "Результаты БК.", (MARGIN, 335), 66, INK, 900, True)
    date_label = format_date(report["current"]["end"])
    draw_text(draw, f"Итоги за {date_label}", (MARGIN, 410), 34, MUTED, 850)


def draw_profit(draw: ImageDraw.ImageDraw, report: dict[str, Any]) -> None:
    left, top, right, bottom = MARGIN, 475, WIDTH - MARGIN, 755
    draw_card(draw, (left, top, right, bottom), VIOLET, 32)
    draw.ellipse((right - 250, top + 20, right - 30, top + 240), outline="#49445d", width=2)
    draw.ellipse((right - 215, top + 55, right - 65, top + 205), outline="#49445d", width=2)
    draw_text(draw, "ГЛАВНЫЙ ПОКАЗАТЕЛЬ", (left + 30, top + 25), 27, "#c8c0d3", 800, True)
    draw_text(draw, "Чистая прибыль Nepsell", (left + 30, top + 75), 33, "#e4dfeb", 800)
    profit = report["current"]["metrics"]["profit_sum"]
    draw_text(draw, format_money(profit), (left + 30, top + 120), 76, WHITE, 900, True)
    change_value = report["changes"]["profit_sum"]
    change = get_change_label(change_value)
    change_color = "#edb9b1" if change_value is not None and change_value < 0 else GREEN
    draw_text(draw, change, (left + 30, top + 205), 30, change_color, 880, True)
    draw_text(draw, "Требует сверки с РНП", (left + 30, top + 245), 25, "#d8c8a4", 850)


def draw_metric(
    draw: ImageDraw.ImageDraw, x: int, y: int, label: str, value: str, change: str, detail: str
) -> None:
    draw_card(draw, (x, y, x + CARD_WIDTH, y + CARD_HEIGHT), WHITE, 28)
    content_width = CARD_WIDTH - 52
    draw_text(draw, label, (x + 25, y + 22), 27, MUTED, content_width, True)
    draw_text(draw, value, (x + 25, y + 65), 48, INK, content_width, True)
    draw_text(draw, change, (x + 25, y + 128), 27, MUTED, content_width)
    draw.line((x + 25, y + 166, x + CARD_WIDTH - 25, y + 166), fill="#efeeeb", width=2)
    draw_text(draw, detail, (x + 25, y + 182), 26, "#6e6c77", content_width)


def draw_metrics(draw: ImageDraw.ImageDraw, report: dict[str, Any]) -> None:
    metrics = report["current"]["metrics"]
    changes = report["changes"]
    second_column = MARGIN + CARD_WIDTH + CARD_GAP
    draw_metric(draw, MARGIN, 780, "ЗАКАЗАНО", format_money(metrics["orders_sum_rub"]),
                get_change_label(changes["orders_sum_rub"]), f"Заказано: {format_count(metrics['orders_count'])}")
    draw_metric(draw, second_column, 780, "ВЫРУЧКА", format_money(metrics["revenue_sum"]),
                get_change_label(changes["revenue_sum"]), "С учётом возвратов")
    draw_metric(draw, MARGIN, 1015, "ПРОДАЖИ", format_count(metrics["sales_count"]),
                "За выбранный день", "Выкупаемость: уточняется")
    draw_metric(draw, second_column, 1015, "ДРР К ВЫРУЧКЕ", format_percent(metrics["drr"]),
                get_change_label(changes["drr"], "п.п."), f"Реклама: {format_money(metrics['ad_sum'])}")


def draw_right_text(
    draw: ImageDraw.ImageDraw, text: str, position: tuple[int, int], size: int, width: int
) -> None:
    font = get_fitted_font(draw, text, size, width, True)
    draw.text(position, text, font=font, fill=INK, anchor="rt")


def draw_finances(draw: ImageDraw.ImageDraw, report: dict[str, Any]) -> None:
    top, bottom = 1260, 1575
    draw_card(draw, (MARGIN, top, WIDTH - MARGIN, bottom), WHITE, 28)
    draw_text(draw, "ИЗ ЧЕГО СКЛАДЫВАЕТСЯ РЕЗУЛЬТАТ", (MARGIN + 28, top + 25), 27, MUTED, 850, True)
    metrics = report["current"]["metrics"]
    rows = (
        ("Себестоимость", metrics["cost_sum"]),
        ("Комиссия и услуги Ozon", metrics["marketplace_expenses"]),
        ("Реклама", metrics["ad_sum"]),
        ("Налоги и внешние расходы", metrics["other_expenses"]),
    )
    for index, (label, amount) in enumerate(rows):
        y = top + 84 + index * 51
        draw_text(draw, label, (MARGIN + 30, y), 30, MUTED, 535)
        draw_right_text(draw, format_money(amount), (WIDTH - MARGIN - 30, y), 30, 370)
    draw_text(draw, "Расходы показаны со знаком источника", (MARGIN + 30, bottom - 30), 25, MUTED, 850)


def draw_goal(draw: ImageDraw.ImageDraw, report: dict[str, Any]) -> None:
    top, bottom = 1595, 1815
    draw_card(draw, (MARGIN, top, WIDTH - MARGIN, bottom), WHITE, 28)
    draw_text(draw, "ДВИГАЕМСЯ К ЦЕЛИ", (MARGIN + 30, top + 24), 27, ACCENT, 800, True)
    draw_text(draw, "План по заказам за день", (MARGIN + 30, top + 65), 36, INK, 700, True)
    draw_right_text(draw, format_percent(report["goal_progress"]), (WIDTH - MARGIN - 30, top + 65), 36, 240)
    draw_card(draw, (MARGIN + 30, top + 120, WIDTH - MARGIN - 30, top + 134), "#efedf3", 7)
    progress = report["goal_progress"]
    if progress is not None:
        clamped = max(Decimal(0), min(Decimal(100), progress))
        filled = int(Decimal(WIDTH - MARGIN * 2 - 60) * clamped / Decimal(100))
        if filled:
            draw_card(draw, (MARGIN + 30, top + 120, MARGIN + 30 + filled, top + 134), ACCENT, 7)
    note = "Цель 3 млн ₽. Правило учёта отмен требует сверки."
    draw_text(draw, note, (MARGIN + 30, top + 160), 26, MUTED, 900)


def render_report_image(report: dict[str, Any]) -> bytes:
    image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw_header(draw, report)
    draw_profit(draw, report)
    draw_metrics(draw, report)
    draw_finances(draw, report)
    draw_goal(draw, report)
    draw_text(draw, "EVERYDAY  ·  С ЦИФРАМИ СПОКОЙНЕЕ", (MARGIN, 1840), 25, MUTED, 900, True)
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
