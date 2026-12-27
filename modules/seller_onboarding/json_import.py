"""Telegram Desktop result.json parsing. Disabled unless enable_json_import=True."""
import csv
import io
import json
import re
import time
from datetime import datetime

MAX_BYTES = 2 * 1024 * 1024
MAX_DAYS = 60
MAX_POSTS = 40


def _text(message):
    t = message.get("text", "")
    if isinstance(t, list):  # formatted text is exported as a list of pieces
        t = "".join(p if isinstance(p, str) else p.get("text", "") for p in t)
    return t


def _when(message):
    if message.get("date_unixtime"):
        return int(message["date_unixtime"])
    return datetime.fromisoformat(message["date"]).timestamp()


def parse_export(raw: bytes, extract, now=None):
    """Return draft items, newest first. Raises ValueError with a seller-friendly message."""
    if len(raw) > MAX_BYTES:
        raise ValueError("The file is over 2 MB. Export a shorter date range.")
    try:
        messages = json.loads(raw.decode("utf-8-sig"))["messages"]
        posts = [(_when(m), m) for m in messages if m.get("type") == "message"]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError("I could not read it. In Telegram Desktop, export the chat as JSON, not HTML.")
    cutoff = (now or time.time()) - MAX_DAYS * 86400
    posts = sorted((p for p in posts if p[0] >= cutoff), key=lambda p: p[0], reverse=True)

    items, seen = [], set()
    for _, m in posts:
        item = extract(_text(m))
        if not item:
            continue
        key = " ".join(item["name"].lower().split()) or f"id{m['id']}"
        if key in seen:
            continue  # older repost: the newest price already won
        seen.add(key)
        item.update(channel_msg_id=m["id"], photo_file_id=None, source_id=str(m["id"]))
        items.append(item)
        if len(items) == MAX_POSTS:
            break
    return items


def parse_csv(raw: bytes):
    """Read a name,price,stock,description CSV into draft items (max MAX_POSTS)."""
    if len(raw) > MAX_BYTES:
        raise ValueError("The file is over 2 MB.")
    try:
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("I could not read it. Save the file as CSV (UTF-8).")
    if not rows:
        raise ValueError("The CSV has no product rows.")
    rows = [{(k or "").strip().lower(): str(v or "").strip() for k, v in r.items() if k} for r in rows]
    if not {"name", "price", "stock"} <= set(rows[0]):
        raise ValueError("The first line must be: name,price,stock,description")
    if len(rows) > MAX_POSTS:
        raise ValueError(f"Send at most {MAX_POSTS} products per file.")
    items = []
    for n, row in enumerate(rows, 1):
        price = row["price"].replace(",", "")
        valid_price = re.fullmatch(r"\d{1,9}(\.\d{1,2})?", price) and float(price) > 0
        stock = row["stock"]
        items.append({
            "name": row["name"][:80],
            "price": price if valid_price else None,
            "stock_qty": int(stock) if re.fullmatch(r"\d{1,6}", stock) else None,
            "description": row.get("description", "")[:500],
            "channel_msg_id": None,
            "photo_file_id": None,
            "source_id": f"csv{n}-{row['name'].lower()}",
        })
    return items
