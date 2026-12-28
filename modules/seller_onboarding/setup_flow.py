"""Seller registration state machine (ONB-1 to ONB-5). Progress is saved after every step."""
import re
import uuid

STEPS = ["name", "languages", "phone", "delivery", "delivery_fee", "pay_provider", "pay_holder", "pay_number", "pay_more", "channel"]
PROVIDERS = {"telebirr": "Telebirr", "cbe": "CBE", "awash": "Awash", "boa": "Abyssinia"}
LANGS = {"en": ["en"], "am": ["am"], "both": ["en", "am"]}
ADMIN = ("administrator", "creator")


def is_person_name(text):
    return (2 <= len(text) <= 80 and any(c.isalpha() for c in text)
            and all(c.isalpha() or c in " .'’-/" for c in text))


_ACCOUNT_RULES = {
    "telebirr": (r"(?:\+?251|0)[79]\d{8}", "a Telebirr phone number: 09XXXXXXXX (10 digits)"),
    "mpesa": (r"(?:\+?251|0)7\d{8}", "an M-Pesa number: 07XXXXXXXX (10 digits)"),
    "cbe": (r"1000\d{9}", "a CBE account: 13 digits starting with 1000"),
}


def account_rule(provider):
    key = re.sub(r"[^a-z]", "", str(provider).lower())
    return _ACCOUNT_RULES.get(key, (r"\d{8,16}", "an account number: 8 to 16 digits"))


