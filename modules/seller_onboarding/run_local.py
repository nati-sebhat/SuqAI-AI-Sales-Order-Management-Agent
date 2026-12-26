"""Try your part in Telegram with YOUR test bot. Data is lost when you stop.

  BOT_TOKEN=... python -m modules.seller_onboarding.run_local
"""
import asyncio
import json
import os
import urllib.request

from . import SellerOnboarding
from .fakes import FakeDB, FakeVectors

TOKEN = os.environ.get("BOT_TOKEN", "")


def _post(method, payload):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as response:
        return json.load(response)["result"]


async def call(method, **payload):
    return await asyncio.to_thread(_post, method, {k: v for k, v in payload.items() if v is not None})


class Telegram:
    async def send_message(self, chat_id, text, reply_markup=None):
        return await call("sendMessage", chat_id=chat_id, text=text, reply_markup=reply_markup)

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        await call("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup)

    async def answer_callback_query(self, callback_query_id, text=""):
        await call("answerCallbackQuery", callback_query_id=callback_query_id, text=text)

    async def download_file(self, file_id):
        path = (await call("getFile", file_id=file_id))["file_path"]
        url = f"https://api.telegram.org/file/bot{TOKEN}/{path}"
        return await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=40).read())

    async def get_chat(self, chat_id):
        return await call("getChat", chat_id=chat_id)

    async def get_chat_member(self, chat_id, user_id):
        return await call("getChatMember", chat_id=chat_id, user_id=user_id)

    async def get_me(self):
        return await call("getMe")


async def main():
    if not TOKEN:
        raise SystemExit("Set BOT_TOKEN to your test bot's token from @BotFather.")
    module = SellerOnboarding(Telegram(), FakeDB(), FakeVectors(), enable_json_import=True)
    offset = 0
    print("Running. Press Ctrl+C to stop.")
    while True:
        try:
            updates = await call("getUpdates", offset=offset, timeout=30)
        except OSError as error:
            print("Network problem:", type(error).__name__)
            await asyncio.sleep(3)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "message" in update:
                    await module.handle_message(update["message"])
                elif "callback_query" in update:
                    await module.handle_callback(update["callback_query"])
            except Exception as error:
                print("Update failed:", type(error).__name__)


if __name__ == "__main__":
    asyncio.run(main())
