"""Amazon Bedrock adapter for chat/tool-calling, receipt OCR, and embeddings.

 
Models:
  - Chat / Tool Calling / Receipt OCR: amazon.nova-lite-v1:0
  - Normalized Text Embeddings (512-dim): amazon.titan-embed-text-v2:0
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any

import boto3

from app.models import ReceiptExtraction


class BedrockAdapter:
    """Thin boto3 bedrock-runtime wrapper."""

    def __init__(
        self,
        region_name: str = "us-east-1",
        chat_model_id: str = "amazon.nova-lite-v1:0",
        embed_model_id: str = "amazon.titan-embed-text-v2:0",
        embed_dimensions: int = 512,
    ) -> None:
        self._region_name = region_name
        self.chat_model_id = chat_model_id
        self.embed_model_id = embed_model_id
        self.embed_dimensions = embed_dimensions
        self._client: Any = None

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = boto3.client("bedrock-runtime", region_name=self._region_name)
        return self._client

    def embed_text(
        self,
        text: str,
        dimensions: int | None = None,
        normalize: bool = True,
    ) -> list[float]:
        """Generate a normalized embedding vector using Titan Text Embeddings v2."""
        body = json.dumps(
            {
                "inputText": text,
                "dimensions": dimensions or self.embed_dimensions,
                "normalize": normalize,
            }
        )
        response = self.client.invoke_model(
            modelId=self.embed_model_id,
            body=body,
            contentType="application/json",
            accept="application/json",
        )
        payload = json.loads(response["body"].read())
        return list(payload["embedding"])

    def converse(
        self,
        messages: list[dict[str, Any]],
        system_prompts: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Call Amazon Bedrock Converse API with Amazon Nova Lite."""
        kwargs: dict[str, Any] = {
            "modelId": self.chat_model_id,
            "messages": messages,
            "inferenceConfig": {
                "maxTokens": max_tokens,
                "temperature": temperature,
            },
        }
        if system_prompts:
            kwargs["system"] = system_prompts
        if tool_config:
            kwargs["toolConfig"] = tool_config
        return self.client.converse(**kwargs)

    def extract_receipt(
        self,
        image_bytes: bytes,
        image_format: str = "jpeg",
        prompt: str | None = None,
    ) -> ReceiptExtraction:
        """Run multimodal receipt OCR with Amazon Nova Lite and parse ReceiptExtraction."""
        ocr_prompt = prompt or (
            "Extract Ethiopian bank or mobile-money payment receipt fields as JSON with keys: "
            "provider, transaction_ref, amount, receiver_account, receiver_name, timestamp, "
            "is_readable (boolean), raw_notes. Set is_readable=false if blurry or cropped."
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"image": {"format": image_format, "source": {"bytes": image_bytes}}},
                    {"text": ocr_prompt},
                ],
            }
        ]
        response = self.converse(messages=messages, max_tokens=512, temperature=0.0)
        content_blocks = response.get("output", {}).get("message", {}).get("content", [])
        raw_text = "".join(block.get("text", "") for block in content_blocks if "text" in block)

        return self._parse_receipt_json(raw_text)

    @staticmethod
    def _parse_receipt_json(raw_text: str) -> ReceiptExtraction:
        """Best-effort JSON parsing for Nova Lite receipt OCR output."""
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:].strip()

        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            return ReceiptExtraction(is_readable=False, raw_notes=raw_text[:500])

        amount_val = data.get("amount")
        parsed_amount: Decimal | None = None
        if amount_val not in (None, ""):
            try:
                parsed_amount = Decimal(str(amount_val).replace(",", "").strip())
            except InvalidOperation:
                parsed_amount = None

        return ReceiptExtraction(
            provider=data.get("provider"),
            transaction_ref=data.get("transaction_ref"),
            amount=parsed_amount,
            receiver_account=data.get("receiver_account"),
            receiver_name=data.get("receiver_name"),
            timestamp=data.get("timestamp"),
            is_readable=bool(data.get("is_readable", False)),
            raw_notes=data.get("raw_notes"),
        )
