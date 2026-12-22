"""Два аккаунта Telegram в одной установке. Опрос работает только у выбранного."""
import os
import re

from aiogram.utils.token import TokenValidationError, extract_bot_id


def active():
    return os.getenv("BORZMARKET_ACTIVE", "0").strip() == "1"


def candidate_token():
    return os.getenv("BORZMARKET_BOT_TOKEN", "").strip()


def candidate_id():
    """Совпадение ID запрещено и после перевыпуска токена тестового бота."""
    try:
        target = extract_bot_id(candidate_token())
        default = os.getenv("BOT_TOKEN", "").strip()
        if default and extract_bot_id(default) == target:
            raise ValueError("Для BorzMarket нужен отдельный бот.")
    except TokenValidationError:
        raise ValueError("Проверьте токены Telegram в настройках.") from None
    return target


def telegram_token():
    if active():
        candidate_id()
        return candidate_token()
    return os.getenv("BOT_TOKEN", "").strip()


def additional_admins():
    raw = os.getenv("BORZMARKET_ADMIN_IDS", "").strip()
    if not raw:
        return set()
    parts = [part.strip() for part in raw.split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,15}", part) for part in parts):
        raise ValueError("В BORZMARKET_ADMIN_IDS нужны числовые ID через запятую.")
    return {int(part) for part in parts}


def admin_ids():
    admins = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))}
    if active():
        if not admins:
            raise ValueError("Сохраните ID владельца в ADMIN_IDS.")
        admins.update(additional_admins())
    return admins


def configured_channel():
    return os.getenv("BORZMARKET_CHANNEL_ID" if active() else "CHANNEL_ID", "").strip()
