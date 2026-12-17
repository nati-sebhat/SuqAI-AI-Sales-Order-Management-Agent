"""Zero-token inline button callback prefix dispatcher.


Registered prefixes:
  - onb:  modules/seller_onboarding/setup_flow.py (Alemaw Wassie)
  - ing:  modules/seller_onboarding/batch_importer.py (Alemaw Wassie)
  - cust: modules/customer_agent/handoff.py (Kalkidan Asmamaw)
  - stk:  modules/seller_ops/stock_menu.py (Mikiyas Aschalew)
  - ord:  modules/orders/fulfillment.py & checkout.py (Makbel Nega / Mikiyas Aschalew)
  - pay:  modules/payments/verifier.py (Mikiyas Aschalew)
"""

from __future__ import annotations

import logging
from typing import Any

from app.telegram_client import TelegramClient

logger = logging.getLogger(__name__)

CALLBACK_PREFIXES: tuple[str, ...] = ("onb:", "ing:", "cust:", "stk:", "ord:", "pay:")


async def dispatch_callback(
    callback_query: dict[str, Any],
    telegram: TelegramClient,
) -> None:
    """Route an incoming callback_query by its registered module prefix."""
    callback_id = str(callback_query.get("id", ""))
    data = str(callback_query.get("data", ""))

    prefix = next((p for p in CALLBACK_PREFIXES if data.startswith(p)), None)
    if prefix is None:
        logger.warning("Received unknown callback prefix: %s", data[:32])
        if callback_id:
            await telegram.answer_callback_query(
                callback_id,
                text="Unsupported action.",
                show_alert=False,
            )
        return

    # TODO(team): Wire each prefix to its owning module handler.
    # - "onb:"  -> modules.seller_onboarding.setup_flow.handle_onboarding_callback
    # - "ing:"  -> modules.seller_onboarding.batch_importer.handle_import_callback
    # - "cust:" -> modules.customer_agent.handoff.handle_customer_callback
    # - "stk:"  -> modules.seller_ops.stock_menu.handle_stock_callback
    # - "ord:"  -> modules.orders.fulfillment.handle_order_callback
    # - "pay:"  -> modules.payments.verifier.handle_payment_callback
    logger.info("Callback prefix '%s' matched (payload=%s)", prefix, data[:48])
    if callback_id:
        await telegram.answer_callback_query(callback_id)
