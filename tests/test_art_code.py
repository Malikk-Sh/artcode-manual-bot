"""Public behavior of ART_CODE_WB, with no Telegram or paid parser requests."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

import apify_ozon
import report
import bot
import publication_settings as settings
from card import Product
from collage import collage_heading, post_caption, post_photo
from delivery import SEND_UNKNOWN, publish
from drafts import DraftItem, DraftStore
import runtime_diagnostics as runtime


class ChannelEditor(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "drafts.sqlite3"
        self.store = DraftStore(self.database)
        self.addCleanup(self.store.close)
        settings.init(self.store)
        with BytesIO() as data, Image.new("RGB", (240, 320), "silver") as picture:
            picture.save(data, format="JPEG")
            photo = data.getvalue()
        self.product = Product(
            "ozon", "Термокружка для долгих поездок", "https://www.ozon.ru/product/123456/",
            price=978, conditional_price=899, conditional_note="с Ozon Картой",
            price_note="по данным Apify",
        )
        self.item = DraftItem(self.product, photo)
        self.draft = self.store.create(1, 2, (self.item,) * 2)

    def test_public_and_admin_price(self):
        for count in (1, 2):
            draft = replace(self.draft, items=(self.item,) * count)
            self.assertNotIn("Apify", post_caption(draft))
            self.assertNotIn("Apify", bot.preview_text(draft))
            self.assertIn("с Ozon Картой", post_caption(draft))
            self.assertIn("899", post_caption(draft))
            public = post_caption(draft, public=True)
            self.assertIn("~ <b>899", public)
            self.assertIn(self.product.url, public)
            for hidden in ("Apify", "Картой", "978"):
                self.assertNotIn(hidden, public)
        normal = replace(self.item, product=replace(self.product, conditional_price=None))
        self.assertIn("~ <b>978", post_caption(replace(draft, items=(normal,)), public=True))
        self.assertIn("по данным Apify", "\n".join(report.summary(self.product, True, [])))

    async def test_saved_draft_keeps_diagnostics_separate(self):
        stored = self.store.get(self.draft.id)
        item = stored.items[0]
        self.assertEqual(item.product.price_note, "по данным Apify")
        for note in ("по данным Apify", "с Ozon Картой · Apify", "по данным WBCON"):
            p = replace(item.product, price_note=note, price_source="apify", price_at=int(time.time()),
                        alternatives={"price": {"value": "750", "label": "Apify", "source": "apify"}})
            draft = replace(stored, items=(replace(item, product=p),))
            with patch.object(bot, "send_view", AsyncMock()) as send:
                await bot.show_item(None, self.store, draft, 0, more=True)
            title, buttons = send.await_args.args[3:5]
            self.assertIn("🩺 Диагностика", str(buttons))
            for text in (title, bot.preview_text(draft)):
                self.assertIn("с Ozon Картой", text)
                self.assertIn("750", text)
                self.assertNotIn("Apify", text)
                self.assertNotIn("WBCON", text)

    async def test_failed_import_is_actionable_without_technical_details(self):
        p = Product("ozon", "", "https://ozon.ru/t/AbC1234",
                    gaps={"title": "Apify: ошибка (HTTP 401) · invalid-token"})
        draft = replace(self.draft, items=(DraftItem(p),))
        with patch.object(bot, "send_view", AsyncMock()) as send:
            await bot.show_item(None, self.store, draft, 0, more=True)
        for text in (bot.preview_text(draft), send.await_args.args[3]):
            self.assertIn("Осталось заполнить", text)
            for private in ("apify", "railway", "http", "invalid-token"):
                self.assertNotIn(private, text.casefold().replace(p.url.casefold(), ""))
        with patch.dict("os.environ", APIFY_OZON_SHORT_TOKEN="test-only"):
            self.assertIn("отклонил ключ", "\n".join(report.summary(p, False, [])))

    def test_title_and_square_dense_collages(self):
        self.assertEqual(collage_heading(self.draft, True), "")
        heading = "Для долгих поездок за город"
        draft = replace(self.draft, heading=heading, collage_heading_override=True)
        self.assertEqual(collage_heading(draft, False), heading)
        self.assertTrue(self.store.update(draft, heading, draft.items))
        self.assertTrue(self.store.get(draft.id).collage_heading_override)
        hidden = replace(draft, heading="-")
        self.assertEqual(collage_heading(hidden, True), "")
        self.assertTrue(post_caption(hidden, public=True).startswith("1. "))
        for count in range(1, 7):
            for layout in ("auto", "alternate"):
                with self.subTest(count=count, layout=layout):
                    data = post_photo(replace(draft, items=(self.item,) * count, layout=layout))
                    expected_height = 864 if count == 3 and layout == "auto" else 1080
                    with Image.open(BytesIO(data)) as picture:
                        self.assertEqual(picture.size, (1080, expected_height))

    def test_destination_persists_and_invalidates_old_buttons(self):
        channel = settings.Channel(-1000000000001, "Тестовый канал", "example_test")
        another = -1000000000002
        active, binding = settings.startup_channel(self.store, self.database, 123, another)
        self.assertIsNone(active)
        settings.switch(self.store, channel, active, binding)
        self.assertFalse(hasattr(bot, "AUTO_POST"))
        self.assertFalse(self.store.claim(self.draft, another, int(time.time())))
        reopened = DraftStore(self.database)
        try:
            for bot_id, configured, expected in (
                (123, another, channel.id), (456, another, None), (123, "@new_test", None),
            ):
                with self.subTest(bot_id=bot_id, configured=configured):
                    active, _ = settings.startup_channel(reopened, self.database, bot_id, configured)
                    self.assertEqual(active, expected)
        finally:
            reopened.close()

    async def test_runtime_reports_persisted_uncertain_delivery(self):
        api = AsyncMock()
        api.send_photo.side_effect = TimeoutError("private-address")
        with self.assertLogs(runtime.log, "INFO") as journal, runtime.RuntimeDiagnostics().running(), \
                runtime.stage("manual.publish"), patch("delivery.post_photo", return_value=b"photo"):
            text, _ = await publish(api, self.store, self.draft, -1000000000001)
        self.assertEqual(text, SEND_UNKNOWN)
        self.assertEqual(self.store.get(self.draft.id).state, "uncertain")
        self.assertTrue(any("event=delivery" in line and "outcome=uncertain" in line for line in journal.output))
        api.send_photo.assert_awaited_once()

    def test_first_start_with_legacy_settings_does_not_adopt_them(self):
        channel = -1000000000002
        self.assertTrue(self.store.claim(self.draft, channel, int(time.time())))
        active, _ = settings.startup_channel(self.store, self.database, 123, channel)
        self.assertIsNone(active)
        with self.store.conn:
            settings.write(self.store.conn, "channel", str(channel))
        active, _ = settings.startup_channel(self.store, self.database, 123, channel)
        self.assertIsNone(active)

    async def test_settings_confirms_configured_channel_before_manual_publication(self):
        test = settings.Channel(-1000000000001, "Тестовый канал", "example_test")
        with self.store.conn:
            settings.write(self.store.conn, "channel", "@production")
        active, binding = settings.startup_channel(self.store, self.database, 123, test.id)

        def set_active(value):
            nonlocal active
            active = value

        panel = settings.make_router(lambda uid: uid == 1, lambda: active, set_active,
                                     lambda *_: None, (), configured_channel=test.id, binding=binding)
        handle = panel.callback_query.handlers[0].callback
        api = AsyncMock()
        api.get_chat.return_value = SimpleNamespace(type="channel", id=test.id, title=test.title, username=test.username)
        api.get_chat_member.return_value = SimpleNamespace(status="administrator", can_post_messages=True)
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1), answer=AsyncMock(), data="pub:configured",
            message=SimpleNamespace(chat=SimpleNamespace(id=2, type="private"), message_id=42),
        )
        await handle(callback, api, self.store)
        self.assertIsNone(active)
        self.assertIn("Для отправки нажмите", api.send_message.await_args.args[1])
        confirmation = api.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        callback.data = confirmation.callback_data
        await handle(callback, api, self.store)
        self.assertEqual(active, test.id)
        self.assertEqual(settings.startup_channel(self.store, self.database, 123, test.id)[0], test.id)

    async def test_heading_toggle_edits_same_message(self):
        panel = settings.make_router(lambda uid: uid == 1, lambda: None, lambda _: None,
                                     lambda *_: None, (), configured_channel=None, binding="test-binding")
        handle = panel.callback_query.handlers[0].callback
        api = AsyncMock()
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1), answer=AsyncMock(), data="pub:open",
            message=SimpleNamespace(chat=SimpleNamespace(id=2, type="private"), message_id=42),
        )

        def heading_button(markup):
            rows = [row for row in markup.inline_keyboard
                    if any((b.callback_data or "").startswith("pub:headings:") for b in row)]
            self.assertEqual([len(row) for row in rows], [1])
            return rows[0][0]

        await handle(callback, api, self.store)
        on = heading_button(api.send_message.await_args.kwargs["reply_markup"])
        self.assertEqual(on.text, "✅ Показывать название на коллажах")
        callback.data = on.callback_data
        for _ in range(2):
            await handle(callback, api, self.store)
            self.assertFalse(self.store.collage_headings_enabled())
        edited = api.edit_message_text.await_args.kwargs
        self.assertEqual(edited["message_id"], 42)
        off = heading_button(edited["reply_markup"])
        self.assertEqual(off.text, "❌ Показывать название на коллажах")
        callback.data = off.callback_data
        await handle(callback, api, self.store)
        self.assertTrue(self.store.collage_headings_enabled())
        api.send_message.assert_awaited_once()

    def test_apify_rows_are_matched_by_market_and_sku(self):
        self.assertIsNone(apify_ozon.matched_row("ozon", [{"id": 99}], "42"))
        self.assertIsNone(apify_ozon.matched_row("wb", [{"type": "review", "nmId": 42}], "42"))
        rows = [{"type": "product", "nmId": 42}, {"type": "product", "nmId": 43}]
        self.assertEqual(apify_ozon.matched_row("wb", rows, "42"), rows[0])
