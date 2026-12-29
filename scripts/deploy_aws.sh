#!/usr/bin/env bash
# Deploy SuqAI to AWS Lambda. Run in AWS CloudShell. Safe to run again to update.
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_PAGER="" APP=suqai
export AWS_REGION="${AWS_REGION:-$(aws configure get region)}"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export S3_BUCKET_NAME="suqai-$ACCOUNT-$AWS_REGION" DYNAMODB_TABLE_PREFIX=""
echo "Deploying to $AWS_REGION"

read -rsp "Telegram bot token (hidden): " TOKEN; echo
read -rsp "Gemini API key (hidden): " GEMINI; echo
curl -fsS "https://api.telegram.org/bot$TOKEN/getMe" >/dev/null || { echo "That bot token is not valid."; exit 1; }
export TOKEN GEMINI SECRET=$(python3 -c 'import secrets;print(secrets.token_hex(24))')

echo "1/5 Building the package"
PKG=/tmp/suqai_pkg; rm -rf $PKG /tmp/suqai.zip; mkdir -p $PKG
grep -viE '^(boto3|uvicorn)' requirements.txt > /tmp/runtime.txt
python3 -m pip install -q -r /tmp/runtime.txt -t $PKG --platform manylinux2014_x86_64 \
  --python-version 3.13 --implementation cp --only-binary=:all:
cp -r app adapters modules $PKG/
find $PKG -name __pycache__ -type d -prune -exec rm -rf {} +
(cd $PKG && zip -qr /tmp/suqai.zip .)

echo "2/5 Creating tables and bucket"
python3 scripts/create_tables.py

echo "3/5 Permissions"
if ! aws iam get-role --role-name $APP-lambda >/dev/null 2>&1; then
  aws iam create-role --role-name $APP-lambda --assume-role-policy-document \
    '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
  sleep 15
fi
aws iam attach-role-policy --role-name $APP-lambda \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
python3 - > /tmp/policy.json <<PY
import json
names = "Shops Products ConversationState PendingActions Orders Payments ProcessedUpdates".split()
tables = [f"arn:aws:dynamodb:$AWS_REGION:$ACCOUNT:table/{n}" for n in names]
print(json.dumps({"Version": "2012-10-17", "Statement": [
    {"Effect": "Allow", "Action": "dynamodb:*", "Resource": tables + [t + "/index/*" for t in tables]},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
     "Resource": ["arn:aws:s3:::$S3_BUCKET_NAME", "arn:aws:s3:::$S3_BUCKET_NAME/*"]}]}))
PY
aws iam put-role-policy --role-name $APP-lambda --policy-name $APP-data --policy-document file:///tmp/policy.json
ROLE=arn:aws:iam::$ACCOUNT:role/$APP-lambda

echo "4/5 Lambda function"
if aws lambda get-function --function-name $APP >/dev/null 2>&1; then
  aws lambda update-function-code --function-name $APP --zip-file fileb:///tmp/suqai.zip >/dev/null
  aws lambda wait function-updated --function-name $APP
else
  aws lambda create-function --function-name $APP --runtime python3.13 --architectures x86_64 \
    --handler app.main.handler --role $ROLE --timeout 120 --memory-size 512 --zip-file fileb:///tmp/suqai.zip >/dev/null
  aws lambda wait function-active --function-name $APP
fi
aws lambda get-function-url-config --function-name $APP >/dev/null 2>&1 ||
  aws lambda create-function-url-config --function-name $APP --auth-type NONE >/dev/null
# A public function URL needs both permissions. "|| true": they already exist on a second run.
aws lambda add-permission --function-name $APP --statement-id url --action lambda:InvokeFunctionUrl \
  --principal '*' --function-url-auth-type NONE >/dev/null 2>&1 || true
aws lambda add-permission --function-name $APP --statement-id url-invoke --action lambda:InvokeFunction \
  --principal '*' --invoked-via-function-url >/dev/null 2>&1 || true
export URL=$(aws lambda get-function-url-config --function-name $APP --query FunctionUrl --output text)
python3 - > /tmp/env.json <<'PY'
import json, os
e = os.environ
print(json.dumps({"Variables": {
    "APP_ENV": "aws", "LLM_PROVIDER": "gemini", "TELEGRAM_BOT_TOKEN": e["TOKEN"],
    "TELEGRAM_WEBHOOK_SECRET": e["SECRET"], "GEMINI_API_KEY": e["GEMINI"], "GEMINI_EMBED_DIMENSIONS": "768",
    "S3_BUCKET_NAME": e["S3_BUCKET_NAME"], "WEB_URL": e["URL"].rstrip("/")}}))
PY
aws lambda update-function-configuration --function-name $APP --environment file:///tmp/env.json >/dev/null
rm /tmp/env.json
aws lambda wait function-updated --function-name $APP

echo "5/5 Connecting Telegram"
curl -fsS "${URL}health"; echo
curl -fsS "https://api.telegram.org/bot$TOKEN/setWebhook" -d "url=${URL}webhook" \
  -d "secret_token=$SECRET" -d "max_connections=5"; echo
echo "Done. Send /start to your bot."
