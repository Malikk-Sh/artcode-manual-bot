import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx

import apify_ozon
import bot
import ozon
import ozon_short as short
import report
import wbcon
from card import ParseError, Product
from drafts import DraftItem
from isolation import CleanState
from links import LinkError

SHORT = "https://ozon.ru/t/AbC1234"
URL = "https://www.ozon.ru/product/karta-1234567/"
PHOTO = "https://ir-20.ozone.ru/s3/test.jpg"
KEY = "test-only-short-key"


def row(**overrides):
    data = dict(status="complete", source="ozon.ru", dataLevel="product", sku="1234567",
                url=URL, name="Карта памяти", images=[PHOTO], price=975, cardPrice=900,
                fetchedAt=datetime.now(timezone.utc).isoformat(), currency="RUB", isAvailable=True)
    return {**data, **overrides}


class ShortLinks(CleanState, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        short._recent.clear()
        self.enterContext(patch.dict(os.environ, APIFY_OZON_SHORT_TOKEN=KEY,
                                     APIFY_OZON_FALLBACK="0", OZON_PRICE_FALLBACK="0"))
        self.slots = asyncio.Semaphore(1)
        self.requests = []
        self.native = []
        self.rows = [row()]
        self.enterContext(patch.object(ozon, "make_client", side_effect=lambda **kw:
                                       httpx.AsyncClient(transport=httpx.MockTransport(self.ozon))))
        self.enterContext(patch.object(bot, "download_jpeg", AsyncMock(return_value=(b"photo", 0))))
        cls = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kw:
                                       cls(**kw) if "transport" in kw else
                                       cls(transport=httpx.MockTransport(self.apify), **kw)))

    def ozon(self, request):
        self.native.append(request.url.host)
        return httpx.Response(403)

    def apify(self, request):
        self.requests.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "test1", "status": "RUNNING"}})
        if request.url.path == "/v2/actor-runs/test1":
            return httpx.Response(200, json={"data": {"id": "test1", "status": "SUCCEEDED",
                                                      "defaultDatasetId": "items2"}})
        self.assertEqual(request.url.path, "/v2/datasets/items2/items")
        return httpx.Response(200, json=self.rows)

    async def test_complete_card_cache_diagnostics_and_charge_limit(self):
        link = SHORT + "?tracking=private#extra"
        [(item, note)] = await bot.retrieve_links([("ozon", link)], self.slots)
        self.assertEqual(self.native, ["ozon.ru", "www.ozon.ru"])
        self.assertFalse(note)
        self.assertFalse(item.missing)
        self.assertEqual(item.photo, b"photo")
        p = item.product
        self.assertEqual(p.url, "https://www.ozon.ru/product/1234567/")
        self.assertEqual((p.title, p.price, p.conditional_price), ("Карта памяти", 975, 900))
        self.assertTrue(p.used_fallback)
        self.assertEqual([e.source for e in p.trace][:3], ["ozon.short", "ozon.short", short.SOURCE])
        p.title = "Ручное исправление"
        cached = await short.lookup(SHORT.replace("ozon.", "www.ozon.") + "/", allow_start=True)
        self.assertEqual(cached.title, "Карта памяти")
        diag = await bot.diagnose(SHORT, self.slots)
        self.assertIn("Apify_short=1", diag)
        self.assertIn("apify.ozon_short:cached", diag)
        self.assertNotIn(KEY, diag)
        self.assertEqual([r.method for r in self.requests], ["POST", "GET", "GET"])
        create = self.requests[0]
        self.assertEqual(create.url.path, "/v2/actors/cliqtomedia~ozon-scraper/runs")
        self.assertEqual(create.url.params["maxTotalChargeUsd"], "0.04")
        self.assertEqual(create.url.params["restartOnError"], "false")
        payload = json.loads(create.content)
        self.assertEqual(payload["productUrls"], [SHORT])
        self.assertEqual(payload["maxItems"], 1)
        self.assertFalse(payload["queries"] or payload["listingUrls"] or payload["monitor"])
        for request in self.requests:
            self.assertEqual(request.headers["Authorization"], "Bearer " + KEY)
            self.assertNotIn(KEY, str(request.url))
            self.assertEqual(request.url.host, "api.apify.com")

    async def test_no_key_no_charge_for_diagnostics_background_or_direct_mode(self):
        self.assertIn("ключ задан", await bot.diagnose("", self.slots))
        self.assertIn("apify.ozon_short:skipped", await bot.diagnose(SHORT, self.slots))
        for mode in ({"allow_paid": False}, {"background": True}, {"direct_only": True}):
            item, _ = await bot.retrieve_item("ozon", SHORT, self.slots, need_photo=False, **mode)
            self.assertTrue(item.missing)
        with patch.dict(os.environ, APIFY_OZON_SHORT_TOKEN="", APIFY_OZON_TOKEN="other", APIFY_OZON_FALLBACK="1"):
            [(item, warning)] = await bot.retrieve_links([("ozon", SHORT)], self.slots)
            self.assertIn("HTTP 403", warning)
            self.assertIn("APIFY_OZON_SHORT_TOKEN", report.next_action(item.product, False, []))
        self.assertFalse(self.requests)

    async def test_normal_resolution_or_foreign_redirect_never_starts_actor(self):
        def redirect(request):
            if request.url.path.startswith("/t/"):
                return httpx.Response(302, headers={"Location": URL})
            return httpx.Response(403)
        self.ozon = redirect
        [(item, _)] = await bot.retrieve_links([("ozon", SHORT)], self.slots)
        self.assertEqual(item.product.url, URL)
        await bot.retrieve_links([("ozon", URL)], self.slots)
        self.ozon = lambda request: httpx.Response(302, headers={"Location": "https://example.org/"})
        with self.assertRaises(LinkError):
            await bot.retrieve_item("ozon", SHORT, self.slots)
        self.assertFalse(self.requests)

    async def test_only_wbcon_after_incomplete_card_and_retry_preserves_edits(self):
        self.rows = [row(price=None, cardPrice=None)]
        quote = Product("ozon", "", URL, price=800, price_source="wbcon")
        with patch.dict(os.environ, OZON_PRICE_FALLBACK="1", APIFY_OZON_TOKEN="other", APIFY_OZON_FALLBACK="1"), \
                patch.object(wbcon, "lookup", AsyncMock(return_value=quote)) as wb, \
                patch.object(apify_ozon, "lookup", AsyncMock()) as other:
            [(fresh, _)] = await bot.retrieve_links([("ozon", SHORT)], self.slots)
            self.assertEqual(fresh.product.price, 800)
            wb.assert_awaited_once()
            self.rows = [row(price=None, cardPrice=None)]
            wb.return_value = Product("ozon", "", URL)
            await bot.retrieve_item("ozon", SHORT, self.slots, retry_apify=True)
            other.assert_not_awaited()
        old = DraftItem(Product("ozon", "Исправлено", SHORT, title_source="manual"))
        merged, changed = bot.merge_missing(old, fresh)
        self.assertEqual(merged.product.title, "Исправлено")
        self.assertEqual(merged.product.url, fresh.product.url)
        self.assertIn("цена", changed)
        self.assertEqual(sum(r.method == "POST" for r in self.requests), 1)

    async def test_parallel_duplicates_and_lost_post_response(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def lost(request):
            self.requests.append(request)
            started.set()
            await release.wait()
            raise httpx.ReadTimeout("sensitive provider message")

        self.apify = lost
        one = asyncio.create_task(short.lookup(SHORT, allow_start=True))
        await asyncio.wait_for(started.wait(), 2)
        two = asyncio.create_task(short.lookup(SHORT + "?second", allow_start=True))
        await asyncio.sleep(0)
        release.set()
        for result in await asyncio.gather(one, two, return_exceptions=True):
            self.assertIsInstance(result, ParseError)
            self.assertNotIn("sensitive", str(result))
        with self.assertRaises(ParseError):
            await short.lookup(SHORT, allow_start=True)
        self.assertEqual(len(self.requests), 1)

    async def test_rate_limit_and_error_report_are_safe(self):
        def limited(request):
            self.requests.append(request)
            return httpx.Response(429, json={"error": {"message": KEY}})
        self.apify = limited
        for link in (SHORT, SHORT + "2"):
            with self.assertRaises(ParseError):
                await short.lookup(link, allow_start=True)
        diag = await bot.diagnose(SHORT, self.slots)
        self.assertIn("apify.ozon_short:limit 429", diag)
        self.assertNotIn(KEY, diag)
        self.assertEqual(len(self.requests), 1)

    async def test_invalid_key_diagnostic_does_not_repeat_post_or_expose_secrets(self):
        def denied(request):
            self.requests.append(request)
            return httpx.Response(401, json={"error": {"type": "invalid-token", "message": KEY}})
        self.apify = denied
        [(item, note)] = await bot.retrieve_links([("ozon", SHORT)], self.slots)
        self.assertIn("401", note)
        self.assertIn("отклонил ключ", report.next_action(item.product, False, []))
        diag = await bot.diagnose(SHORT, self.slots)
        self.assertIn("invalid-token", diag)
        self.assertNotIn(KEY, diag + note)
        self.assertEqual(len(self.requests), 1)

    def test_validate_urls_and_reject_ambiguous_results(self):
        for url in ("https://sub.ozon.ru/t/abc", "https://ozon.ru:81/t/abc",
                    "https://x@ozon.ru/t/abc", "https://ozon.ru/t/abc/more",
                    URL, "https://ozon.ru.example.org/t/abc", "https://ozon.by/t/abc"):
            self.assertFalse(short.canonical_url(url))
        for rows in ([], [row(), row()], [row(sku="999")], [row(url="https://example.org/product/1234567/")],
                     [row(status="not_found")], [row(dataLevel="listing")], [row(query="search")],
                     [row(source="ozon.by")], [row(error=True)], [row(url=SHORT)]):
            with self.assertRaises(ParseError):
                short.parse(rows)

    def test_card_price_and_restrictions(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        for data in (row(fetchedAt=old), row(currency="BYN"), row(isAvailable=False)):
            self.assertIsNone(short.parse([data]).price)
        self.assertTrue(short.parse([row(isAvailable=False)]).price_unavailable)
        card = short.parse([row(price=None, images=["https://example.org/bad.jpg", PHOTO])])
        self.assertIn("с Ozon Картой", card.price_note)
        self.assertEqual(card.price, 900)
        self.assertEqual(card.image_urls, [PHOTO])
