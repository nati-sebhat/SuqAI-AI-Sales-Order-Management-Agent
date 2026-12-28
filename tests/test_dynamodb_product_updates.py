from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from adapters.dynamodb import DynamoDBAdapter, ProductStockConflictError


def _conditional_failure() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}},
        "UpdateItem",
    )


def test_set_stock_qty_requires_revision_and_observed_quantity() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    table.update_item.return_value = {"Attributes": {"stock_qty": 5, "stock_revision": 8}}
    adapter._table = MagicMock(return_value=table)

    updated = adapter.set_stock_qty(
        "shop-a",
        "product-a",
        5,
        expected_stock_revision=7,
        expected_stock_qty=2,
    )

    request = table.update_item.call_args.kwargs
    assert updated["stock_revision"] == 8
    assert "stock_qty = :expected_qty" in request["ConditionExpression"]
    assert "stock_revision = :expected_revision" in request["ConditionExpression"]
    assert request["ExpressionAttributeValues"][":expected_revision"] == 7
    assert "if_not_exists(stock_revision" in request["UpdateExpression"]


def test_set_stock_qty_rejects_stale_legacy_revision() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    table.update_item.side_effect = _conditional_failure()
    adapter._table = MagicMock(return_value=table)

    with pytest.raises(ProductStockConflictError):
        adapter.set_stock_qty(
            "shop-a",
            "product-a",
            0,
            expected_stock_revision=None,
            expected_stock_qty=3,
        )

    request = table.update_item.call_args.kwargs
    assert "attribute_not_exists(stock_revision)" in request["ConditionExpression"]
    assert request["ExpressionAttributeValues"][":expected_qty"] == 3


def test_atomic_stock_reserve_and_restore_increment_revision() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    adapter._table = MagicMock(return_value=table)

    assert adapter.reserve_stock("shop-a", "product-a", 1) is True
    reserve_request = table.update_item.call_args.kwargs
    assert "if_not_exists(stock_revision" in reserve_request["UpdateExpression"]

    adapter.restore_stock("shop-a", "product-a", 1)
    restore_request = table.update_item.call_args.kwargs
    assert "if_not_exists(stock_revision" in restore_request["UpdateExpression"]


def test_existing_product_upsert_does_not_write_stock_qty() -> None:
    adapter = DynamoDBAdapter()
    table = MagicMock()
    table.put_item.side_effect = _conditional_failure()
    table.update_item.return_value = {
        "Attributes": {
            "shop_id": "shop-a",
            "product_id": "product-a",
            "name": "Renamed",
            "stock_qty": 1,
        }
    }
    adapter._table = MagicMock(return_value=table)

    adapter.put_product(
        {
            "shop_id": "shop-a",
            "product_id": "product-a",
            "name": "Renamed",
            "price": Decimal("12.50"),
            "stock_qty": 3,
        }
    )

    request = table.update_item.call_args.kwargs
    assert "stock_qty" not in request["UpdateExpression"]
    assert "stock_qty" not in request["ExpressionAttributeNames"].values()
    assert "attribute_exists(product_id)" in request["ConditionExpression"]


def test_checkout_stock_transaction_increments_stock_revision() -> None:
    adapter = DynamoDBAdapter()
    client = MagicMock()
    adapter._resource = SimpleNamespace(meta=SimpleNamespace(client=client))
    adapter._table = MagicMock(side_effect=lambda name: SimpleNamespace(name=f"test-{name}"))

    adapter.complete_checkout_transaction(
        "shop-a",
        42,
        "checkout-a",
        "revision-a",
        {
            "shop_id": "shop-a",
            "order_id": "order-a",
            "buyer_telegram_id": 42,
            "items": [
                {
                    "product_id": "product-a",
                    "qty": 1,
                    "unit_price": Decimal("12.50"),
                }
            ],
        },
        clear_cart=True,
    )

    stock_update = client.transact_write_items.call_args.kwargs["TransactItems"][0]["Update"]
    assert "stock_revision = if_not_exists(stock_revision, :zero) + :one" in stock_update["UpdateExpression"]
    assert stock_update["ExpressionAttributeValues"][":zero"] == {"N": "0"}
    assert stock_update["ExpressionAttributeValues"][":one"] == {"N": "1"}
