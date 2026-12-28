"""Rule-based product extraction (English + Amharic). No LLM cost.

A Nova Lite extractor can be passed to SellerOnboarding instead; this is the default.
"""
import re
from decimal import Decimal

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_PRICE = [
    re.compile(rf"(?:price|ዋጋ)\s*[:=\-፡]?\s*{_NUM}", re.I),
    re.compile(rf"{_NUM}\s*(?:birr\b|etb\b|br\b|ብር)", re.I),
    re.compile(rf"(?:\betb\b|\bbirr\b)\s*{_NUM}", re.I),
]
_STOCK = [
    re.compile(r"(?:stock|qty|quantity|ብዛት)\s*[:=\-፡]?\s*(\d+)", re.I),
    re.compile(r"(\d+)\s*(?:pcs\b|pieces\b|in stock|available|left\b|ፍሬ)", re.I),
]
_SOLD_OUT = re.compile(r"sold\s*out|out of stock|አልቋል|ተሸጧል", re.I)


def _first(patterns, text):
    for p in patterns:
        m = p.search(text)
        if m:
            return m
    return None


def parse_product(text: str):
    """Return a draft dict, or None if the text does not look like a product."""
    text = (text or "").strip()
    if not text:
        return None
    price = _first(_PRICE, text)
    sold_out = bool(_SOLD_OUT.search(text))
    stock = _first(_STOCK, text)
    if not price and not stock and not sold_out:
        return None  # announcement, greeting, etc.

    name = ""
    for line in text.splitlines():
        for p in _PRICE + _STOCK + [_SOLD_OUT]:
            line = p.sub("", line)
        line = re.sub(r"^\W+|[\s\-:|,.]+$", "", line).strip()
        if any(ch.isalpha() for ch in line):
            name = line[:80]
            break

    return {
        "name": name,
        "price": str(Decimal(price.group(1).replace(",", ""))) if price else None,
        "stock_qty": 0 if sold_out else (int(stock.group(1)) if stock else None),
        "description": text[:1000],
    }
