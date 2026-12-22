"""Парсер цен BorzMarket. Работает отдельно от Telegram.

Порядок источников (v10):
  1. Площадка: Ozon — публичная страница товара, WB — витрина цен и каталог фото.
  2. Память бота: название и ссылки на фото из прошлых импортов; цена — только свежая (до 10 мин),
     иначе справка с датой.
  3. Резерв: WBCON (демо, 2 запроса в минуту), BHAPI (ключ владельца).
Каждое поле хранит источник, а цена — время, когда её показал источник.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path

import httpx

from card import ParseError, Product, fmt_price, parse_price, with_article_price
from runtime_diagnostics import stage
from diagnostics import capture, capture_events, event, step
from history import product_key
from links import normalize_references, product_link
from ozon import fetch_ozon
import report
import state
from storefront import PageMarkup, from_page, merged, node_matches, product_nodes, sku_in_url
from wb import fetch_wb
import bhapi
import parserhub
import apify_ozon
import net
import wbcon


def market_url(value):
    market, url = product_link(normalize_references(value.strip()))
    return market, str(url)


# Полные ответы живут три минуты: повторная ссылка, добавление в подборку и «Дальше» не трогают площадку.
# Неполные не кэшируются никогда, чтобы «Загрузить недостающее» всегда делало настоящий запрос.
_RESULT_CACHE = net.TTLCache(180, 64)


def _complete(product) -> bool:
    return bool(product.title and product.price and product.image_urls and not product.price_unavailable
                and not product.provisional_title)


def memory_key(product) -> str:
    key = product_key(product, variant=True)
    if product.marketplace == "wb":
        key += "@" + (os.getenv("WB_DEST") or "-1257786")
    return key


def remember(product) -> None:
    """В память попадают только поля от источников, без ручного ввода и черновых названий."""
    if product.price_source in ("manual", "message", "screenshot") or product.title_source in ("manual", "message"):
        return
    keep = product
    if product.provisional_title:
        keep = replace(product, title="", title_source="")
    if keep.title or keep.price is not None or keep.image_urls:
        state.STATE.remember(memory_key(product), keep)


def recall(product) -> Product:
    """Дополняет пустые поля из памяти. Старая цена становится справкой с возрастом."""
    saved = state.STATE.recall(memory_key(product))
    if not saved:
        return product
    fetched_at, data = saved
    age = time.time() - fetched_at
    used = []
    if (not product.title or product.provisional_title) and data.get("title") and age <= state.STABLE_FRESH:
        product = replace(product, title=data["title"], title_source="memory")
        used.append("название")
    if not product.image_urls and data.get("image_urls") and age <= state.STABLE_FRESH:
        product = replace(product, image_urls=list(data["image_urls"])[:3])
        used.append("ссылки на фото")
    price = data.get("price")
    if product.price is None and not product.price_unavailable and price is not None:
        observed = data.get("price_at") or fetched_at
        price_age = time.time() - observed
        label = report.PRICE_SOURCES.get(data.get("price_source") or "", data.get("price_source") or "источник")
        if price_age <= state.PRICE_FRESH:
            product = replace(product, price=Decimal(price),
                              old_price=Decimal(data["old_price"]) if data.get("old_price") else None,
                              price_note=data.get("price_note") or "",
                              conditional_price=Decimal(data["conditional_price"]) if data.get("conditional_price") else None,
                              conditional_note=data.get("conditional_note") or "",
                              price_source=data.get("price_source") or "memory", price_at=int(observed),
                              wb_dest=data.get("wb_dest") or "")
            used.append(f"цена ({state.age_text(price_age)})")
        else:
            when = datetime.fromtimestamp(observed, report.MOSCOW).strftime("%d.%m %H:%M")
            note = (f"Последняя известная цена {fmt_price(Decimal(price))} ({label}, {when} МСК, "
                    f"{state.age_text(price_age)}). Для поста нужна сегодняшняя цена.")
            product = replace(product, reference_note=product.reference_note or note)
    if used:
        step("Память бота", ", ".join(used))
        event("memory", "cached", detail=", ".join(used) + f" · {state.age_text(age)}")
    return product


async def fetch_product(value, *, direct_only=False, allow_paid=True, fresh=False, background=False, retry_apify=False):
    market, url = market_url(value)
    key = (market, url)
    result = None if fresh else _RESULT_CACHE.get(key)
    if result is not None:
        result = copy.deepcopy(result)
        step("Кэш", "ответ площадки до трёх минут назад")
        event("memory", "cached", detail="полный ответ площадки до 3 мин назад")
    else:
        def load():
            async def run():
                with capture_events() as events:
                    product = await (fetch_ozon(url, fresh=fresh) if market == "ozon" else fetch_wb(url, fresh=fresh))
                product.trace = list(events)
                return product
            return run()
        with stage(f"import.{market}.storefront"):
            result = await load() if fresh else await net.once(key, load)
        result = copy.copy(result)
        result.trace = list(result.trace)
        remember(result)
        if _complete(result):
            _RESULT_CACHE.set(key, copy.deepcopy(result))
    with capture_events() as recalled:
        result = recall(result)
    if result.price is not None and result.alternatives.get("price", {}).get("article_price"):
        result.alternatives = {k: v for k, v in result.alternatives.items() if k != "price"}
    result.trace = list(result.trace) + recalled
    if direct_only:
        return finish(result)
    return (await supplement_products([result], allow_paid=allow_paid, background=background,
                                      retry_apify=retry_apify, auto_retry_apify=True))[0]


def finish(product, has_photo: bool | None = None) -> Product:
    """Записывает причины пропусков по полям. has_photo=None — оцениваем по ссылкам."""
    photo = bool(product.image_urls) if has_photo is None else has_photo
    product.gaps = report.field_gaps(product, photo, product.trace)
    return product


async def supplement_wb(products, *, background=False):
    """Объединяет недостающие цены WB из одной подборки в запросы по пять артикулов."""
    output = list(products)
    if os.getenv("WB_PRICE_FALLBACK", "1") != "1":
        return output
    pending = {}
    for i, product in enumerate(output):
        if (not isinstance(product, Product) or product.marketplace != "wb"
                or product.price_unavailable or product.price is not None or "price" in product.alternatives):
            continue
        request = wbcon.article_request(product)
        if (not background or request is product) and wbcon.available(request):
            cached = recall_wb_article_price(product) if request is not product else product
            if cached is not product:
                with capture_events() as events:
                    event("memory", "cached", detail="общая цена WB без подтверждения размера")
                output[i] = replace(cached, trace=[*product.trace, *events])
                continue
            pending[i] = request
    positions = list(pending)
    for start in range(0, len(pending), wbcon.DEMO_BATCH):
        indexes = positions[start:start + wbcon.DEMO_BATCH]
        with capture_events() as events:
            try:
                with stage("import.wbcon.wb"):
                    quotes = await wbcon.lookup_batch([pending[i] for i in indexes], background=background)
            except ParseError as error:
                quotes = None
                failure = str(error)
            except asyncio.TimeoutError:
                quotes = None
                failure = "WBCON не ответил вовремя."
                event("wbcon.wb", "timeout")
        for i in indexes:
            output[i].trace = list(output[i].trace) + events
        if quotes is None:
            for i in indexes:
                output[i] = replace(output[i], import_note=(output[i].import_note + " " + failure).strip())
            continue
        for i, quote in zip(indexes, quotes):
            p = output[i]
            if quote.price is None:
                reason = quote.import_note or "WBCON не указал положительную цену."
                output[i] = replace(p, import_note=(p.import_note + " " + reason).strip())
            elif pending[i].url != p.url:
                remember(quote)
                output[i] = with_article_price(p, quote)
            else:
                output[i] = replace(p, price=quote.price, price_note=quote.price_note, price_source="wbcon",
                                    used_fallback=True, price_at=quote.price_at or int(time.time()),
                                    import_note="Цена из WBCON. Сверьте её в приложении перед публикацией.")
                remember(output[i])
    return output


def recall_wb_article_price(product):
    """Общая оценка WBCON хранится по артикулу и предлагается отдельно от цены размера."""
    if (product.marketplace != "wb" or product.price is not None or product.price_unavailable
            or "price" in product.alternatives or os.getenv("WB_PRICE_FALLBACK", "1") != "1"):
        return product
    article = wbcon.article_request(product)
    if article is product or not wbcon.available(article):
        return product
    saved = state.STATE.recall(memory_key(article))
    if saved is None:
        return product
    fetched_at, data = saved
    observed = data.get("price_at") or fetched_at
    if data.get("price_source") != "wbcon" or not 0 <= time.time() - observed <= state.PRICE_FRESH:
        return product
    amount = parse_price(data.get("price"))
    if amount is None:
        return product
    return with_article_price(product, replace(article, price=amount, price_source="wbcon", price_at=int(observed)))


async def supplement_products(
    products, *, allow_paid=True, background=False, retry_apify=False, auto_retry_apify=False,
):
    """Проверяет резервные источники для позиций подборки параллельно."""
    output = await supplement_wb(products, background=background)
    return await asyncio.gather(*(
        supplement_one(product, allow_paid=allow_paid, background=background, retry_apify=retry_apify,
                       auto_retry_apify=auto_retry_apify)
        for product in output
    ))


async def supplement_one(product, *, allow_paid, background, retry_apify=False, auto_retry_apify=False):
    if not isinstance(product, Product):
        return product
    if product.price_unavailable or not sku_in_url(product.url):
        return finish(product)
    providers = []
    if allow_paid and not background and not _complete(product) and parserhub.available(product):
        providers.append(("ParserHub", parserhub.lookup))
    if product.marketplace == "ozon" and os.getenv("OZON_PRICE_FALLBACK", "1") == "1":
        providers.append(("WBCON", lambda p: wbcon.lookup(p, background=background)))
    if allow_paid and not background and bhapi.token(product.marketplace):
        providers.append(("BHAPI", bhapi.lookup))
    if allow_paid and not background and apify_ozon.automatic(product.marketplace):
        lookup_apify = apify_ozon.lookup
        if retry_apify or auto_retry_apify:
            lookup_apify = partial(lookup_apify, retry=retry_apify, auto_retry=auto_retry_apify)
        providers.append(("Apify", lookup_apify))
    for label, lookup in providers:
        if product.title and product.price and product.image_urls and not product.provisional_title:
            break
        with capture_events() as events:
            try:
                with stage(f"import.{label.lower()}.{product.marketplace}"):
                    extra = await lookup(product)
                failure = None
            except ParseError as error:
                extra, failure = None, error
            except asyncio.TimeoutError:
                source = f"{label.lower()}.{product.marketplace}"
                event(source, "timeout")
                extra, failure = None, f"{label} не ответил вовремя."
        product.trace = list(product.trace) + events
        if failure is not None:
            step(label, str(failure))
            product = replace(product, import_note=(product.import_note + " " + str(failure)).strip())
            continue
        fields = [name for name, value in (("название", extra.title), ("цена", extra.price),
                                            ("галерея", extra.image_urls), ("общая цена", extra.alternatives.get("price"))) if value]
        step(label, ", ".join(fields) or "поля не получены")
        note = product.import_note
        previous = product
        if previous.provisional_title and extra.title:
            product = replace(product, title="", title_source="")
        product = merged(product, extra)
        offer = extra.alternatives.get("price")
        if product.price is None and offer and "price" not in product.alternatives:
            product.alternatives = {**product.alternatives, "price": offer}
        if previous.price is not None and product.price_source == previous.price_source:
            product.conditional_price = previous.conditional_price
            product.conditional_note = previous.conditional_note
        if product.price is not None and product.alternatives.get("price", {}).get("article_price"):
            product.alternatives = {name: option for name, option in product.alternatives.items() if name != "price"}
        if previous.title and not previous.provisional_title and product.title == previous.title:
            product.title_source = previous.title_source
        elif product.title and product.title == extra.title:
            product.title_source = extra.title_source or label.lower()
        if not previous.image_urls and extra.image_urls:
            product.photo_source = extra.photo_source or label.lower()
        product.trace = previous.trace
        product.reference_note = previous.reference_note
        if product.price is not None and product.price_at is None:
            product.price_at = extra.price_at or int(time.time())
        product.used_fallback = previous.used_fallback or bool(
            product.title != previous.title or product.price != previous.price or product.image_urls != previous.image_urls
        )
        if not (product.title and product.price and product.image_urls):
            product = replace(product, import_note=" ".join(filter(None, (note, extra.import_note))))
        if not fields and not extra.import_note:
            product = replace(product, import_note=(product.import_note + f" {label} не вернул данные артикула.").strip())
        remember(product)
    return finish(product)


def saved_page(value, path):
    return saved_markup(value, path.read_text(encoding="utf-8-sig"))


def saved_markup(value, markup):
    parser = PageMarkup()
    parser.feed(markup)
    parser.close()
    if not value:
        value = parser.canonical or parser.meta.get("og:url") or ""
        if not value:
            raise ParseError("В подписи к HTML укажите прямую ссылку или ozon:АРТИКУЛ / wb:АРТИКУЛ.")
    market, url = market_url(value)
    sku = sku_in_url(url)
    if not sku:
        raise ParseError("Для HTML нужна полная ссылка на товар или wb:АРТИКУЛ / ozon:АРТИКУЛ.")
    if market == "wb" and ("size" in httpx.URL(url).params or (os.getenv("WB_DEST") or "-1257786") != "-1257786"):
        raise ParseError("HTML не подтверждает цену выбранного размера или региона WB.")
    urls = [parser.canonical, parser.meta.get("og:url")]
    sku_match = any(node_matches(node, sku) is True for doc in parser.documents for node in product_nodes(doc))
    canonical_match = False
    for candidate in filter(None, urls):
        other_market, other_url = market_url(str(httpx.URL(url).join(candidate)))
        if other_market != market or sku_in_url(other_url) != sku:
            raise ParseError("В HTML указан адрес другого товара.")
        canonical_match = True
    if not (canonical_match or sku_match):
        raise ParseError("В HTML не удалось подтвердить артикул товара.")
    response = httpx.Response(200, text=markup, request=httpx.Request("GET", url))
    product = from_page(Product(market, "", url), response)
    if product.title:
        product.title_source = "saved_html"
    return product


def record(product, mode):
    def price(value):
        return format(value, "f") if value is not None else None

    return {
        "marketplace": product.marketplace, "sku": sku_in_url(product.url), "url": product.url,
        "title": product.title, "title_source": product.title_source or None,
        "title_confirmed": bool(product.title) and not product.provisional_title,
        "image_urls": product.image_urls, "price": price(product.price), "currency": "RUB",
        "old_price": price(product.old_price), "price_note": product.price_note or None,
        "conditional_price": price(product.conditional_price), "conditional_note": product.conditional_note or None,
        "source": product.price_source or None, "mode": mode,
        "price_at": (datetime.fromtimestamp(product.price_at, timezone.utc).isoformat(timespec="seconds")
                     if product.price_at else None),
        "requested_size": httpx.URL(product.url).params.get("size"),
        "requested_wb_dest": (os.getenv("WB_DEST") or "-1257786") if product.marketplace == "wb" and mode == "live" else None,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "ok" if product.price is not None else ("unavailable" if product.price_unavailable else "unknown"),
        "gaps": product.gaps or None,
        "reference": product.reference_note or None,
        "article_price": (product.alternatives.get("price") if product.alternatives.get("price", {}).get("article_price")
                          else None),
        "message": product.import_note or None,
    }


async def source_sample(value, source):
    market, url = market_url(value)
    item = Product(market, "", url)
    if not sku_in_url(url):
        raise ParseError("Для проверки укажите площадку и артикул, например ozon:2560389810.")
    if source == "apify":
        if not apify_ozon.token(market):
            raise ParseError("Для Apify нужен токен в APIFY_OZON_TOKEN или APIFY_WB_TOKEN.")
        lookup = apify_ozon.lookup
    else:
        if not parserhub.available(item):
            raise ParseError("Для ParserHub нужен PARSERHUB_TOKEN и поддерживаемый артикул.")
        lookup = parserhub.lookup
    with capture_events() as events:
        try:
            item = await lookup(item)
        except ParseError as err:
            item.import_note = str(err)
            if not events:
                event(source + "." + market, "error", detail=str(err))
    item.trace = events
    return finish(item)


async def run(args):
    source = getattr(args, "source", None)
    slots = asyncio.Semaphore(3)
    traces: dict[int, list] = {}

    async def collect(index, value):
        async with slots:
            try:
                if source:
                    return await source_sample(value, source)
                if args.html:
                    return saved_page(value, args.html)
                with capture() as _lines:
                    product = await fetch_product(value, direct_only=True)
                traces[index] = list(product.trace)
                return product
            except (ParseError, OSError, UnicodeError, httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError) as error:
                return {"input": value, "status": "error", "price": None, "message": str(error) or "Истекло время ожидания."}

    results = await asyncio.gather(*(collect(i, value) for i, value in enumerate(args.products)))
    if not source and not args.html and not args.direct_only:
        results = await supplement_products(results)
    mode = source or ("saved_html" if args.html else "live")
    rows = [record(p, mode) if isinstance(p, Product) else p for p in results]
    if args.diag:
        blocks = []
        for value, p in zip(args.products, results):
            if not isinstance(p, Product):
                blocks.append((value, None, False, []))
                print(f"{value}: {p['message']}\n")
                continue
            has_photo = False
            if p.image_urls and not args.html:
                # Как в боте: фото считается полученным, только если файл скачан и декодирован.
                try:
                    from photos import download_jpeg
                    with capture_events() as photo_events:
                        photo, _ = await asyncio.wait_for(download_jpeg(p), 18)
                    p.trace = list(p.trace) + photo_events
                    has_photo = photo is not None
                except (ImportError, asyncio.TimeoutError):
                    has_photo = False
            finish(p, has_photo)
            events = list(p.trace)
            print("\n".join(line.replace("<b>", "").replace("</b>", "") for line in
                            report.summary(p, has_photo, events, sku=sku_in_url(p.url))))
            for e in events:
                print("   · " + report.describe_event(e))
            print()
            blocks.append((value, p, has_photo, events))
        print("Для пересылки (без токенов и данных базы):")
        print(report.export(blocks))
    elif args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(row.get("title") or row.get("url") or row.get("input"))
            if row["price"] is None:
                print(row.get("message") or "Цена не получена.")
                if row.get("reference"):
                    print(row["reference"])
            if option := row.get("article_price"):
                print(f"Общая цена WB · {fmt_price(Decimal(option['value']))} · {option['source']}")
                continue
            if row["price"] is None:
                continue
            caption = fmt_price(Decimal(row["price"]))
            print(caption + (" · " + row["price_note"] if row["price_note"] else ""))
            if row["conditional_price"] and row["conditional_price"] != row["price"]:
                print(f"{row['conditional_note']} · {fmt_price(Decimal(row['conditional_price']))}")
            print(f"Источник: {row['source']}")
    return 0 if all(row["status"] == "ok" for row in rows) else 1


def main():
    from dotenv import load_dotenv
    here = Path(__file__).resolve().parent
    load_dotenv(here / ".env")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("products", nargs="+", help="Ссылки, wb:АРТИКУЛ или ozon:АРТИКУЛ")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--source", choices=("parserhub", "apify"), help="Проверить один сервис по артикулу (Apify оплачивается за запуск)")
    inputs.add_argument("--direct-only", action="store_true", help="Запрашивать только площадки")
    parser.add_argument("--json", action="store_true", help="Результаты в JSON")
    parser.add_argument("--diag", action="store_true", help="Отчёт как /diag и строка для пересылки")
    inputs.add_argument("--html", type=Path, metavar="ФАЙЛ", help="Разобрать сохранённую страницу UTF-8 офлайн")
    parser.add_argument("--no-memory", action="store_true", help="Не читать и не писать память бота в базе")
    args = parser.parse_args()
    if args.html and len(args.products) != 1:
        parser.error("--html используется для одного товара")
    from data_paths import data_path
    database = data_path("borzmarket.sqlite3")
    if not args.no_memory and database.exists():
        state.configure(database)  # общая с ботом пауза WBCON и возраст последней цены
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
