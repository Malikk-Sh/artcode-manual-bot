"""Название канала для карточек и панели администратора."""

BRAND_NAME = "ART_CODE_WB"
COLLECTION_HEADING = f"Подборка {BRAND_NAME}"
LEGACY_HEADING = "Подборка BorzMarket"
HIDDEN_COLLECTION_HEADING = "-"
COLLECTION_HEADING_LIMIT = 70
DEFAULT_COLLECTION_HEADINGS = frozenset(
    text.casefold() for text in ("", "Подборка", "Подборка товаров", COLLECTION_HEADING, LEGACY_HEADING)
)


def collection_heading(heading: str) -> str:
    return COLLECTION_HEADING if heading == LEGACY_HEADING else heading


def custom_collection_heading(heading: str) -> str:
    title = heading.strip()
    if title == HIDDEN_COLLECTION_HEADING or title.casefold() in DEFAULT_COLLECTION_HEADINGS:
        return ""
    return title