def buttons(*rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def normalize_phone(text):
    digits = re.sub(r"[\s\-()]", "", text or "")
    m = re.fullmatch(r"(?:\+?251|0)([79]\d{8})", digits)
    return "+251" + m.group(1) if m else None


class SetupFlow:
    def __init__(self, tg, db, vectors):
        self.tg, self.db, self.vectors = tg, db, vectors

    async def start(self, user_id, chat_id):
        shop = await self.db.get_shop_by_owner(user_id)
        if shop and shop["status"] != "setup":
            await self.tg.send_message(chat_id, f"Your shop '{shop['shop_name']}' is already registered.\n"
                                       f"Buyer link: {await self.link(shop)}")
        elif shop:
            await self.tg.send_message(chat_id, "Welcome back. Let's continue where you stopped.")
            await self.ask(shop, chat_id)
        else:
            await self.tg.send_message(chat_id, "Welcome to SuqAI!", buttons([("Register a Shop", "onb:register")]))

    async def ask(self, shop, chat_id):
        step, kb = shop["setup_step"], None
        if step == "languages":
            kb = buttons([("English", "onb:lang:en"), ("አማርኛ", "onb:lang:am"), ("Both", "onb:lang:both")])
        if step == "pay_provider":
            kb = buttons(*[[(v, f"onb:pay:{k}")] for k, v in PROVIDERS.items()])
        if step == "pay_more":
            kb = buttons([("Add another account", "onb:more:yes"), ("Continue", "onb:more:no")])
        if step == "channel":
            kb = buttons([("Check channel again", "onb:check")])
        text = {
            "name": "What is your shop's name?",
            "languages": "Which languages should the bot use with buyers? (Currency is ETB.)",
            "phone": "What is your contact phone number? Example: 0911234567",
            "delivery": "Describe your delivery and pickup rules (areas, fees, pickup place).",
            "delivery_fee": "What is your delivery fee in birr? Send a number (0 if free).",
            "pay_provider": "How do you receive payments?",
            "pay_holder": "What is the account holder's full name?",
            "pay_number": "Send " + account_rule((shop.get("draft_account") or {}).get("provider"))[1] + ".",
            "pay_more": "Payment account saved.",
            "channel": "Add me as an administrator of your channel, then send its @username here "
                       "(or forward any post from it).",
        }[step]
        await self.tg.send_message(chat_id, text, kb)

    async def _advance(self, shop, chat_id, step=None):
        shop["setup_step"] = step or STEPS[STEPS.index(shop["setup_step"]) + 1]
        await self.db.save_shop(shop)
        await self.ask(shop, chat_id)

    async def on_callback(self, user_id, chat_id, data):
        shop = await self.db.get_shop_by_owner(user_id)
        parts = data.split(":")
        action, value = parts[1], parts[2] if len(parts) > 2 else ""
        if action == "register":
            if shop:
                return await self.start(user_id, chat_id)
            shop = {"shop_id": uuid.uuid4().hex[:8], "owner_telegram_id": user_id, "status": "setup",
                    "setup_step": "name", "currency": "ETB", "payment_accounts": [], "daily_msg_count": 0}
            await self.db.save_shop(shop)
            return await self.ask(shop, chat_id)
        if not shop or shop["status"] != "setup":
            return  # old button
        step = shop["setup_step"]
        if action == "lang" and step == "languages" and value in LANGS:
            shop["languages"] = LANGS[value]
            await self._advance(shop, chat_id)
        elif action == "pay" and step == "pay_provider" and value in PROVIDERS:
            shop["draft_account"] = {"provider": PROVIDERS[value]}
            await self._advance(shop, chat_id)
        elif action == "more" and step == "pay_more":
            await self._advance(shop, chat_id, "pay_provider" if value == "yes" else "channel")
        elif action == "check" and step == "channel":
            if shop.get("channel_ref"):
                await self.link_channel(shop, chat_id, shop["channel_ref"])
            else:
                await self.ask(shop, chat_id)

    async def on_message(self, shop, chat_id, message):
        step = shop["setup_step"]
        text = (message.get("text") or "").strip()
        if message.get("photo") and step != "channel":
            shop["logo_file_id"] = message["photo"][-1]["file_id"]
            await self.db.save_shop(shop)
            await self.tg.send_message(chat_id, "Shop picture saved.")
            return await self.ask(shop, chat_id)
        if step == "channel":
            origin = (message.get("forward_origin") or {}).get("chat")
            ref = origin["id"] if origin else None
            if not ref and re.fullmatch(r"(?:https?://t\.me/|@)[A-Za-z]\w{3,31}", text):
                ref = "@" + re.split(r"[/@]", text)[-1]
            if not ref:
                return await self.ask(shop, chat_id)
            return await self.link_channel(shop, chat_id, ref)
        if step in ("languages", "pay_provider", "pay_more") or not text or text.startswith("/"):
            return await self.ask(shop, chat_id)
        if step == "name":
            if not 2 <= len(text) <= 60 or not any(c.isalpha() for c in text):
                return await self.tg.send_message(chat_id, "A shop name needs 2 to 60 characters, including letters.")
            shop["shop_name"] = text
            await self.tg.send_message(chat_id, "Optional: send a profile picture for your shop now, or just answer the next question.")
        elif step == "phone":
            phone = normalize_phone(text)
            if not phone:
                return await self.tg.send_message(chat_id, "That is not a valid Ethiopian phone number. Try again.")
            shop["contact_phone"] = phone
        elif step == "delivery":
            shop["delivery_rules"] = text[:2000]
        elif step == "delivery_fee":
            if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", text):
                return await self.tg.send_message(chat_id, "Please send only a number, for example 100 or 0.")
            shop["delivery_fee"] = text
        elif step == "pay_holder":
            if not is_person_name(text):
                return await self.tg.send_message(chat_id, "Please write the holder's name in letters, without numbers.")
            shop["draft_account"]["holder"] = text
        elif step == "pay_number":
            number = re.sub(r"[\s\-]", "", text)
            pattern, hint = account_rule(shop["draft_account"].get("provider"))
            if not re.fullmatch(pattern, number):
                return await self.tg.send_message(chat_id, f"That doesn't look right. Send {hint}.")
            account = shop.pop("draft_account")
            account["number"] = number
            shop["payment_accounts"].append(account)
        await self._advance(shop, chat_id)

    async def link_channel(self, shop, chat_id, ref):
        """ONB-4. Both the bot AND this seller must be admins, so nobody can claim another's channel."""
        shop["channel_ref"] = ref
        await self.db.save_shop(shop)
        try:
            chat = await self.tg.get_chat(ref)
            me = await self.tg.get_me()
            bot = await self.tg.get_chat_member(chat["id"], me["id"])
            seller = await self.tg.get_chat_member(chat["id"], shop["owner_telegram_id"])
        except Exception:
            chat, bot, seller = {}, {}, {}
        if chat.get("type") != "channel" or bot.get("status") not in ADMIN or seller.get("status") not in ADMIN:
            return await self.tg.send_message(
                chat_id, "I could not verify that channel. Make sure it is your channel and I am an administrator.",
                buttons([("Check channel again", "onb:check")]))
        other = await self.db.get_shop_by_channel(chat["id"])
        if other and other["shop_id"] != shop["shop_id"]:
            return await self.tg.send_message(chat_id, "That channel is already linked to another shop.")
        # Index first: if it fails, the shop stays in setup and the seller can retry.
        await self.vectors.save_chunks(shop["shop_id"], [
            {"id": "policy-delivery", "type": "policy", "text": shop["delivery_rules"]}])
        shop.update(channel_id=chat["id"], status="live", setup_step="done")
        await self.db.save_shop(shop)
        await self.tg.send_message(
            chat_id, f"Your shop is live!\nBuyer link: {await self.link(shop)}\n\n"
                     "Now forward your product posts to me to add them.")

    async def link(self, shop):
        me = await self.tg.get_me()
        return f"https://t.me/{me['username']}?start=shop_{shop['shop_id']}"


async def handle_onboarding_message(
    user_id: int,
    message: dict,
    *,
    db,
    telegram,
    settings=None,
    vector_store=None,
    embed_fn=None,
) -> None:
    """Router entrypoint for seller onboarding /start and setup-step messages."""
    from .bridge import build_ports

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    flow = SetupFlow(telegram, db_port, vec_port)
    chat_id = (message.get("chat") or {}).get("id") or user_id
    raw_text = str(message.get("text") or "").strip()
    first_word = raw_text.split(None, 1)[0].split("@", 1)[0].lower() if raw_text else ""

    if first_word == "/start":
        await flow.start(user_id, chat_id)
        return

    shop = await db_port.get_shop_by_owner(user_id)
    if shop and shop.get("status") == "setup":
        await flow.on_message(shop, chat_id, message)
        return

    await flow.start(user_id, chat_id)


async def handle_onboarding_callback(
    callback_query: dict,
    *,
    db,
    telegram,
    settings=None,
    vector_store=None,
    embed_fn=None,
) -> None:
    """Callback entrypoint for onb: inline buttons."""
    from .bridge import build_ports, safe_answer_callback

    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    user_id = (callback_query.get("from") or {}).get("id")
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or user_id

    await safe_answer_callback(telegram, callback_id)
    if not isinstance(user_id, int) or isinstance(user_id, bool) or not data.startswith("onb:"):
        return

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    flow = SetupFlow(telegram, db_port, vec_port)
    await flow.on_callback(user_id, chat_id, data)
