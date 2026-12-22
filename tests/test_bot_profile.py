"""Два аккаунта на одном диске. Проверки без реального Telegram."""
import asyncio
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import bot_profile as profile
import publication_settings as settings
from card import Product
from data_paths import data_path
from drafts import DraftItem, DraftStore


class ProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.dict(os.environ, {
            "RAILWAY_PROJECT_ID": "project", "RAILWAY_VOLUME_MOUNT_PATH": folder,
            "BOT_TOKEN": "111:fixture", "ADMIN_IDS": "10,20", "CHANNEL_ID": "",
            "BORZMARKET_ACTIVE": "0", "BORZMARKET_BOT_TOKEN": "222:another",
            "BORZMARKET_ADMIN_IDS": "30", "BORZMARKET_CHANNEL_ID": "@testchannel",
        }, clear=True))
        self.api = AsyncMock()
        self.api.id = 222
        self.api.get_me.return_value = SimpleNamespace(id=222, username="fixture_bot")
        self.api.get_webhook_info.return_value = SimpleNamespace(url="")
        self.api.get_chat.return_value = SimpleNamespace(type="channel", id=-100007, title="Test", username="testchannel")
        self.api.get_chat_member.return_value = SimpleNamespace(status="administrator", can_post_messages=True)

    def test_separate_files_and_accounts(self):
        self.assertEqual(profile.admin_ids(), {10, 20})
        self.assertEqual(profile.telegram_token(), "111:fixture")
        self.assertFalse(profile.configured_channel())
        default = data_path("borzmarket.sqlite3")
        default.write_bytes(b"fixture")
        self.assertEqual(default, self.root / "borzmarket.sqlite3")
        with patch.dict(os.environ, BORZMARKET_ACTIVE="1"):
            self.assertEqual(profile.admin_ids(), {10, 20, 30})
            self.assertEqual(profile.configured_channel(), "@testchannel")
            self.assertEqual(profile.telegram_token(), "222:another")
            self.assertEqual(data_path("tg_preview.session").parent, self.root / "borzmarket-222")
            self.assertFalse(data_path("borzmarket.sqlite3").exists())
        self.assertEqual(data_path("borzmarket.sqlite3").read_bytes(), b"fixture")
        self.assertNotIn(30, profile.admin_ids())

    def test_fail_closed_on_invalid_config(self):
        os.environ["BORZMARKET_ACTIVE"] = "1"
        for value in ("", "bad-token", "111:reissued"):
            with patch.dict(os.environ, BORZMARKET_BOT_TOKEN=value):
                with self.assertRaises(ValueError):
                    profile.telegram_token()
        for values in ({"BORZMARKET_ADMIN_IDS": "30x44"}, {"ADMIN_IDS": ""}):
            with patch.dict(os.environ, **values):
                with self.assertRaises(ValueError):
                    profile.admin_ids()

    async def test_preflight_is_read_only(self):
        self.api.__aenter__.return_value = self.api
        with patch.object(bot, "Bot", return_value=self.api), self.assertLogs("shopbot") as logs:
            await bot.check_borzmarket_candidate()
        self.assertIn("can_post=1", str(logs.output))
        self.assertNotIn(profile.candidate_token(), str(logs.output))
        self.api.get_me.assert_awaited_once()
        self.api.get_chat_member.assert_awaited_once_with(-100007, 222, request_timeout=12)
        self.api.get_updates.assert_not_awaited()
        self.api.delete_webhook.assert_not_awaited()
        self.api.send_message.assert_not_awaited()
        self.api.send_photo.assert_not_awaited()
        with patch.dict(os.environ, BORZMARKET_ACTIVE="1"), patch.object(bot, "Bot") as other:
            await bot.check_borzmarket_candidate()
            other.assert_not_called()

    async def test_no_channel_selection_without_post_permission_or_after_copy(self):
        os.environ["BORZMARKET_ACTIVE"] = "1"
        path = data_path("borzmarket.sqlite3")
        store = DraftStore(path)
        self.addCleanup(store.close)
        settings.init(store)
        channel, binding = settings.startup_channel(store, path, 222, "@testchannel")
        self.api.get_chat_member.return_value.can_post_messages = False
        with self.assertLogs("shopbot", level="WARNING"):
            self.assertIsNone(await bot.verified_destination(self.api, store, channel, binding))
        self.api.get_chat_member.return_value.can_post_messages = True
        destination = await bot.verified_destination(self.api, store, channel, binding)
        self.assertEqual(destination, -100007)
        self.assertEqual(settings.startup_channel(store, path, 222, "@testchannel")[0], -100007)
        changed, binding = settings.startup_channel(store, path, 222, "@different")
        self.assertIsNone(await bot.verified_destination(self.api, store, changed, binding))
        self.api.send_photo.assert_not_awaited()

    async def test_customer_can_only_publish_own_draft_manually(self):
        os.environ["BORZMARKET_ACTIVE"] = "1"
        store = DraftStore(data_path("borzmarket.sqlite3"))
        self.addCleanup(store.close)
        item = DraftItem(Product("wb", "Термос", "https://www.wildberries.ru/catalog/12345/detail.aspx", price=555), b"photo")
        draft = store.create(30, 30, (item,))
        self.assertTrue(store.bind_view(draft, 99))
        self.api.send_photo.return_value = SimpleNamespace(
            chat=SimpleNamespace(id=-100007, username="testchannel"), message_id=1,
            date=datetime.now(timezone.utc), get_url=lambda: None)
        with patch.multiple(bot, ADMIN_IDS=profile.admin_ids(), CHANNEL_ID=-100007), \
                patch("delivery.post_photo", return_value=b"prepared"):
            self.assertTrue(bot.is_admin(10))
            self.assertTrue(bot.is_admin(30))
            self.assertFalse(bot.is_admin(40))
            self.assertEqual(store.count_drafts(10, 10), 0)
            for user in (40, 10, 30, 30):
                callback = SimpleNamespace(
                    from_user=SimpleNamespace(id=user), message=SimpleNamespace(chat=SimpleNamespace(id=30), message_id=99),
                    data=f"bm:post:{draft.id}:{draft.revision}", answer=AsyncMock())
                await bot.on_callback(callback, self.api, store, asyncio.Semaphore(2))
                if user != 30:
                    self.api.send_photo.assert_not_awaited()
            self.api.send_photo.assert_awaited_once()
            self.assertEqual(self.api.send_photo.await_args.args[0], -100007)
