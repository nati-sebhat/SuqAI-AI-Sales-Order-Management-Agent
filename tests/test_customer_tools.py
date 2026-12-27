"""Unit tests for modules/customer_agent/tools.py using mocked adapters."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

from modules.customer_agent.tools import (
    add_to_cart,
    check_stock,
    get_shop_policies,
    remove_from_cart,
    search_products,
    view_cart,
)


def _make_mock_db() -> tuple[MagicMock, dict[tuple[str, int], dict]]:
    db = MagicMock()
    state_store: dict[tuple[str, int], dict] = {}
    db.get_shop.return_value = {
        "shop_id": "shop_1",
        "shop_name": "Addis Tech",
        "delivery_rules": "150 ETB inside Bole",
        "return_policy": "7-day replacement for defects",
        "warranty_policy": "No manufacturer warranty unless stated",
        "updated_at": "2026-12-18T00:00:00Z",
    }
    db.get_conversation_state.side_effect = lambda sid, bid: state_store.get((sid, bid))
    db.put_conversation_state.side_effect = lambda st: state_store.__setitem__(
        (st["shop_id"], st["buyer_telegram_id"]), st
    )
    return db, state_store


def test_search_products_returns_matching_products_and_live_db_values() -> None:
    db, _ = _make_mock_db()
    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "USB-C Hub",
        "description": "7-in-1 adapter",
        "price": Decimal("950.50"),
        "stock_qty": 4,
        "unit": "piece",
        "is_active": True,
    }
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    # S3 chunk might contain stale text/price, but live DB price/stock must win.
    vs.search.return_value = [
        {"product_id": "p1", "price": "500", "stock_qty": 99, "score": 0.94},
        {"text": "Delivery to Bole is 150 ETB.", "section": "delivery", "score": 0.81},
    ]

    results = search_products("shop_1", "usb hub", db=db, vector_store=vs, bedrock=bedrock)

    assert len(results) == 2
    assert results[0]["type"] == "product"
    assert results[0]["price"] == "950.50"
    assert results[0]["stock_qty"] == 4
    assert results[0]["in_stock"] is True
    assert results[1]["type"] == "policy"
    db.get_product.assert_called_once_with("shop_1", "p1")


def test_search_products_handles_no_results_and_empty_query() -> None:
    db, _ = _make_mock_db()
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    vs.search.return_value = []

    assert search_products("shop_1", "   ", db=db, vector_store=vs, bedrock=bedrock) == []
    assert search_products("shop_1", "laptop", db=db, vector_store=vs, bedrock=bedrock) == []


def test_search_products_normal_mode_returns_policy_chunks() -> None:
    db, _ = _make_mock_db()
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    vs.search.return_value = [
        {"text": "Delivery to Bole is 150 ETB.", "section": "delivery", "score": 0.81},
    ]

    results = search_products("shop_1", "delivery", db=db, vector_store=vs, bedrock=bedrock)

    assert len(results) == 1
    assert results[0]["type"] == "policy"
    assert results[0]["text"] == "Delivery to Bole is 150 ETB."


def test_search_products_in_stock_only_excludes_policy_chunks() -> None:
    db, _ = _make_mock_db()
    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "USB-C Adapter",
        "price": Decimal("750"),
        "stock_qty": 3,
        "is_active": True,
    }
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    vs.search.return_value = [
        {"product_id": "p1", "score": 0.93},
        {"text": "Returns are accepted within 7 days.", "section": "returns", "score": 0.81},
    ]

    results = search_products(
        "shop_1",
        "USB-C adapter",
        in_stock_only=True,
        db=db,
        vector_store=vs,
        bedrock=bedrock,
    )

    assert [item["type"] for item in results] == ["product"]
    assert results[0]["product_id"] == "p1"


def test_search_products_in_stock_only_filters_live_stock() -> None:
    db, _ = _make_mock_db()
    db.get_product.side_effect = lambda shop_id, product_id: {
        "shop_id": "shop_1",
        "product_id": "p_out",
        "name": "USB-C Hub Pro",
        "price": Decimal("1200"),
        "stock_qty": 0,
        "is_active": True,
    } if product_id == "p_out" else {
        "shop_id": "shop_1",
        "product_id": "p_alt",
        "name": "USB-C Adapter",
        "price": Decimal("750"),
        "stock_qty": 3,
        "is_active": True,
    }
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    vs.search.return_value = [
        {"product_id": "p_out", "score": 0.99},
        {"product_id": "p_alt", "score": 0.93},
    ]

    default_results = search_products("shop_1", "USB-C", db=db, vector_store=vs, bedrock=bedrock)
    in_stock_results = search_products(
        "shop_1",
        "USB-C",
        in_stock_only=True,
        db=db,
        vector_store=vs,
        bedrock=bedrock,
    )

    assert {item["product_id"] for item in default_results if item["type"] == "product"} == {
        "p_out",
        "p_alt",
    }
    assert [item["product_id"] for item in in_stock_results] == ["p_alt"]
    assert in_stock_results[0]["price"] == "750"
    assert in_stock_results[0]["stock_qty"] == 3


def test_search_products_in_stock_only_rejects_inactive_and_invalid_price() -> None:
    db, _ = _make_mock_db()
    db.get_product.side_effect = lambda shop_id, product_id: {
        "shop_id": "shop_1",
        "product_id": "p_inactive",
        "name": "Inactive Hub",
        "price": Decimal("500"),
        "stock_qty": 5,
        "is_active": False,
    } if product_id == "p_inactive" else {
        "shop_id": "shop_1",
        "product_id": "p_bad_price",
        "name": "Unpriced Hub",
        "price": None,
        "stock_qty": 5,
        "is_active": True,
    }
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.1, 0.2]
    vs = MagicMock()
    vs.search.return_value = [
        {"product_id": "p_inactive", "score": 0.99},
        {"product_id": "p_bad_price", "score": 0.93},
    ]

    results = search_products(
        "shop_1",
        "hub",
        in_stock_only=True,
        db=db,
        vector_store=vs,
        bedrock=bedrock,
    )

    assert results == []


def test_check_stock_available_and_unavailable() -> None:
    db, _ = _make_mock_db()
    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "Charger",
        "price": Decimal("600"),
        "stock_qty": 3,
        "unit": "piece",
        "is_active": True,
    }
    res_ok = check_stock("shop_1", "p1", db=db)
    assert res_ok["ok"] is True
    assert res_ok["found"] is True
    assert res_ok["in_stock"] is True
    assert res_ok["stock_qty"] == 3
    assert res_ok["price"] == "600"

    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p2",
        "name": "Cable",
        "price": Decimal("250"),
        "stock_qty": 0,
        "is_active": True,
    }
    res_oos = check_stock("shop_1", "p2", db=db)
    assert res_oos["ok"] is True
    assert res_oos["found"] is True
    assert res_oos["in_stock"] is False
    assert res_oos["stock_qty"] == 0

    db.get_product.return_value = None
    res_missing = check_stock("shop_1", "unknown", db=db)
    assert res_missing["ok"] is True
    assert res_missing["found"] is False
    assert res_missing["in_stock"] is False


def test_add_to_empty_cart_and_increment_existing_item() -> None:
    db, _ = _make_mock_db()
    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "USB-C Hub",
        "price": Decimal("950.50"),
        "stock_qty": 5,
        "is_active": True,
    }

    first = add_to_cart("shop_1", 1001, "p1", 2, db=db)
    assert first["ok"] is True
    assert first["cart"]["total_items"] == 2
    assert first["cart"]["subtotal_etb"] == "1901.00"

    second = add_to_cart("shop_1", 1001, "p1", 1, db=db)
    assert second["ok"] is True
    assert second["cart"]["total_items"] == 3
    assert second["cart"]["subtotal_etb"] == "2851.50"
    assert len(second["cart"]["items"]) == 1


def test_remove_from_cart_and_view_empty_cart() -> None:
    db, _ = _make_mock_db()
    empty = view_cart("shop_1", 1001, db=db)
    assert empty["ok"] is True
    assert empty["cart"]["items"] == []
    assert empty["cart"]["total_items"] == 0
    assert empty["cart"]["subtotal_etb"] == "0"

    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "Mouse",
        "price": Decimal("400"),
        "stock_qty": 10,
        "is_active": True,
    }
    add_to_cart("shop_1", 1001, "p1", 2, db=db)
    removed = remove_from_cart("shop_1", 1001, "p1", db=db)
    assert removed["ok"] is True
    assert removed["removed"] is True
    assert removed["cart"]["total_items"] == 0


def test_invalid_product_ids_and_quantities() -> None:
    db, _ = _make_mock_db()
    db.get_product.return_value = {
        "shop_id": "shop_1",
        "product_id": "p1",
        "name": "Mouse",
        "price": Decimal("400"),
        "stock_qty": 2,
        "is_active": True,
    }

    assert add_to_cart("shop_1", 1001, "p1", 0, db=db)["ok"] is False
    assert add_to_cart("shop_1", 1001, "p1", -3, db=db)["ok"] is False
    assert add_to_cart("shop_1", 1001, "p1", True, db=db)["ok"] is False
    assert add_to_cart("shop_1", 1001, "p1", 5, db=db)["ok"] is False
    assert add_to_cart("shop_1", 1001, "", 1, db=db)["ok"] is False

    db.get_product.return_value = None
    assert add_to_cart("shop_1", 1001, "missing_id", 1, db=db)["ok"] is False


def test_adapter_failures_are_handled_gracefully() -> None:
    db = MagicMock()
    db.get_shop.side_effect = RuntimeError("DynamoDB timeout")
    db.get_product.side_effect = RuntimeError("DynamoDB timeout")
    db.get_conversation_state.side_effect = RuntimeError("DynamoDB timeout")
    bedrock = MagicMock()
    bedrock.embed_text.side_effect = RuntimeError("Bedrock unavailable")
    vs = MagicMock()

    assert search_products("shop_1", "charger", db=db, vector_store=vs, bedrock=bedrock) == []
    assert check_stock("shop_1", "p1", db=db)["ok"] is False
    assert add_to_cart("shop_1", 1001, "p1", 1, db=db)["ok"] is False
    assert remove_from_cart("shop_1", 1001, "p1", db=db)["ok"] is False
    assert view_cart("shop_1", 1001, db=db)["ok"] is False
    assert get_shop_policies("shop_1", db=db)["ok"] is False


def test_get_shop_policies_returns_shop_fields_and_chunks() -> None:
    db, _ = _make_mock_db()
    bedrock = MagicMock()
    bedrock.embed_text.return_value = [0.5, 0.5]
    vs = MagicMock()
    vs.search.return_value = [
        {"section": "delivery", "text": "Same-day delivery before 3 PM.", "score": 0.91},
        {"product_id": "p1", "text": "Should be excluded from policy chunks", "score": 0.89},
    ]

    res = get_shop_policies("shop_1", "delivery", db=db, vector_store=vs, bedrock=bedrock)
    assert res["ok"] is True
    assert res["found"] is True
    assert res["delivery_rules"] == "150 ETB inside Bole"
    assert len(res["matched_policy_chunks"]) == 1
    assert res["matched_policy_chunks"][0]["section"] == "delivery"
