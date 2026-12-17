# SuqAI — Serverless Telegram AI Shop Assistant

SuqAI is a multi-tenant, serverless Telegram AI sales and order management assistant built in pure Python for AWS Lambda (Python 3.13).

## Architecture Overview

- **Runtime & API**: Pure Python 3.13, FastAPI, Mangum (`lifespan="off"`), and asynchronous `httpx` targeting AWS Lambda Function URL (512 MB RAM, 30s timeout, unzipped deployment bundle < 250 MB).
- **AI & Embeddings**: Amazon Bedrock using `amazon.nova-lite-v1:0` (bilingual English/Amharic chat, tool calling, and multimodal receipt OCR) and `amazon.titan-embed-text-v2:0` (512-dim normalized embeddings).
- **Database**: Amazon DynamoDB (on-demand) across 7 tables (`Shops`, `Products`, `ConversationState`, `PendingActions`, `Orders`, `Payments`, `ProcessedUpdates`) with TTL attributes and atomic `ConditionExpression` writes for stock reservation and payment deduplication.
- **Vector Search**: Amazon S3 JSON chunk/embedding storage + NumPy cosine similarity, cached in `/tmp` on AWS Lambda and `./local_data/vectors` locally.
- **Financial & Bot Rules**: All monetary calculations use stdlib `Decimal` (never `float`). Bot tokens come from environment variables and the bot username is resolved dynamically via Telegram `getMe`.
- **Optional Payment Auto-Verification**: Controlled by `ENABLE_AUTO_VERIFY=false` with `VERIFY_API_URL=https://cheki.et/api/verify` and `VERIFY_API_KEY=` (supports switching to Verify.et with `x-api-key`), falling back to manual seller approval.

## Local Setup

1. Create and activate a Python 3.13 virtual environment:
   ```bash
   python -m venv .venv
   # Windows PowerShell: .venv\Scripts\Activate.ps1
   # macOS/Linux: source .venv/bin/activate
   ```
2. Install runtime and development dependencies:
   ```bash
   pip install -r requirements.txt -r requirements-dev.txt
   ```
3. Copy `.env.example` to `.env` and fill in your personal test bot token and AWS settings:
   - **Personal `@BotFather` Dev Bot Note**: Each team member must create their own personal dev bot via `@BotFather` (e.g., `@SuqAIDev1Bot`–`@SuqAIDev6Bot`) and place its token in their local `.env`. This prevents Telegram `409 Conflict` errors when multiple developers run local long polling simultaneously against the shared AWS DynamoDB/S3/Bedrock backend.
4. Run the local long-polling loop (with `APP_ENV=local`):
   ```bash
   python -m app.main
   ```
   Or start the FastAPI server locally with Uvicorn:
   ```bash
   uvicorn app.main:app --reload
   ```


