"""Configuration and full structured logging for QJL Data Warehouse."""
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "data" / "config.json"


def _load_fallback_config() -> dict:
    if DEFAULT_CONFIG_PATH.exists():
        try:
            return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


_FALLBACK = _load_fallback_config()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://qjl:qjl_secret@127.0.0.1:5432/qjl_dw",
)
QJL_TOKEN = os.getenv("QJL_TOKEN") or _FALLBACK.get("auth_token", "")
QJL_UID = os.getenv("QJL_UID") or str(_FALLBACK.get("uid", ""))
QJL_GH_ID = os.getenv("QJL_GH_ID") or _FALLBACK.get("gh_id", "PspU4o9_bsxkBH0_6c6cef00")
WECOM_WEBHOOK_URL = os.getenv("WECOM_WEBHOOK_URL") or _FALLBACK.get("wecom_webhook", "")

LOG_DIR = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs")))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


def get_logger(name: str = "qjl_dw") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(funcName)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            LOG_DIR / "dw_etl.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=10,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception as exc:
        logger.warning("Failed to initialize file logger in %s: %s", LOG_DIR, exc)

    return logger
