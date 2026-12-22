"""Read recent quotes for products already tracked in the owner's ParserHub account."""
import hashlib
import json
import os
import time

import httpx

from card import ParseError, Product, parse_price
from diagnostics import event
from storefront import images, retry_after, sku_in_url
import net
import state


_covers = net.TTLCache(300, 4)


def token():
    return os.getenv("PARSERHUB_TOKEN", "").strip()


def available(product):
    if not token() or not sku_in_url(product.url):
        return False
    if product.marketplace == "ozon":
        return True
    return (product.marketplace == "wb" and "size" not in httpx.URL(product.url).params
            and (os.getenv("WB_DEST") or "-1257786") == "-1257786")


def parse(product, payload, now):
    market = product.marketplace
    sku = sku_in_url(product.url)
    id_field = "sku" if market == "ozon" else "article"
    rows = [r for r in payload if isinstance(r, dict) and str(r.get(id_field)) == sku] if isinstance(payload, list) else []
    if len(rows) != 1:
        raise ParseError("ParserHub: артикул не найден в мониторинге.")
    row = rows[0]
    name = row.get("name")
    result = Product(market, name.strip() if isinstance(name, str) else "", product.url)
    result.title_source = "parserhub" if result.title else ""
    latest, latest_at = None, 0
    history = row.get("today_history")
    for sample in history if isinstance(history, list) else ():
        stamp = state.fresh_sample(sample.get("recorded_at"), now) if isinstance(sample, dict) else None
        if stamp is not None and stamp > latest_at:
            latest, latest_at = sample, stamp
    if latest:
        if market == "ozon":
            ordinary = parse_price(latest.get("price_without_card"))
            card = parse_price(latest.get("price_with_card"))
            result.price = ordinary or card
            result.conditional_price = card
            result.conditional_note = "с Ozon Картой" if card else ""
            note = "по данным ParserHub" if ordinary else "с Ozon Картой · ParserHub"
        else:
            result.price = parse_price(latest.get("price_spp"))
            note = "регион и вариант сервиса ParserHub"
        if result.price:
            result.price_at = int(latest_at)
            result.price_source, result.price_note = "parserhub", note
    return result


async def read_api(market, route, key, params=None):
    source = "parserhub." + market
    if state.STATE.blocked("parserhub"):
        event(source, "skipped")
        raise ParseError("ParserHub на паузе.")
    url = f"https://parserhub.ru/api/{market}/products/{route}/"
    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Authorization": "Token " + key}, params=params) as response:
                if response.status_code == 429:
                    until = time.time() + max(60, retry_after(response.headers.get("Retry-After")) or 60)
                    state.STATE.block("parserhub", until, "HTTP 429")
                    event(source, "limit", http=429, retry_at=until)
                    raise ParseError("ParserHub ограничил запросы.")
                if response.status_code != 200:
                    event(source, "error", http=response.status_code)
                    raise ParseError(f"ParserHub · HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    if len(data) + len(chunk) > 4 * 1024 * 1024:
                        event(source, "error", detail="слишком большой ответ")
                        raise ParseError("Список ParserHub слишком большой.")
                    data.extend(chunk)
                return json.loads(data)
    except (httpx.HTTPError, ValueError, ImportError, RecursionError) as err:
        event(source, "error", detail=type(err).__name__)
        raise ParseError("ParserHub временно недоступен.") from err


async def cover_for(product, key):
    market = product.marketplace
    cache_key = (market, hashlib.sha256(key.encode()).digest())
    async def load():
        rows = await read_api(market, "all", key)
        if not isinstance(rows, list):
            raise ParseError("ParserHub не вернул каталог.")
        id_field, field = ("sku", "cover_image") if market == "ozon" else ("article", "image")
        covers = {str(row.get(id_field)): row[field] for row in rows
                  if isinstance(row, dict) and isinstance(row.get(field), str)}
        _covers.set(cache_key, covers)
        return covers
    covers = _covers.get(cache_key)
    if covers is None:
        covers = await net.once(("parserhub.covers", cache_key), load)
    return images(product, [covers.get(sku_in_url(product.url))])


async def lookup(product):
    market = product.marketplace
    source = "parserhub." + market
    param = "sku" if market == "ozon" else "article"
    key = token()
    rows = await read_api(market, "history", key, {"days": 0, param: sku_in_url(product.url)})
    try:
        result = parse(product, rows, time.time())
    except ParseError:
        event(source, "empty", http=200)
        raise
    if not product.image_urls:
        try:
            result.image_urls = await cover_for(product, key)
        except ParseError:
            pass  # A separate photo request may fail after the price was received.
        if result.image_urls:
            result.photo_source = "parserhub"
    event(source, "ok" if result.price or result.image_urls else "empty", http=200,
          detail="" if result.price else "нет свежей цены")
    return result
