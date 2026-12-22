"""Загрузка карточек Ozon и WB через Apify."""
import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass, replace

import httpx

import net
import state
from card import ParseError, Product, parse_price, with_article_price
from diagnostics import event
from storefront import images, retry_after, sku_in_url

API_BASE = "https://api.apify.com/v2"
ENDPOINT = API_BASE + "/actors/solidrows~ozon-scraper/runs"
WB_ENDPOINT = API_BASE + "/actors/automation-lab~wildberries-scraper/runs"
# Apify rejects caps below this Actor's published minimalMaxTotalChargeUsd.
MAX_RUN_CHARGE_USD = "0.50"
WB_MAX_RUN_CHARGE_USD = "0.10"
API_ERROR_CODES = {
    "actor-disabled", "actor-memory-limit-exceeded", "actor-not-found", "actor-run-failed",
    "apify-plan-required-to-use-paid-actor", "build-not-found", "concurrent-runs-limit-exceeded",
    "insufficient-permissions", "invalid-input", "invalid-parameter", "invalid-token",
    "limit-reached", "max-total-charge-usd-below-minimum", "missing-actor-rights",
    "not-enough-usage-to-run-paid-actor", "russia-is-evil", "run-failed", "run-timeout-exceeded",
    "store-terms-not-accepted", "token-not-provided", "user-email-not-verified", "user-not-verified",
    "user-plan-not-allowed-for-coupon", "user-problem-with-card",
}
_recent = net.TTLCache(300, 128)
_RUNNING = {"READY", "RUNNING", "TIMING-OUT", "ABORTING"}
_FINISHED = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}
_RETRY_DELAY = 60
_RETRY_COOLDOWN = 120
_RUN_TIMEOUT = 180
_RESOURCE_ID = re.compile(r"[0-9A-Za-z]{1,64}")
_slots = asyncio.Semaphore(3)


@dataclass(frozen=True)
class Run:
    id: str
    status: str
    dataset: str
    retried: bool = False


@dataclass(frozen=True)
class RunResult:
    status: str
    rows: list
    retry_at: float | None
    retried: bool


def ozon_payload(product: Product, sku: str, retried: bool) -> dict:
    if not retried:
        return {"skus": [sku]}
    url = httpx.URL(product.url)
    if (url.scheme == "https" and url.host in ("ozon.ru", "www.ozon.ru") and not url.userinfo
            and url.port in (None, 443) and re.fullmatch(rf"/product/(?:[^/]+-)?{sku}/?", url.path)):
        canonical = str(url.copy_with(query=None, fragment=None))
    else:
        canonical = f"https://www.ozon.ru/product/{sku}/"
    return {"startUrls": [{"url": canonical}]}


def token(market="ozon"):
    if market == "wb":
        key = os.getenv("APIFY_WB_TOKEN", "").strip() or token()
        # Не отправляем в API нераскрытую ссылку на переменную Railway.
        return "" if key.startswith("${{") else key
    return os.getenv("APIFY_OZON_TOKEN", "").strip()


def automatic(market="ozon"):
    return bool(token(market)) and os.getenv(f"APIFY_{market.upper()}_FALLBACK") == "1"


def api_error_code(response):
    """Read the structured reason without carrying the provider's message into diagnostics."""
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("type") if isinstance(error, dict) else None
    return code if isinstance(code, str) and code in API_ERROR_CODES else ""


def matched_row(market, rows, sku):
    matches = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("error"):
            continue
        if market == "ozon" and str(row.get("id")) == sku:
            matches.append(row)
        elif market == "wb" and row.get("type") == "product" and str(row.get("nmId")) == sku:
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def parse(product, rows, now):
    row = matched_row("ozon", rows, sku_in_url(product.url))
    if row is None:
        event("apify.ozon", "empty", detail="артикул не получен")
        raise ParseError("Apify не вернул карточку с этим артикулом.")
    name = row.get("title")
    quote = Product("ozon", name.strip() if isinstance(name, str) else "", product.url)
    quote.title_source = "apify" if quote.title else ""
    gallery = row.get("imageUrls")
    quote.image_urls = images(product, gallery) if isinstance(gallery, list) else []
    quote.photo_source = "apify" if quote.image_urls else ""
    stamp = state.fresh_sample(row.get("scrapedAt"), now)
    if stamp is None or row.get("currency") != "RUB" or row.get("isAvailable") is not True or row.get("detailsError"):
        return quote
    regular = parse_price(row.get("priceWithoutCard"))
    card = parse_price(row.get("cardPrice"))
    quote.price = regular or card
    if quote.price:
        quote.price_source, quote.price_at = "apify", int(stamp)
        quote.price_note = "по данным Apify" if regular else "с Ozon Картой · Apify"
        quote.conditional_price = card
        quote.conditional_note = "с Ozon Картой" if card else ""
    return quote


