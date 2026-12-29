"""Seller product table: GET /edit (page) and /api/products. Access is a signed one-hour link."""
import hashlib, hmac, time, uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from modules.customer_agent import waitlist
from modules.seller_onboarding.bridge import build_ports


def _sign(secret: str, data: str) -> str:
    return hmac.new(secret.encode(), ("edit:" + data).encode(), hashlib.sha256).hexdigest()[:32]


def make_token(secret: str, shop_id: str, ttl: int = 3600) -> str:
    data = f"{shop_id}.{int(time.time()) + ttl}"
    return f"{data}.{_sign(secret, data)}"


def read_token(secret: str, token: str) -> str:
    data, _, sig = token.rpartition(".")
    shop_id, _, expires = data.partition(".")
    if not secret or not hmac.compare_digest(sig.encode(), _sign(secret, data).encode()) or int(expires) < time.time():
        raise HTTPException(403, "This link has expired. Send /edit to the bot again.")
    return shop_id


def list_rows(db, shop_id: str) -> list[dict]:
    """Saved products, then imported ones that are not saved yet (draft)."""
    def row(pid, p, stock, draft):
        return {"id": pid, "name": p["name"], "price": str(p.get("price") or ""),
                "stock": "" if stock is None else int(stock), "description": p.get("description") or "",
                "photo": p.get("photo_file_id") or "", "draft": draft}

    rows = [row(p["product_id"], p, p.get("stock_qty", 0), False) for p in db.list_products(shop_id)]
    seen = {r["id"] for r in rows}
    for i in (db.get_pending_action(f"imp{shop_id}") or {}).get("items", []):
        if _new_id(i) not in seen:
            rows.append(row(_new_id(i), i, i.get("stock_qty"), True))
    return rows


def _new_id(item: dict) -> str:
    key = item["source_id"] if item.get("channel_msg_id") else hashlib.sha1(item["name"].lower().encode()).hexdigest()[:10]
    return f"p{key}"


async def save_rows(db, shop_id: str, rows: list, vector_store=None, embed_fn=None) -> int:
    pending = db.get_pending_action(f"imp{shop_id}")
    draft = {_new_id(i): i for i in (pending or {}).get("items", [])}
    products, used = [], set()
    for n, row in enumerate(rows, 1):
        try:
            name, price, stock = str(row["name"]).strip()[:80], Decimal(str(row["price"])), int(str(row["stock"]))
            if not name or not price.is_finite() or not 0 < price < 10**9 or not 0 <= stock < 10**6:
                raise ValueError
        except (KeyError, ValueError, InvalidOperation):
            raise HTTPException(422, f"Row {n}: fill in a name, a price above 0 and a whole-number stock.")
        pid = str(row.get("id") or "")
        old = db.get_product(shop_id, pid) if pid else None
        source = old or draft.get(pid) or {}
        used.add(pid)
        pid = pid if source else "p" + uuid.uuid4().hex[:10]
        # Orders may have changed stock since the page loaded: keep it unless the seller edited it.
        if old and str(row.get("stock_was")) == str(stock):
            stock = int(old.get("stock_qty", 0))
        products.append({
            "unit": "pcs", **source,
            "shop_id": shop_id, "product_id": pid, "name": name, "price": price, "stock_qty": stock,
            "description": str(row.get("description", source.get("description", "")))[:1000],
            "photo_file_id": str(row.get("photo") or "") or source.get("photo_file_id"),
            "channel_msg_id": source.get("channel_msg_id"), "is_active": not row.get("remove"),
        })
    for product in products:
        db.put_product(product)
    if draft:
        left = [i for key, i in draft.items() if key not in used]
        if left:
            db.put_pending_action({**pending, "items": left})
        else:
            db.pop_pending_action(f"imp{shop_id}")
    _, vectors = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    await vectors.save_chunks(shop_id, [
        {"id": f"prod-{p['product_id']}", "type": "product", "product_id": p["product_id"],
         "text": f"{p['name']}\\n{p['description']}"} for p in products if p["is_active"]])
    return len(products)


PAGE = (Path(__file__).parent / "webedit.html").read_text(encoding="utf-8")


def build_router(get_db, get_ai, secret: str, get_telegram=None) -> APIRouter:
    router = APIRouter()

    @router.get("/edit", response_class=HTMLResponse)
    def page():
        return PAGE

    @router.get("/api/products")
    def products(x_edit_token: str = Header("")):
        return list_rows(get_db(), read_token(secret, x_edit_token))

    @router.post("/api/products")
    async def save(rows: list[dict], x_edit_token: str = Header("")):
        shop_id = read_token(secret, x_edit_token)
        _, store, embed = get_ai()
        saved = await save_rows(get_db(), shop_id, rows, store, embed)
        if get_telegram:
            await waitlist.notify(get_db(), get_telegram(), shop_id)
        return {"saved": saved}

    @router.get("/api/photo/{product_id}")
    async def photo(product_id: str, x_edit_token: str = Header("")):
        shop_id = read_token(secret, x_edit_token)
        row = next((r for r in list_rows(get_db(), shop_id) if r["id"] == product_id and r["photo"]), None)
        if not row:
            raise HTTPException(404, "No photo.")
        return Response(await get_telegram().download_file(row["photo"]), media_type="image/jpeg")

    @router.post("/api/photo")
    async def upload(request: Request, x_edit_token: str = Header("")):
        shop = get_db().get_shop(read_token(secret, x_edit_token))
        image = await request.body()
        if not 0 < len(image) <= 5 * 1024 * 1024:
            raise HTTPException(413, "The photo must be under 5 MB.")
        # Telegram gives a file_id only for uploads: send to the owner, then delete.
        telegram, owner = get_telegram(), int(shop["owner_telegram_id"])
        sent = await telegram.upload_photo(owner, image)
        await telegram.delete_message(owner, sent["message_id"])
        return {"photo": sent["photo"][-1]["file_id"]}

    return router
