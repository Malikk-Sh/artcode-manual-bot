"""Общая модель товара и сборка подписи для карточки в Telegram."""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal

MARKET_NAMES = {"wb": "Wildberries", "ozon": "Ozon"}
TITLE_MAX = 120
RUBLE_PRICE = re.compile(
    r"([0-9]{1,3}(?:[ \u00a0\u202f\u2009\u2007][0-9]{3})+|[0-9]+)"
    r"(?:[,.]([0-9]{1,2}))?(?:\s*(?:₽|руб(?:лей|ля|ль)?\.?|р\.?|RUB))?",
    re.IGNORECASE,
)


class ParseError(Exception):
    """Не удалось получить данные товара (текст показывается пользователю)."""


@dataclass
class Product:
    marketplace: str  # "wb" | "ozon"
    title: str
    url: str
    price: Decimal | int | None = None  # рубли с точностью до копеек
    old_price: Decimal | int | None = None
    image_urls: list[str] = field(default_factory=list)
    price_note: str = ""
    import_note: str = field(default="", compare=False, repr=False)
    # Условия цены и источник сохраняются в черновике вместе с основной суммой.
    price_source: str = field(default="", compare=False)
    conditional_price: Decimal | None = field(default=None, compare=False)
    conditional_note: str = field(default="", compare=False)
    price_unavailable: bool = field(default=False, compare=False)
    wb_dest: str = field(default="", compare=False)
    used_fallback: bool = field(default=False, compare=False)
    rating: float | None = None
    feedbacks: int | None = None
    # v10: происхождение каждого поля. Пустая строка — источник неизвестен (черновики до v10).
    title_source: str = field(default="", compare=False)
    photo_source: str = field(default="", compare=False)
    price_at: int | None = field(default=None, compare=False)  # когда источник показал эту цену, unix time
    reference_note: str = field(default="", compare=False)  # датированная справка, в пост не попадает
    gaps: dict = field(default_factory=dict, compare=False)  # поле → почему не заполнено
    trace: list = field(default_factory=list, compare=False, repr=False)  # события импорта, в базу не пишутся
    # Противоречивые значения из другого источника: {"price": {"value": "1299", "source": "message"}}.
    alternatives: dict = field(default_factory=dict, compare=False)

    @property
    def market_name(self) -> str:
        return MARKET_NAMES.get(self.marketplace, self.marketplace)

    @property
    def provisional_title(self) -> bool:
        """Название восстановлено из адреса ссылки и ждёт подтверждения администратора."""
        return self.title_source == PROVISIONAL_TITLE and bool(self.title.strip())


PROVISIONAL_TITLE = "ozon.slug"
WB_ARTICLE_PRICE_NOTE = "общая цена WB, без привязки к размеру"


def with_article_price(product: Product, quote: Product) -> Product:
    """Предлагает общую цену для подтверждения в черновике с выбранным размером WB."""
    if product.price is not None or product.price_unavailable or quote.price is None or "price" in product.alternatives:
        return product
    option = {"value": str(quote.price), "source": quote.price_source, "article_price": True,
              "checked_at": quote.price_at or int(time.time())}
    return replace(product, alternatives={**product.alternatives, "price": option})


def manual_price(product, amount, source="manual"):
    return replace(product, price=amount, old_price=None, price_note="", conditional_price=None,
                   conditional_note="", price_unavailable=False, price_source=source,
                   price_at=int(time.time()) if amount is not None else None,
                   alternatives={k: v for k, v in product.alternatives.items()
                                 if k != "price" or not v.get("article_price")},
                   gaps={k: v for k, v in product.gaps.items() if k != "price"})


def parse_price(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    text = html.unescape(str(value)).translate({0x200B: None, 0x2060: None, 0xFEFF: None})
    match = RUBLE_PRICE.fullmatch(text.strip())
    if match is None:
        return None
    whole = re.sub(r"\s", "", match.group(1))
    if len(whole) > 15:
        return None
    amount = Decimal(f"{whole}.{match.group(2) or '0'}")
    return amount if amount > 0 else None


def fmt_price(value: Decimal | int) -> str:
    whole, fraction = f"{value:,.2f}".split(".")
    number = whole.replace(",", "\u00a0")
    if fraction != "00":
        number += "," + fraction
    return number + "\u00a0₽"


def short_text(value: str, limit: int) -> str:
    text = " ".join(value.split())
    encoded = text.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return text
    cut = encoded[:(limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return (cut.rpartition(" ")[0] or cut).rstrip() + "…"


def shorten_name(value: str) -> str:
    text = " ".join(value.split())
    first = re.split(r"\s*[,;|]\s*|\s+[—•]\s+", text, maxsplit=1)[0]
    if len(first) >= 10:
        text = first
    seen = set()
    words = []
    for word in text.split():
        key = word.strip(".,").casefold()
        if key and key not in seen:
            seen.add(key)
            words.append(word)
    return short_text(" ".join(words[:10]), 62)


def title_html(product: Product, limit: int = TITLE_MAX) -> str:
    title = short_text(product.title, limit) or f"Товар на {product.market_name}"
    url = html.escape(product.url, quote=True)
    return f'<a href="{url}">{html.escape(title)}</a>'


def display_price(product: Product) -> Product:
    """Представление цены для публикации. Условия и суммы в черновике остаются исходными."""
    if (product.price_unavailable or not product.conditional_price or product.conditional_price <= 0
            or not product.conditional_note.strip()):
        return product
    condition = product.conditional_note.strip()
    label = "с Ozon Картой" if product.marketplace == "ozon" else condition
    replaced = {label.casefold(), condition.casefold(), "цена в карточке"}
    notes = [part.strip() for part in product.price_note.split("·") if part.strip().casefold() not in replaced]
    return replace(product, price=product.conditional_price, old_price=None,
                   price_note=" · ".join(filter(None, (label, *notes))))


def visible_price_note(note: str, source: str = "") -> str:
    """Для карточки оставляем условия цены. Источник доступен в диагностике."""
    services = {"wbcon", "apify", "parserhub", "bhapi", source.casefold()}
    visible = []
    for part in note.split("·"):
        part = part.strip()
        label = part.casefold()
        if label in services or label.startswith("по данным "):
            continue
        if label.startswith("регион и вариант сервиса "):
            part = "регион и вариант источника"
        elif label.startswith("регион сервиса "):
            part = "регион источника"
        visible.append(part)
    return " · ".join(visible)


def without_price_source(product: Product) -> Product:
    return replace(product, price_note=visible_price_note(product.price_note, product.price_source))


def price_html(product: Product) -> str:
    product = without_price_source(display_price(product))
    if not product.price:
        return ""

    price = f"<b>{fmt_price(product.price)}</b>"
    if product.price_note:
        price += f" · {html.escape(product.price_note)}"
    elif product.old_price and product.old_price > product.price:
        price += f"  <s>{fmt_price(product.old_price)}</s>"
    return price


def build_caption(product: Product) -> str:
    """Под фото стоят название-ссылка и цена."""
    return "\n".join(filter(None, (title_html(product), price_html(product))))
