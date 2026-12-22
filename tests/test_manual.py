"""Проверки ручного режима без реальных запросов к Telegram."""
import asyncio
import os
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendPhoto
import bot
import delivery
import publication_settings
import ui
from card import Product
from data_paths import data_path
from drafts import DraftItem, DraftStore, SEND_LEASE


class ManualBot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db.sqlite3"
        self.store = DraftStore(self.path)
        self.addCleanup(self.store.close)
        self.channel = -1000000001122
        self.api = AsyncMock()
        self.api.send_photo.return_value = SimpleNamespace(
            chat=SimpleNamespace(id=self.channel, username=None), message_id=123,
            get_url=lambda: None, date=datetime.now(timezone.utc))
        self.enterContext(patch.multiple(bot, ADMIN_IDS={1}, CHANNEL_ID=self.channel))
        self.enterContext(patch.dict(os.environ, PRICE_MONITOR="0"))
        self.enterContext(patch("delivery.post_photo", return_value=b"prepared"))
        self.product = Product("wb", "Термос", "https://www.wildberries.ru/catalog/123456/detail.aspx", price=555)
        self.draft = self.store.create(1, 2, (DraftItem(self.product, b"photo"),))
        self.assertTrue(self.store.bind_view(self.draft, 45))

    async def press(self, action, user=1, message=45):
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=user),
            data=f"bm:{action}:{self.draft.id}:{self.draft.revision}",
            answer=AsyncMock(), message=SimpleNamespace(chat=SimpleNamespace(id=2), message_id=message))
        await bot.on_callback(callback, self.api, self.store, asyncio.Semaphore(2))
        return callback

    async def test_ui_and_stale_buttons(self):
        await bot.show_home(self.api, self.store, 1, 2)
        await bot.send_list(self.api, self.store, 1, 2)
        full = bot.preview_keyboard(self.draft).inline_keyboard
        labels = str((ui.HELP_TEXT, ui.REPLY_ROWS, full, self.api.send_message.await_args_list)).lower()
        for old in ("очеред", "запланир", "/queue", "bm:slot:", "bm:list:q:", "bm:time:"):
            self.assertNotIn(old, labels)
        self.assertTrue(full[0][0].callback_data.startswith("bm:post:"))
        partial = replace(self.draft, items=(DraftItem(self.product, None),))
        self.assertNotIn("bm:post:", str(bot.preview_keyboard(partial)))
        for action in ("time", "soon", "slot", "unschedule"):
            await self.press(action)
        await self.press("post", user=77)
        await self.press("post", message=44)
        self.api.send_photo.assert_not_awaited()
        self.assertEqual(self.store.get(self.draft.id).state, "draft")
        self.assertFalse(hasattr(delivery, "run_queue"))
        self.assertFalse(hasattr(self.store, "schedule"))

    async def test_import_notice_and_progress(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=2),
                                  answer=AsyncMock(return_value=AsyncMock()))
        link = "https://ozon.ru/t/AbC1234"
        item = DraftItem(Product("ozon", "Термос", link, price=555, price_source="apify"), b"photo")
        with patch.dict(os.environ, APIFY_OZON_SHORT_TOKEN="test-only"), \
                patch.object(bot, "retrieve_links", AsyncMock(return_value=[(item, "")])), \
                patch.object(bot, "show_preview", AsyncMock()):
            await bot.collect_links(message, self.api, self.store, asyncio.Semaphore(1), [link], hints=False)
        self.assertEqual(message.answer.await_args.args[0], "⏳ Собираю карточку…")
        for count in (1, 3):
            status = SimpleNamespace(edit_text=Mock(), bot=AsyncMock())
            token = bot.IMPORT_COUNTS.set(bot.ImportCounts())
            try:
                with patch.object(bot.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])):
                    with self.assertRaises(asyncio.CancelledError):
                        await bot.import_progress(status, "Собираю карточку…", "", count)
            finally:
                bot.IMPORT_COUNTS.reset(token)
            text = status.edit_text.call_args.args[0]
            self.assertIn(" с", text)
            self.assertEqual("Готово" in text, count > 1)

    async def test_diagnostics_button_sends_separate_message(self):
        btn = next(b for row in bot.item_buttons(self.draft, 0, more=True)
                   for b in row if b.text == "🩺 Диагностика")
        cb = SimpleNamespace(from_user=SimpleNamespace(id=1), data=btn.callback_data,
                             answer=AsyncMock(), message=SimpleNamespace(chat=SimpleNamespace(id=2), message_id=45))
        details = "Ход загрузки · apify.ozon_short:ok"
        with patch.object(bot, "diagnose", AsyncMock(return_value=details)) as diag:
            await bot.on_callback(cb, self.api, self.store, asyncio.Semaphore(1))
        self.assertEqual(diag.await_args.args[0], self.product.url)
        self.assertEqual(self.api.send_message.await_args.args, (2, details))
        self.api.edit_message_text.assert_not_awaited()

    async def test_missing_channel(self):
        with patch.object(bot, "CHANNEL_ID", None):
            cb = await self.press("post")
        self.assertIn("/settings", cb.answer.await_args.args[0])
        self.assertIsNotNone(self.store.get(self.draft.id))
        self.api.send_photo.assert_not_awaited()

    async def test_manual_double_click(self):
        await asyncio.gather(self.press("post"), self.press("post"))
        self.api.send_photo.assert_awaited_once()
        self.assertEqual(self.api.send_photo.await_args.args[0], self.channel)
        self.assertIsNone(self.store.get(self.draft.id))
        self.assertEqual(self.store.conn.execute("SELECT status FROM published").fetchone()[0], "sent")
        self.assertEqual(self.store.conn.execute("SELECT count(*) FROM price_watch").fetchone()[0], 0)

    async def test_retry_after_returns_draft_without_retry(self):
        self.api.send_photo.side_effect = TelegramRetryAfter(
            method=SendPhoto(chat_id=self.channel, photo="file"), message="wait", retry_after=10)
        await self.press("post")
        draft = self.store.get(self.draft.id)
        self.assertEqual(draft.state, "draft")
        self.assertIsNone(draft.due_at)
        self.assertIsNone(draft.view_id)
        await self.press("post")
        self.api.send_photo.assert_awaited_once()

    async def test_interrupted_send_is_never_retried(self):
        self.assertTrue(self.store.claim(self.draft, self.channel, int(time.time())))
        with patch("drafts.time.time", return_value=int(time.time()) + SEND_LEASE + 10):
            self.assertEqual(self.store.page(1, 2, 0, 10)[0].state, "uncertain")
        self.assertEqual(self.store.conn.execute("SELECT status FROM published").fetchone()[0], "uncertain")
        self.assertNotIn("bm:post:", str(bot.preview_keyboard(self.store.get(self.draft.id))))
        await self.press("post")
        self.api.send_photo.assert_not_awaited()

    async def test_old_scheduled_entry_is_editable_after_restart(self):
        # Воспроизводим старый формат файла, разрешавший состояние queued.
        with self.store.conn:
            self.store.conn.execute("PRAGMA ignore_check_constraints = ON")
            self.store.conn.execute("UPDATE drafts SET state='queued', due_at=1, destination='@old'")
            self.store.conn.execute("PRAGMA ignore_check_constraints = OFF")
        for _ in range(2):
            reopened = DraftStore(self.path)
            self.addCleanup(reopened.close)
            draft = reopened.get(self.draft.id)
            self.assertEqual(draft.revision, self.draft.revision + 1)
            self.assertEqual((draft.state, draft.view_id, draft.due_at, draft.destination), ("draft", None, None, None))
            self.assertEqual(draft.items[0].photo, b"photo")
            self.assertEqual(reopened.count_drafts(1, 2), 1)
            self.assertEqual(reopened.count_drafts(3, 4), 0)
            active, _ = publication_settings.startup_channel(reopened, self.path, 456, self.channel)
            self.assertIsNone(active)
        await self.press("post")
        self.api.send_photo.assert_not_awaited()
        self.assertTrue(reopened.update(draft, "Подборка", draft.items, comment="Обновлено"))

    def test_persistent_data(self):
        with patch.dict(os.environ, {"RAILWAY_PROJECT_ID": "project"}, clear=True):
            with self.assertRaises(SystemExit):
                data_path("test.db")
            os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = str(self.path.parent)
            self.assertEqual(data_path("db.sqlite3"), self.path)
