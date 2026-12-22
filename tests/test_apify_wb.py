"""Проверки платного резерва WB без внешних запросов."""
import asyncio
import json
import os
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx

import apify_ozon as api
import bot
import prices
import wbcon
from card import ParseError, Product
from isolation import CleanState

SKU = "866768707"
URL = f"https://www.wildberries.ru/catalog/{SKU}/detail.aspx"
PHOTO = f"https://basket-01.wbbasket.ru/vol8667/part866768/{SKU}/images/big/1.webp"
KEY = "test-only-wb-key"


class WildberriesFallback(CleanState, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, APIFY_WB_TOKEN=KEY, APIFY_WB_FALLBACK="1",
                                     APIFY_OZON_TOKEN="", WB_DEST="-1257786", WB_PRICE_FALLBACK="1",
                                     BHAPI_WB_TOKEN="", PARSERHUB_TOKEN=""))
        api._recent.clear()
        self.addCleanup(api._recent.clear)
        self.product = Product("wb", "Термос", URL, image_urls=[PHOTO])
        self.slots = asyncio.Semaphore(2)
        self.requests = []
        self.status = "SUCCEEDED"
        self.rows = [dict(type="product", nmId=int(SKU), name="Термос", price=975, currency="RUB",
                          inStock=True, dest=-1257786, images=[PHOTO],
                          scrapedAt=datetime.now(timezone.utc).isoformat())]
        self.enterContext(patch.object(prices, "fetch_wb", AsyncMock(return_value=self.product)))
        self.enterContext(patch.object(bot, "download_jpeg", AsyncMock(return_value=(b"photo", 0))))
        self.wbcon = self.enterContext(patch.object(wbcon, "lookup_batch", AsyncMock(side_effect=ParseError("429"))))
        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kw:
                                       client(transport=httpx.MockTransport(self.respond), **kw)))

    def respond(self, request):
        self.requests.append(request)
        self.assertEqual(request.url.host, "api.apify.com")
        self.assertEqual(request.headers["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, str(request.url))
        if request.method == "POST":
            self.assertEqual(request.url.path, "/v2/actors/automation-lab~wildberries-scraper/runs")
            self.assertEqual(request.url.params["maxTotalChargeUsd"], "0.10")
            self.assertEqual(request.url.params["restartOnError"], "false")
            payload = json.loads(request.content)
            self.assertEqual(payload["productIds"], [SKU])
            self.assertEqual(payload["dest"], -1257786)
            self.assertEqual(payload["maxItems"], 1)
            self.assertFalse(payload["searchQueries"] or payload["startUrls"] or payload["includeReviews"])
            if self.status == "LOST":
                raise httpx.ReadTimeout("lost POST response")
            return httpx.Response(201, json={"data": {"id": "testWB", "status": "RUNNING"}})
        if request.url.path == "/v2/actor-runs/testWB":
            return httpx.Response(200, json={"data": {"id": "testWB", "status": self.status,
                                                      "defaultDatasetId": "itemsWB"}})
        self.assertEqual(request.url.path, "/v2/datasets/itemsWB/items")
        return httpx.Response(200, json=self.rows)

    def posts(self):
        return sum(r.method == "POST" for r in self.requests)

    async def test_wbcon_is_first_then_apify_fills_missing_price(self):
        [(item, _)] = await bot.retrieve_links([("wb", URL)], self.slots)
        self.wbcon.assert_awaited_once()
        self.assertFalse(item.missing)
        self.assertEqual((item.product.price, item.product.price_source), (975, "apify"))
        self.assertEqual([r.method for r in self.requests], ["POST", "GET", "GET"])

    async def test_wbcon_success_complete_and_unavailable_cards_do_not_launch(self):
        self.wbcon.side_effect = None
        self.wbcon.return_value = [replace(self.product, price=800)]
        [(item, _)] = await bot.retrieve_links([("wb", URL)], self.slots)
        self.assertEqual((item.product.price, item.product.price_source), (800, "wbcon"))
        for product in (replace(self.product, price=500), replace(self.product, price_unavailable=True)):
            await prices.supplement_one(product, allow_paid=True, background=False)
        self.assertFalse(self.requests)

    async def test_diagnostics_background_and_disabled_modes_are_free(self):
        diag = await bot.diagnose("", self.slots)
        self.assertIn("Apify вкл. без автоповтора", diag)
        self.assertNotIn(KEY, diag)
        self.assertIn("Apify_wb=1", await bot.diagnose(URL, self.slots))
        await prices.supplement_one(self.product, allow_paid=True, background=True)
        for settings in (dict(APIFY_WB_FALLBACK="0"), dict(APIFY_WB_TOKEN=""),
                         dict(APIFY_WB_TOKEN="${{APIFY_OZON_SHORT_TOKEN}}")):
            with patch.dict(os.environ, **settings):
                self.assertFalse(api.automatic("wb"))
                await prices.supplement_one(self.product, allow_paid=True, background=False)
        self.assertFalse(self.requests)

    async def test_no_second_paid_run_for_empty_failed_timeout_or_lost_reply(self):
        self.rows = []
        for status in ("SUCCEEDED", "FAILED", "TIMED-OUT", "LOST"):
            with self.subTest(status=status):
                api._recent.clear()
                self.requests.clear()
                self.status = status
                for _ in range(2):
                    with self.assertRaises(ParseError):
                        await api.lookup(self.product, auto_retry=True)
                self.assertEqual(self.posts(), 1)

    async def test_manual_retry_after_timeout_starts_at_most_one_new_run(self):
        self.status, self.rows = "TIMED-OUT", []
        for attempt in (1, 2):
            with self.assertRaises(ParseError):
                await api.lookup(self.product, retry=attempt > 1, auto_retry=True)
            self.assertEqual(self.posts(), attempt)

    async def test_parallel_duplicates_and_repeat_share_one_run(self):
        a, b = await asyncio.gather(api.lookup(self.product), api.lookup(self.product))
        c = await api.lookup(self.product)
        self.assertEqual([p.price for p in (a, b, c)], [975] * 3)
        self.assertEqual(self.posts(), 1)
