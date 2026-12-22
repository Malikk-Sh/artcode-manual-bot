"""Настройки публикации ART_CODE_WB."""

from __future__ import annotations

import html
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageOriginChannel

from delivery import parse_channel
from history import destination_key


CHANNEL_CONFIRMATION_REQUIRED = "Публикации приостановлены. Подтвердите канал в /settings."


@dataclass(frozen=True)
class Channel:
    id: int
    title: str
    username: str


def init(store):
    store.conn.executescript("""
        CREATE TABLE IF NOT EXISTS publication_channels (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            username TEXT NOT NULL,
            changed_at INTEGER NOT NULL
        );
    """)


def startup_channel(
    store, database_path: Path, bot_id: int, configured_channel: int | str | None,
) -> tuple[int | str | None, str]:
    """Восстанавливает выбор только для подтверждённой установки."""
    marker = database_path.with_suffix(".publication-id")
    with store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        try:
            installation_id = marker.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            installation_id = ""
        if not installation_id:
            installation_id = secrets.token_hex(16)
            marker.write_text(installation_id + "\n", encoding="ascii")

        binding = f"{installation_id}:{bot_id}:{destination_key(configured_channel)}"
        preferences = dict(store.conn.execute(
            "SELECT name, value FROM publication_preferences WHERE name IN ('channel', 'channel_binding')"
        ))
        if preferences.get("channel_binding") == binding:
            saved = preferences.get("channel")
            return (parse_channel(saved) if saved is not None else configured_channel), binding

        # Даже после перезапуска не привязываем непустую базу к новому каналу автоматически.
        existing = store.conn.execute("SELECT 1 FROM drafts LIMIT 1").fetchone()
        if preferences or existing:
            return None, binding

        if configured_channel is not None:
            write(store.conn, "channel_binding", binding)
        return configured_channel, binding


def write(db, key, value):
    db.execute(
        "INSERT INTO publication_preferences(name, value) VALUES (?, ?) "
        "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def remember(db, channel):
    db.execute("""
        INSERT INTO publication_channels(id, title, username, changed_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET title=excluded.title, username=excluded.username,
                                     changed_at=excluded.changed_at
        """, (channel.id, channel.title, channel.username, int(time.time())))


def channels(store):
    rows = store.conn.execute(
        "SELECT id, title, username FROM publication_channels ORDER BY changed_at DESC, id"
    ).fetchall()
    return [Channel(*row) for row in rows]


def describe(channel):
    suffix = f"@{channel.username}" if channel.username else str(channel.id)
    return f"{html.escape(channel.title)} · <code>{html.escape(suffix)}</code>"


def lookup_text(store, value):
    if not value.startswith(("@", "https://", "http://", "t.me/")) and not value.lstrip("-").isdigit():
        folded = value.casefold()
        matches = [channel.id for channel in channels(store) if channel.title.casefold() == folded]
        if len(matches) > 1:
            raise ValueError("Есть несколько каналов с таким названием. Выберите канал кнопкой или укажите @username либо ID.")
        if matches:
            return matches[0]
    result = parse_channel(value)
    if result is None:
        raise ValueError("Укажите @username, ссылку t.me или ID канала. Для закрытого канала можно переслать пост.")
    return result


def as_channel(chat):
    return Channel(chat.id, chat.title or str(chat.id), chat.username or "")


def may_post(member):
    return member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_post_messages", False))
    )


async def verify(bot, destination):
    try:
        chat = await bot.get_chat(destination, request_timeout=12)
        if chat.type != "channel":
            raise ValueError("По этому адресу найден чат. Выберите канал.")
        member = await bot.get_chat_member(chat.id, bot.id, request_timeout=12)
    except (TelegramAPIError, TimeoutError, OSError) as exc:
        raise ValueError("Telegram не подтвердил доступ. Проверьте адрес и добавьте бота в администраторы канала.") from exc
    if not may_post(member):
        raise ValueError("Дайте боту право «Публикация сообщений» в этом канале.")
    return as_channel(chat)


