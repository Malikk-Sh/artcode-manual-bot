"""Настройка Webshare Backbone и локального Midas для Telegram Bot API."""

import os
import shutil
import stat
import subprocess
import sys
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote

from dotenv import dotenv_values, set_key

from telegram_proxy import validate_proxy


MIDAS_PROXY = "socks5://127.0.0.1:10809"


def webshare_proxy(row: str) -> str:
    try:
        host, port, login, password = row.strip().split(":", 3)
        if not host or not login or not password:
            raise ValueError
        proxy = f"socks5://{quote(login, safe='')}:{quote(password, safe='')}@{host}:{int(port)}"
        validate_proxy(proxy)
    except ValueError:
        raise ValueError("Нужна одна строка Backbone в формате host:port:username:password.") from None
    return proxy


def save_verified_proxies(path: Path, primary: str) -> Path:
    path = path.resolve(strict=True)
    metadata = path.stat()
    env = dict(os.environ, TELEGRAM_PROXY=primary, TELEGRAM_PROXY_FALLBACKS=MIDAS_PROXY)
    probe = subprocess.run(
        [sys.executable, "-B", "bot.py", "--check-telegram-proxies"],
        cwd=path.parent, env=env, timeout=40,
    )
    if probe.returncode:
        raise ValueError("Оба маршрута должны пройти проверку перед сменой основного прокси.")

    fallbacks = [MIDAS_PROXY]
    previous = dotenv_values(path).get("TELEGRAM_PROXY_FALLBACKS") or ""
    for entry in previous.split(","):
        entry = entry.strip()
        try:
            validate_proxy(entry)
        except ValueError:
            continue
        if entry != primary and entry not in fallbacks:
            fallbacks.append(entry)

    with TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder) / ".env"
        shutil.copyfile(path, staged)
        set_key(staged, "TELEGRAM_PROXY", primary)
        set_key(staged, "TELEGRAM_PROXY_FALLBACKS", ",".join(fallbacks))
        os.chown(staged, metadata.st_uid, metadata.st_gid)
        os.chmod(staged, stat.S_IMODE(metadata.st_mode))
        with NamedTemporaryFile(prefix=".env.before-webshare.", dir=path.parent, delete=False) as backup:
            with path.open("rb") as current:
                shutil.copyfileobj(current, backup)
        os.replace(staged, path)
    return Path(backup.name)


def main() -> int:
    path = Path(".env")
    if not Path("bot.py").is_file() or not path.is_file():
        print("Запустите команду из каталога shopbot с существующим файлом .env.", file=sys.stderr)
        return 1
    try:
        primary = webshare_proxy(getpass("Строка Backbone из Webshare: "))
        backup = save_verified_proxies(path, primary)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Настройка не завершена. {error}", file=sys.stderr)
        return 1
    print(f"Настройки сохранены. Резервная копия: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
