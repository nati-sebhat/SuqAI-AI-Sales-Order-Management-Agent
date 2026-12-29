"""The only entry point Natnael's router needs. Both methods return True if the update was handled."""
from .batch_importer import BatchImporter
from .json_import import MAX_BYTES, parse_export
from .parser import parse_product
from .setup_flow import SetupFlow


class SellerOnboarding:
    def __init__(self, tg, db, vectors, extract=parse_product, enable_json_import=False):
        self.tg, self.db, self.extract = tg, db, extract
        self.json_enabled = enable_json_import
        self.setup = SetupFlow(tg, db, vectors)
        self.importer = BatchImporter(tg, db, vectors, extract)

    async def handle_message(self, message: dict) -> bool:
        if message.get("chat", {}).get("type") != "private":
            return False
        user_id, chat_id = message["from"]["id"], message["chat"]["id"]
        text = message.get("text") or ""
        words = text.split()
        if words and words[0] == "/start":
            if len(words) > 1:
                return False  # buyer deep link: customer agent's job
            await self.setup.start(user_id, chat_id)
            return True

        shops = await self.db.list_shops_by_owner(user_id)
        if len(shops) > 1:
            await self.tg.send_message(chat_id, "Select a shop in the seller chat with /shops before continuing.")
            return True
        if not shops:
            return False
        shop = await self.db.get_shop_by_id(str(shops[0].get("shop_id") or ""))
        if not shop or str(shop.get("owner_telegram_id")) != str(user_id):
            return False
        if shop["status"] == "setup":
            await self.setup.on_message(shop, chat_id, message)
            return True
        if message.get("forward_origin"):
            await self.importer.add_forwarded(shop, chat_id, message)
            return True
        document = message.get("document")
        if document and self.json_enabled:
            await self._import_file(shop, chat_id, document)
            return True
        return await self.importer.on_text(shop, chat_id, text) if text else False

    async def handle_callback(self, callback: dict) -> bool:
        data = callback.get("data", "")
        if not data.startswith(("onb:", "ing:")):
            return False
        await self.tg.answer_callback_query(callback["id"])
        user_id, chat_id = callback["from"]["id"], callback["message"]["chat"]["id"]
        if data.startswith("onb:"):
            await self.setup.on_callback(user_id, chat_id, data)
        else:
            parts = data.split(":", 2)
            action_id = parts[2] if len(parts) == 3 else ""
            shop_id = action_id[3:] if action_id.startswith("imp") else ""
            shop = await self.db.get_shop_by_id(shop_id) if shop_id else None
            owner_shops = await self.db.list_shops_by_owner(user_id)
            if (
                shop
                and str(shop.get("owner_telegram_id")) == str(user_id)
                and any(str(owned.get("shop_id") or "") == shop_id for owned in owner_shops)
                and shop["status"] != "setup"
            ):
                await self.importer.on_callback(shop, chat_id, data)
        return True

    async def _import_file(self, shop, chat_id, document):
        if not document.get("file_name", "").lower().endswith(".json"):
            return await self.tg.send_message(chat_id, "Please send the result.json file (not HTML).")
        if document.get("file_size", 0) > MAX_BYTES:
            return await self.tg.send_message(chat_id, "The file is over 2 MB. Export a shorter date range.")
        try:
            items = parse_export(await self.tg.download_file(document["file_id"]), self.extract)
        except ValueError as error:
            return await self.tg.send_message(chat_id, str(error))
        if not items:
            return await self.tg.send_message(chat_id, "I found no products from the last 60 days.")
        for item in items:
            await self.importer.add_item(shop, chat_id, item)
        await self.importer.preview(shop, fresh=True)
