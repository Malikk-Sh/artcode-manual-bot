"""Постоянные данные одной установки бота."""
import os
from pathlib import Path

import bot_profile


def data_path(filename: str) -> Path:
    volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if os.getenv("RAILWAY_PROJECT_ID") and not volume:
        raise SystemExit("Подключите к сервису Railway постоянный диск Volume с путём /data.")
    root = volume or os.getenv("BOT_DATA_DIR", "").strip()
    folder = Path(root).expanduser() if root else Path(__file__).resolve().parent
    if volume and not folder.is_dir():
        raise SystemExit("Постоянный диск Railway недоступен. Проверьте Volume.")
    if bot_profile.active():
        # Отдельные SQLite, привязка получателя и сессия Telethon для каждого бота.
        folder = folder / f"borzmarket-{bot_profile.candidate_id()}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / filename
