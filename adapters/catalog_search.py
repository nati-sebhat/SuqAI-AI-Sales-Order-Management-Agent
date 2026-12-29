"""Stand-in for the S3 vector store when S3_BUCKET_NAME is empty: reads the catalog from the database."""
from __future__ import annotations


class CatalogSearch:
    def __init__(self, db) -> None:
        self.db = db

    def search(self, shop_id: str, query_embedding=None, top_k: int = 5, shop_updated_at=None) -> list[dict]:
        shop = self.db.get_shop(shop_id) or {}
        hits = []
        if shop.get("delivery_rules"):
            hits.append({"type": "policy", "section": "delivery", "text": shop["delivery_rules"], "score": 1.0})
        # No ranking without embeddings: give the model up to 30 products to choose from.
        hits += [{"product_id": p["product_id"], "score": 0.0} for p in self.db.list_products(shop_id)[:30]]
        return hits
