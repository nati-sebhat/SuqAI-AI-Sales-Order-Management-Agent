"""Read a zipped Telegram Desktop export (result.json plus photos/) without unpacking to disk."""
import asyncio
import io
import json
import logging
import posixpath
import zipfile

from .json_import import MAX_BYTES, parse_export

logger = logging.getLogger(__name__)

MAX_ZIP_BYTES = 20 * 1024 * 1024  # the most a bot can download from Telegram
MAX_PHOTO_BYTES = 8 * 1024 * 1024


def parse_zip(raw: bytes, extract):
    """Return (items, {message_id: photo bytes}). Raises ValueError with a seller-friendly message."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        sizes = {info.filename: info.file_size for info in archive.infolist()}
        name = min((n for n in sizes if posixpath.basename(n) == "result.json"), key=len, default=None)
        if name is None:
            raise ValueError("The ZIP has no result.json. Export the chat as JSON, then zip that folder.")
        if sizes[name] > MAX_BYTES:
            raise ValueError("result.json is over 2 MB. Export a shorter date range.")
        data = archive.read(name)
        items = parse_export(data, extract)
        paths = {m.get("id"): m.get("photo") for m in json.loads(data.decode("utf-8-sig"))["messages"]}
        photos = {}
        for item in items:
            path = paths.get(item["channel_msg_id"])
            if isinstance(path, str):
                member = posixpath.join(posixpath.dirname(name), path)
                if 0 < sizes.get(member, 0) <= MAX_PHOTO_BYTES:
                    photos[item["channel_msg_id"]] = archive.read(member)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
        raise ValueError("I could not open that ZIP. Make a normal ZIP without a password.")
    return items, photos


async def upload_photos(telegram, chat_id, items, photos):
    """Telegram gives a file_id only for uploaded photos: send each to the seller, then delete the message."""
    for item in items:
        image = photos.get(item["channel_msg_id"])
        if not image:
            continue
        try:
            sent = await telegram.upload_photo(chat_id, image)
            item["photo_file_id"] = sent["photo"][-1]["file_id"]
            await telegram.delete_message(chat_id, sent["message_id"])
        except Exception:
            logger.warning("Could not upload one product photo.", exc_info=True)
        await asyncio.sleep(1)  # Telegram limits messages to one chat
