"""Draft preview, editing and saving of imported products (CAT-2, CAT-5)."""
import hashlib
import logging
import re
import time
from decimal import Decimal, InvalidOperation

from .namer import clean_names
from app.seller_shop import resolve_selected_shop, shop_is_owned_by

from .setup_flow import buttons
from .zip_import import MAX_ZIP_BYTES, parse_zip, upload_photos

TTL = 30 * 60
MAX_ITEMS = 40  # keeps the preview under Telegram's 4096-character limit


class BatchImporter:
    def __init__(self, tg, db, vectors, extract, ai=None):
        self.tg, self.db, self.vectors, self.extract = tg, db, vectors, extract
        self.ai = ai

    @staticmethod
    def action_id(shop):
        return f"imp{shop['shop_id']}"  # one open draft per shop

    async def draft(self, shop):
        d = await self.db.get_pending(self.action_id(shop))
        if d and d["ttl"] < time.time():
            await self.db.pop_pending(self.action_id(shop))
            return None
        return d

    async def ensure_draft(self, shop, chat_id):
        await self.draft(shop)  # clears an expired one
        await self.db.create_pending(self.action_id(shop), {
            "shop_id": shop["shop_id"], "actor_telegram_id": shop["owner_telegram_id"], "actor_role": "seller",
            "action_type": "add_products", "items": [], "editing": False, "message_id": None,
            "chat_id": chat_id, "ttl": int(time.time()) + TTL})

    async def add_forwarded(self, shop, chat_id, message):
        item = self.extract(message.get("caption") or message.get("text") or "")
        if not item:
            # Album photos after the first have no caption: stay quiet for those.
            if not message.get("media_group_id"):
                await self.tg.send_message(chat_id, "I skipped one post: it does not look like a product.")
            return
        origin = message.get("forward_origin") or {}
        own = (origin.get("chat") or {}).get("id") == shop.get("channel_id")
        item["channel_msg_id"] = origin.get("message_id") if own else None
        item["photo_file_id"] = message["photo"][-1]["file_id"] if message.get("photo") else None
        item["source_id"] = str(item["channel_msg_id"] or f"d{message['message_id']}")
        if item["photo_file_id"] and await self.attach_photo(shop, chat_id, origin.get("message_id"), item):
            return
        clean_names(self.ai, [item])
        await self.add_item(shop, chat_id, item)
        await self.preview(shop)

    async def attach_photo(self, shop, chat_id, post_id, item):
        """A forwarded post of a product we already have (same post number and price) only adds its photo."""
        if post_id is None:
            return False

        def same(other):
            return (other.get("channel_msg_id") is not None and int(other["channel_msg_id"]) == int(post_id)
                    and other.get("price") is not None and item["price"] is not None
                    and Decimal(str(other["price"])) == Decimal(item["price"]))

        d = await self.draft(shop)
        for existing in (d or {}).get("items", []):
            if same(existing):
                existing["photo_file_id"] = item["photo_file_id"]
                await self.db.save_pending(self.action_id(shop), d)
                await self.preview(shop)
                return True
        get_product = getattr(self.db, "get_product", None)
        product = await get_product(shop["shop_id"], f"p{post_id}") if get_product else None
        if product and Decimal(str(product["price"])) == Decimal(item["price"] or "-1"):
            await self.db.put_product({**product, "photo_file_id": item["photo_file_id"]})
            await self.tg.send_message(chat_id, f"Photo added to {product['name']}.")
            return True
        return False

    async def add_item(self, shop, chat_id, item):
        await self.ensure_draft(shop, chat_id)
        d = await self.draft(shop)
        if any(i["source_id"] == item["source_id"] for i in d["items"]):
            return
        if len(d["items"]) >= MAX_ITEMS:
            return await self.tg.send_message(chat_id, f"Limit is {MAX_ITEMS} products. Save these first.")
        await self.db.append_pending_item(self.action_id(shop), item)

    async def preview(self, shop, fresh=False):
        d = await self.draft(shop)
        if not d or not d["items"]:
            return
        lines = ["Products found (not saved yet):"]
        for n, i in enumerate(d["items"], 1):
            price = f"{i['price']} ETB" if i["price"] is not None else "PRICE?"
            stock = f"stock {i['stock_qty']}" if i["stock_qty"] is not None else "STOCK?"
            photo = " | photo" if i.get("photo_file_id") else ""
            lines.append(f"{n}. {i['name'][:40] or 'NAME?'} | {price} | {stock}{photo}")
        if any(self.missing(i) for i in d["items"]):
            lines.append("\nFill the ? fields, e.g. 'all stock 5', '2 price 950', '2 name USB cable'.")
        aid = self.action_id(shop)
        kb = buttons([("Save All", f"ing:save:{aid}"), ("Edit", f"ing:edit:{aid}"), ("Cancel", f"ing:cancel:{aid}")])
        if d["message_id"] and not fresh:
            try:
                return await self.tg.edit_message_text(d["chat_id"], d["message_id"], "\n".join(lines), kb)
            except Exception:
                pass  # message deleted or unchanged: send a new one
        sent = await self.tg.send_message(d["chat_id"], "\n".join(lines), kb)
        # Partial update, so a post arriving at the same moment is not overwritten.
        await self.db.update_pending(aid, {"message_id": sent["message_id"]})

    @staticmethod
    def missing(item):
        return not item["name"] or item["price"] is None or item["stock_qty"] is None

    async def on_text(self, shop, chat_id, text):
        """Handle draft edit commands. False means 'not mine' so the router can continue."""
        d = await self.draft(shop)
        if not d:
            return False
        every = re.fullmatch(r"\s*all\s+stock\s+(\d{1,6})\s*", text, re.I)
        if every:
            targets = [i for i in d["items"] if i["stock_qty"] is None] or d["items"]
            for i in targets:
                i["stock_qty"] = int(every.group(1))
            await self.db.save_pending(self.action_id(shop), d)
            await self.preview(shop, fresh=True)
            return True
        remove = re.fullmatch(r"\s*remove\s+(\d+)\s*", text, re.I)
        edit = re.fullmatch(r"\s*(\d+)\s+(price|stock|name)\s+(.+?)\s*", text, re.I)
        if not remove and not edit:
            return False
        n = int((remove or edit).group(1))
        if not 1 <= n <= len(d["items"]):
            await self.tg.send_message(chat_id, f"There is no item {n}.")
            return True
        if remove:
            d["items"].pop(n - 1)
        else:
            field, value = edit.group(2).lower(), edit.group(3)
            item = d["items"][n - 1]
            try:
                if field == "name":
                    item["name"] = value[:80]
                elif field == "stock":
                    if not re.fullmatch(r"\d{1,6}", value):
                        raise ValueError
                    item["stock_qty"] = int(value)
                else:
                    price = Decimal(value.replace(",", ""))
                    if not price.is_finite() or not 0 < price < 10**9:
                        raise ValueError
                    item["price"] = str(price)
            except (ValueError, InvalidOperation):
                await self.tg.send_message(chat_id, f"'{value}' is not a valid {field}.")
                return True
        if not d["items"]:
            await self.db.pop_pending(self.action_id(shop))
            await self.tg.send_message(chat_id, "Draft is empty, so I cancelled it.")
            return True
        await self.db.save_pending(self.action_id(shop), d)
        await self.preview(shop, fresh=True)
        return True

    async def on_callback(self, shop, chat_id, data):
        _, action, aid = data.split(":", 2)
        if aid != self.action_id(shop):
            return  # someone else's draft
        d = await self.draft(shop)
        if not d:
            return await self.tg.send_message(chat_id, "That draft expired or was already handled.")
        if action == "cancel":
            await self.db.pop_pending(aid)
            await self.tg.send_message(chat_id, "Cancelled. Nothing was saved.")
        elif action == "edit":
            await self.tg.send_message(chat_id, "Send changes like '2 price 950', '2 stock 5', "
                                                "'2 name USB cable' or 'remove 2'. Then tap Save All.")
        elif action == "save":
            if any(self.missing(i) for i in d["items"]):
                return await self.preview(shop, fresh=True)
            await self.save(shop, chat_id, aid)

    async def save(self, shop, chat_id, aid):
        d = await self.db.pop_pending(aid)  # claim first: a double tap saves once
        if not d:
            return
        chunks = []
        try:
            for i in d["items"]:
                key = i["source_id"] if i["channel_msg_id"] else hashlib.sha1(i["name"].lower().encode()).hexdigest()[:10]
                pid = f"p{key}"
                await self.db.put_product({
                    "shop_id": shop["shop_id"], "product_id": pid, "name": i["name"],
                    "description": i["description"], "price": Decimal(i["price"]), "stock_qty": i["stock_qty"],
                    "unit": "pcs", "photo_file_id": i["photo_file_id"], "channel_msg_id": i["channel_msg_id"],
                    "is_active": True, "updated_at": int(time.time())})
                chunks.append({"id": f"prod-{pid}", "type": "product", "product_id": pid,
                               "text": f"{i['name']}\n{i['description']}"})
            await self.vectors.save_chunks(shop["shop_id"], chunks)
        except Exception:
            await self.db.save_pending(aid, d)  # keep the draft; retrying is safe
            await self.tg.send_message(chat_id, "Saving failed. Please tap Save All again.")
            raise
        await self.tg.send_message(chat_id, f"Saved {len(chunks)} products.")


