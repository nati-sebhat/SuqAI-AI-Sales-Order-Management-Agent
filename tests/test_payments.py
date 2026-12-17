"""Automated tests for receipt OCR retries, duplicate blocking, auto-verify, and seller fallback.


"""

from __future__ import annotations


def test_duplicate_transaction_ref_rejected() -> None:
    """TODO: Verify duplicate provider#transaction_ref is rejected globally."""
    raise NotImplementedError("TODO: implement test_duplicate_transaction_ref_rejected")


def test_auto_verify_disabled_routes_to_seller_fallback() -> None:
    """TODO: Verify ENABLE_AUTO_VERIFY=false routes directly to seller approval buttons."""
    raise NotImplementedError("TODO: implement test_auto_verify_disabled_routes_to_seller_fallback")
