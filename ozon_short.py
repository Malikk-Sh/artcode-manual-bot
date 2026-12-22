"""Резерв для ссылок ozon.ru/t/… без артикула. Один платный запуск на ссылку."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import os
import re
import time
from dataclasses import dataclass

import httpx

import apify_ozon as api
import net
import state
from card import ParseError, Product
from diagnostics import Timer, capture, current_events, event, step
from links import LinkError, allowed_url, article_url
from runtime_diagnostics import stage

SOURCE = "apify.ozon_short"
ENDPOINT = api.API_BASE + "/actors/cliqtomedia~ozon-scraper/runs"
MAX_USD = "0.04"
_recent = net.TTLCache(ttl=300, limit=128)
_slots = asyncio.Semaphore(3)


def token() -> str:
    return os.getenv("APIFY_OZON_SHORT_TOKEN", "").strip()


def canonical_url(value) -> str:
    """Передаём только публичный код, без параметров из сообщения."""
    try:
        url = allowed_url(value, ("ozon.ru",))
    except LinkError:
        return ""
    match = re.fullmatch(r"/t/([A-Za-z0-9_-]{3,64})/?", url.path)
    if not match or url.host not in ("ozon.ru", "www.ozon.ru"):
        return ""
    return "https://ozon.ru/t/" + match.group(1)


def parse(rows) -> Product:
    invalid = ParseError("Apify не вернул одну подтверждённую карточку Ozon.")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise invalid
    row = rows[0]
    sku = str(row.get("sku"))
    if (row.get("status") != "complete" or row.get("dataLevel") != "product"
            or row.get("source") != "ozon.ru" or row.get("query") or row.get("error")
            or not re.fullmatch(r"[1-9][0-9]{0,15}", sku) or not isinstance(row.get("url"), str)):
        raise invalid
    try:
        url = allowed_url(row["url"], ("ozon.ru",))
    except LinkError:
        raise invalid from None
    if url.host not in ("ozon.ru", "www.ozon.ru") or not re.fullmatch(rf"/product/(?:[^/]+-)?{sku}/?", url.path):
        raise invalid
    base = Product("ozon", "", article_url("ozon", sku))
    # Общие проверки валюты, свежести цены, условий Ozon Карты и доменов фотографий.
    product = api.parse(base, [{
        "id": sku, "title": row.get("name"), "imageUrls": row.get("images"),
        "priceWithoutCard": row.get("price"), "cardPrice": row.get("cardPrice"),
        "currency": row.get("currency"), "scrapedAt": row.get("fetchedAt"),
        "isAvailable": row.get("isAvailable"),
    }], time.time())
    product.price_unavailable = row.get("isAvailable") is False
    product.used_fallback = True
    return product


def _client(key):
    return httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5), follow_redirects=False,
                             headers={"Authorization": "Bearer " + key})


async def _run(key, link):
    async with _client(key) as client:
        # POST не повторяем даже при потере ответа. Повторять можно только чтение.
        response = await client.post(
            ENDPOINT, params={"timeout": 150, "maxTotalChargeUsd": MAX_USD, "restartOnError": "false"},
            json={"productUrls": [link], "queries": [], "listingUrls": [], "maxItems": 1,
                  "storefront": "ru", "maxReviews": 0, "maxQuestions": 0, "monitor": False},
        )
        run = api.parse_run(api.read_response(response, SOURCE))
        while run.status in api._RUNNING:
            data = await api.read_run_data(client, f"{api.API_BASE}/actor-runs/{run.id}", SOURCE,
                                           params={"waitForFinish": 20}, timeout=httpx.Timeout(25, connect=5))
            run = api.parse_run(data, run.id)
            if run.status in api._RUNNING:
                await asyncio.sleep(1)
        if run.status != "SUCCEEDED" or not run.dataset:
            raise ParseError(f"Apify завершил обработку без результата ({run.status}).")
        rows = await api.read_run_data(client, f"{api.API_BASE}/datasets/{run.dataset}/items", SOURCE,
                                       params={"limit": 2, "clean": "true"})
        return parse(rows)


@dataclass(frozen=True)
class Result:
    product: Product | None = None
    error: str = ""
    http: int | None = None
    detail: str = ""
    outcome: str = "error"


async def _attempt(key, link, cache_key):
    async with _slots:
        pause = state.STATE.blocked(SOURCE)
        if pause:
            return Result(error="Apify временно ограничил запросы.", outcome="limit", http=429)
        with capture():
            try:
                product = await asyncio.wait_for(_run(key, link), timeout=180)
                result = Result(product=product)
            except asyncio.CancelledError:
                _recent.set(cache_key, Result(error="Не удалось подтвердить запуск Apify."))
                raise
            except ParseError as exc:
                records = current_events()
                last = records[-1] if records else None
                result = Result(error=str(exc), http=last.http if last else None,
                                detail=last.detail if last else "", outcome=last.outcome if last else "empty")
            except (asyncio.TimeoutError, httpx.TimeoutException):
                result = Result(error="Apify не ответил вовремя.", outcome="timeout")
            except (httpx.HTTPError, ValueError, RecursionError, TypeError, OverflowError):
                result = Result(error="Не удалось прочитать ответ Apify.")
        _recent.set(cache_key, result)
        return result


async def lookup(url, *, allow_start: bool) -> Product:
    key, link = token(), canonical_url(url)
    if not key or not link:
        raise ParseError("Для короткой ссылки Ozon нужен отдельный ключ Apify.")
    cache_key = (SOURCE, hashlib.sha256(key.encode()).digest(), link)
    result = _recent.get(cache_key)
    cached = result is not None
    if not cached and not allow_start:
        event(SOURCE, "skipped")
        raise ParseError("Диагностика не запускает сбор через Apify. Отправьте ссылку обычным сообщением.")
    with stage("import.apify.ozon_short"), Timer() as timer:
        if not cached:
            result = await net.once(cache_key, lambda: _attempt(key, link, cache_key))
    label = "Apify · короткая ссылка" + (" (из памяти)" if cached else "")
    if result.error:
        event(SOURCE, result.outcome, http=result.http, detail=result.detail, ms=timer.ms)
        step(label, result.error)
        raise ParseError(result.error)
    product = copy.deepcopy(result.product)
    if product.price_at and time.time() - product.price_at > state.PRICE_FRESH:
        product.price = product.price_at = product.conditional_price = None
        product.price_source = product.price_note = product.conditional_note = ""
    fields = tuple(name for name, value in (("название", product.title), ("цена", product.price),
                                            ("фото", product.image_urls)) if value)
    event(SOURCE, "cached" if cached else "ok", fields=fields, ms=timer.ms)
    step(label, ", ".join(fields) or "получен только артикул")
    return product