def parse_wb(product, rows, now, dest):
    row = matched_row("wb", rows, sku_in_url(product.url))
    if row is None:
        event("apify.wb", "empty", detail="артикул не получен")
        raise ParseError("Apify не вернул карточку WB с этим артикулом.")
    name = row.get("name")
    quote = Product("wb", name.strip() if isinstance(name, str) else "", product.url)
    quote.title_source = "apify" if quote.title else ""
    gallery = row.get("images")
    quote.image_urls = images(product, gallery) if isinstance(gallery, list) else []
    quote.photo_source = "apify" if quote.image_urls else ""
    stamp = state.fresh_sample(row.get("scrapedAt"), now)
    if stamp is None or row.get("currency") != "RUB" or str(row.get("dest")) != str(dest) or row.get("inStock") is not True:
        return quote

    size = httpx.URL(product.url).params.get("size")
    sizes = row.get("sizes")
    sizes = sizes if isinstance(sizes, list) else []
    matches = [variant for variant in sizes if isinstance(variant, dict)
               and str(variant.get("optionId")) == size and size is not None]
    exact = matches[0] if len(matches) == 1 else None
    quantity = exact.get("quantity") if exact else None
    if type(quantity) is not int or quantity <= 0:
        exact = None
    priced = exact or row
    amount = parse_price(priced.get("price"))
    if amount is None:
        return quote
    quote = replace(quote, price=amount, price_note="по данным Apify", price_source="apify",
                    price_at=int(stamp), wb_dest=str(dest))
    if size is not None and exact is None:
        return with_article_price(replace(quote, price=None, price_note="", price_source="", price_at=None), quote)
    return quote


def read_response(response, source):
    if response.status_code == 429:
        until = time.time() + max(60, retry_after(response.headers.get("Retry-After")) or 60)
        state.STATE.block(source, until, "HTTP 429")
        event(source, "limit", http=429, retry_at=until)
        raise ParseError("Apify ограничил запросы.")
    if response.status_code not in (200, 201):
        code = api_error_code(response)
        event(source, "error", http=response.status_code, detail=code)
        raise ParseError(f"Apify · HTTP {response.status_code}")
    return response.json()


def parse_run(payload, expected_id=None):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("Отсутствуют данные запуска")
    run_id, status = data.get("id"), data.get("status")
    dataset = data.get("defaultDatasetId") or ""
    if (not isinstance(run_id, str) or _RESOURCE_ID.fullmatch(run_id) is None
            or expected_id is not None and run_id != expected_id
            or not isinstance(status, str) or status not in _RUNNING | _FINISHED
            or not isinstance(dataset, str) or dataset and _RESOURCE_ID.fullmatch(dataset) is None):
        raise ValueError("Некорректные данные запуска")
    return Run(run_id, status, dataset)


async def read_run_data(client, url, source, *, params, timeout=None):
    """Повторяет безопасное чтение при кратком сетевом сбое, без повторного запуска Actor."""
    options = {"timeout": timeout} if timeout is not None else {}
    for attempt in range(3):
        try:
            response = await client.get(url, params=params, **options)
        except httpx.TransportError:
            if attempt == 2:
                raise
        else:
            if response.status_code not in (500, 502, 503, 504) or attempt == 2:
                return read_response(response, source)
        await asyncio.sleep(1 + attempt)


