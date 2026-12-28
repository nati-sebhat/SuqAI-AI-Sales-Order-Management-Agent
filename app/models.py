"""Shared Pydantic schemas for SuqAI.


All monetary fields strictly use stdlib Decimal (never float).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _ensure_decimal(value: Any) -> Decimal:
    """Parse monetary inputs into Decimal without silent binary float drift."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ValueError("Boolean is not valid for monetary Decimal fields.")
    if isinstance(value, (int, str)):
        return Decimal(str(value).strip())
    if isinstance(value, float):
        # Convert via str to avoid raw IEEE-754 representation if deserialized from JSON,
        # while preferring string/Decimal inputs everywhere in Python code.
        return Decimal(str(value))
    raise TypeError(f"Expected Decimal, int, or str for money field, got {type(value).__name__}")


MoneyDecimal = Annotated[Decimal, BeforeValidator(_ensure_decimal)]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PaymentAccount(BaseModel):
    """Seller receiving payment account details."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(..., min_length=1, description="e.g., Telebirr, CBE, Awash, Abyssinia")
    account_number: str = Field(..., min_length=1, description="Full account or phone number")
    account_holder_name: str = Field(..., min_length=1)


class Shop(BaseModel):
    """Multi-tenant shop profile stored in the Shops DynamoDB table."""

    model_config = ConfigDict(extra="forbid")

    shop_id: str = Field(..., min_length=1)
    owner_telegram_id: int
    channel_id: int | None = None
    shop_name: str = Field(..., min_length=1)
    languages: list[Literal["en", "am"]] = Field(default_factory=lambda: ["en", "am"])
    currency: str = Field(default="ETB")
    contact_phone: str | None = None
    delivery_rules: str = ""
    return_policy: str = ""
    warranty_policy: str = ""
    payment_accounts: list[PaymentAccount] = Field(default_factory=list)
    status: Literal["setup", "live", "paused"] = "setup"
    daily_msg_count: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=_utc_now)


class Product(BaseModel):
    """Catalog item stored in the Products DynamoDB table (partitioned by shop_id)."""

    model_config = ConfigDict(extra="forbid")

    shop_id: str = Field(..., min_length=1)
    product_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = ""
    price: MoneyDecimal = Field(..., ge=Decimal("0"))
    stock_qty: int = Field(default=0, ge=0)
    unit: str = Field(default="piece")
    photo_file_id: str | None = None
    channel_msg_id: int | None = None
    is_active: bool = True
    updated_at: datetime = Field(default_factory=_utc_now)


class CartItem(BaseModel):
    """Line item inside a buyer's shopping cart or order."""

    model_config = ConfigDict(extra="forbid")

    product_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    qty: int = Field(..., ge=1)
    unit_price: MoneyDecimal = Field(..., ge=Decimal("0"))

    @property
    def line_subtotal(self) -> Decimal:
        """Return deterministic Decimal line-item subtotal."""
        return self.unit_price * Decimal(self.qty)


class PendingAction(BaseModel):
    """Staged confirmation payload stored in the PendingActions DynamoDB table."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(..., min_length=1)
    shop_id: str = Field(..., min_length=1)
    actor_telegram_id: int
    actor_role: Literal["buyer", "seller"]
    action_type: Literal["create_order", "update_stock", "add_products", "update_product"]
    payload: dict[str, Any] = Field(default_factory=dict)
    ttl: int = Field(..., ge=0, description="Unix epoch expiration timestamp for DynamoDB TTL")


class OrderStatus(str, Enum):
    """Explicit order lifecycle states."""

    AWAITING_PAYMENT = "awaiting_payment"
    PAYMENT_REVIEW = "payment_review"
    PAID = "paid"
    ACCEPTED = "accepted"
    OUT_FOR_DELIVERY = "out_for_delivery"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class Order(BaseModel):
    """Customer order stored in the Orders DynamoDB table."""

    model_config = ConfigDict(extra="forbid")

    shop_id: str = Field(..., min_length=1)
    order_id: str = Field(..., min_length=1)
    buyer_telegram_id: int
    buyer_name: str = Field(..., min_length=1)
    buyer_phone: str = Field(..., min_length=1)
    delivery_address: str = Field(..., min_length=1)
    items: list[CartItem] = Field(..., min_length=1)
    delivery_fee: MoneyDecimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_amount: MoneyDecimal = Field(..., ge=Decimal("0"))
    status: OrderStatus = OrderStatus.AWAITING_PAYMENT
    created_at: datetime = Field(default_factory=_utc_now)
    updated_at: datetime = Field(default_factory=_utc_now)


class ReceiptExtraction(BaseModel):
    """Structured OCR output extracted from a payment receipt image."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    transaction_ref: str | None = None
    amount: MoneyDecimal | None = None
    receiver_account: str | None = None
    receiver_name: str | None = None
    timestamp: str | None = None
    is_readable: bool = False
    raw_notes: str | None = None