def switch(store, channel, previous, binding):
    """Закрепляет подтверждённый канал по ID."""
    with store.conn:
        remember(store.conn, channel)
        write(store.conn, "channel", str(channel.id))
        write(store.conn, "channel_binding", binding)
        if str(previous).casefold() != str(channel.id):
            # Старое превью требует повторного открытия после смены получателя.
            store.conn.execute("UPDATE drafts SET revision=revision+1 WHERE state='draft'")


def button(title, call):
    return InlineKeyboardButton(text=title, callback_data="pub:" + call)


def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def make_router(is_admin, active_channel, set_channel, clear_editor, navigation_words, *, configured_channel, binding):
    panel = Router(name="publication-settings")
    waiting = {}
    confirmations = {}

    def admin_private(message):
        return (message and message.chat.type == "private" and message.from_user
                and is_admin(message.from_user.id))

    def can_capture(message):
        if not admin_private(message) or message.from_user.id not in waiting:
            return False
        if message.text and (message.text.startswith("/") or message.text in navigation_words):
            waiting.pop(message.from_user.id, None)
            return False
        return True

    def screen(store):
        destination = active_channel()
        show_heading = store.collage_headings_enabled()
        saved = next((item for item in channels(store) if item.id == destination or (
            item.username and str(destination).casefold() == "@" + item.username.casefold()
        )), None)
        current = describe(saved) if saved else html.escape(str(destination or "Не выбран"))
        rows = [
            [button("✏️ Ввести канал", "input"), button("🔎 Проверить доступ", "check")],
        ]
        if destination is None and configured_channel is not None:
            rows.append([button(f"Подтвердить {configured_channel} из .env", "configured")])
        for item in channels(store)[:8]:
            suffix = f"@{item.username}" if item.username else str(item.id)
            rows.append([button(f"{item.title[:35]} · {suffix}", f"pick:{item.id}")])
        indicator = "✅" if show_heading else "❌"
        next_action = "hide" if show_heading else "show"
        rows.extend([
            [button(f"{indicator} Показывать название на коллажах", f"headings:{next_action}")],
            [InlineKeyboardButton(text="‹ Меню", callback_data="bm:home")],
        ])
        status = ("Выберите канал, чтобы публиковать посты." if destination is None else
                  "Пост попадёт в канал, когда вы нажмёте «🚀 Опубликовать».")
        text = (f"<b>⚙️ Настройки</b>\n\nКанал: {current}\n\n"
                f"У отдельной подборки выбор можно изменить в черновике.\n\n{status}")
        return text, markup(rows)

    async def show(bot, chat_id, store, *, message_id=None):
        text, keyboard = screen(store)
        if message_id is not None:
            try:
                await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=keyboard)
            except TelegramBadRequest as error:
                if "message is not modified" in error.message.lower():
                    return
            else:
                return
        await bot.send_message(chat_id, text, reply_markup=keyboard)

    async def candidate(bot, store, user_id, chat_id, target):
        nonce = secrets.token_hex(6)
        confirmations[user_id] = (nonce, None, active_channel(), time.monotonic() + 300)
        try:
            channel = await verify(bot, target)
        except ValueError as exc:
            if confirmations.get(user_id, (None,))[0] == nonce:
                confirmations.pop(user_id, None)
                await bot.send_message(chat_id, str(exc))
            return
        record = confirmations.get(user_id)
        if not record or record[0] != nonce:
            return
        with store.conn:
            remember(store.conn, channel)
        confirmations[user_id] = (nonce, channel, record[2], record[3])
        waiting.pop(user_id, None)
        await bot.send_message(chat_id, f"Выбрать канал {describe(channel)}?\n\n"
                               "Смена канала сохранит все черновики. Для отправки нажмите «🚀 Опубликовать» в карточке.",
                               reply_markup=markup([[button("✅ Сделать активным", "set:" + nonce)],
                                                    [button("‹ Настройки", "open")]]))

    @panel.message(Command("settings"), F.chat.type == "private")
    async def settings_command(message, bot, store):
        if not admin_private(message):
            return
        user_id = message.from_user.id
        waiting.pop(user_id, None)
        confirmations.pop(user_id, None)
        clear_editor(user_id, message.chat.id)
        await show(bot, message.chat.id, store)

    @panel.my_chat_member(F.chat.type == "channel")
    async def learn_membership(event, store):
        with store.conn:
            if may_post(event.new_chat_member):
                remember(store.conn, as_channel(event.chat))
            else:
                store.conn.execute("DELETE FROM publication_channels WHERE id=?", (event.chat.id,))

    @panel.message(can_capture)
    async def respond(message, bot, store):
        user_id = message.from_user.id
        origin = message.forward_origin
        try:
            if isinstance(origin, MessageOriginChannel):
                target = origin.chat.id
            else:
                target = lookup_text(store, (message.text or "").strip())
        except ValueError as exc:
            await message.answer(str(exc))
            return
        await candidate(bot, store, user_id, message.chat.id, target)

    @panel.callback_query(F.data.startswith("pub:"))
    async def settings_button(callback, bot, store):
        user_id = callback.from_user.id
        if not callback.message or callback.message.chat.type != "private" or not is_admin(user_id):
            await callback.answer("Настройка доступна администратору в личном чате.", show_alert=True)
            return
        chat_id = callback.message.chat.id
        action, _, value = callback.data.removeprefix("pub:").partition(":")
        clear_editor(user_id, chat_id)
        await callback.answer()
        if action == "open":
            waiting.pop(user_id, None)
            confirmations.pop(user_id, None)
            await show(bot, chat_id, store)
        elif action == "input":
            confirmations.pop(user_id, None)
            waiting[user_id] = True
            await bot.send_message(
                chat_id,
                "Введи название запомненного канала, @username, ссылку t.me или числовой ID. "
                "Из закрытого канала можно переслать пост.",
                reply_markup=markup([[button("‹ Настройки", "open")]]),
            )
        elif action == "pick" and value.lstrip("-").isdigit():
            await candidate(bot, store, user_id, chat_id, int(value))
        elif action == "configured" and active_channel() is None and configured_channel is not None:
            await candidate(bot, store, user_id, chat_id, configured_channel)
        elif action == "set":
            record = confirmations.get(user_id)
            if not record or record[0] != value or record[1] is None or record[3] < time.monotonic():
                await bot.send_message(chat_id, "Выбор устарел. Открой /settings и выбери канал заново.")
                return
            try:
                channel = await verify(bot, record[1].id)
                previous = active_channel()
                if confirmations.get(user_id) != record or previous != record[2]:
                    raise ValueError("Настройка изменилась. Выбери канал заново.")
                switch(store, channel, previous, binding)
                set_channel(channel.id)
            except (ValueError, sqlite3.Error) as exc:
                await bot.send_message(chat_id, str(exc) if isinstance(exc, ValueError) else "Не удалось сохранить настройки.")
                return
            confirmations.pop(user_id, None)
            await bot.send_message(chat_id, f"✅ Активный канал — {describe(channel)}.")
            await show(bot, chat_id, store)
        elif action == "check":
            destination = active_channel()
            if destination is None:
                await bot.send_message(chat_id, "Сначала выбери канал в /settings.")
                return
            try:
                channel = await verify(bot, destination)
            except ValueError as exc:
                await bot.send_message(chat_id, str(exc))
                return
            with store.conn:
                remember(store.conn, channel)
            await bot.send_message(chat_id, f"✅ Есть право публиковать в {describe(channel)}.")
        elif action == "headings" and value in {"show", "hide"}:
            store.set_collage_headings(value == "show")
            await show(bot, chat_id, store, message_id=callback.message.message_id)
        elif action in {"auto", "auto-on"}:
            await show(bot, chat_id, store)

    return panel
