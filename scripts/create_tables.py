"""AWS resource provisioning script for SuqAI DynamoDB tables and S3 bucket.

Provisions all 7 on-demand DynamoDB tables (plus GSI & TTL attributes):
1. Shops             - PK: shop_id (S), SK: sk (S, "METADATA"), GSI on owner_telegram_id (N)
2. Products          - PK: shop_id (S), SK: product_id (S)
3. ConversationState - PK: shop_id (S), SK: buyer_telegram_id (S), TTL: ttl (7 days)
4. PendingActions    - PK: action_id (S), SK: sk (S, "METADATA"), TTL: ttl (30 mins)
5. Orders            - PK: shop_id (S), SK: order_id (S)
6. Payments          - PK: provider_ref_key (S), SK: sk (S, "METADATA")
7. ProcessedUpdates  - PK: update_id (S), SK: sk (S, "METADATA"), TTL: ttl (24 hours)

Also creates the S3 vector bucket if S3_BUCKET is configured in .env.
"""

from __future__ import annotations

import os
import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

load_dotenv()

TABLE_SPECS = [
    {
        "name": "Shops",
        "key_schema": [
            {"AttributeName": "shop_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "shop_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "owner_telegram_id", "AttributeType": "N"},
        ],
        "gsis": [
            {
                "IndexName": "owner_telegram_id-index",
                "KeySchema": [{"AttributeName": "owner_telegram_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        "ttl_attribute": None,
    },
    {
        "name": "Products",
        "key_schema": [
            {"AttributeName": "shop_id", "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "shop_id", "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        "ttl_attribute": None,
    },
    {
        "name": "ConversationState",
        "key_schema": [
            {"AttributeName": "shop_id", "KeyType": "HASH"},
            {"AttributeName": "buyer_telegram_id", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "shop_id", "AttributeType": "S"},
            {"AttributeName": "buyer_telegram_id", "AttributeType": "S"},
        ],
        "ttl_attribute": "ttl",
    },
    {
        "name": "PendingActions",
        "key_schema": [
            {"AttributeName": "action_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "action_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        "ttl_attribute": "ttl",
    },
    {
        "name": "Orders",
        "key_schema": [
            {"AttributeName": "shop_id", "KeyType": "HASH"},
            {"AttributeName": "order_id", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "shop_id", "AttributeType": "S"},
            {"AttributeName": "order_id", "AttributeType": "S"},
        ],
        "ttl_attribute": None,
    },
    {
        "name": "Payments",
        "key_schema": [
            {"AttributeName": "provider_ref_key", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "provider_ref_key", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        "ttl_attribute": None,
    },
    {
        "name": "ProcessedUpdates",
        "key_schema": [
            {"AttributeName": "update_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "attributes": [
            {"AttributeName": "update_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        "ttl_attribute": "ttl",
    },
]


def create_dynamodb_tables(region_name: str | None = None, table_prefix: str = "") -> None:
    """Create the 7 SuqAI DynamoDB tables and enable TTL attributes."""
    region = region_name or os.getenv("AWS_REGION", "eu-north-1")
    client = boto3.client("dynamodb", region_name=region)
    print(f"Provisioning DynamoDB tables in {region}...")

    for spec in TABLE_SPECS:
        table_name = f"{table_prefix}{spec['name']}"
        params = {
            "TableName": table_name,
            "KeySchema": spec["key_schema"],
            "AttributeDefinitions": spec["attributes"],
            "BillingMode": "PAY_PER_REQUEST",
        }
        if "gsis" in spec:
            params["GlobalSecondaryIndexes"] = spec["gsis"]

        try:
            client.create_table(**params)
            print(f"[CREATED] {table_name} (waiting until ACTIVE...)")
            client.get_waiter("table_exists").wait(TableName=table_name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceInUseException":
                print(f"[EXISTS]  {table_name}")
            else:
                raise

        ttl_attr = spec["ttl_attribute"]
        if ttl_attr:
            try:
                client.update_time_to_live(
                    TableName=table_name,
                    TimeToLiveSpecification={
                        "Enabled": True,
                        "AttributeName": ttl_attr,
                    },
                )
                print(f"  -> TTL enabled on '{ttl_attr}'")
            except ClientError as exc:
                msg = exc.response["Error"].get("Message", "")
                if "already enabled" in msg.lower():
                    print(f"  -> TTL already enabled on '{ttl_attr}'")
                else:
                    raise


def create_s3_bucket(bucket_name: str | None = None, region_name: str | None = None) -> None:
    """Create the private S3 vector bucket if it does not already exist."""
    region = region_name or os.getenv("AWS_REGION", "eu-north-1")
    bucket = bucket_name or os.getenv("S3_BUCKET_NAME", "").strip()

    if not bucket or "your-" in bucket or "example" in bucket:
        print("[SKIPPED] S3 bucket: set a real unique S3_BUCKET name in .env first.")
        return

    s3 = boto3.client("s3", region_name=region)
    params: dict = {"Bucket": bucket}
    if region != "us-east-1":
        params["CreateBucketConfiguration"] = {"LocationConstraint": region}

    try:
        s3.create_bucket(**params)
        print(f"[CREATED] S3 bucket '{bucket}' in {region}")
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code == "BucketAlreadyOwnedByYou":
            print(f"[EXISTS]  S3 bucket '{bucket}'")
        elif code == "BucketAlreadyExists":
            raise RuntimeError(
                f"S3 bucket name '{bucket}' is already taken globally by another AWS account. "
                "Pick a more unique name in .env."
            ) from exc
        else:
            raise


if __name__ == "__main__":
    create_dynamodb_tables()
    create_s3_bucket()
    print("Provisioning complete.")