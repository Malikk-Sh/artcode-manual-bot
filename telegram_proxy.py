"""Резервные соединения с Telegram Bot API."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from urllib.parse import urlsplit

from aiohttp import ClientConnectorError, ClientError, ClientResponseError
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetChat, GetChatMember, GetFile, GetMe, GetUpdates

from runtime_diagnostics import proxy_failure


log = logging.getLogger("shopbot.telegram_proxy")
RETRY_DELAY = 30
CONNECT_GRACE = 10


def configured_proxies() -> tuple[str, ...]:
    primary = os.getenv("TELEGRAM_PROXY", "").strip()
    backups = (value.strip() for value in os.getenv("TELEGRAM_PROXY_FALLBACKS", "").split(","))
    return tuple(dict.fromkeys(filter(None, (primary, *backups))))


def validate_proxy(value: str) -> None:
    address = urlsplit(value)
    if (address.scheme not in ("socks5", "http") or not address.hostname or not address.port
            or address.path not in ("", "/") or address.query or address.fragment
            or any(char.isspace() for char in value)):
        raise ValueError("Некорректный адрес прокси")


class ProxySession(BaseSession):
    def __init__(self, sessions):
        from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

        super().__init__(timeout=sessions[0].timeout)
        self._sessions = sessions
        self._pre_connect = (ClientConnectorError, ProxyConnectionError, ProxyError, ProxyTimeoutError)
        self._transport_errors = self._pre_connect + (TelegramNetworkError, ClientError, OSError, TimeoutError)
        self._active = 0
        self._retry_at = [0.0] * len(sessions)

    @property
    def active_number(self) -> int:
        return self._active + 1

    def _order(self) -> tuple[int, ...]:
        count = len(self._sessions)
        return tuple((self._active + offset) % count for offset in range(count))

    def _failed(self, index: int) -> None:
        now = time.monotonic()
        self._retry_at[index] = now + RETRY_DELAY
        if index != self._active:
            return
        for candidate in self._order()[1:]:
            if self._retry_at[candidate] <= now:
                self._active = candidate
                log.info("Telegram Bot API: переключение на прокси №%d", self.active_number)
                break

    def _connected(self, index: int) -> None:
        if index != self._active and self._retry_at[self._active] > time.monotonic():
            self._active = index
            log.info("Telegram Bot API: подключён прокси №%d", self.active_number)

    async def close(self) -> None:
        await asyncio.gather(*(session.close() for session in self._sessions))

    async def make_request(self, bot, method, timeout=None):
        safe_to_repeat = isinstance(method, (GetUpdates, GetMe, GetFile, GetChat, GetChatMember))
        if isinstance(method, GetUpdates):
            timeout = min(timeout or self.timeout, (method.timeout or 0) + CONNECT_GRACE)
        elif safe_to_repeat:
            timeout = min(timeout or self.timeout, CONNECT_GRACE)
        for index in self._order():
            if self._retry_at[index] > time.monotonic():
                continue
            try:
                result = await self._sessions[index].make_request(bot, method, timeout=timeout)
            except self._transport_errors as error:
                proxy_failure(method.__api_method__, index + 1, error)
                self._failed(index)
                before_send = isinstance(error, self._pre_connect)
                if isinstance(error, TelegramNetworkError):
                    cause = getattr(error, "original", None) or error.__cause__ or error.__context__
                    before_send = isinstance(cause, self._pre_connect)
                if not (safe_to_repeat or before_send):
                    raise TelegramNetworkError(method, "Связь с Telegram прервалась. Результат операции неизвестен.") from None
            else:
                self._connected(index)
                return result
        raise TelegramNetworkError(method, "Telegram недоступен через настроенные прокси.") from None

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        for index in self._order():
            if self._retry_at[index] > time.monotonic():
                continue
            started = False
            try:
                stream = self._sessions[index].stream_content(url, headers, timeout, chunk_size, raise_for_status)
                async for chunk in stream:
                    started = True
                    yield chunk
            except ClientResponseError as error:
                raise OSError(f"Telegram отклонил загрузку файла (HTTP {error.status}).") from None
            except self._transport_errors as error:
                proxy_failure("downloadFile", index + 1, error)
                self._failed(index)
                if started:
                    raise OSError("Загрузка файла Telegram прервалась.") from None
            else:
                self._connected(index)
                return
        raise OSError("Не удалось скачать файл Telegram через прокси.") from None
