"""Отправка отчёта БК и напоминаний в рабочую Telegram-группу."""

from __future__ import annotations

import argparse
import asyncio
from decimal import InvalidOperation
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import aiohttp
from loguru import logger
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from server import CONNECT_TIMEOUT, READ_TIMEOUT, ROOT, Settings, SourceError, get_report
from report_format import format_count, format_date, format_money, format_percent
from report_image import render_report_image

try:
    import aiohttp_socks
except ModuleNotFoundError as error:
    if error.name != "aiohttp_socks":
        raise
    aiohttp_socks = None

TELEGRAM_API = "https://api.telegram.org"
REQUEST_ATTEMPTS = 4
EXPECTED_GROUP_COUNT = 2
REPORT_FAILURE_MESSAGE = "Отчёт БК: не удалось получить данные Nepsell. Проверьте источник и повторите позже."
MEETING_MESSAGE = (
    "Напоминание: сегодня в 14:00 по Москве встреча партнёров БК.\n"
    "Обсудим результаты недели и письменные предложения."
)


class TelegramError(Exception):
    """Не удалось безопасно выполнить запрос к Telegram."""


PROXY_ERRORS: tuple[type[Exception], ...] = ()
PROXY_CONNECT_ERRORS: tuple[type[Exception], ...] = ()
PROXY_READ_ERRORS: tuple[type[Exception], ...] = ()
if aiohttp_socks is not None:
    PROXY_ERRORS = (aiohttp_socks.ProxyError, aiohttp_socks.ProxyConnectionError,
                    aiohttp_socks.ProxyTimeoutError)
    PROXY_CONNECT_ERRORS = (aiohttp_socks.ProxyConnectionError,)
    PROXY_READ_ERRORS = (aiohttp_socks.ProxyConnectionError, aiohttp_socks.ProxyTimeoutError)
DELIVERY_ERRORS = (TelegramError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) + PROXY_ERRORS
RUN_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, ValidationError, ValueError,
              InvalidOperation) + PROXY_ERRORS
SEND_RETRY_ERRORS = (aiohttp.ClientConnectorError,) + PROXY_CONNECT_ERRORS
READ_RETRY_ERRORS = (aiohttp.ClientConnectionError, asyncio.TimeoutError) + PROXY_READ_ERRORS


class TelegramSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")
    telegram_token_file: Path = ROOT / ".telegram-token"
    telegram_chat_id: str = ""
    telegram_chat_ids: str = ""
    telegram_proxy_url: SecretStr | None = None


def get_telegram_connector(settings: TelegramSettings) -> aiohttp.BaseConnector | None:
    proxy_url = settings.telegram_proxy_url
    if proxy_url is None or not proxy_url.get_secret_value():
        return None
    if proxy_url.get_secret_value().startswith("http://"):
        return None
    if not proxy_url.get_secret_value().startswith("socks5://"):
        raise TelegramError("Поддерживается только HTTP или SOCKS5-прокси.")
    if aiohttp_socks is None:
        raise TelegramError("Библиотека для SOCKS5 не установлена.")
    try:
        return aiohttp_socks.ProxyConnector.from_url(proxy_url.get_secret_value(), rdns=True)
    except (TypeError, ValueError) as error:
        raise TelegramError("Некорректные настройки SOCKS5-прокси.") from error


def get_http_proxy(settings: TelegramSettings) -> str | None:
    proxy = settings.telegram_proxy_url
    if proxy is None or not proxy.get_secret_value():
        return None
    value = proxy.get_secret_value()
    if value.startswith("socks5://"):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "http" or not parsed.hostname or not parsed.port:
            raise ValueError("Неверный адрес прокси.")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Неверный адрес прокси.")
    except ValueError as error:
        raise TelegramError("Некорректные настройки HTTP-прокси.") from error
    return value


def get_telegram_token(settings: TelegramSettings) -> str:
    token_path = settings.telegram_token_file
    if not token_path.is_absolute():
        token_path = ROOT / token_path
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise TelegramError("Файл доступа к Telegram недоступен.") from error
    if not token:
        raise TelegramError("Файл доступа к Telegram пуст.")
    return token


def get_group_id(settings: TelegramSettings) -> int:
    try:
        chat_id = int(settings.telegram_chat_id)
    except ValueError as error:
        raise TelegramError("Рабочая группа Telegram не настроена.") from error
    if chat_id >= 0:
        raise TelegramError("Укажите идентификатор группы, а не личного чата.")
    return chat_id


