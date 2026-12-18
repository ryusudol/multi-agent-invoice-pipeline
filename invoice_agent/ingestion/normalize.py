"""Deterministic normalization used for source matching, item matching, and duplicate detection."""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

_NUMERIC_TOKEN = re.compile(r"[\dOo$][\dOo,.$]*")
_TRAILING_PAREN = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")
_THOUSANDS_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_PLAIN_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%m-%d-%Y",
    "%d/%m/%Y",  # only when the US reading fails, e.g. 15/01/2026
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%b %d %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%B %d, %Y",
    "%d %B %Y",
)
_DOCUMENT_LABELS = {"INVOICE", "INV"}
_NUMBER_LABELS = {"NO", "NUMBER", "NUM", "NBR"}
_GLUED_LABEL = re.compile(r"^(?:INVOICE|INV)(?=\d)")
_REVISION_TOKEN = re.compile(r"^(?:R|REV|V)\d+$")
_REVISION_WORDS = {"REV", "REVISED", "REVISION"}
_CURRENCY_ALIASES = {"$": "USD", "US$": "USD", "USD": "USD", "€": "EUR", "£": "GBP"}


def fix_ocr_digits(text: str) -> str:
    """Letter O inside a number is a zero: '2O26' -> '2026', '$3,500.O0' -> '$3,500.00'."""

    def repl(match: re.Match[str]) -> str:
        token = match.group()
        return re.sub("[Oo]", "0", token) if any(c.isdigit() for c in token) else token

    return _NUMERIC_TOKEN.sub(repl, text)


def squash(text: str) -> str:
    """Lowercase alphanumerics only, after OCR fixes. Used for substring source matching."""
    return re.sub(r"[^a-z0-9]", "", fix_ocr_digits(text).lower())


def numbers_in(text: str) -> set[Decimal]:
    """Every number that appears in the text. Ambiguous comma groups are read both ways."""
    fixed = fix_ocr_digits(text)
    found = {Decimal(m.replace(",", "")) for m in _THOUSANDS_NUMBER.findall(fixed)}
    found |= {Decimal(m) for m in _PLAIN_NUMBER.findall(fixed)}
    return found


def to_decimal(value: float) -> Decimal:
    return Decimal(str(value))


def round_cents(amount: Decimal) -> int:
    """Half-up to a whole number of cents."""
    return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def cents(value: float | None) -> int | None:
    if value is None:
        return None
    return round_cents(to_decimal(value) * 100)


def split_parenthetical(text: str) -> tuple[str, str | None]:
    """'WidgetA (rush order)' -> ('WidgetA', 'rush order')."""
    match = _TRAILING_PAREN.match(text.strip())
    if not match or not match.group(1):
        return text.strip(), None
    return match.group(1), match.group(2).strip() or None


def item_key(description: str) -> str:
    """Catalog comparison key: whitespace removed. 'Widget A' -> 'WidgetA'."""
    return re.sub(r"\s+", "", description)


def split_invoice_number(raw: str | None) -> tuple[str | None, str | None]:
    """The normalized number, and a revision marker written into it: 'INV-1004-R1' -> ('INV-1004', 'R1').

    Only whole label tokens are dropped ('Invoice No.', 'INV'), and the remaining tokens keep a separator,
    so 'INV-NORTH-7' stays 'INV-NORTH-7' and 'INV-10-04' is not 'INV-1004'.
    """
    if not raw:
        return None, None
    tokens = re.findall(r"[A-Z0-9]+", fix_ocr_digits(raw).upper())
    first = True
    while tokens:  # 'Invoice Number: INV-1001' -> '1001'; 'No. 7' -> '7'; 'NUM-55' after a label stays
        document_label = tokens[0] in _DOCUMENT_LABELS
        if document_label:
            tokens.pop(0)
        if (document_label or first) and tokens and tokens[0] in _NUMBER_LABELS:
            tokens.pop(0)
        if not document_label:
            break
        first = False
    if tokens:
        tokens[0] = _GLUED_LABEL.sub("", tokens[0])  # 'INV1012' -> '1012'
    revision = None
    if len(tokens) > 1 and _REVISION_TOKEN.match(tokens[-1]):
        revision = tokens.pop()
    elif len(tokens) > 2 and tokens[-2] in _REVISION_WORDS and tokens[-1].isdigit():
        revision = tokens[-2] + tokens[-1]
        del tokens[-2:]
    elif len(tokens) > 1 and tokens[-1] in _REVISION_WORDS:
        revision = tokens.pop()
    return (f"INV-{'-'.join(tokens)}" if tokens else None), revision


def normalize_invoice_number(raw: str | None) -> str | None:
    """'Inv #: 1002', 'INV 1012', '#INV-1010', 'INV-1004-R1' -> 'INV-1002', 'INV-1012', 'INV-1010', 'INV-1004'."""
    return split_invoice_number(raw)[0]


def extends_number(base: str, number: str) -> bool:
    """True if `number` is `base` with a short suffix, as a revision might be: 'INV-1004A', 'INV-1004-2'.
    'INV-10045' is not: a digit straight after the base reads as the next number in sequence."""
    if number == base or not number.startswith(base):
        return False
    rest = number[len(base) :]
    if rest.startswith("-"):
        rest = rest[1:]
    elif not (base[-1].isdigit() and rest[0].isalpha()):
        return False
    return 0 < len(rest) <= 4


def normalize_vendor(raw: str | None) -> str | None:
    """'Widgets Inc.' -> 'widgets inc'; a trailing parenthetical is dropped."""
    if not raw:
        return None
    name, _ = split_parenthetical(raw)
    name = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    return name or None


def normalize_currency(raw: str | None) -> str:
    """Missing or '$' means USD."""
    if not raw or not raw.strip():
        return "USD"
    value = raw.strip().upper()
    return _CURRENCY_ALIASES.get(value, value)


def parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", fix_ocr_digits(raw).strip())
    text = re.sub(r"\s+", " ", text)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def due_date_text(raw: str | None) -> str:
    """One format for every invoice ('02/28/2026' -> '2026-02-28'); a value that isn't a date is shown as written."""
    if raw is None:
        return "—"
    parsed = parse_date(raw)
    return parsed.isoformat() if parsed else f"{raw} (not a date)"


def format_money(amount_cents: int | None, currency: str = "USD") -> str:
    if amount_cents is None:
        return "—"
    sign = "-" if amount_cents < 0 else ""
    value = f"{abs(amount_cents) / 100:,.2f}"
    return f"{sign}${value}" if currency == "USD" else f"{sign}{value} {currency}"