async def handle_forwarded_batch(
    shop_id: str,
    seller_telegram_id: int,
    messages: list[dict],
    *,
    db,
    telegram,
    settings=None,
    vector_store=None,
    embed_fn=None,
    bedrock=None,
) -> None:
    """Router entrypoint for forwarded seller product posts."""
    from .bridge import build_ports
    from .parser import parse_product

    shop = db.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("status") == "setup":
        return

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    importer = BatchImporter(telegram, db_port, vec_port, parse_product, ai=bedrock)
    for msg in messages:
        if isinstance(msg, dict):
            await importer.add_forwarded(shop, seller_telegram_id, msg)


async def handle_result_json_upload(
    shop_id: str,
    seller_telegram_id: int,
    document: dict,
    *,
    db,
    telegram,
    settings=None,
    vector_store=None,
    embed_fn=None,
    bedrock=None,
) -> None:
    """Router entrypoint for Telegram Desktop result.json catalog imports."""
    from .bridge import build_ports
    from .json_import import MAX_BYTES, parse_csv, parse_export
    from .parser import parse_product

    shop = db.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("status") == "setup":
        return

    file_name = str(document.get("file_name") or "")
    is_csv = file_name.lower().endswith(".csv")
    is_zip = file_name.lower().endswith(".zip")
    if not is_csv and not is_zip and not file_name.lower().endswith(".json"):
        await telegram.send_message(seller_telegram_id, "Please send a .zip of your JSON export, result.json or a .csv file.")
        return
    if int(document.get("file_size") or 0) > (MAX_ZIP_BYTES if is_zip else MAX_BYTES):
        await telegram.send_message(seller_telegram_id, "The file is too big (ZIP: 20 MB, others: 2 MB). Export a shorter date range.")
        return

    file_id = str(document.get("file_id") or "")
    if not file_id:
        await telegram.send_message(seller_telegram_id, "That file is missing a Telegram file_id.")
        return

    await telegram.send_message(seller_telegram_id, "Got your file. Reading it now...")
    try:
        raw = await telegram.download_file(file_id)
        photos = {}
        if is_zip:
            items, photos = parse_zip(raw, parse_product)
        else:
            items = parse_csv(raw) if is_csv else parse_export(raw, parse_product)
    except ValueError as error:
        await telegram.send_message(seller_telegram_id, str(error))
        return
    except Exception:
        logging.getLogger(__name__).exception("Catalog import failed for shop %s", shop_id)
        await telegram.send_message(seller_telegram_id, "I couldn't download that file. Please send it again.")
        return

    if not items:
        await telegram.send_message(seller_telegram_id, "I found no products from the last 60 days.")
        return

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    importer = BatchImporter(telegram, db_port, vec_port, parse_product, ai=bedrock)
    if not is_csv:
        clean_names(bedrock, items)
    await upload_photos(telegram, seller_telegram_id, items, photos)
    for item in items:
        await importer.add_item(shop, seller_telegram_id, item)
    await importer.preview(shop, fresh=True)


