"""Telegram Desktop result.json parsing. Disabled unless enable_json_import=True."""
import json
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
