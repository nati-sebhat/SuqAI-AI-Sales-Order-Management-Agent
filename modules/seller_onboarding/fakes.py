"""In-memory stand-ins for local testing only. Never use in production."""
import copy


class FakeDB:
    def __init__(self):
        self.shops, self.products, self.pending = {}, {}, {}

    async def get_shop_by_owner(self, owner_id):
        return copy.deepcopy(next((s for s in self.shops.values() if s["owner_telegram_id"] == owner_id), None))

    async def list_shops_by_owner(self, owner_id):
        return copy.deepcopy([s for s in self.shops.values() if s["owner_telegram_id"] == owner_id])

    async def get_shop_by_id(self, shop_id):
        return copy.deepcopy(self.shops.get(shop_id))

    async def get_shop_by_channel(self, channel_id):
        return copy.deepcopy(next((s for s in self.shops.values() if s.get("channel_id") == channel_id), None))

    async def save_shop(self, shop):
        self.shops[shop["shop_id"]] = copy.deepcopy(shop)

    async def put_product(self, product):
        self.products[(product["shop_id"], product["product_id"])] = copy.deepcopy(product)

    async def get_pending(self, action_id):
        return copy.deepcopy(self.pending.get(action_id))

    async def create_pending(self, action_id, data):
        if action_id in self.pending:
            return False
        self.pending[action_id] = copy.deepcopy(data)
        return True

    async def append_pending_item(self, action_id, item):
        self.pending[action_id]["items"].append(copy.deepcopy(item))
        return copy.deepcopy(self.pending[action_id])

    async def update_pending(self, action_id, fields):
        if action_id in self.pending:
            self.pending[action_id].update(fields)

    async def save_pending(self, action_id, data):
        self.pending[action_id] = copy.deepcopy(data)

    async def pop_pending(self, action_id):
        return self.pending.pop(action_id, None)


class FakeVectors:
    def __init__(self):
        self.chunks = {}

    async def save_chunks(self, shop_id, chunks):
        for c in chunks:
            self.chunks[(shop_id, c["id"])] = c


class FakeTelegram:
    def __init__(self):
        self.sent, self.files, self.members, self.chats, self._id = [], {}, {}, {}, 0

    async def send_message(self, chat_id, text, reply_markup=None):
        self._id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": self._id})
        return {"message_id": self._id}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": message_id})

    async def answer_callback_query(self, callback_query_id, text=""):
        pass

    async def download_file(self, file_id):
        return self.files[file_id]

    async def get_chat(self, chat_id):
        return self.chats[chat_id]

    async def get_chat_member(self, chat_id, user_id):
        return self.members.get((chat_id, user_id), {"status": "left"})

    async def get_me(self):
        return {"id": 999, "username": "SuqAITestBot"}
