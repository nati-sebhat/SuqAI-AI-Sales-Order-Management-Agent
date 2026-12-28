"""Amazon Bedrock adapter for chat/tool-calling, receipt OCR, and embeddings.


Models:
  - Chat / Tool Calling / Receipt OCR: amazon.nova-lite-v1:0
  - Normalized Text Embeddings (512-dim): amazon.titan-embed-text-v2:0
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

import boto3

from app.models import ReceiptExtraction

_VALID_IMAGE_FORMATS = {"jpeg", "png", "gif", "webp"}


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
        if not text or not text.strip():
            raise ValueError("text must be non-empty for embeddings.")
        dim = self.embed_dimensions if dimensions is None else dimensions
        if dim <= 0:
            raise ValueError("dimensions must be positive.")

        body = json.dumps(
            {
                "inputText": text,
                "dimensions": dim,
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
        embedding = payload.get("embedding") if isinstance(payload, dict) else None
        if not isinstance(embedding, list) or not embedding:
            raise ValueError("Bedrock embedding response missing non-empty 'embedding' list.")
        return [float(x) for x in embedding]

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
        if not image_bytes:
            raise ValueError("image_bytes must be non-empty.")

        fmt = image_format.strip().lower().lstrip(".")
        if fmt == "jpg":
            fmt = "jpeg"
        if fmt not in _VALID_IMAGE_FORMATS:
            raise ValueError(
                f"Unsupported image_format {image_format!r}; expected one of {sorted(_VALID_IMAGE_FORMATS)}."
            )

        ocr_prompt = prompt or (
            "Extract Ethiopian bank or mobile-money payment receipt fields. "
            "Return ONLY a valid JSON object (no markdown fences or extra text) with keys: "
            "provider, transaction_ref, amount, receiver_account, receiver_name, timestamp, "
            "is_readable (boolean), raw_notes. Set is_readable=false if blurry or cropped."
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"image": {"format": fmt, "source": {"bytes": image_bytes}}},
                    {"text": ocr_prompt},
                ],
            }
        ]
        response = self.converse(messages=messages, max_tokens=512, temperature=0.0)
        content_blocks = response.get("output", {}).get("message", {}).get("content", [])
        raw_text = "".join(block.get("text", "") for block in content_blocks if "text" in block)

        return self._parse_receipt_json(raw_text)

    @staticmethod
    def _clean_opt_str(value: Any) -> str | None:
        if value is None or isinstance(value, (bool, dict, list)):
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _parse_amount(value: Any) -> Decimal | None:
        if value is None or isinstance(value, (bool, dict, list)):
            return None
        cleaned = str(value).replace(",", "").strip()
        cleaned = re.sub(r"(?i)^(?:etb|birr|br\.?)\s*", "", cleaned)
        cleaned = re.sub(r"(?i)\s*(?:etb|birr|br\.?)$", "", cleaned).strip()
        if not cleaned:
            return None
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation:
            return None
        if not parsed.is_finite():
            return None
        return parsed

    @classmethod
    def _parse_receipt_json(cls, raw_text: str) -> ReceiptExtraction:
        """Best-effort JSON parsing for Nova Lite receipt OCR output."""
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if len(lines) >= 2 and lines[-1].strip() == "```":
                cleaned = "\n".join(lines[1:-1]).strip()
            else:
                cleaned = cleaned.strip("`").strip()
                if cleaned.lower().startswith("json"):
                    cleaned = cleaned[4:].strip()

        data: Any = None
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            decoder = json.JSONDecoder()
            brace_idx = cleaned.find("{")
            while brace_idx != -1:
                try:
                    data, _ = decoder.raw_decode(cleaned, brace_idx)
                    break
                except json.JSONDecodeError:
                    brace_idx = cleaned.find("{", brace_idx + 1)

        if not isinstance(data, dict):
            return ReceiptExtraction(is_readable=False, raw_notes=raw_text[:500] or None)

        raw_readable = data.get("is_readable", False)
        if isinstance(raw_readable, bool):
            is_readable = raw_readable
        elif isinstance(raw_readable, str):
            is_readable = raw_readable.strip().lower() == "true"
        else:
            is_readable = False

        return ReceiptExtraction(
            provider=cls._clean_opt_str(data.get("provider")),
            transaction_ref=cls._clean_opt_str(data.get("transaction_ref")),
            amount=cls._parse_amount(data.get("amount")),
            receiver_account=cls._clean_opt_str(data.get("receiver_account")),
            receiver_name=cls._clean_opt_str(data.get("receiver_name")),
            timestamp=cls._clean_opt_str(data.get("timestamp")),
            is_readable=is_readable,
            raw_notes=cls._clean_opt_str(data.get("raw_notes")),
        )