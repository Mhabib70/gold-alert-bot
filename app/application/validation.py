"""Input normalisation and validation helpers (pure functions, Persian errors)."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from app.application.errors import ValidationError
from app.domain.enums import Direction
from app.domain.pricing import to_decimal

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"
_DIGIT_TRANSLATION = str.maketrans(PERSIAN_DIGITS + ARABIC_DIGITS, "0123456789" * 2)

MAX_TITLE_LENGTH = 100
MAX_PROXIMITY_PIPS = Decimal("1000")
PRICE_QUANT = Decimal("0.01")
PIPS_QUANT = Decimal("0.1")

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_NUMBER_PATTERN = re.compile(r"^\d+(\.\d+)?$")


def normalize_digits(text: str) -> str:
    """Convert Persian/Arabic digits and decimal separators to ASCII."""
    result = str(text).translate(_DIGIT_TRANSLATION)
    return result.replace("٫", ".").replace("٬", ",")


def _normalize_number_text(raw: str) -> str:
    text = normalize_digits(raw).strip()
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif text.count(",") == 1 and "." not in text:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    return text


def sanitize_title(text: str | None) -> str:
    """Remove control / bidi-override characters and trim whitespace."""
    if text is None:
        return ""
    cleaned = _CONTROL_CHARS.sub("", str(text))
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def validate_title(text: str | None, *, field_label: str = "عنوان") -> str:
    """Validate an optional alert title (max 100 characters, no control chars)."""
    cleaned = sanitize_title(text)
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise ValidationError(
            f"{field_label} نباید بیشتر از {MAX_TITLE_LENGTH} کاراکتر باشد (اکنون {len(cleaned)} کاراکتر)."
        )
    return cleaned


def parse_price(raw: object, *, min_price: Decimal, max_price: Decimal) -> Decimal:
    """Parse a positive target price in the allowed XAUUSD range."""
    text = _normalize_number_text(str(raw))
    if not _NUMBER_PATTERN.match(text):
        raise ValidationError("قیمت وارد‌شده معتبر نیست. لطفاً یک عدد مثبت مانند 3581.40 وارد کنید.")
    value = to_decimal(text)
    if value is None or value <= 0:
        raise ValidationError("قیمت باید یک عدد مثبت باشد.")
    if value < min_price or value > max_price:
        raise ValidationError(
            f"قیمت هدف باید بین {min_price} و {max_price} باشد."
        )
    return value.quantize(PRICE_QUANT, rounding=ROUND_HALF_UP)


def parse_proximity_pips(raw: object, *, max_pips: Decimal = MAX_PROXIMITY_PIPS) -> Decimal:
    """Parse a positive pip distance (max 1000 by default)."""
    text = _normalize_number_text(str(raw))
    if not _NUMBER_PATTERN.match(text):
        raise ValidationError("فاصلهٔ پیپ معتبر نیست. لطفاً یک عدد مثبت مانند 10 وارد کنید.")
    value = to_decimal(text)
    if value is None or value <= 0:
        raise ValidationError("فاصلهٔ پیپ باید یک عدد مثبت باشد.")
    if value > max_pips:
        raise ValidationError(f"فاصلهٔ پیپ نباید بیشتر از {max_pips} باشد.")
    return value.quantize(PIPS_QUANT, rounding=ROUND_HALF_UP)


def parse_direction(raw: object) -> Direction:
    """Parse BUY/SELL from English or Persian input."""
    text = str(raw or "").strip().upper()
    if "خرید" in text or "BUY" in text:
        return Direction.BUY
    if "فروش" in text or "SELL" in text:
        return Direction.SELL
    raise ValidationError("جهت هشدار باید «خرید» (BUY) یا «فروش» (SELL) باشد.")


def parse_chat_id(raw: object) -> int:
    """Parse a numeric chat id from user input."""
    text = normalize_digits(str(raw)).strip().replace(",", "").replace(" ", "")
    if not re.match(r"^-?\d{3,20}$", text):
        raise ValidationError("شناسهٔ عددی چت معتبر نیست. لطفاً یک chat_id عددی وارد کنید.")
    return int(text)
