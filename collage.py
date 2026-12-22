"""Подписи Telegram и коллажи ART_CODE в стиле уличной афиши."""
from __future__ import annotations

import hashlib
import html
import io
import math
import os
import random
import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from branding import (
    COLLECTION_HEADING, COLLECTION_HEADING_LIMIT, HIDDEN_COLLECTION_HEADING,
    collection_heading, custom_collection_heading,
)
from card import Product, display_price, fmt_price, price_html, title_html, short_text
from drafts import Draft, DraftItem


def caption_units(markup: str) -> int:
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    return len(text.encode("utf-16-le")) // 2


def post_caption(
    draft: Draft, urls: tuple[str, ...] | None = None, *, reserve: int = 0, public: bool = False,
) -> str:
    products = []
    for item in draft.items:
        product = item.product
        products.append(channel_price(product) if public else product)
    if urls is not None:
        products = [replace(product, url=url) for product, url in zip(products, urls)]
    prices = [price_html(product) for product in products]

    tail = []
    if draft.comment:
        tail.append(f"<blockquote>{html.escape(short_text(draft.comment, 120))}</blockquote>")
    if draft.tags:
        tail.append(html.escape(" ".join(draft.tags)))
    if draft.erid:
        tail.append(f"erid {html.escape(draft.erid)}")
    suffix = "\n\n" + "\n".join(tail) if tail else ""

    cap = 120 if len(products) == 1 else 66
    while True:
        if len(products) == 1:
            amount = prices[0]
            if amount and public:
                amount = "~ " + amount
            body = "\n".join(filter(None, (title_html(products[0], cap), amount)))
        else:
            heading = collection_heading(draft.heading.strip()) or COLLECTION_HEADING
            if heading == HIDDEN_COLLECTION_HEADING:
                heading = ""
            rows = []
            for index, (product, amount) in enumerate(zip(products, prices), 1):
                separator = " ~ " if public and amount else " · "
                rows.append(f"{index}. {title_html(product, cap)}{separator}{amount or 'цена не указана'}")
            body = "\n".join(rows)
            if heading:
                body = f"<b>{html.escape(heading[:COLLECTION_HEADING_LIMIT])}</b>\n\n" + body

        caption = body + suffix
        excess = caption_units(caption) + reserve - 1024
        if excess <= 0 or cap == 12:
            return caption
        cap = max(12, cap - (excess + len(products) - 1) // len(products))


WIDTH = HEIGHT = 1080
MARGIN, GUTTER = 24, 16
DENSE_MARGIN, DENSE_GUTTER = 16, 12
HEADER = 116
INK, MUTED = "#151515", "#505050"
MARKET_SHORT = {"wb": "WB", "ozon": "Ozon"}

LAYOUT_NAMES = {
    3: ("Три в ряд", "Два сверху, один снизу"),
    5: ("Два сверху", "Три сверху"),
    6: ("Три в ряд", "Два в ряд"),
}

FONT_DIR = Path(__file__).with_name("fonts")
LOGO_PATH = Path(__file__).with_name("art_code_logo.webp")
POSTER_PATH = Path(__file__).with_name("art_code_poster.jpg")


@lru_cache(maxsize=96)
def font(size: int, weight: int = 500):
    """Manrope нужного веса (400–800). Без файла или без поддержки осей работает DejaVu."""
    try:
        face = ImageFont.truetype(str(FONT_DIR / "Manrope-Variable.ttf"), size)
        face.set_variation_by_axes([max(200, min(800, weight))])
        return face
    except (OSError, ValueError, AttributeError):
        name = "DejaVuSans-Bold.ttf" if weight >= 650 else "DejaVuSans.ttf"
        return ImageFont.truetype(str(FONT_DIR / name), size)


def fit_line(text, face, width):
    text = short_text(text, 130)
    if face.getlength(text) <= width:
        return text
    while text and face.getlength(text.rstrip() + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


_UNIT = re.compile(r"(\d)\s+(мл|л|кг|г|см|мм|м|кВт|Вт|В|ГБ|ТБ|шт|бар|%|₽)(?=$|[\s,.;:/)])")


def wrap_lines(text, face, width, lines=2):
    """Переносит название по словам. Если текст не поместился, последняя строка кончается на «…» после целого слова.

    Число и единица («30 л», «15 бар») не разрываются переносом.
    """
    text = _UNIT.sub("\\1\u00a0\\2", " ".join(text.split()))
    words = [word for word in text.split(" ") if word]
    out, i = [], 0
    while i < len(words) and len(out) < lines:
        line = ""
        while i < len(words):
            trial = f"{line} {words[i]}".strip()
            if face.getlength(trial) > width:
                break
            line, i = trial, i + 1
        if not line:  # одно слово шире строки
            line, i = fit_line(words[i], face, width), i + 1
        out.append(line)
    if i < len(words) and out:
        last = out[-1]
        while last and face.getlength(last + "…") > width:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        out[-1] = last.rstrip(" ,.;:-—/") + "…"
    return out or [""]


@lru_cache(maxsize=3)
def paper_texture(width, height):
    page = Image.new("RGB", (width, height), "#F4F4F4")
    try:
        with Image.open(POSTER_PATH) as source:
            texture = source.resize(page.size, Image.Resampling.LANCZOS).convert("RGB")
            return Image.blend(page, texture, .31)
    except OSError:
        return page


def background(width, height):
    return paper_texture(width, height).copy()


def badges_enabled() -> bool:
    return os.getenv("IMAGE_BADGES", "1") != "0"


# --- фото товара: поиск однородных полей ----------------------------------------------------
@dataclass(frozen=True)
class PhotoInfo:
    image: Image.Image
    box: tuple[int, int, int, int]  # область с товаром (с запасом)
    background: tuple[int, int, int] | None  # цвет однородного фона или None для «живого» кадра

    @property
    def aspect(self) -> float:
        left, top, right, bottom = self.box
        return max(0.2, min(5.0, (right - left) / max(1, bottom - top)))


TRIM_TOLERANCE = 18  # отличие пикселя от фона, после которого он считается товаром
BORDER_SHARE = 0.93  # такая доля краёв кадра должна совпасть с фоном


def _analyze(data: bytes) -> PhotoInfo:
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    probe = image.copy()
    probe.thumbnail((220, 220))
    w, h = probe.size
    pixels = probe.load()
    ring = max(1, min(w, h) // 40)
    border = [pixels[x, y] for x in range(w) for y in (*range(ring), *range(h - ring, h))]
    border += [pixels[x, y] for y in range(h) for x in (*range(ring), *range(w - ring, w))]
    bg = tuple(sorted(c[i] for c in border)[len(border) // 2] for i in range(3))
    close = sum(max(abs(c[i] - bg[i]) for i in range(3)) <= TRIM_TOLERANCE for c in border) / len(border)
    full = (0, 0, image.width, image.height)
    if close < BORDER_SHARE:
        return PhotoInfo(image, full, None)
    diff = ImageChops.difference(probe, Image.new("RGB", probe.size, bg))
    r, g, b = diff.split()
    strongest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mask = strongest.point(lambda v: 255 if v > TRIM_TOLERANCE else 0).filter(ImageFilter.MaxFilter(3))
    found = mask.getbbox()
    if not found:
        return PhotoInfo(image, full, bg)  # пустой кадр — показываем как есть
    sx, sy = image.width / w, image.height / h
    left, top, right, bottom = found[0] * sx, found[1] * sy, found[2] * sx, found[3] * sy
    margin = 0.04 * max(right - left, bottom - top)  # запас, чтобы не задеть край товара
    box = (max(0, math.floor(left - margin)), max(0, math.floor(top - margin)),
           min(image.width, math.ceil(right + margin)), min(image.height, math.ceil(bottom + margin)))
    if (box[2] - box[0]) * (box[3] - box[1]) > 0.94 * image.width * image.height:
        box = full
    return PhotoInfo(image, box, bg)


_ANALYSIS: dict[str, PhotoInfo] = {}


def analyze(data: bytes) -> PhotoInfo:
    key = hashlib.sha1(data).hexdigest()
    info = _ANALYSIS.get(key)
    if info is None:
        info = _analyze(data)
        if len(_ANALYSIS) > 48:
            _ANALYSIS.pop(next(iter(_ANALYSIS)))
        _ANALYSIS[key] = info
    return info


def contain_area(ratio: float, width: float, height: float) -> float:
    """Площадь товара с пропорциями ratio, вписанного в рамку."""
    if width <= 0 or height <= 0:
        return 0.0
    return min(width, height * ratio) * min(height, width / ratio)


def _rows(spec, left, top, width, height, *, gutter=GUTTER):
    boxes = []
    row_h = (height - gutter * (len(spec) - 1)) / len(spec)
    for r, count in enumerate(spec):
        usable = width - gutter * (count - 1)
        tile_w = usable / count
        y = top + r * (row_h + gutter)
        for c in range(count):
            x = left + c * (tile_w + gutter)
            right = left + width if c == count - 1 else x + tile_w
            boxes.append((round(x), round(y), round(right) - round(x), round(row_h)))
    return boxes


def estimated_area(ratio: float, w: int, h: int) -> float:
    """Оценка площади товара в плитке: лучшее из «подпись снизу» и «подпись сбоку»."""
    pad = 0.06 * min(w, h)
    footer = 190 if w < 400 else 210
    stacked = contain_area(ratio, w - 2 * pad, h - footer - 2 * pad - 30)
    text_w = max(190, w * 0.44)
    side = contain_area(ratio, w - text_w - 2 * pad, h - 2 * pad - 30) if w - text_w >= 140 else 0
    return max(stacked, side, 1.0)


def best_rows(candidates, ratios, left, top, width, height):
    """Из нескольких сеток выбирает ту, где товары в сумме крупнее (сумма логарифмов площадей)."""
    best, best_score = None, None
    for spec in candidates:
        boxes = _rows(spec, left, top, width, height)
        score = sum(math.log(estimated_area(r, w, h)) for r, (_, _, w, h) in zip(ratios, boxes))
        if best_score is None or score > best_score + 1e-9:
            best, best_score = boxes, score
    return best


def poster_height(count: int, mode: str) -> int:
    if count == 3 and mode != "alternate":
        return 864
    return HEIGHT


def layout_boxes(ratios, mode="auto", *, top=MARGIN):
    """Плитки товаров в порядке номеров. Формат зависит от числа товаров и макета."""
    n = len(ratios)
    left = DENSE_MARGIN if n >= 5 else MARGIN
    width = WIDTH - 2 * left
    height = poster_height(n, mode) - left - top
    if n <= 1:
        return [(left, top, width, height)]
    if n == 2:
        return best_rows(((2,), (1, 1)), ratios, left, top, width, height)
    if n == 3:
        if mode != "alternate":
            return _rows((3,), left, top, width, height)
        first, second, bottom = _rows((2, 1), left, top, width, height)
        center_width = first[2] + 24
        return [first, second, ((WIDTH - center_width) // 2, bottom[1], center_width, bottom[3])]
    if n == 4:
        return _rows((2, 2), left, top, width, height)
    if n == 5:
        return _rows((3, 2) if mode == "alternate" else (2, 3), left, top, width, height, gutter=DENSE_GUTTER)
    return _rows((2, 2, 2) if mode == "alternate" else (3, 3), left, top, width, height, gutter=DENSE_GUTTER)


@lru_cache(maxsize=1)
def logo_mask() -> Image.Image | None:
    try:
        with Image.open(LOGO_PATH) as source:
            mask = ImageOps.grayscale(source).point(lambda pixel: 255 - min(255, round(pixel * 1.10)))
    except OSError:
        return None
    bounds = mask.getbbox()
    return mask.crop(bounds) if bounds else None


def collection_title_lines(title, face, width):
    """Сохраняет все слова, при необходимости переносит очень длинное слово."""
    remaining = " ".join(title.split())
    rows = []
    while remaining:
        end = len(remaining)
        while end > 1 and face.getlength(remaining[:end]) > width:
            end -= 1
        if end < len(remaining) and remaining[end] != " ":
            split = remaining.rfind(" ", 0, end)
            if split > 0:
                end = split
        rows.append(remaining[:end])
        remaining = remaining[end:].lstrip()
    return rows


def collage_heading(draft: Draft, show_heading: bool) -> str:
    override = draft.collage_heading_override
    enabled = show_heading if override is None else override
    return custom_collection_heading(draft.heading) if enabled else ""


def draw_header(canvas, draft, *, compact=False, show_heading=True) -> int:
    """Логотип по центру, заголовок подборки от левого края сетки."""
    draw = ImageDraw.Draw(canvas)
    logo = logo_mask()
    logo_middle = 45 if compact else 80
    if logo is not None:
        bounds = (252, 82) if compact else (338, 140)
        logo = ImageOps.contain(logo, bounds, Image.Resampling.LANCZOS)
        logo_left = (WIDTH - logo.width) // 2
        canvas.paste(INK, (logo_left, logo_middle - logo.height // 2), logo)
    else:
        brand_face = font(43 if compact else 55, 800)
        draw.text((WIDTH // 2, logo_middle), "ART_CODE", font=brand_face, fill=INK, anchor="mm")
        logo_left = (WIDTH - math.ceil(brand_face.getlength("ART_CODE"))) // 2
    if len(draft.items) == 1:
        return HEADER + 42

    header = 90 if compact else HEADER + 49
    heading = collage_heading(draft, show_heading)
    if not heading:
        return header

    margin = DENSE_MARGIN if compact else MARGIN
    width = logo_left - margin - 24
    for size in range(23, 11, -1):
        face = font(size, 800)
        lines = collection_title_lines(heading[:COLLECTION_HEADING_LIMIT].upper(), face, width)
        if len(lines) <= 3:
            break
    if len(lines) > 3:
        lines = lines[:2] + [fit_line(" ".join(lines[2:]), face, width)]
    step = face.size + 4
    top = logo_middle - (face.size + (len(lines) - 1) * step) // 2
    for index, line in enumerate(lines):
        draw.text((margin, top + index * step), line, font=face, fill=INK, anchor="lt")
    return header


def encode(canvas) -> bytes:
    buffer = io.BytesIO()
    canvas.save(buffer, "JPEG", quality=90, optimize=True, progressive=True)
    return buffer.getvalue()


def without_price_source(product: Product) -> Product:
    services = {"wbcon", "apify", "parserhub", "bhapi", product.price_source.casefold()}
    visible = []
    for part in product.price_note.split("·"):
        part = part.strip()
        label = part.casefold()
        if label in services or label.startswith("по данным "):
            continue
        if label.startswith("регион и вариант сервиса "):
            part = "регион и вариант источника"
        elif label.startswith("регион сервиса "):
            part = "регион источника"
        visible.append(part)
    return replace(product, price_note=" · ".join(visible))


def channel_price(product: Product) -> Product:
    displayed = display_price(product)
    visible = without_price_source(displayed)
    note = visible.price_note
    if product.marketplace == "ozon":
        note = " · ".join(part for part in note.split(" · ") if part.casefold() != "с ozon картой")
    old_price = None if displayed.price_note and not note else visible.old_price
    return replace(visible, price_note=note, old_price=old_price, conditional_price=None)


def image_item(item: DraftItem) -> DraftItem:
    return replace(item, product=without_price_source(display_price(item.product)))


def scaled_text(value, width, size, *, weight=800):
    face = font(size, weight)
    while size > 12 and face.getlength(value) > width:
        size -= 1
        face = font(size, weight)
    return fit_line(value, face, width), face


@lru_cache(maxsize=48)
def price_brush(width, height):
    rng = random.Random(width * 3 + height)
    alpha = Image.new("L", (width, height))
    top = [(x, rng.randint(1, 6)) for x in range(4, width, 5)]
    bottom = [(x, height - rng.randint(2, 7)) for x in reversed(range(4, width, 5))]
    ImageDraw.Draw(alpha).polygon([(0, height // 3), *top, (width - 1, height // 3),
                                  (width - 2, height * 4 // 5), *bottom, (3, height * 4 // 5)], fill=255)
    return alpha


def draw_photo(canvas, box, photo, *, tilt=0, compact=False):
    """Вписывает исходную карточку целиком, сохраняя фон и текст продавца."""
    x, y, w, h = box
    if photo is None:
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((x + 6, y + 6, x + w - 6, y + h - 6), fill="#EAEAEA", outline="#CBCBCB")
        face = font(22, 750)
        text = fit_line("Добавьте фото", face, w - 20)
        draw.text((x + w / 2, y + h / 2), text, font=face, fill=MUTED, anchor="mm")
        return
    pad = 8 if compact else (12 if tilt else 5)
    border = 3 if compact else 4
    scale = min((w - 2 * pad) / photo.width, (h - 2 * pad) / photo.height)
    fitted = photo.resize((max(1, round(photo.width * scale)), max(1, round(photo.height * scale))),
                          Image.Resampling.LANCZOS)
    frame = Image.new("RGBA", (fitted.width + 2 * border, fitted.height + 2 * border), "#FCFCFC")
    frame.paste(fitted, (border, border))
    if tilt:
        frame = frame.rotate(tilt, Image.Resampling.BICUBIC, expand=True)
    left = x + (w - frame.width) // 2
    top = y + (h - frame.height) // 2
    mask = frame.getchannel("A")
    shadow = mask.filter(ImageFilter.GaussianBlur(3)).point(lambda alpha: alpha // 5)
    canvas.paste("#141414", (left + 2, top + 4), shadow)
    canvas.paste(frame.convert("RGB"), (left, top), mask)


def draw_poster_text(canvas, box, product, index, *, single, centered, compact):
    x, y, w, h = box
    meta_inline = compact and not centered
    pad = 6 if compact else 9
    gap = 4 if compact else 7
    inner = w - pad * 2
    meta_size = 15 if compact else (17 if inner >= 220 else 14)
    meta_name = MARKET_SHORT.get(product.marketplace, product.marketplace)
    meta = f"{index:02d} / {meta_name.upper()}" if index else meta_name.upper()
    meta_face = font(meta_size, 780)
    price_note = product.price_note if product.price else ""
    old = product.old_price if product.price and not price_note and product.old_price else None
    old = old if old and old > product.price else None
    subline = price_note or (fmt_price(old) if old else "")
    note_size = 15 if compact else (20 if single else (18 if inner >= 290 else 16))
    note_width = inner // 3 if meta_inline else inner
    note, note_face = scaled_text(subline, note_width, note_size, weight=650) if subline else ("", None)
    meta_width = 0
    if meta_inline:
        width = max(meta_face.getlength(meta), note_face.getlength(note) if note_face else 0)
        meta_width = math.ceil(width) + 10
    meta_height = 0 if meta_inline else meta_size + 6
    price_text = fmt_price(product.price) if product.price else "Указать цену"
    price_size = 77 if single and w >= 340 else min(58, max(32, inner // 6))
    if compact:
        price_size = min(36, price_size)
    if not product.price:
        price_size = min(32, price_size)
    price, price_face = scaled_text(price_text, inner - meta_width - 28, price_size)
    price_height = price_face.size + (9 if compact else 12)
    note_height = note_size + 6 if note and not meta_inline else 0
    title = product.title or "Добавьте название"
    available = h - 2 * pad - meta_height - gap - price_height - note_height
    preferred = 22 if compact else (37 if single else (28 if inner >= 400 else 24))
    for size in range(preferred, 16, -1):
        face = font(size, 740)
        step = round(size * 1.20)
        lines = wrap_lines(title, face, inner, max(1, min(10, available // step)))
        if not any(line.endswith("…") for line in lines):
            break

    used = 2 * pad + meta_height + gap + len(lines) * step + price_height + note_height
    top = y + max(0, (h - used) // 2) if centered else y
    canvas.paste("#F7F7F7", (x, top, x + w, min(y + h, top + used)))
    draw = ImageDraw.Draw(canvas)
    left = x + pad
    text_top = top + pad
    if not meta_inline:
        draw.text((left, text_top), meta, font=meta_face, fill=MUTED, anchor="lt")
        text_top += meta_height
    for line in lines:
        draw.text((left, text_top), line, font=face, fill=MUTED if product.provisional_title else INK, anchor="lt")
        text_top += step

    text_top += gap
    tag_width = min(inner, round(price_face.getlength(price)) + 28)
    right = x + w - pad
    middle = text_top + price_height // 2
    if badges_enabled():
        canvas.paste(INK, (left, text_top), price_brush(tag_width, price_height))
        draw.text((left + 12, middle), price, font=price_face, fill="#FFFFFF", anchor="lm")
    else:
        draw.text((left, middle), price, font=price_face, fill=INK, anchor="lm")
    if meta_inline:
        draw.text((right, middle - (8 if note else 0)), meta, font=meta_face, fill=MUTED, anchor="rm")
    if note:
        note_top = middle + 2 if meta_inline else text_top + price_height + 4
        note_left = right - note_face.getlength(note) if meta_inline else left
        draw.text((note_left, note_top), note, font=note_face, fill=MUTED, anchor="lt")
        if old:
            stroke_y = note_top + note_face.size // 3
            draw.line((note_left, stroke_y, note_left + note_face.getlength(note), stroke_y), fill=MUTED, width=2)


def draw_poster_tile(canvas, box, item, photo, index, *, compact):
    x, y, w, h = box
    ratio = photo.width / photo.height if photo else .75
    single = index is None
    footer = 118 if compact else min(224, max(162, h // 3))
    photo_width = round(w * (.62 if single or (compact and h >= 400) else .55))
    stacked = contain_area(ratio, w, h - footer)
    side = contain_area(ratio, photo_width, h)
    horizontal = w >= 450 and (side > stacked * 1.15 or single and ratio < .88)
    angle = .65 if compact else .9
    tilt = angle if index is not None and index % 2 == 0 else -angle
    if horizontal:
        draw_photo(canvas, (x, y, photo_width, h), photo, tilt=tilt, compact=compact)
        text_box = (x + photo_width + 7, y + 6, w - photo_width - 7, h - 12)
    else:
        photo_height = h - footer
        draw_photo(canvas, (x, y, w, photo_height), photo, tilt=tilt, compact=compact)
        text_box = (x, y + photo_height + 4, w, footer - 4)
    draw_poster_text(canvas, text_box, item.product, index, single=single, centered=horizontal, compact=compact)


def poster_source(data):
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            return ImageOps.exif_transpose(image).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def post_photo(draft: Draft, *, show_heading: bool = True) -> bytes | None:
    single = len(draft.items) == 1
    if single and (not draft.items[0].photo or not badges_enabled()):
        return draft.items[0].photo
    photos = [poster_source(item.photo) for item in draft.items]
    if single and photos[0] is None:
        return None
    try:
        count = len(draft.items)
        height = poster_height(count, draft.layout)
        compact = count >= 5
        ratios = [photo.width / photo.height if photo else .75 for photo in photos]
        with background(WIDTH, height) as canvas:
            top = draw_header(canvas, draft, compact=compact, show_heading=show_heading)
            boxes = layout_boxes(ratios, draft.layout, top=top)
            for index, (box, item, photo) in enumerate(zip(boxes, draft.items, photos), 1):
                draw_poster_tile(canvas, box, image_item(item), photo, None if single else index, compact=compact)
            return encode(canvas)
    finally:
        for photo in photos:
            if photo is not None:
                photo.close()