async def handle_import_callback(
    callback_query: dict,
    *,
    db,
    telegram,
    settings=None,
    vector_store=None,
    embed_fn=None,
) -> None:
    """Callback entrypoint for both channel_sync (ing:ok/no) and BatchImporter (ing:save/edit/cancel)."""
    from .bridge import build_ports, handle_channel_sync_callback, safe_answer_callback
    from .parser import parse_product

    data = str(callback_query.get("data") or "")
    parts = data.split(":", 2)
    if len(parts) == 3 and parts[1] in ("ok", "no"):
        await handle_channel_sync_callback(
            callback_query,
            db=db,
            telegram=telegram,
            vector_store=vector_store,
            embed_fn=embed_fn,
        )
        return

    callback_id = str(callback_query.get("id") or "")
    user_id = (callback_query.get("from") or {}).get("id")
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or user_id

    await safe_answer_callback(telegram, callback_id)
    if len(parts) != 3 or not isinstance(user_id, int) or isinstance(user_id, bool):
        return

    action_id = parts[2]
    if not action_id.startswith("imp") or len(action_id) <= 3:
        return
    shop_id = action_id[3:]
    shop = db.get_shop(shop_id)
    selected_shop = resolve_selected_shop(db, user_id)
    pending = db.get_pending_action(action_id)
    if (
        not shop_is_owned_by(shop, user_id)
        or not isinstance(selected_shop, dict)
        or str(selected_shop.get("shop_id") or "") != shop_id
        or not isinstance(pending, dict)
        or str(pending.get("shop_id") or "") != shop_id
        or str(pending.get("actor_telegram_id") or "") != str(user_id)
        or shop.get("status") == "setup"
    ):
        return

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)

    importer = BatchImporter(telegram, db_port, vec_port, parse_product)
    await importer.on_callback(shop, chat_id, data)
