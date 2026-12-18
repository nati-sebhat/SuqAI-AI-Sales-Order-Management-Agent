"""Amazon DynamoDB adapter with atomic conditional writes and multi-tenant isolation.


Tables: Shops, Products, ConversationState, PendingActions, Orders, Payments, ProcessedUpdates
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import ClientError


class DynamoDBAdapter:
    """Thin boto3 DynamoDB resource wrapper scoped by shop_id."""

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
                UpdateExpression="SET stock_qty = stock_qty - :qty, updated_at = :now",
                ConditionExpression="stock_qty >= :qty AND is_active = :active",
                ExpressionAttributeValues={
                    ":qty": qty,
                    ":active": True,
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
    # TODO stubs for remaining CRUD operations across the 7 tables
    # ------------------------------------------------------------------

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        """TODO: Fetch a shop record by shop_id from Shops."""
        raise NotImplementedError("TODO: implement get_shop")

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        """TODO: Query Shops GSI on owner_telegram_id."""
        raise NotImplementedError("TODO: implement get_shop_by_owner")

    def put_shop(self, shop_data: dict[str, Any]) -> None:
        """TODO: Create or update a shop record in Shops."""
        raise NotImplementedError("TODO: implement put_shop")

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        """TODO: Fetch a single product scoped by shop_id and product_id."""
        raise NotImplementedError("TODO: implement get_product")

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        """TODO: Query all products for shop_id from Products."""
        raise NotImplementedError("TODO: implement list_products")

    def put_product(self, product_data: dict[str, Any]) -> None:
        """TODO: Insert or update a product record (preserving Decimal price) in Products."""
        raise NotImplementedError("TODO: implement put_product")

    def restore_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        """TODO: Atomically increment stock_qty back on order cancellation."""
        raise NotImplementedError("TODO: implement restore_stock")

    def get_conversation_state(
        self,
        shop_id: str,
        buyer_telegram_id: int,
    ) -> dict[str, Any] | None:
        """TODO: Fetch ConversationState for (shop_id, buyer_telegram_id)."""
        raise NotImplementedError("TODO: implement get_conversation_state")

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        """TODO: Save ConversationState with 7-day TTL."""
        raise NotImplementedError("TODO: implement put_conversation_state")

    def put_pending_action(self, action_data: dict[str, Any]) -> None:
        """TODO: Save PendingActions item with 30-minute TTL."""
        raise NotImplementedError("TODO: implement put_pending_action")

    def get_pending_action(self, action_id: str) -> dict[str, Any] | None:
        """TODO: Fetch PendingActions item by action_id."""
        raise NotImplementedError("TODO: implement get_pending_action")

    def delete_pending_action(self, action_id: str) -> None:
        """TODO: Delete a resolved PendingActions item."""
        raise NotImplementedError("TODO: implement delete_pending_action")

    def put_order(self, order_data: dict[str, Any]) -> None:
        """TODO: Persist an Order record (Decimal totals) in Orders."""
        raise NotImplementedError("TODO: implement put_order")

    def get_order(self, shop_id: str, order_id: str) -> dict[str, Any] | None:
        """TODO: Fetch an Order record by (shop_id, order_id)."""
        raise NotImplementedError("TODO: implement get_order")

    def list_orders_by_buyer(
        self,
        shop_id: str,
        buyer_telegram_id: int,
    ) -> list[dict[str, Any]]:
        """TODO: Query buyer orders partitioned by shop_id."""
        raise NotImplementedError("TODO: implement list_orders_by_buyer")

    def update_order_status(
        self,
        shop_id: str,
        order_id: str,
        new_status: str,
        expected_status: str | None = None,
    ) -> bool:
        """TODO: Update order status (optionally guarding transition via ConditionExpression)."""
        raise NotImplementedError("TODO: implement update_order_status")

    def update_payment_status(
        self,
        provider_ref_key: str,
        status: str,
        reviewed_by: int | None = None,
    ) -> None:
        """TODO: Update payment review status in Payments."""
        raise NotImplementedError("TODO: implement update_payment_status")

    @staticmethod
    def to_decimal(value: str | int | Decimal) -> Decimal:
        """Convert numeric values explicitly to Decimal (never float)."""
        if isinstance(value, Decimal):
            return value
        if isinstance(value, float):
            raise TypeError("float is disallowed for DynamoDB monetary values; use Decimal or str.")
        return Decimal(str(value))
