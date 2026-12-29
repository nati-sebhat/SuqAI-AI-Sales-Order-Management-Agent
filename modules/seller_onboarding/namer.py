"""Turn advertisement lines into short product names with one LLM call."""
import json
import logging
import re

logger = logging.getLogger(__name__)

_PROMPT = (
    "Each entry below is an advertisement post for one product. For each, give only the brand (if stated) "
    "and the product name, at most 6 words, with no slogans, prices or emojis. Keep the post's language "
    "and never invent a brand. Return ONLY a JSON array of strings, in the same order.\n\n"
)


def clean_names(ai, items):
    """Rename items in place. On any problem the original names are kept."""
    if ai is None or not items:
        return items
    posts = [str(i.get("description") or i.get("name") or "")[:500] for i in items]
    try:
        reply = ai.converse(messages=[{"role": "user", "content": [{"text": _PROMPT + json.dumps(posts, ensure_ascii=False)}]}])
        text = "".join(b.get("text", "") for b in reply["output"]["message"]["content"])
        names = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
        if len(names) != len(items):
            raise ValueError("wrong number of names")
    except Exception:
        logger.warning("Could not clean product names; keeping the originals.", exc_info=True)
        return items
    for item, name in zip(items, names):
        if isinstance(name, str) and name.strip():
            item["name"] = name.strip()[:80]
    return items