def get_group_ids(settings: TelegramSettings) -> list[int]:
    if not settings.telegram_chat_ids:
        raise TelegramError("Укажите идентификаторы обеих рабочих групп.")
    if settings.telegram_chat_id:
        raise TelegramError("Укажите идентификаторы групп только в одном поле настроек.")
    values = settings.telegram_chat_ids.split(",")
    if any(not value.strip() for value in values):
        raise TelegramError("Проверьте список рабочих групп.")
    try:
        chat_ids = [int(value.strip()) for value in values]
    except ValueError as error:
        raise TelegramError("Идентификаторы групп должны быть числами.") from error
    if any(chat_id >= 0 for chat_id in chat_ids):
        raise TelegramError("В списке допускаются только группы Telegram.")
    if len(set(chat_ids)) != len(chat_ids):
        raise TelegramError("В списке групп есть повторяющиеся идентификаторы.")
    if len(chat_ids) != EXPECTED_GROUP_COUNT:
        raise TelegramError("Для отчёта БК необходимо указать две рабочие группы.")
    return chat_ids


def format_report(report: dict[str, Any]) -> str:
    current = report["current"]
    metrics = current["metrics"]
    date_label = format_date(current["end"])
    lines = [
        f"Результаты БК за {date_label}",
        "",
        f"Заказано: {format_count(metrics['orders_count'])} / {format_money(metrics['orders_sum_rub'])}",
        f"Продажи: {format_count(metrics['sales_count'])}",
        f"Выручка: {format_money(metrics['revenue_sum'])}",
        f"Себестоимость: {format_money(metrics['cost_sum'])}",
        f"Комиссия и услуги Ozon: {format_money(metrics['marketplace_expenses'])}",
        f"Реклама: {format_money(metrics['ad_sum'])} (ДРР {format_percent(metrics['drr'])})",
        f"Налоги и внешние расходы: {format_money(metrics['other_expenses'])}",
        f"Чистая прибыль Nepsell: {format_money(metrics['profit_sum'])}",
        f"Цель по заказам 3 млн ₽: {format_percent(report['goal_progress'])}",
        "",
        "Прибыль требует сверки с РНП. Полнота начислений Ozon не подтверждена.",
    ]
    if current["missing_dates"]:
        lines.append("Внимание: данные за часть периода отсутствуют.")
    return "\n".join(lines)


@retry(
    stop=stop_after_attempt(REQUEST_ATTEMPTS),
    wait=wait_exponential(min=1, max=30),
    retry=retry_if_exception_type(SEND_RETRY_ERRORS),
    reraise=True,
)
async def send_message(
    session: aiohttp.ClientSession, token: str, chat_id: int, message: str
) -> None:
    url = f"{TELEGRAM_API}/bot{token}/sendMessage"
    async with session.post(url, json={"chat_id": chat_id, "text": message}) as response:
        if response.status != 200:
            raise TelegramError(f"Telegram отклонил отправку: код {response.status}.")
        result = await response.json()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise TelegramError("Telegram не подтвердил отправку сообщения.")


@retry(
    stop=stop_after_attempt(REQUEST_ATTEMPTS),
    wait=wait_exponential(min=1, max=30),
    retry=retry_if_exception_type(SEND_RETRY_ERRORS),
    reraise=True,
)
async def send_photo(
    session: aiohttp.ClientSession, token: str, chat_id: int, image: bytes, caption: str
) -> None:
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("caption", caption)
    form.add_field("photo", image, filename="bk-report.png", content_type="image/png")
    url = f"{TELEGRAM_API}/bot{token}/sendPhoto"
    async with session.post(url, data=form) as response:
        if response.status != 200:
            raise TelegramError(f"Telegram отклонил отправку изображения: код {response.status}.")
        result = await response.json()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise TelegramError("Telegram не подтвердил отправку изображения.")


