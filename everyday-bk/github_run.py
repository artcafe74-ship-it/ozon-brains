"""Запуск отчёта в GitHub Actions с закрытыми настройками."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from loguru import logger

ROOT = Path(__file__).resolve().parent
if not (ROOT / "notifications.py").is_file():
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))

from notifications import RUN_ERRORS, TelegramError, TelegramSettings, run_action

TOKEN_FILES = {
    "NEPSELL_TOKEN": "NEPSELL_TOKEN_FILE",
    "TELEGRAM_TOKEN": "TELEGRAM_TOKEN_FILE",
}


def write_token_files(directory: Path) -> None:
    """Создать временные файлы ключей, доступные только владельцу."""
    for secret_name, setting_name in TOKEN_FILES.items():
        value = os.environ.get(secret_name, "").strip()
        if not value:
            raise ValueError(f"Не задана обязательная настройка: {secret_name}.")
        path = directory / secret_name.lower()
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
            token_file.write(value)
        os.environ[setting_name] = str(path)


def configure_logging() -> None:
    """Исключить идентификаторы групп из открытого журнала."""
    logger.remove()
    logger.add(sys.stderr, filter=lambda record: record["function"] != "deliver_to_groups")


def main() -> int:
    """Подготовить настройки и отправить отчёт однократно."""
    configure_logging()
    try:
        with TemporaryDirectory(prefix="everyday-bk-") as temporary_directory:
            write_token_files(Path(temporary_directory))
            asyncio.run(run_action("report", TelegramSettings()))
    except (TelegramError, OSError, *RUN_ERRORS) as error:
        logger.error("Ошибка отчёта | тип={}", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
