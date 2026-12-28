"""Google Gemini REST adapter (httpx) matching BedrockAdapter's interface.

Drop-in methods:
  - embed_text(...)       -> L2-normalized embedding vector
  - converse(...)         -> Bedrock Converse-shaped dict (with tool calling)
  - extract_receipt(...)  -> ReceiptExtraction via multimodal generateContent
"""

from __future__ import annotations

import base64
import logging
import uuid
from decimal import Decimal
from typing import Any

import httpx
import numpy as np

from adapters.bedrock import BedrockAdapter
from app.models import ReceiptExtraction

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_VALID_IMAGE_FORMATS = {"jpeg", "png", "gif", "webp"}


def _json_safe(value: Any) -> Any:
    """Recursively convert Decimal/bytes values so httpx can JSON-encode payloads."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            return str(value)
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(value).decode("ascii")
    return value


def _sanitize_schema(node: Any) -> Any:
    """Strip JSON Schema fields Gemini functionDeclarations may reject."""
    if isinstance(node, list):
        return [_sanitize_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if key in {"$schema", "additionalProperties"}:
            continue
        if key == "type" and isinstance(value, list):
            non_null = [t for t in value if t != "null"]
            cleaned["type"] = non_null[0] if non_null else "string"
            if "null" in value:
                cleaned["nullable"] = True
            continue
        cleaned[key] = _sanitize_schema(value)
    return cleaned


class GeminiAdapter:
    """Thin synchronous httpx wrapper over the Gemini REST API."""

    def __init__(
        self,
        api_key: str,
        chat_model_id: str = "gemini-3.5-flash-lite",
        embed_model_id: str = "gemini-embedding-2",
        embed_dimensions: int = 768,
        timeout: float = 30.0,
        base_url: str = _DEFAULT_BASE_URL,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("api_key must be set (configure GEMINI_API_KEY in .env).")
        self._api_key = cleaned_key
        self.chat_model_id = chat_model_id.strip().removeprefix("models/")
        self.embed_model_id = embed_model_id.strip().removeprefix("models/")
        self.embed_dimensions = embed_dimensions
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout)
        return self._client

    def _scrub(self, text: str) -> str:
        return text.replace(self._api_key, "***") if self._api_key else text

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        try:
            response = self.client.post(url, json=_json_safe(payload), headers=headers)
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Gemini network error: {type(exc).__name__}: {self._scrub(str(exc))}"
            ) from exc
        if response.status_code >= 400:
            body_preview = self._scrub(response.text)[:400]
            raise RuntimeError(
                f"Gemini API error (HTTP {response.status_code}): {body_preview}"
            )
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Gemini API returned a non-object JSON payload.")
        return data

    def embed_text(
        self,
        text: str,
        dimensions: int | None = None,
        normalize: bool = True,
    ) -> list[float]:
        """Generate an embedding vector via Gemini embedContent."""
        if not text or not text.strip():
            raise ValueError("text must be non-empty for embeddings.")
        dim = self.embed_dimensions if dimensions is None else dimensions
        if dim <= 0:
            raise ValueError("dimensions must be positive.")

        payload: dict[str, Any] = {
            "model": f"models/{self.embed_model_id}",
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": dim,
        }
        data = self._post(f"/models/{self.embed_model_id}:embedContent", payload)
        embedding_obj = data.get("embedding")
        values = embedding_obj.get("values") if isinstance(embedding_obj, dict) else None
        if not isinstance(values, list) or not values:
            raise ValueError("Gemini embedding response missing non-empty 'embedding.values'.")

        vec = np.asarray(values, dtype=np.float64)
        if normalize:
            norm = float(np.linalg.norm(vec))
            if norm > 0.0:
                vec = vec / norm
        return [float(x) for x in vec.tolist()]

    @staticmethod
    def _convert_tools(tool_config: dict[str, Any]) -> list[dict[str, Any]]:
        declarations: list[dict[str, Any]] = []
        for entry in tool_config.get("tools") or []:
            spec = entry.get("toolSpec") if isinstance(entry, dict) else None
            if not isinstance(spec, dict) or not spec.get("name"):
                continue
            decl: dict[str, Any] = {
                "name": str(spec["name"]),
                "description": str(spec.get("description") or ""),
            }
            raw_schema = (spec.get("inputSchema") or {}).get("json")
            if isinstance(raw_schema, dict):
                sanitized = _sanitize_schema(raw_schema)
                if sanitized.get("properties"):
                    decl["parameters"] = sanitized
            declarations.append(decl)
        return [{"functionDeclarations": declarations}] if declarations else []

    @staticmethod
    def _convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        tool_id_to_name: dict[str, str] = {}
        for msg in messages:
            for block in msg.get("content") or []:
                if isinstance(block, dict) and isinstance(block.get("toolUse"), dict):
                    tu = block["toolUse"]
                    tu_id = str(tu.get("toolUseId") or "")
                    tu_name = str(tu.get("name") or "")
                    if tu_id and tu_name:
                        tool_id_to_name[tu_id] = tu_name

        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = "model" if msg.get("role") == "assistant" else "user"
            parts: list[dict[str, Any]] = []
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if "text" in block and block["text"] is not None:
                    text_val = str(block["text"])
                    if text_val:
                        parts.append({"text": text_val})
                elif "image" in block and isinstance(block["image"], dict):
                    img = block["image"]
                    fmt = str(img.get("format") or "jpeg").strip().lower().lstrip(".")
                    if fmt == "jpg":
                        fmt = "jpeg"
                    raw_bytes = (img.get("source") or {}).get("bytes", b"")
                    b64 = (
                        base64.b64encode(raw_bytes).decode("ascii")
                        if isinstance(raw_bytes, (bytes, bytearray))
                        else str(raw_bytes)
                    )
                    parts.append({"inlineData": {"mimeType": f"image/{fmt}", "data": b64}})
                elif "toolUse" in block and isinstance(block["toolUse"], dict):
                    tu = block["toolUse"]
                    part: dict[str, Any] = {
                        "functionCall": {
                            "name": str(tu.get("name") or ""),
                            "args": _json_safe(tu.get("input") or {}),
                        }
                    }
                    sig = tu.get("thoughtSignature") or block.get("thoughtSignature")
                    if sig:
                        part["thoughtSignature"] = sig
                    parts.append(part)
                elif "toolResult" in block and isinstance(block["toolResult"], dict):
                    tr = block["toolResult"]
                    tu_id = str(tr.get("toolUseId") or "")
                    fn_name = tool_id_to_name.get(tu_id) or str(tr.get("name") or "unknown_tool")
                    items = tr.get("content") or []
                    resp_obj: Any = {}
                    if len(items) == 1 and isinstance(items[0], dict):
                        if "json" in items[0]:
                            resp_obj = items[0]["json"]
                        elif "text" in items[0]:
                            resp_obj = {"text": items[0]["text"]}
                    elif items:
                        resp_obj = {"items": items}
                    if not isinstance(resp_obj, dict):
                        resp_obj = {"result": resp_obj}
                    parts.append(
                        {
                            "functionResponse": {
                                "name": fn_name,
                                "response": _json_safe(resp_obj),
                            }
                        }
                    )

            if not parts:
                continue
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})
        return contents

    def converse(
        self,
        messages: list[dict[str, Any]],
        system_prompts: list[dict[str, Any]] | None = None,
        tool_config: dict[str, Any] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Call Gemini generateContent and normalize output to Bedrock Converse shape."""
        payload: dict[str, Any] = {
            "contents": self._convert_messages(messages),
            "generationConfig": {
                "maxOutputTokens": max_tokens,
                "temperature": temperature,
            },
        }
        if system_prompts:
            sys_text = "\n\n".join(
                str(p["text"]) for p in system_prompts if isinstance(p, dict) and p.get("text")
            ).strip()
            if sys_text:
                payload["systemInstruction"] = {"parts": [{"text": sys_text}]}
        if tool_config:
            gemini_tools = self._convert_tools(tool_config)
            if gemini_tools:
                payload["tools"] = gemini_tools

        data = self._post(f"/models/{self.chat_model_id}:generateContent", payload)
        candidates = data.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            raise RuntimeError(
                f"Gemini returned no candidates (promptFeedback={data.get('promptFeedback')})."
            )

        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        content_blocks: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict) or part.get("thought") is True:
                continue
            if "text" in part and isinstance(part["text"], str):
                content_blocks.append({"text": part["text"]})
            elif "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                tu: dict[str, Any] = {
                    "toolUseId": f"call_{uuid.uuid4().hex[:12]}",
                    "name": str(fc.get("name") or ""),
                    "input": fc.get("args") if isinstance(fc.get("args"), dict) else {},
                }
                sig = part.get("thoughtSignature")
                if sig:
                    tu["thoughtSignature"] = sig
                content_blocks.append({"toolUse": tu})

        has_tool_use = any("toolUse" in b for b in content_blocks)
        if has_tool_use:
            stop_reason = "tool_use"
        elif candidate.get("finishReason") == "MAX_TOKENS":
            stop_reason = "max_tokens"
        else:
            stop_reason = "end_turn"

        return {
            "stopReason": stop_reason,
            "output": {
                "message": {
                    "role": "assistant",
                    "content": content_blocks,
                }
            },
        }

    def extract_receipt(
        self,
        image_bytes: bytes,
        image_format: str = "jpeg",
        prompt: str | None = None,
    ) -> ReceiptExtraction:
        """Run multimodal receipt OCR via Gemini and parse ReceiptExtraction."""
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
        response = self.converse(messages=messages, max_tokens=1024, temperature=0.0)
        content_blocks = response.get("output", {}).get("message", {}).get("content", [])
        raw_text = "".join(block.get("text", "") for block in content_blocks if "text" in block)
        return BedrockAdapter._parse_receipt_json(raw_text)