async def lookup(product, *, retry=False, auto_retry=False):
    market = product.marketplace
    source = "apify." + market
    key = token(market)
    sku = sku_in_url(product.url)
    if market not in ("wb", "ozon") or not key or not sku:
        raise ParseError("Для Apify нужны артикул и токен.")
    try:
        dest = int(os.getenv("WB_DEST") or "-1257786") if market == "wb" else 0
    except ValueError:
        raise ParseError("WB_DEST должен быть числовым кодом региона.") from None
    cache_key = (hashlib.sha256(key.encode()).digest(), market, sku, dest)
    loop = asyncio.get_running_loop()

    async def run(after_failure=None):
        cached = _recent.get(cache_key)
        retried = retry and cached is None
        if isinstance(cached, RunResult):
            manual_due = retry and cached.retry_at is not None and time.time() >= cached.retry_at
            retry_cached = cached is after_failure if after_failure is not None else manual_due
            if not retry_cached:
                return cached
            retried, cached = True, None
        elif cached is None and after_failure is not None:
            return after_failure
        if state.STATE.blocked(source):
            event(source, "skipped")
            raise ParseError("Apify на паузе.")
        if cached is True:
            event(source, "skipped", detail="повторный запуск для артикула отложен")
            raise ParseError("Не удалось подтвердить запуск Apify. Повтор возможен через пять минут.")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8, connect=5), follow_redirects=False,
                                         headers={"Authorization": "Bearer " + key}) as client:
                if cached is None:
                    # Потерянный ответ на POST всё ещё может означать платный запуск.
                    _recent.set(cache_key, True)
                    params = {"timeout": _RUN_TIMEOUT, "maxTotalChargeUsd": MAX_RUN_CHARGE_USD, "restartOnError": "false"}
                    payload = {"searchQueries": [], "startUrls": [], "includeDetails": True, "maxItems": 1}
                    endpoint = ENDPOINT
                    if market == "wb":
                        endpoint = WB_ENDPOINT
                        params["maxTotalChargeUsd"] = WB_MAX_RUN_CHARGE_USD
                        payload.update(productIds=[sku], dest=dest, includeReviews=False, includePriceHistory=False)
                    else:
                        payload.update(ozon_payload(product, sku, retried))
                    if after_failure is not None:
                        event(source, "retrying", detail=f"run={after_failure.status}")
                    response = await client.post(endpoint, params=params, json=payload)
                    if response.status_code in (400, 401, 403, 404, 429):
                        _recent.set(cache_key, None)  # API явно отклонил запуск.
                    cached = replace(parse_run(read_response(response, source)), retried=retried)
                    _recent.set(cache_key, cached)
                while cached.status in _RUNNING:
                    started = loop.time()
                    data = await read_run_data(client, f"{API_BASE}/actor-runs/{cached.id}", source,
                                               params={"waitForFinish": 20}, timeout=httpx.Timeout(25, connect=5))
                    cached = replace(parse_run(data, cached.id), retried=cached.retried)
                    _recent.set(cache_key, cached)
                    if cached.status in _RUNNING and loop.time() - started < 1:
                        await asyncio.sleep(1)
                # Даже после FAILED/TIMED-OUT хранилище может содержать уже записанную карточку.
                rows = []
                if cached.dataset:
                    rows = await read_run_data(client, f"{API_BASE}/datasets/{cached.dataset}/items", source,
                                               params={"limit": 10})
                    if not isinstance(rows, list):
                        raise ValueError("Ожидался список результатов Apify")
        except (httpx.HTTPError, ValueError, ImportError, RecursionError) as err:
            event(source, "error", detail=type(err).__name__)
            raise ParseError("Ответ Apify не получен.") from err
        row = matched_row(market, rows, sku)
        missing_ozon_price = (cached.status == "TIMED-OUT" and market == "ozon" and product.price is None
                              and row is not None and row.get("isAvailable") is not False
                              and parse(product, [row], time.time()).price is None)
        retry_at = None
        if cached.status != "ABORTED" and (row is None or missing_ozon_price):
            delay = _RETRY_COOLDOWN if cached.retried else (0 if cached.status == "TIMED-OUT" else _RETRY_DELAY)
            retry_at = time.time() + delay
        result = RunResult(cached.status, rows, retry_at, cached.retried)
        _recent.set(cache_key, result)
        return result

    async def limited_run(after_failure=None):
        async with _slots:
            return await run(after_failure)

    request_key = (source, cache_key)

    result = await net.once(request_key, limited_run)
    original_rows = result.rows
    # Для WB повтор возможен только по кнопке в следующем вызове run().
    # Даже ручная дозагрузка не должна сделать второй POST при TIMED-OUT.
    if market == "ozon" and result.retry_at is not None:
        manual_due = retry and result.retry_at <= time.time()
        auto_due = auto_retry and not result.retried
        if manual_due or auto_due:
            failed = result
            try:
                result = await net.once(request_key, lambda: limited_run(failed))
            except ParseError:
                if matched_row(market, original_rows, sku) is None:
                    raise
    if matched_row(market, result.rows, sku) is None:
        outcome = {"SUCCEEDED": "empty", "TIMED-OUT": "timeout"}.get(result.status, "error")
        retry_at = result.retry_at if result.retry_at and result.retry_at > time.time() else None
        event(source, outcome, detail=f"run={result.status}", retry_at=retry_at)
        message = f"Apify не вернул карточку этого артикула ({result.status})."
        if result.retry_at is not None:
            wait = f" через {max(1, int(retry_at - time.time()) + 1)} с" if retry_at else ""
            message += f" Повторите{wait} кнопкой «Дозагрузить»."
        if market == "ozon" and matched_row(market, original_rows, sku) is not None:
            return replace(parse(product, original_rows, time.time()), import_note=message)
        raise ParseError(message)
    quote = (parse_wb(product, result.rows, time.time(), dest) if market == "wb"
             else parse(product, result.rows, time.time()))
    if result.status == "TIMED-OUT" and quote.price is None and product.price is None:
        event(source, "timeout", detail=f"run={result.status}", retry_at=result.retry_at)
        return replace(quote, import_note="Apify завершил запуск, не успев получить цену.")
    event(source, "ok", detail=f"run={result.status}")
    return quote