@retry(
    stop=stop_after_attempt(REQUEST_ATTEMPTS),
    wait=wait_exponential(min=1, max=30),
    retry=retry_if_exception_type(READ_RETRY_ERRORS),
    reraise=True,
)
async def get_updates(session: aiohttp.ClientSession, token: str) -> list[dict[str, Any]]:
    url = f"{TELEGRAM_API}/bot{token}/getUpdates"
    async with session.get(url, params={"timeout": 0}) as response:
        if response.status != 200:
            raise TelegramError(f"Не удалось получить группы: код {response.status}.")
        result = await response.json()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise TelegramError("Telegram не подтвердил получение групп.")
    updates = result.get("result")
    if not isinstance(updates, list):
        raise TelegramError("Telegram вернул список групп неожиданного формата.")
    return updates


def get_groups(updates: list[dict[str, Any]]) -> dict[int, str]:
    groups = {}
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") not in {"group", "supergroup"}:
            continue
        if not isinstance(chat.get("id"), int):
            continue
        groups[chat["id"]] = str(chat.get("title", "Без названия"))
    return groups


async def get_report_data() -> dict[str, Any] | None:
    try:
        return await get_report(Settings(), 1)
    except (SourceError, aiohttp.ClientError, asyncio.TimeoutError,
            ValidationError, ValueError, InvalidOperation) as error:
        logger.warning("Не удалось получить отчёт | error_type={}", type(error).__name__)
        return None


async def get_report_message() -> str:
    report = await get_report_data()
    return format_report(report) if report is not None else REPORT_FAILURE_MESSAGE


async def get_report_delivery() -> tuple[str, bytes | None]:
    report = await get_report_data()
    if report is None:
        return REPORT_FAILURE_MESSAGE, None
    message = format_report(report)
    try:
        return message, render_report_image(report)
    except (OSError, ValueError) as error:
        logger.warning("Не удалось создать карточку | error_type={}", type(error).__name__)
        return message, None


async def deliver_to_groups(chat_ids: list[int], sender: Callable[[int], Awaitable[None]]) -> None:
    failed_groups = []
    for chat_id in chat_ids:
        try:
            await sender(chat_id)
            logger.info("Уведомление доставлено | группа={}", chat_id)
        except DELIVERY_ERRORS as error:
            failed_groups.append(chat_id)
            logger.warning("Ошибка доставки | группа={} error_type={}", chat_id, type(error).__name__)
    if failed_groups:
        raise TelegramError("Доставка подтверждена не во все группы. Проверьте каждую группу до повтора.")


async def send_to_groups(
    session: aiohttp.ClientSession, token: str, chat_ids: list[int], message: str
) -> None:
    async def send_one(chat_id: int) -> None:
        await send_message(session, token, chat_id, message)

    await deliver_to_groups(chat_ids, send_one)


async def send_photo_to_groups(
    session: aiohttp.ClientSession, token: str, chat_ids: list[int], image: bytes, caption: str
) -> None:
    async def send_one(chat_id: int) -> None:
        await send_photo(session, token, chat_id, image, caption)

    await deliver_to_groups(chat_ids, send_one)


async def run_action(action: str, settings: TelegramSettings) -> None:
    token = get_telegram_token(settings)
    timeout = aiohttp.ClientTimeout(connect=CONNECT_TIMEOUT, sock_read=READ_TIMEOUT)
    connector = get_telegram_connector(settings)
    proxy = get_http_proxy(settings)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector, proxy=proxy) as session:
        if action == "groups":
            groups = get_groups(await get_updates(session, token))
            if not groups:
                logger.info("Группы не найдены | действие=отправить команду боту в группе")
            for chat_id, title in groups.items():
                logger.info("Группа Telegram | id={} название={}", chat_id, title)
            return
        chat_ids = get_group_ids(settings)
        if action == "report":
            message, image = await get_report_delivery()
            if image is not None:
                await send_photo_to_groups(session, token, chat_ids, image, message)
            else:
                await send_to_groups(session, token, chat_ids, message)
        else:
            await send_to_groups(session, token, chat_ids, MEETING_MESSAGE)
        logger.info("Отправка завершена | тип={} групп={}", action, len(chat_ids))


def main() -> int:
    parser = argparse.ArgumentParser(description="Уведомления партнёров БК")
    parser.add_argument("action", choices=("groups", "report", "reminder"))
    args = parser.parse_args()
    try:
        asyncio.run(run_action(args.action, TelegramSettings()))
    except TelegramError as error:
        logger.error("Ошибка уведомления | причина={}", str(error))
        return 1
    except RUN_ERRORS as error:
        logger.error("Ошибка уведомления | error_type={}", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
