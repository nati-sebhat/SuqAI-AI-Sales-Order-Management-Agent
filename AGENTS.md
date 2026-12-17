# SuqAI Workspace Rules (`AGENTS.md`)

All contributors and coding agents working in this repository must follow these strict rules.

## 1. Fixed Tech Stack & Runtime Target

- **Target Runtime**: AWS Lambda Python 3.13 (512 MB RAM, 30s timeout, unzipped bundle strictly under 250 MB).
- **Runtime Dependencies (`requirements.txt`)**: `fastapi`, `mangum`, `pydantic`, `httpx`, `numpy`, `python-dotenv`.
- **Dev/Test Dependencies (`requirements-dev.txt`)**: `boto3` (preinstalled in AWS Lambda Python 3.13 runtime), `uvicorn`, `pytest`.
- **Lambda Adapter**: Mangum must always be initialized with `lifespan="off"`.
- **Bedrock Models**:
  - Chat, tool calling, and multimodal receipt OCR: `amazon.nova-lite-v1:0`
  - Embeddings (512-dim normalized): `amazon.titan-embed-text-v2:0`
- **Vector Search**: Amazon S3 JSON storage + NumPy cosine similarity, cached in `/tmp` on AWS Lambda (`APP_ENV=aws`) and `./local_data/vectors` locally (`APP_ENV=local`).
- **Optional Payment Verification**: `ENABLE_AUTO_VERIFY=false`, `VERIFY_API_URL=https://cheki.et/api/verify`, `VERIFY_API_KEY=` (empty for Cheki.et; supports switching to Verify.et with `x-api-key`).

## 2. Banned Libraries & Architecture Constraints

- **No Docker / Containers**: Do NOT add `Dockerfile`, `docker-compose.yml`, or container tooling.
- **No Heavy Vector Engines**: Do NOT add `faiss-cpu` or `chromadb`.
- **No Banned Frameworks or Databases**: Do NOT add `LangChain`, `SQLAlchemy`, `PostgreSQL`, `SQLite`, `Node.js`, `TypeScript`, `python-telegram-bot`, or `aiogram`.
- **No Hardcoded Secrets or Bot Usernames**: Never hardcode Telegram bot tokens or bot usernames. Read `TELEGRAM_BOT_TOKEN` from environment variables and fetch the bot username dynamically via Telegram `getMe`.

## 3. Financial Integrity & Multi-Tenant Isolation

- **Money Math**: Always use `Decimal` from the Python standard library `decimal` for prices, delivery fees, line-item subtotals, order totals, and extracted receipt amounts. Never use `float` for money.
- **Strict Shop Isolation**: Every DynamoDB query, cart state, vector index, and callback action must be partitioned and verified by `shop_id`.
- **Idempotency & Concurrency**: Every incoming Telegram `update_id` is checked against `ProcessedUpdates`; stock reservation and `provider#transaction_ref` payment uniqueness must use atomic DynamoDB conditional writes (`ConditionExpression`).

## 4. Folder Ownership & Callback Prefixes

Work inside your assigned files and callback prefixes to keep parallel PRs into `develop` conflict-free:

- **Natnael Sebhat**: `app/`, `adapters/dynamodb.py`, `adapters/bedrock.py`, `modules/channel_sync/`, `scripts/build_lambda_zip.sh`
- **Mikiyas Aschalew**: `modules/payments/`, `modules/orders/checkout.py`, `modules/seller_ops/` (prefixes: `pay:`, `stk:`)
- **Amanuel Abrahaley**: `adapters/s3_vectors.py`, `scripts/create_tables.py`
- **Makbel Nega**: `modules/orders/fulfillment.py`, `tests/` (prefix: `ord:`)
- **Kalkidan Asmamaw**: `modules/customer_agent/` (prefix: `cust:`)
- **Alemaw Wassie**: `modules/seller_onboarding/` (prefixes: `onb:`, `ing:`)

### Callback Prefix Registry

- `onb:` — Seller onboarding wizard (`modules/seller_onboarding/setup_flow.py`)
- `ing:` — Batch catalog import confirmation (`modules/seller_onboarding/batch_importer.py`)
- `cust:` — Customer chat & human handoff resume (`modules/customer_agent/handoff.py`)
- `stk:` — Zero-token `/stock` quick-editor buttons (`modules/seller_ops/stock_menu.py`)
- `ord:` — Order confirmation & fulfillment status buttons (`modules/orders/fulfillment.py` / `checkout.py`)
- `pay:` — Seller payment approval / rejection buttons (`modules/payments/verifier.py`)
