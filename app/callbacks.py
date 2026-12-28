"""Zero-token inline button callback prefix dispatcher.


Registered prefixes:
  - onb:  modules/seller_onboarding/setup_flow.py (Alemaw Wassie)
  - ing:  modules/seller_onboarding/batch_importer.py (Alemaw Wassie)
  - cust: modules/customer_agent/handoff.py (Kalkidan Asmamaw)
  - stk:  modules/seller_ops/stock_menu.py (Mikiyas Aschalew)
  - ord:  modules/orders/fulfillment.py & checkout.py (Makbel Nega / Mikiyas Aschalew)
  - pay:  modules/payments/verifier.py (Mikiyas Aschalew)

Handler contract:
  Each owning handler accepts `callback_query: dict[str, Any]` and may optionally
  declare keyword arguments `telegram`, `db`, and/or `settings` (or `**kwargs`).
  Implemented handlers are responsible for calling `telegram.answer_callback_query(...)`.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from app.telegram_client import TelegramAPIError, TelegramClient

if TYPE_CHECKING:
    from adapters.dynamodb import DynamoDBAdapter
    from app.config import Settings

logger = logging.getLogger(__name__)

CallbackHandler = Callable[..., Awaitable[Any]]

CALLBACK_ROUTES: dict[str, tuple[str, str]] = {
    "sls:": ("app.router", "handle_seller_shop_callback"),
    "onb:": ("modules.seller_onboarding.setup_flow", "handle_onboarding_callback"),
    "ing:": ("modules.seller_onboarding.batch_importer", "handle_import_callback"),
    "cust:": ("modules.customer_agent.handoff", "handle_customer_callback"),
    "stk:": ("modules.seller_ops.stock_menu", "handle_stock_callback"),
    "ord:confirm:": ("modules.orders.checkout", "handle_checkout_callback"),
    "ord:cocancel:": ("modules.orders.checkout", "handle_checkout_callback"),
    "ord:": ("modules.orders.fulfillment", "handle_order_callback"),
    "pay:": ("modules.payments.verifier", "handle_payment_callback"),
    "rev:": ("modules.customer_agent.commands", "handle_review_callback"),
    "ops:": ("modules.seller_ops.agent", "handle_seller_ops_callback"),
}

CALLBACK_PREFIXES: tuple[str, ...] = tuple(CALLBACK_ROUTES.keys())


def _resolve_handler(prefix: str) -> CallbackHandler:
    module_name, func_name = CALLBACK_ROUTES[prefix]
    module = importlib.import_module(module_name)
    handler = getattr(module, func_name)
    if not callable(handler):
        raise TypeError(f"Callback handler {module_name}.{func_name} is not callable.")
    return handler


def _select_handler_kwargs(
    handler: CallbackHandler,
    *,
    telegram: TelegramClient,
    db: DynamoDBAdapter | None,
    settings: Settings | None,
    bedrock: Any | None = None,
    vector_store: Any | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> dict[str, Any]:
    sig = inspect.signature(handler)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kw_param_names = {
        name
        for name, p in params.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }

    candidates: dict[str, Any] = {
        "telegram": telegram,
        "db": db,
        "settings": settings,
        "bedrock": bedrock,
        "vector_store": vector_store,
        "embed_fn": embed_fn,
    }
    selected: dict[str, Any] = {}
    for key, value in candidates.items():
        if value is None:
            continue
        if has_var_kw or key in kw_param_names:
            selected[key] = value
    return selected


async def _safe_answer_callback(
    telegram: TelegramClient,
    callback_id: str,
    *,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    if not callback_id:
        return
    try:
        await telegram.answer_callback_query(
            callback_id,
            text=text,
            show_alert=show_alert,
        )
    except TelegramAPIError as exc:
        logger.debug("Could not answer callback_id=%s: %s", callback_id, exc)


async def dispatch_callback(
    callback_query: dict[str, Any],
    telegram: TelegramClient,
    *,
    db: DynamoDBAdapter | None = None,
    settings: Settings | None = None,
    bedrock: Any | None = None,
    vector_store: Any | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
    handlers: Mapping[str, CallbackHandler] | None = None,
) -> dict[str, Any]:
    """Route an incoming callback_query by its registered module prefix."""
    callback_id = str(callback_query.get("id") or "")
    raw_data = callback_query.get("data")
    data = raw_data if isinstance(raw_data, str) else ""

    prefix = next((p for p in CALLBACK_PREFIXES if data.startswith(p)), None)
    if prefix is None:
        logger.warning("Received unknown callback prefix: %s", data[:32])
        await _safe_answer_callback(
            telegram,
            callback_id,
            text="Unsupported action.",
            show_alert=False,
        )
        return {"status": "unknown", "prefix": None}

    logger.info("Callback prefix '%s' matched (payload=%s)", prefix, data[:48])

    try:
        if handlers is not None and prefix in handlers:
            handler = handlers[prefix]
        else:
            handler = _resolve_handler(prefix)

        kwargs = _select_handler_kwargs(
            handler,
            telegram=telegram,
            db=db,
            settings=settings,
            bedrock=bedrock,
            vector_store=vector_store,
            embed_fn=embed_fn,
        )
        await handler(callback_query, **kwargs)
    except NotImplementedError:
        logger.info("Handler for callback prefix '%s' is not implemented yet.", prefix)
        await _safe_answer_callback(
            telegram,
            callback_id,
            text="This action is not available yet.",
            show_alert=False,
        )
        return {"status": "unimplemented", "prefix": prefix}
    except Exception:
        logger.exception("Unhandled error in callback handler for prefix '%s'", prefix)
        await _safe_answer_callback(
            telegram,
            callback_id,
            text="Something went wrong. Please try again.",
            show_alert=False,
        )
        return {"status": "error", "prefix": prefix}

    return {"status": "handled", "prefix": prefix}