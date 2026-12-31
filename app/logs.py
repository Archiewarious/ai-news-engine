"""Логи: stdout (ротирует json-file драйвер Docker) + файл logs/<service>.log с ротацией."""
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import anthropic

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(service: str, logs_dir: Path) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        logs_dir / f"{service}.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    logging.basicConfig(
        level=logging.INFO,
        format=FORMAT,
        handlers=[logging.StreamHandler(sys.stdout), file_handler],
        force=True,
    )
    for name in ("httpx", "httpx2", anthropic.__name__):     # иначе строка INFO на каждый запрос
        logging.getLogger(name).setLevel(logging.WARNING)
