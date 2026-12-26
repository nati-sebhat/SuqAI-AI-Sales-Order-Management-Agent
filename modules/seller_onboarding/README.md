# Seller onboarding and catalog import (Alemaw)

## Run
    python -m unittest discover -s . -t .
    BOT_TOKEN=<your test bot> python -m modules.seller_onboarding.run_local

## Plug into the app 
    onboarding = SellerOnboarding(telegram, db, vectors, enable_json_import=False)
    handled = await onboarding.handle_message(update["message"])
    handled = await onboarding.handle_callback(update["callback_query"])

- Call it before the seller agent. If it returns False, continue routing.
- Do not call handle_message while the seller is in /testbuyer mode.
- `ports.py` lists the database and Telegram methods needed. `create_pending`,
  `append_pending_item`, `update_pending` and `pop_pending` must be DynamoDB
  conditional or atomic operations.
- Shops need lookup by owner_telegram_id and by channel_id.

## Ask 
`save_chunks` must add or replace chunks by id. If it overwrites the whole
index, delivery rules are lost when products are saved.

## Known limits
- Forwarding many posts at once may show more than one preview card on Lambda.
- The draft expires 30 minutes after the first post (SRS PendingActions).
- "Edit" uses text commands: `2 price 950`, `2 stock 5`, `2 name X`, `remove 2`.
- The default parser is rule-based. Pass `extract=` to use another one.
- JSON import is off by default until the team decides (SRS lists it as future).

## Git
    git checkout develop && git pull origin develop
    git checkout -b feat/seller-onboarding
