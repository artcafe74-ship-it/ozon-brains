"""Локальный кабинет партнёров с данными Nepsell."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from loguru import logger
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

ROOT = Path(__file__).resolve().parent
API_URL = "https://nepsell.ru/api/a1"
MOSCOW = ZoneInfo("Europe/Moscow")
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 30
REQUEST_ATTEMPTS = 4
MAX_CHUNK_DAYS = 7
DAILY_GOAL = Decimal("3000000")
ALLOWED_PERIODS = {1, 7, 30}
ASSETS = {"/": "index.html", "/styles.css": "styles.css", "/app.js": "app.js"}
METRICS = {
    "orders_count", "orders_sum_rub", "sales_count", "revenue_sum",
    "cost_sum", "sale_commission_sum", "logistic_price_sum", "ad_sum",
    "expences_sum", "taxes_sum", "profit_sum", "gross_profit_sum",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")
    nepsell_client_id: str = ""
    nepsell_token_file: Path = ROOT / ".nepsell-token"
    port: int = 8765


class FinanceRow(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)
    period_start: date
    metric_name: str
    metric_value: Decimal | None
    skus: list[str] | None = None


class SourceError(Exception):
    """Данные источника недоступны или неполны."""


def get_token(settings: Settings) -> str:
    token_path = settings.nepsell_token_file
    if not token_path.is_absolute():
        token_path = ROOT / token_path
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SourceError("Не удалось прочитать файл доступа Nepsell.") from error
    if not token:
        raise SourceError("Файл доступа Nepsell пуст.")
    return token


@retry(
    stop=stop_after_attempt(REQUEST_ATTEMPTS),
    wait=wait_exponential(min=1, max=30),
    retry=retry_if_exception_type((aiohttp.ClientConnectionError, asyncio.TimeoutError)),
    reraise=True,
)
async def fetch_source(
    session: aiohttp.ClientSession, endpoint: str, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    async with session.post(f"{API_URL}/{endpoint}", json=payload) as response:
        response.raise_for_status()
        body = json.loads(await response.text(), parse_float=Decimal, parse_int=Decimal)
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise SourceError("Источник вернул ответ неожиданного формата.")
    return body["data"]


async def get_client_id(session: aiohttp.ClientSession, settings: Settings) -> str:
    if not settings.nepsell_client_id:
        raise SourceError("Кабинет БК ещё не подтверждён. Укажите его идентификатор в настройках.")
    clients = await fetch_source(session, "clients", {})
    matching = [client for client in clients if client.get("marketplace") == "Ozon"]
    matching = [client for client in matching if client.get("client_id") == settings.nepsell_client_id]
    if len(matching) != 1 or not matching[0].get("client_id"):
        raise SourceError("Не удалось однозначно выбрать кабинет Ozon. Укажите его в настройках.")
    return str(matching[0]["client_id"])


def get_date_ranges(start: date, end: date) -> list[tuple[date, date]]:
    ranges = []
    while start <= end:
        chunk_end = min(start + timedelta(days=MAX_CHUNK_DAYS - 1), end)
        ranges.append((start, chunk_end))
        start = chunk_end + timedelta(days=1)
    return ranges


async def fetch_finances(
    session: aiohttp.ClientSession, client_id: str, start: date, end: date
) -> list[FinanceRow]:
    rows = []
    for chunk_start, chunk_end in get_date_ranges(start, end):
        payload = {
            "client_id": client_id,
            "start_date": chunk_start.isoformat(),
            "end_date": chunk_end.isoformat(),
        }
        chunk = await fetch_source(session, "finances", payload)
        rows.extend(FinanceRow.model_validate(item) for item in chunk)
    return rows


def get_totals(rows: list[FinanceRow], start: date, end: date) -> dict[str, Decimal | None]:
    totals: dict[str, Decimal | None] = {metric: None for metric in METRICS}
    missing: set[str] = set()
    groups: set[tuple[date, tuple[str, ...]]] = set()
    metric_groups: dict[str, set[tuple[date, tuple[str, ...]]]] = {metric: set() for metric in METRICS}
    for row in rows:
        if not row.skus or row.metric_name not in METRICS:
            continue
        if not start <= row.period_start <= end:
            continue
        group = (row.period_start, tuple(sorted(row.skus)))
        groups.add(group)
        metric_groups[row.metric_name].add(group)
        if row.metric_value is None:
            missing.add(row.metric_name)
            continue
        current = totals[row.metric_name]
        totals[row.metric_name] = (current if current is not None else Decimal(0)) + row.metric_value
    for metric in METRICS:
        if metric in missing or metric_groups[metric] != groups:
            totals[metric] = None
    return totals


def get_ratio(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator * Decimal(100)


def get_change(current: Decimal | None, previous: Decimal | None) -> Decimal | None:
    if current is None or previous is None or previous <= 0:
        return None
    return (current - previous) / previous * Decimal(100)


def get_sum(*values: Decimal | None) -> Decimal | None:
    if any(value is None for value in values):
        return None
    return sum((value for value in values if value is not None), Decimal(0))


def get_missing_dates(rows: list[FinanceRow], start: date, end: date) -> list[str]:
    received = {row.period_start for row in rows if row.skus and row.metric_name in METRICS}
    expected = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return [day.isoformat() for day in expected if day not in received]


def build_period(rows: list[FinanceRow], start: date, end: date) -> dict[str, Any]:
    missing_dates = get_missing_dates(rows, start, end)
    totals = get_totals(rows, start, end)
    if missing_dates:
        totals = {metric: None for metric in METRICS}
    totals["drr"] = get_ratio(totals["ad_sum"], totals["revenue_sum"])
    totals["profitability"] = get_ratio(totals["profit_sum"], totals["revenue_sum"])
    totals["marketplace_expenses"] = get_sum(totals["sale_commission_sum"], totals["logistic_price_sum"])
    totals["other_expenses"] = get_sum(totals["expences_sum"], totals["taxes_sum"])
    return {"start": start.isoformat(), "end": end.isoformat(), "missing_dates": missing_dates, "metrics": totals}


def build_report(rows: list[FinanceRow], days: int, end: date) -> dict[str, Any]:
    start = end - timedelta(days=days - 1)
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=days - 1)
    current = build_period(rows, start, end)
    previous = build_period(rows, previous_start, previous_end)
    yesterday = build_period(rows, end, end)
    daily_orders = yesterday["metrics"]["orders_sum_rub"]
    goal_progress = get_ratio(daily_orders, DAILY_GOAL)
    goal_remaining = None if daily_orders is None else max(DAILY_GOAL - daily_orders, Decimal(0))
    changes = {
        metric: get_change(current["metrics"][metric], previous["metrics"][metric])
        for metric in ("profit_sum", "orders_sum_rub", "revenue_sum")
    }
    current_drr = current["metrics"]["drr"]
    previous_drr = previous["metrics"]["drr"]
    changes["drr"] = None if current_drr is None or previous_drr is None else current_drr - previous_drr
    return {
        "current": current,
        "previous": previous,
        "yesterday": yesterday,
        "goal_progress": goal_progress,
        "goal_remaining": goal_remaining,
        "changes": changes,
        "fetched_at": datetime.now(MOSCOW).isoformat(timespec="seconds"),
    }


async def get_report(settings: Settings, days: int) -> dict[str, Any]:
    end = datetime.now(MOSCOW).date() - timedelta(days=1)
    start = end - timedelta(days=days * 2 - 1)
    timeout = aiohttp.ClientTimeout(connect=CONNECT_TIMEOUT, sock_read=READ_TIMEOUT)
    headers = {"Authorization": f"Bearer {get_token(settings)}"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        client_id = await get_client_id(session, settings)
        rows = await fetch_finances(session, client_id, start, end)
    return build_report(rows, days, end)


def get_error_message(error: Exception) -> str:
    if isinstance(error, SourceError):
        return str(error)
    if isinstance(error, aiohttp.ClientResponseError) and error.status in (401, 403):
        return "Nepsell отклонил запрос. Проверьте доступ ключа и подписку на финансы."
    return "Не удалось получить данные Nepsell. Попробуйте обновить страницу позже."


def encode_json_value(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError("Неподдерживаемый тип данных ответа.")


async def handle_report(request: web.Request) -> web.Response:
    try:
        days = int(request.query.get("days", "1"))
    except ValueError:
        return web.json_response({"error": "Неверный период."}, status=400)
    if days not in ALLOWED_PERIODS:
        return web.json_response({"error": "Период не поддерживается."}, status=400)
    try:
        report = await get_report(request.app["settings"], days)
    except (SourceError, aiohttp.ClientError, asyncio.TimeoutError, ValidationError,
            json.JSONDecodeError, InvalidOperation) as error:
        logger.warning("Nepsell request failed | error_type={}", type(error).__name__)
        return web.json_response({"error": get_error_message(error)}, status=503)
    logger.info("Report loaded | days={} end={}", days, report["current"]["end"])
    return web.json_response(report, dumps=lambda value: json.dumps(value, default=encode_json_value))


async def handle_asset(request: web.Request) -> web.StreamResponse:
    asset = ASSETS.get(request.path)
    if asset is None:
        raise web.HTTPNotFound()
    return web.FileResponse(ROOT / asset, headers={"Cache-Control": "no-store"})


@web.middleware
async def check_host(request: web.Request, handler: Any) -> web.StreamResponse:
    if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
        raise web.HTTPForbidden()
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    return response


def create_app(settings: Settings) -> web.Application:
    app = web.Application(middlewares=[check_host])
    app["settings"] = settings
    app.router.add_get("/api/report", handle_report)
    app.router.add_get("/{path:.*}", handle_asset)
    return app


if __name__ == "__main__":
    settings = Settings()
    logger.info("Local dashboard starting | host={} port={}", "127.0.0.1", settings.port)
    web.run_app(create_app(settings), host="127.0.0.1", port=settings.port, print=None, access_log=None)
