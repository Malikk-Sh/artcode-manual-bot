"""Ручная публикация карточки по нажатию администратора."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from collage import post_caption, post_photo
from drafts import Draft, DraftStore
from history import Receipt
from runtime_diagnostics import stage
from outbound import outgoing_links, reaction_keyboard

log = logging.getLogger("shopbot.delivery")
try:
    MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:
    MOSCOW = timezone(timedelta(hours=3), "МСК")

SEND_UNKNOWN = "⚠️ Telegram не подтвердил отправку. Проверьте канал. Запись видна в /drafts."
SEND_REJECTED = (
    TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
    TelegramRetryAfter, TelegramUnauthorizedError,
)


def parse_channel(value: str) -> int | str | None:
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"-?[0-9]{1,20}", value):
        return int(value)
    if value.startswith(("t.me/", "https://t.me/", "http://t.me/")):
        link = urlsplit(value if "://" in value else f"https://{value}")
        parts = link.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "c" and re.fullmatch(r"[0-9]{1,12}", parts[1]) and parts[2].isdigit():
            return -1_000_000_000_000 - int(parts[1])
        if parts[0] == "s":
            parts = parts[1:]
        if parts and (len(parts) == 1 or len(parts) == 2 and parts[1].isdigit()):
            value = parts[0]
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", value):
        return "@" + value.lstrip("@")
    return None


async def check_channel(bot, destination: int | str | None) -> tuple[bool, str]:
    if destination is None:
        return False, "Укажите в CHANNEL_ID публичный @username или числовой ID канала."
    try:
        chat = await bot.get_chat(destination, request_timeout=15)
        if chat.type != "channel":
            return False, f"Telegram нашёл чат {chat.id} ({chat.type}). Проверьте, что указан канал для публикации."
        member = await bot.get_chat_member(chat.id, bot.id, request_timeout=15)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
        return False, ("Бот не видит канал. Проверьте CHANNEL_ID и добавьте именно этого бота "
                       "в администраторы канала с правом «Публикация сообщений».")
    except TelegramUnauthorizedError:
        return False, "Telegram отклонил токен. Проверьте BOT_TOKEN."
    except (TelegramAPIError, OSError, TimeoutError):
        return False, "Не удалось проверить канал через Telegram. Повторите проверку позже."
    if member.status != "creator" and not (member.status == "administrator" and getattr(member, "can_post_messages", False)):
        return False, f"Канал найден. CHANNEL_ID={chat.id}. Включите для бота право «Публикация сообщений»."
    return True, f"Канал «{chat.title}» доступен для публикации. CHANNEL_ID={chat.id}"


def format_time(timestamp: int, short: bool = False) -> str:
    pattern = "%d.%m %H:%M" if short else "%d.%m.%Y %H:%M МСК"
    return datetime.fromtimestamp(timestamp, MOSCOW).strftime(pattern)


def published_keyboard(post: Message) -> InlineKeyboardMarkup | None:
    url = post.get_url()
    if url:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть пост", url=url)
        ]])
    return None


async def publish(
    bot: Bot, store: DraftStore, draft: Draft, destination: int | str, *, avoid_repeat: bool = False,
) -> tuple[str, InlineKeyboardMarkup | None]:
    originals, urls, tracked = outgoing_links(draft)
    if not store.claim(
        draft, destination, int(time.time()), urls=originals, tracked=tracked, avoid_repeat=avoid_repeat,
    ):
        if avoid_repeat:
            return "Карточка сохранена для проверки повтора. Откройте /drafts.", None
        return "Запись уже обработана. Откройте /drafts.", None

    try:
        with stage("publish.collage"):
            photo = await asyncio.to_thread(post_photo, draft, show_heading=store.collage_headings_enabled())
        if not photo:
            raise ValueError("no photo")
        caption = post_caption(draft, urls, public=True)
    except asyncio.CancelledError:
        store.finish(draft, "draft")
        raise
    except Exception:
        reason = "Не удалось подготовить фото. Замените изображение в /drafts."
        store.finish(draft, "draft", reason)
        return f"⚠️ {reason}", None

    try:
        post = await asyncio.wait_for(
            bot.send_photo(
                destination, BufferedInputFile(photo, "art_code_wb.jpg"),
                caption=caption, reply_markup=reaction_keyboard(draft.id),
            ),
            timeout=75,
        )
    except TelegramRetryAfter as error:
        reason = f"Telegram попросил подождать {error.retry_after} с. Карточка в /drafts."
        store.finish(draft, "draft", reason)
        return f"⚠️ {html.escape(reason)}", None
    except SEND_REJECTED as error:
        description = error.message.lower()
        if isinstance(error, TelegramNotFound) or "chat not found" in description:
            reason = "Telegram не нашёл канал. Проверьте CHANNEL_ID и доступ бота командой /channel."
        elif isinstance(error, TelegramForbiddenError) or any(
            word in description for word in ("not enough rights", "chat_write_forbidden", "bot is not a member")
        ):
            reason = "Telegram запретил публикацию. Проверьте права бота в канале командой /channel."
        else:
            reason = f"Публикация отклонена. {str(error)[:170]}"
        store.finish(draft, "draft", reason)
        return f"⚠️ {html.escape(reason)} Карточка в /drafts.", None
    except asyncio.CancelledError:
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        raise
    except (TelegramAPIError, asyncio.TimeoutError):
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        return SEND_UNKNOWN, None
    except Exception as error:
        log.warning("Сбой во время отправки записи %s (%s)", draft.id, type(error).__name__)
        store.finish(draft, "uncertain", SEND_UNKNOWN)
        return SEND_UNKNOWN, None

    username = getattr(post.chat, "username", None)
    receipt = Receipt(
        post.chat.id, f"@{username.lower()}" if username else "",
        post.message_id, post.get_url() or "", int(post.date.timestamp()),
    )
    with stage("sqlite.confirm_publication"):
        store.finish(draft, "sent", receipt=receipt)
    return "✅ Опубликовано в канале.", published_keyboard(post)
