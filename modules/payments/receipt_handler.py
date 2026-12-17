"""Receipt screenshot and transaction reference capture handler.


Callback prefix: pay:
"""

from __future__ import annotations

from typing import Any


async def handle_receipt_submission(message: dict[str, Any], shop_id: str, order_id: str) -> None:
    """Download highest-res receipt photo or read transaction code for an awaiting_payment order."""
    raise NotImplementedError(
        "TODO: implement handle_receipt_submission in modules/payments/receipt_handler.py"
    )
