"""Amazon DynamoDB adapter with atomic conditional writes and multi-tenant isolation.


Tables: Shops, Products, ConversationState, PendingActions, Orders, Payments, ProcessedUpdates
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError


class ProductUpdateConflictError(RuntimeError):
    """Raised when a product update no longer matches the state it was based on."""


class ProductStockConflictError(ProductUpdateConflictError):
    """Raised when inventory changed after a seller began editing stock."""


class MultipleShopsOwnedError(RuntimeError):
    """Raised when a caller requests one shop but the owner has several."""


class DynamoDBAdapter:
    """Thin boto3 DynamoDB resource wrapper scoped by shop_id."""

    _CONVERSATION_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days
    _PENDING_ACTION_TTL_SECONDS = 30 * 60  # 30 minutes

    def __init__(self, region_name: str = "eu-north-1", table_prefix: str = "") -> None:
        self._region_name = region_name
        self._table_prefix = table_prefix
        self._resource: Any = None

    @property
    def resource(self) -> Any:
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=self._region_name)
        return self._resource

    def _table(self, name: str) -> Any:
        return self.resource.Table(f"{self._table_prefix}{name}")

    @classmethod
    def _sanitize_value(cls, value: Any) -> Any:
        """Convert datetime/Enum for DynamoDB and block raw floats."""
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, float):
            raise TypeError(
                "float is disallowed for DynamoDB values; use Decimal or str."
            )
        if isinstance(value, list):
            return [cls._sanitize_value(item) for item in value]
        if isinstance(value, dict):
            return {k: cls._sanitize_value(v) for k, v in value.items()}
        return value

    @classmethod
    def _prepare_item(cls, data: dict[str, Any]) -> dict[str, Any]:
        return {k: cls._sanitize_value(v) for k, v in data.items()}

    def mark_update_processed(
        self,
        update_id: int | str,
        ttl_seconds: int = 86400,
    ) -> bool:
        """Atomically record a Telegram update_id in ProcessedUpdates (24h TTL).

        Returns True if recorded for the first time, False if update_id already exists.
        """
        expires_at = int(time.time()) + ttl_seconds
        try:
            self._table("ProcessedUpdates").put_item(
                Item={
                    "update_id": str(update_id),
                    "sk": "METADATA",
                    "ttl": expires_at,
                },
                ConditionExpression="attribute_not_exists(update_id)",
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def reserve_stock(self, shop_id: str, product_id: str, qty: int) -> bool:
        """Atomically decrement stock_qty using ConditionExpression stock_qty >= :qty.

        Returns True if reserved, False if insufficient stock or inactive product.
        """
        if qty <= 0:
            raise ValueError("qty must be positive.")
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            self._table("Products").update_item(
                Key={"shop_id": shop_id, "product_id": product_id},
                UpdateExpression=(
                    "SET stock_qty = stock_qty - :qty, "
                    "stock_revision = if_not_exists(stock_revision, :zero) + :one, "
                    "updated_at = :now"
                ),
                ConditionExpression="stock_qty >= :qty AND is_active = :active",
                ExpressionAttributeValues={
                    ":qty": qty,
                    ":active": True,
                    ":zero": 0,
                    ":one": 1,
                    ":now": now_iso,
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def put_payment_if_unique(
        self,
        provider: str,
        transaction_ref: str,
        payment_data: dict[str, Any],
    ) -> bool:
        """Globally claim provider#transaction_ref in Payments via ConditionExpression.

        Returns True if unique and stored, False if reference was already used.
        """
        provider_ref_key = f"{provider.strip().upper()}#{transaction_ref.strip()}"
        item = {
            **payment_data,
            "provider_ref_key": provider_ref_key,
            "sk": "METADATA",
        }
        try:
            self._table("Payments").put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(provider_ref_key)",
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    # ------------------------------------------------------------------
    # CRUD operations across the 7 tables
    # ------------------------------------------------------------------

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        """Fetch a shop record by shop_id from Shops."""
        resp = self._table("Shops").get_item(
            Key={"shop_id": shop_id, "sk": "METADATA"}
        )
        item = resp.get("Item")
        if item is None:
            return None
        item.pop("sk", None)
        return item

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        """Return the sole owned shop; never choose arbitrarily among multiple shops."""
        shops = self.list_shops_by_owner(owner_telegram_id)
        if not shops:
            return None
        if len(shops) > 1:
            raise MultipleShopsOwnedError(
                "This seller owns multiple shops; select a shop or use list_shops_by_owner()."
            )
        return shops[0]

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        """Return every shop owned by a Telegram user, following GSI pagination."""
        query_kwargs: dict[str, Any] = {
            "IndexName": "owner_telegram_id-index",
            "KeyConditionExpression": Key("owner_telegram_id").eq(int(owner_telegram_id)),
        }
        items: list[dict[str, Any]] = []
        table = self._table("Shops")
        while True:
            response = table.query(**query_kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
        for item in items:
            item.pop("sk", None)
        return sorted(items, key=lambda shop: str(shop.get("shop_id") or ""))

    def put_shop(self, shop_data: dict[str, Any]) -> None:
        """Create or update a shop record in Shops."""
        item = self._prepare_item(shop_data)
        if not item.get("shop_id"):
            raise ValueError("shop_data must include a non-empty 'shop_id'.")
        if "owner_telegram_id" in item and item["owner_telegram_id"] is not None:
            item["owner_telegram_id"] = int(item["owner_telegram_id"])
        item["sk"] = "METADATA"
        item.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        self._table("Shops").put_item(Item=item)

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        """Fetch a single product scoped by shop_id and product_id."""
        resp = self._table("Products").get_item(
            Key={"shop_id": shop_id, "product_id": product_id}
        )
        return resp.get("Item")

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        """Query all products for shop_id from Products."""
        query_kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("shop_id").eq(shop_id),
        }
        if active_only:
            query_kwargs["FilterExpression"] = Attr("is_active").eq(True)

        items: list[dict[str, Any]] = []
        table = self._table("Products")
        while True:
            resp = table.query(**query_kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
        return items

    def put_product(self, product_data: dict[str, Any]) -> None:
        """Insert or update a product record (preserving Decimal price) in Products."""
        item = self._prepare_item(product_data)
        if not item.get("shop_id") or not item.get("product_id"):
            raise ValueError("product_data must include non-empty 'shop_id' and 'product_id'.")
        if "price" in item and item["price"] is not None:
            item["price"] = self.to_decimal(item["price"])
        item.setdefault("is_active", True)
        item.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        item.setdefault("stock_revision", 0)
        try:
            self._table("Products").put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(product_id)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            mutable_fields = {
                key: value
                for key, value in item.items()
                if key not in {
                    "shop_id",
                    "product_id",
                    "stock_qty",
                    "stock_revision",
                    "updated_at",
                }
            }
            if not mutable_fields:
                raise ProductUpdateConflictError(
                    "Product already exists; use a conditional stock update to change inventory."
                ) from exc
            self.update_product_fields(item["shop_id"], item["product_id"], mutable_fields)

    def update_product_fields(
        self,
        shop_id: str,
        product_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        """Update only supplied catalog fields without replacing inventory."""
        protected_fields = {"shop_id", "product_id", "stock_qty", "stock_revision"}
        updates = {key: value for key, value in fields.items() if key not in protected_fields}
        if not updates:
            raise ValueError("fields must include at least one supported product field.")
        if "price" in updates and updates["price"] is not None:
            updates["price"] = self.to_decimal(updates["price"])
        updates.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
        updates = self._prepare_item(updates)
        names = {f"#field_{index}": key for index, key in enumerate(updates)}
        values = {f":value_{index}": value for index, value in enumerate(updates.values())}
        assignments = [
            f"#field_{index} = :value_{index}"
            for index in range(len(updates))
        ]
        try:
            response = self._table("Products").update_item(
                Key={"shop_id": shop_id, "product_id": product_id},
                UpdateExpression="SET " + ", ".join(assignments),
                ConditionExpression="attribute_exists(product_id)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ProductUpdateConflictError("Product no longer exists; reload and retry.") from exc
            raise
        return response["Attributes"]

    def restore_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        """Atomically increment stock_qty back on order cancellation."""
        if qty <= 0:
            raise ValueError("qty must be positive.")
        now_iso = datetime.now(timezone.utc).isoformat()
        self._table("Products").update_item(
            Key={"shop_id": shop_id, "product_id": product_id},
            UpdateExpression=(
                "SET stock_qty = stock_qty + :qty, "
                "stock_revision = if_not_exists(stock_revision, :zero) + :one, "
                "updated_at = :now"
            ),
            ConditionExpression="attribute_exists(product_id)",
            ExpressionAttributeValues={
                ":qty": qty,
                ":zero": 0,
                ":one": 1,
                ":now": now_iso,
            },
        )
        
    def set_stock_qty(
        self,
        shop_id: str,
        product_id: str,
        qty: int,
        *,
        expected_stock_revision: int | None,
        expected_stock_qty: int,
    ) -> dict[str, Any]:
        """Set stock only if the product still has the revision and quantity just read."""
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
            raise ValueError("qty must be a non-negative integer.")
        if isinstance(expected_stock_qty, bool) or not isinstance(expected_stock_qty, int) or expected_stock_qty < 0:
            raise ValueError("expected_stock_qty must be a non-negative integer.")
        if expected_stock_revision is not None and (
            isinstance(expected_stock_revision, bool)
            or not isinstance(expected_stock_revision, int)
            or expected_stock_revision < 0
        ):
            raise ValueError("expected_stock_revision must be a non-negative integer or None.")

        now_iso = datetime.now(timezone.utc).isoformat()
        condition = "attribute_exists(product_id) AND stock_qty = :expected_qty"
        values: dict[str, Any] = {
            ":qty": qty,
            ":expected_qty": expected_stock_qty,
            ":zero": 0,
            ":one": 1,
            ":now": now_iso,
        }
        if expected_stock_revision is None:
            condition += " AND attribute_not_exists(stock_revision)"
        else:
            condition += " AND stock_revision = :expected_revision"
            values[":expected_revision"] = expected_stock_revision
        try:
            response = self._table("Products").update_item(
                Key={"shop_id": shop_id, "product_id": product_id},
                UpdateExpression=(
                    "SET stock_qty = :qty, "
                    "stock_revision = if_not_exists(stock_revision, :zero) + :one, "
                    "updated_at = :now"
                ),
                ConditionExpression=condition,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ProductStockConflictError(
                    "Stock changed while you were editing it; reload the product and retry."
                ) from exc
            raise
        return response["Attributes"]

    def create_pending_action_if_absent(self, action_data: dict[str, Any]) -> bool:
        """Conditionally put a PendingActions record; return False if action_id exists."""
        item = self._prepare_item(action_data)
        if not item.get("action_id"):
            raise ValueError("action_data must include a non-empty 'action_id'.")
        item["sk"] = "METADATA"
        item.setdefault("ttl", int(time.time()) + self._PENDING_ACTION_TTL_SECONDS)
        try:
            self._table("PendingActions").put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(action_id)",
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def append_pending_item(self, action_id: str, item: dict[str, Any]) -> dict[str, Any]:
        """Atomically append an item to PendingActions.items and return the updated record."""
        clean_item = self._sanitize_value(item)
        resp = self._table("PendingActions").update_item(
            Key={"action_id": action_id, "sk": "METADATA"},
            UpdateExpression="SET #items = list_append(if_not_exists(#items, :empty), :new_items)",
            ConditionExpression="attribute_exists(action_id)",
            ExpressionAttributeNames={"#items": "items"},
            ExpressionAttributeValues={":empty": [], ":new_items": [clean_item]},
            ReturnValues="ALL_NEW",
        )
        updated = dict(resp["Attributes"])
        updated.pop("sk", None)
        return updated

    def update_pending_action(self, action_id: str, fields: dict[str, Any]) -> None:
        """Update only the given fields on an existing PendingActions record."""
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        assignments: list[str] = []
        for idx, (key, val) in enumerate(fields.items()):
            if key in ("action_id", "sk"):
                continue
            names[f"#f{idx}"] = key
            values[f":v{idx}"] = self._sanitize_value(val)
            assignments.append(f"#f{idx} = :v{idx}")
        if not assignments:
            return
        try:
            self._table("PendingActions").update_item(
                Key={"action_id": action_id, "sk": "METADATA"},
                UpdateExpression="SET " + ", ".join(assignments),
                ConditionExpression="attribute_exists(action_id)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise

    def pop_pending_action(self, action_id: str) -> dict[str, Any] | None:
        """Atomically delete a PendingActions record and return its previous attributes."""
        resp = self._table("PendingActions").delete_item(
            Key={"action_id": action_id, "sk": "METADATA"},
            ReturnValues="ALL_OLD",
        )
        old = resp.get("Attributes")
        if not old:
            return None
        ttl = old.get("ttl")
        if ttl is not None and int(ttl) <= int(time.time()):
            return None
        old.pop("sk", None)
        return old

    
    def get_conversation_state(
        self,
        shop_id: str,
        buyer_telegram_id: int,
    ) -> dict[str, Any] | None:
        """Fetch ConversationState for (shop_id, buyer_telegram_id)."""
        resp = self._table("ConversationState").get_item(
            Key={
                "shop_id": shop_id,
                "buyer_telegram_id": str(buyer_telegram_id),
            }
        )
        item = resp.get("Item")
        if item is None:
            return None
        ttl = item.get("ttl")
        if ttl is not None and int(ttl) <= int(time.time()):
            return None
        return item

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        """Save ConversationState with a fresh revision token and 7-day TTL."""
        item = self._prepare_item(state_data)
        if not item.get("shop_id") or item.get("buyer_telegram_id") is None:
            raise ValueError("state_data must include 'shop_id' and 'buyer_telegram_id'.")
        item["buyer_telegram_id"] = str(item["buyer_telegram_id"])
        item.setdefault("ttl", int(time.time()) + self._CONVERSATION_TTL_SECONDS)
        item["updated_at"] = datetime.now(timezone.utc).isoformat()
        item["state_revision"] = uuid.uuid4().hex
        self._table("ConversationState").put_item(Item=item)

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        """Compare-and-set a state item; return False only when its revision changed."""
        item = self._prepare_item(state_data)
        if not item.get("shop_id") or item.get("buyer_telegram_id") is None:
            raise ValueError("state_data must include 'shop_id' and 'buyer_telegram_id'.")
        item["buyer_telegram_id"] = str(item["buyer_telegram_id"])
        item["ttl"] = int(time.time()) + self._CONVERSATION_TTL_SECONDS
        item["updated_at"] = datetime.now(timezone.utc).isoformat()
        expected_revision = item.get("state_revision")
        item["state_revision"] = uuid.uuid4().hex
        expression_names = {"#revision": "state_revision"}
        if expected_revision is None:
            condition_expression = "attribute_not_exists(#revision)"
            expression_values: dict[str, Any] = {}
        else:
            condition_expression = "#revision = :expected_revision"
            expression_values = {":expected_revision": expected_revision}

        try:
            request = {
                "Item": item,
                "ConditionExpression": condition_expression,
                "ExpressionAttributeNames": expression_names,
            }
            if expression_values:
                request["ExpressionAttributeValues"] = expression_values
            self._table("ConversationState").put_item(**request)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    @staticmethod
    def _serialize_transaction_values(values: dict[str, Any]) -> dict[str, dict[str, Any]]:
        serializer = TypeSerializer()
        return {key: serializer.serialize(value) for key, value in values.items()}

    def complete_checkout_transaction(
        self,
        shop_id: str,
        buyer_telegram_id: int,
        checkout_id: str,
        expected_revision: str,
        order_data: dict[str, Any],
        *,
        clear_cart: bool,
    ) -> tuple[str, str | None]:
        """Atomically reserve stock, create the order, and finish its checkout state."""
        quantities: dict[str, int] = {}
        quoted_prices: dict[str, Decimal] = {}
        for line in order_data.get("items", []):
            product_id = str(line.get("product_id", "")).strip()
            quantity = line.get("qty")
            if not product_id or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ValueError("Checkout order items must have a product_id and positive integer qty.")
            if line.get("unit_price") is None:
                raise ValueError("Checkout order items must include their quoted unit_price.")
            unit_price = self.to_decimal(line["unit_price"])
            if not unit_price.is_finite() or unit_price < Decimal("0"):
                raise ValueError("Checkout order items must include a valid quoted unit_price.")
            if product_id in quoted_prices and quoted_prices[product_id] != unit_price:
                raise ValueError("Checkout lines for a product must use the same quoted unit_price.")
            quantities[product_id] = quantities.get(product_id, 0) + quantity
            quoted_prices[product_id] = unit_price
        if not quantities:
            raise ValueError("Checkout order must contain at least one product.")
        if len(quantities) + 2 > 100:
            raise ValueError("Checkout has too many distinct products for an atomic DynamoDB transaction.")
        if not expected_revision:
            raise ValueError("Checkout transaction requires the current state revision.")

        now = int(time.time())
        now_iso = datetime.now(timezone.utc).isoformat()
        stock_transactions: list[dict[str, Any]] = []
        product_ids = list(quantities)
        products_table = self._table("Products").name
        for index, product_id in enumerate(product_ids):
            stock_transactions.append(
                {
                    "Update": {
                        "TableName": products_table,
                        "Key": self._serialize_transaction_values(
                            {"shop_id": shop_id, "product_id": product_id}
                        ),
                        "UpdateExpression": (
                            "SET stock_qty = stock_qty - :qty, "
                            "stock_revision = if_not_exists(stock_revision, :zero) + :one, "
                            "updated_at = :updated_at"
                        ),
                        "ConditionExpression": (
                            "stock_qty >= :qty AND is_active = :active AND #price = :price"
                        ),
                        "ExpressionAttributeNames": {"#price": "price"},
                        "ExpressionAttributeValues": self._serialize_transaction_values(
                            {
                                ":qty": quantities[product_id],
                                ":active": True,
                                ":price": quoted_prices[product_id],
                                ":zero": 0,
                                ":one": 1,
                                ":updated_at": now_iso,
                            }
                        ),
                    }
                }
            )

        order_item = self._prepare_order_item(order_data)
        orders_table = self._table("Orders").name
        order_transaction = {
            "Put": {
                "TableName": orders_table,
                "Item": self._serialize_transaction_values(order_item),
                "ConditionExpression": "attribute_not_exists(#order_id)",
                "ExpressionAttributeNames": {"#order_id": "order_id"},
            }
        }

        state_table = self._table("ConversationState").name
        state_values = {
            ":expected_revision": expected_revision,
            ":checkout_id": checkout_id,
            ":processing": "processing",
            ":confirmation_version": 3,
            ":new_revision": uuid.uuid4().hex,
            ":updated_at": now_iso,
            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
        }
        state_names = {
            "#revision": "state_revision",
            "#checkout": "checkout",
            "#checkout_id": "checkout_id",
            "#step": "step",
            "#confirmation_version": "confirmation_version",
            "#updated_at": "updated_at",
            "#ttl": "ttl",
        }
        state_update = (
            "SET #revision = :new_revision, #updated_at = :updated_at, #ttl = :ttl "
            "REMOVE #checkout"
        )
        if clear_cart:
            state_update = (
                "SET #cart = :empty, #revision = :new_revision, "
                "#updated_at = :updated_at, #ttl = :ttl REMOVE #checkout"
            )
            state_names["#cart"] = "cart"
            state_values[":empty"] = []

        state_transaction = {
            "Update": {
                "TableName": state_table,
                "Key": self._serialize_transaction_values(
                    {
                        "shop_id": shop_id,
                        "buyer_telegram_id": str(buyer_telegram_id),
                    }
                ),
                "UpdateExpression": state_update,
                "ConditionExpression": (
                    "#revision = :expected_revision "
                    "AND #checkout.#checkout_id = :checkout_id "
                    "AND #checkout.#step = :processing "
                    "AND #checkout.#confirmation_version = :confirmation_version"
                ),
                "ExpressionAttributeNames": state_names,
                "ExpressionAttributeValues": self._serialize_transaction_values(state_values),
            }
        }
        transactions = [*stock_transactions, order_transaction, state_transaction]
        try:
            self.resource.meta.client.transact_write_items(TransactItems=transactions)
            return "committed", None
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            reasons = exc.response.get("CancellationReasons") or []
            order_index = len(stock_transactions)
            if order_index < len(reasons) and reasons[order_index].get("Code") == "ConditionalCheckFailed":
                return "order_exists", None
            stock_failure: str | None = None
            for index, product_id in enumerate(product_ids):
                product = self.get_product(shop_id, product_id)
                if isinstance(product, dict) and product.get("is_active", True):
                    try:
                        current_price = self.to_decimal(product.get("price"))
                    except (TypeError, ValueError, ArithmeticError):
                        current_price = quoted_prices[product_id]
                    if current_price != quoted_prices[product_id]:
                        return "price_changed", product_id
                if (
                    stock_failure is None
                    and index < len(reasons)
                    and reasons[index].get("Code") == "ConditionalCheckFailed"
                ):
                    stock_failure = product_id
            if stock_failure is not None:
                return "stock_unavailable", stock_failure
            return "state_changed", None

    @staticmethod
    def _is_handoff_condition_failure(exc: ClientError) -> bool:
        if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            return False
        reasons = exc.response.get("CancellationReasons") or []
        return any(reason.get("Code") == "ConditionalCheckFailed" for reason in reasons)

    def start_handoff_session(
        self,
        owner_telegram_id: int,
        shop_id: str,
        buyer_telegram_id: int,
        handoff_session_id: str,
    ) -> bool:
        """Atomically claim the seller slot and set the buyer to handoff mode."""
        if (
            not isinstance(handoff_session_id, str)
            or len(handoff_session_id) != 32
            or any(char not in "0123456789abcdef" for char in handoff_session_id)
        ):
            raise ValueError("handoff_session_id must be a 32-character UUID hex string.")
        now = int(time.time())
        now_iso = datetime.now(timezone.utc).isoformat()
        table_name = self._table("ConversationState").name
        transaction_items = [
            {
                "Update": {
                    "TableName": table_name,
                    "Key": self._serialize_transaction_values(
                        {
                            "shop_id": "SYS#SESSION",
                            "buyer_telegram_id": str(owner_telegram_id),
                        }
                    ),
                    "UpdateExpression": (
                        "SET #mode = :handoff, handoff_buyer_id = :buyer_id, "
                        "handoff_shop_id = :shop_id, handoff_session_id = :handoff_session_id, "
                        "#ttl = :ttl, "
                        "updated_at = :updated_at, state_revision = :revision, "
                        "cart = if_not_exists(cart, :empty), "
                        "history = if_not_exists(history, :empty)"
                    ),
                    "ConditionExpression": (
                        "attribute_not_exists(handoff_buyer_id) OR #ttl < :now"
                    ),
                    "ExpressionAttributeNames": {"#mode": "mode", "#ttl": "ttl"},
                    "ExpressionAttributeValues": self._serialize_transaction_values(
                        {
                            ":handoff": "handoff",
                            ":buyer_id": buyer_telegram_id,
                            ":shop_id": shop_id,
                            ":handoff_session_id": handoff_session_id,
                            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
                            ":updated_at": now_iso,
                            ":revision": uuid.uuid4().hex,
                            ":empty": [],
                            ":now": now,
                        }
                    ),
                }
            },
            {
                "Update": {
                    "TableName": table_name,
                    "Key": self._serialize_transaction_values(
                        {
                            "shop_id": shop_id,
                            "buyer_telegram_id": str(buyer_telegram_id),
                        }
                    ),
                    "UpdateExpression": (
                        "SET #mode = :handoff, #ttl = :ttl, updated_at = :updated_at, "
                        "handoff_session_id = :handoff_session_id, "
                        "state_revision = :revision, cart = if_not_exists(cart, :empty), "
                        "history = if_not_exists(history, :empty)"
                    ),
                    "ExpressionAttributeNames": {"#mode": "mode", "#ttl": "ttl"},
                    "ExpressionAttributeValues": self._serialize_transaction_values(
                        {
                            ":handoff": "handoff",
                            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
                            ":updated_at": now_iso,
                            ":handoff_session_id": handoff_session_id,
                            ":revision": uuid.uuid4().hex,
                            ":empty": [],
                        }
                    ),
                }
            },
        ]
        try:
            self.resource.meta.client.transact_write_items(TransactItems=transaction_items)
            return True
        except ClientError as exc:
            if self._is_handoff_condition_failure(exc):
                return False
            raise

    def finish_handoff_session(
        self,
        owner_telegram_id: int,
        shop_id: str,
        buyer_telegram_id: int,
        handoff_session_id: str | None = None,
    ) -> bool:
        """Atomically release the matching seller slot and resume that buyer's bot."""
        now = int(time.time())
        now_iso = datetime.now(timezone.utc).isoformat()
        table_name = self._table("ConversationState").name
        owner_condition = "handoff_buyer_id = :buyer_id AND handoff_shop_id = :shop_id"
        buyer_condition = "#mode = :handoff"
        handoff_values: dict[str, Any] = {}
        if handoff_session_id is None:
            owner_condition += " AND attribute_not_exists(handoff_session_id)"
            buyer_condition += " AND attribute_not_exists(handoff_session_id)"
        else:
            owner_condition += " AND handoff_session_id = :handoff_session_id"
            buyer_condition += " AND handoff_session_id = :handoff_session_id"
            handoff_values[":handoff_session_id"] = handoff_session_id
        transaction_items = [
            {
                "Update": {
                    "TableName": table_name,
                    "Key": self._serialize_transaction_values(
                        {
                            "shop_id": "SYS#SESSION",
                            "buyer_telegram_id": str(owner_telegram_id),
                        }
                    ),
                    "UpdateExpression": (
                        "SET #mode = :bot, #ttl = :ttl, updated_at = :updated_at, "
                        "state_revision = :revision REMOVE "
                        "handoff_buyer_id, handoff_shop_id, handoff_session_id"
                    ),
                    "ConditionExpression": owner_condition,
                    "ExpressionAttributeNames": {"#mode": "mode", "#ttl": "ttl"},
                    "ExpressionAttributeValues": self._serialize_transaction_values(
                        {
                            ":bot": "bot",
                            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
                            ":updated_at": now_iso,
                            ":revision": uuid.uuid4().hex,
                            ":buyer_id": buyer_telegram_id,
                            ":shop_id": shop_id,
                            **handoff_values,
                        }
                    ),
                }
            },
            {
                "Update": {
                    "TableName": table_name,
                    "Key": self._serialize_transaction_values(
                        {
                            "shop_id": shop_id,
                            "buyer_telegram_id": str(buyer_telegram_id),
                        }
                    ),
                    "UpdateExpression": (
                        "SET #mode = :bot, #ttl = :ttl, updated_at = :updated_at, "
                        "state_revision = :revision REMOVE handoff_session_id"
                    ),
                    "ConditionExpression": buyer_condition,
                    "ExpressionAttributeNames": {"#mode": "mode", "#ttl": "ttl"},
                    "ExpressionAttributeValues": self._serialize_transaction_values(
                        {
                            ":bot": "bot",
                            ":handoff": "handoff",
                            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
                            ":updated_at": now_iso,
                            ":revision": uuid.uuid4().hex,
                            **handoff_values,
                        }
                    ),
                }
            },
        ]
        try:
            self.resource.meta.client.transact_write_items(TransactItems=transaction_items)
            return True
        except ClientError as exc:
            if self._is_handoff_condition_failure(exc):
                return False
            raise

    def release_handoff_session(
        self,
        owner_telegram_id: int,
        shop_id: str,
        buyer_telegram_id: int,
        handoff_session_id: str | None = None,
    ) -> bool:
        """Release the active handoff only if it still belongs to this buyer and shop."""
        now = int(time.time())
        condition = "handoff_buyer_id = :buyer_id AND handoff_shop_id = :shop_id"
        values: dict[str, Any] = {
            ":bot": "bot",
            ":ttl": now + self._CONVERSATION_TTL_SECONDS,
            ":updated_at": datetime.now(timezone.utc).isoformat(),
            ":revision": uuid.uuid4().hex,
            ":buyer_id": buyer_telegram_id,
            ":shop_id": shop_id,
        }
        if handoff_session_id is None:
            condition += " AND attribute_not_exists(handoff_session_id)"
        else:
            condition += " AND handoff_session_id = :handoff_session_id"
            values[":handoff_session_id"] = handoff_session_id
        try:
            self._table("ConversationState").update_item(
                Key={
                    "shop_id": "SYS#SESSION",
                    "buyer_telegram_id": str(owner_telegram_id),
                },
                UpdateExpression=(
                    "SET #mode = :bot, #ttl = :ttl, updated_at = :updated_at, "
                    "state_revision = :revision "
                    "REMOVE handoff_buyer_id, handoff_shop_id, handoff_session_id"
                ),
                ConditionExpression=condition,
                ExpressionAttributeNames={"#mode": "mode", "#ttl": "ttl"},
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def put_pending_action(self, action_data: dict[str, Any]) -> None:
        """Save PendingActions item with 30-minute TTL."""
        item = self._prepare_item(action_data)
        if not item.get("action_id"):
            raise ValueError("action_data must include a non-empty 'action_id'.")
        item["sk"] = "METADATA"
        item.setdefault("ttl", int(time.time()) + self._PENDING_ACTION_TTL_SECONDS)
        self._table("PendingActions").put_item(Item=item)

    def get_pending_action(self, action_id: str) -> dict[str, Any] | None:
        """Fetch PendingActions item by action_id."""
        resp = self._table("PendingActions").get_item(
            Key={"action_id": action_id, "sk": "METADATA"}
        )
        item = resp.get("Item")
        if item is None:
            return None
        ttl = item.get("ttl")
        if ttl is not None and int(ttl) <= int(time.time()):
            return None
        item.pop("sk", None)
        return item

    def delete_pending_action(self, action_id: str) -> None:
        """Delete a resolved PendingActions item."""
        self._table("PendingActions").delete_item(
            Key={"action_id": action_id, "sk": "METADATA"}
        )

    def create_pending_action_if_absent(self, action_data: dict[str, Any]) -> bool:
        """Conditionally put a PendingActions record; return False if action_id exists."""
        item = self._prepare_item(action_data)
        if not item.get("action_id"):
            raise ValueError("action_data must include a non-empty 'action_id'.")
        item["sk"] = "METADATA"
        item.setdefault("ttl", int(time.time()) + self._PENDING_ACTION_TTL_SECONDS)
        try:
            self._table("PendingActions").put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(action_id)",
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def append_pending_item(self, action_id: str, item: dict[str, Any]) -> dict[str, Any]:
        """Atomically append an item to PendingActions.items and return the updated record."""
        clean_item = self._sanitize_value(item)
        resp = self._table("PendingActions").update_item(
            Key={"action_id": action_id, "sk": "METADATA"},
            UpdateExpression="SET #items = list_append(if_not_exists(#items, :empty), :new_items)",
            ConditionExpression="attribute_exists(action_id)",
            ExpressionAttributeNames={"#items": "items"},
            ExpressionAttributeValues={":empty": [], ":new_items": [clean_item]},
            ReturnValues="ALL_NEW",
        )
        updated = dict(resp["Attributes"])
        updated.pop("sk", None)
        return updated

    def update_pending_action(self, action_id: str, fields: dict[str, Any]) -> None:
        """Update only the given fields on an existing PendingActions record."""
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        assignments: list[str] = []
        for idx, (key, val) in enumerate(fields.items()):
            if key in ("action_id", "sk"):
                continue
            names[f"#f{idx}"] = key
            values[f":v{idx}"] = self._sanitize_value(val)
            assignments.append(f"#f{idx} = :v{idx}")
        if not assignments:
            return
        try:
            self._table("PendingActions").update_item(
                Key={"action_id": action_id, "sk": "METADATA"},
                UpdateExpression="SET " + ", ".join(assignments),
                ConditionExpression="attribute_exists(action_id)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise

    def pop_pending_action(self, action_id: str) -> dict[str, Any] | None:
        """Atomically delete a PendingActions record and return its previous attributes."""
        resp = self._table("PendingActions").delete_item(
            Key={"action_id": action_id, "sk": "METADATA"},
            ReturnValues="ALL_OLD",
        )
        old = resp.get("Attributes")
        if not old:
            return None
        ttl = old.get("ttl")
        if ttl is not None and int(ttl) <= int(time.time()):
            return None
        old.pop("sk", None)
        return old

    
    def _prepare_order_item(self, order_data: dict[str, Any]) -> dict[str, Any]:
        item = self._prepare_item(order_data)
        if not item.get("shop_id") or not item.get("order_id"):
            raise ValueError("order_data must include non-empty 'shop_id' and 'order_id'.")
        if "buyer_telegram_id" in item and item["buyer_telegram_id"] is not None:
            item["buyer_telegram_id"] = int(item["buyer_telegram_id"])
        if "delivery_fee" in item and item["delivery_fee"] is not None:
            item["delivery_fee"] = self.to_decimal(item["delivery_fee"])
        if "total_amount" in item and item["total_amount"] is not None:
            item["total_amount"] = self.to_decimal(item["total_amount"])
        if isinstance(item.get("items"), list):
            item["items"] = [
                {
                    **line,
                    "unit_price": self.to_decimal(line["unit_price"]),
                }
                if isinstance(line, dict) and "unit_price" in line and line["unit_price"] is not None
                else line
                for line in item["items"]
            ]
        now_iso = datetime.now(timezone.utc).isoformat()
        item.setdefault("status", "awaiting_payment")
        item.setdefault("created_at", now_iso)
        item.setdefault("updated_at", now_iso)
        return item

    def put_order(self, order_data: dict[str, Any]) -> None:
        """Persist an Order record (Decimal totals) in Orders."""
        item = self._prepare_order_item(order_data)
        self._table("Orders").put_item(Item=item)

    def get_order(
        self,
        shop_id: str,
        order_id: str,
        *,
        consistent_read: bool = False,
    ) -> dict[str, Any] | None:
        """Fetch an Order record by (shop_id, order_id)."""
        request: dict[str, Any] = {
            "Key": {"shop_id": shop_id, "order_id": order_id}
        }
        if consistent_read:
            request["ConsistentRead"] = True
        resp = self._table("Orders").get_item(**request)
        return resp.get("Item")

    def list_orders_by_buyer(
        self,
        shop_id: str,
        buyer_telegram_id: int,
    ) -> list[dict[str, Any]]:
        """Query buyer orders partitioned by shop_id."""
        query_kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("shop_id").eq(shop_id),
            "FilterExpression": Attr("buyer_telegram_id").eq(int(buyer_telegram_id)),
        }
        items: list[dict[str, Any]] = []
        table = self._table("Orders")
        while True:
            resp = table.query(**query_kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
        items.sort(key=lambda o: str(o.get("created_at", "")), reverse=True)
        return items

    def list_orders_by_shop(self, shop_id: str) -> list[dict[str, Any]]:
        """All orders of one shop (for seller reports)."""
        kwargs: dict[str, Any] = {"KeyConditionExpression": Key("shop_id").eq(shop_id)}
        items: list[dict[str, Any]] = []
        while True:
            resp = self._table("Orders").query(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def set_order_review(self, shop_id: str, order_id: str, *, rating: int | None = None, comment: str | None = None) -> None:
        names = {"rating": rating, "review_comment": comment}
        values = {k: v for k, v in names.items() if v is not None}
        self._table("Orders").update_item(
            Key={"shop_id": shop_id, "order_id": order_id},
            UpdateExpression="SET " + ", ".join(f"{k} = :{k}" for k in values),
            ConditionExpression="attribute_exists(order_id)",
            ExpressionAttributeValues={f":{k}": v for k, v in values.items()},
        )

    def update_order_status(
        self,
        shop_id: str,
        order_id: str,
        new_status: str,
        expected_status: str | None = None,
    ) -> bool:
        """Update order status (optionally guarding transition via ConditionExpression)."""
        new_val = new_status.value if isinstance(new_status, Enum) else new_status
        now_iso = datetime.now(timezone.utc).isoformat()
        expr_values: dict[str, Any] = {
            ":new_status": new_val,
            ":now": now_iso,
        }
        if expected_status is not None:
            exp_val = expected_status.value if isinstance(expected_status, Enum) else expected_status
            condition = "attribute_exists(order_id) AND #status = :expected_status"
            expr_values[":expected_status"] = exp_val
        else:
            condition = "attribute_exists(order_id)"

        try:
            self._table("Orders").update_item(
                Key={"shop_id": shop_id, "order_id": order_id},
                UpdateExpression="SET #status = :new_status, updated_at = :now",
                ConditionExpression=condition,
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=expr_values,
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def get_payment(self, provider_ref_key: str) -> dict[str, Any] | None:
        """Fetch a claimed payment reference from Payments."""
        resp = self._table("Payments").get_item(
            Key={"provider_ref_key": provider_ref_key, "sk": "METADATA"}
        )
        return resp.get("Item")

    def update_payment_status(
        self,
        provider_ref_key: str,
        status: str,
        reviewed_by: int | None = None,
    ) -> None:
        """Update payment review status in Payments."""
        status_val = status.value if isinstance(status, Enum) else status
        now_iso = datetime.now(timezone.utc).isoformat()
        expr_parts = ["#status = :status", "updated_at = :now"]
        expr_values: dict[str, Any] = {
            ":status": status_val,
            ":now": now_iso,
        }
        if reviewed_by is not None:
            expr_parts.append("reviewed_by = :reviewed_by")
            expr_parts.append("reviewed_at = :now")
            expr_values[":reviewed_by"] = int(reviewed_by)

        self._table("Payments").update_item(
            Key={"provider_ref_key": provider_ref_key, "sk": "METADATA"},
            UpdateExpression=f"SET {', '.join(expr_parts)}",
            ConditionExpression="attribute_exists(provider_ref_key)",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues=expr_values,
        )

    @staticmethod
    def to_decimal(value: str | int | Decimal) -> Decimal:
        """Convert numeric values explicitly to Decimal (never float)."""
        if isinstance(value, Decimal):
            return value
        if isinstance(value, float):
            raise TypeError("float is disallowed for DynamoDB monetary values; use Decimal or str.")
        return Decimal(str(value))