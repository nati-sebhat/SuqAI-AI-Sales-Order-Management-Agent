"""S3 JSON + NumPy cosine similarity vector store with /tmp and local caching.


Storage: S3 JSON embeddings/chunks per shop_id, cached in /tmp on AWS Lambda
         and ./local_data/vectors during local development.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import boto3
import numpy as np
from botocore.exceptions import ClientError

_SAFE_SHOP_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_NOT_FOUND_CODES = {"NoSuchKey", "404", "NotFound"}


class S3VectorAdapter:
    """Per-shop S3 JSON vector storage and NumPy cosine similarity search."""

    def __init__(
        self,
        bucket_name: str,
        cache_dir: Path,
        region_name: str = "eu-north-1",
    ) -> None:
        cleaned_bucket = bucket_name.strip()
        if not cleaned_bucket:
            raise ValueError("bucket_name must be set (configure S3_BUCKET_NAME in .env).")
        self.bucket_name = cleaned_bucket
        self.cache_dir = Path(cache_dir)
        self.region_name = region_name
        self._s3_client: Any = None

    @property
    def s3_client(self) -> Any:
        if self._s3_client is None:
            self._s3_client = boto3.client("s3", region_name=self.region_name)
        return self._s3_client

    @staticmethod
    def _validate_shop_id(shop_id: str) -> str:
        cleaned = shop_id.strip()
        if not cleaned or ".." in cleaned or not _SAFE_SHOP_ID_RE.match(cleaned):
            raise ValueError(f"Invalid shop_id for vector storage: {shop_id!r}")
        return cleaned

    def _s3_key(self, shop_id: str) -> str:
        safe_id = self._validate_shop_id(shop_id)
        return f"shops/{safe_id}/vectors.json"

    def _cache_path(self, shop_id: str) -> Path:
        safe_id = self._validate_shop_id(shop_id)
        return self.cache_dir / f"{safe_id}.json"

    def _write_cache_atomic(self, cache_path: Path, serialized: str) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cache_dir,
                prefix=f"{cache_path.stem}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
            os.replace(tmp_path, cache_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _read_cache(self, cache_path: Path) -> dict[str, Any] | None:
        if not cache_path.exists():
            return None
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("chunks"), list):
            return None
        return payload

    def _fetch_from_s3(self, shop_id: str, cache_path: Path) -> dict[str, Any] | None:
        key = self._s3_key(shop_id)
        try:
            resp = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _NOT_FOUND_CODES:
                return None
            raise

        raw_bytes = resp["Body"].read()
        serialized = raw_bytes.decode("utf-8")
        payload = json.loads(serialized)
        if not isinstance(payload, dict) or not isinstance(payload.get("chunks"), list):
            raise ValueError(f"Malformed vector payload in s3://{self.bucket_name}/{key}")
        self._write_cache_atomic(cache_path, serialized)
        return payload

    def _load_payload(
        self,
        shop_id: str,
        shop_updated_at: str | None,
    ) -> dict[str, Any] | None:
        cache_path = self._cache_path(shop_id)
        cached = self._read_cache(cache_path)
        if cached is not None:
            if shop_updated_at is None:
                return cached
            if str(cached.get("updated_at", "")) == str(shop_updated_at):
                return cached
        return self._fetch_from_s3(shop_id, cache_path)

    def save_chunks(
        self,
        shop_id: str,
        chunks: list[dict[str, Any]],
        updated_at: str,
    ) -> None:
        """Persist shop chunks + 512-dim embeddings JSON to S3 and refresh local cache."""
        safe_id = self._validate_shop_id(shop_id)
        normalized_chunks: list[dict[str, Any]] = []
        expected_dim: int | None = None

        for idx, chunk in enumerate(chunks):
            if not isinstance(chunk, dict) or "embedding" not in chunk:
                raise ValueError(f"Chunk at index {idx} must be a dict containing 'embedding'.")
            raw_emb = chunk["embedding"]
            if not isinstance(raw_emb, (list, tuple, np.ndarray)):
                raise ValueError(f"Chunk at index {idx} 'embedding' must be a sequence of numbers.")
            emb = [float(x) for x in raw_emb]
            if not emb:
                raise ValueError(f"Chunk at index {idx} has an empty embedding.")
            if expected_dim is None:
                expected_dim = len(emb)
            elif len(emb) != expected_dim:
                raise ValueError(
                    f"Inconsistent embedding dimensions: expected {expected_dim}, "
                    f"got {len(emb)} at index {idx}."
                )
            normalized_chunks.append({**chunk, "embedding": emb})

        payload = {
            "shop_id": safe_id,
            "updated_at": str(updated_at),
            "chunks": normalized_chunks,
        }
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        key = self._s3_key(safe_id)

        self.s3_client.put_object(
            Bucket=self.bucket_name,
            Key=key,
            Body=serialized.encode("utf-8"),
            ContentType="application/json",
        )
        self._write_cache_atomic(self._cache_path(safe_id), serialized)

    def search(
        self,
        shop_id: str,
        query_embedding: list[float],
        top_k: int = 5,
        shop_updated_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run NumPy cosine similarity search for shop_id using /tmp or ./local_data/vectors cache."""
        if top_k <= 0:
            return []

        query_vec = np.asarray(query_embedding, dtype=np.float32)
        if query_vec.ndim != 1 or query_vec.size == 0:
            raise ValueError("query_embedding must be a non-empty 1D sequence of numbers.")
        query_norm = float(np.linalg.norm(query_vec))
        if not np.isfinite(query_norm) or query_norm == 0.0:
            return []

        payload = self._load_payload(shop_id, shop_updated_at)
        if payload is None:
            return []
        chunks: list[dict[str, Any]] = payload["chunks"]
        if not chunks:
            return []

        embeddings: list[list[float]] = []
        for idx, chunk in enumerate(chunks):
            emb = chunk.get("embedding")
            if not isinstance(emb, list) or len(emb) != query_vec.size:
                raise ValueError(
                    f"Stored chunk at index {idx} does not match query dimension {query_vec.size}."
                )
            embeddings.append(emb)

        matrix = np.asarray(embeddings, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1)
        scores = np.zeros(len(chunks), dtype=np.float32)
        valid_mask = np.isfinite(norms) & (norms > 0.0)
        if np.any(valid_mask):
            scores[valid_mask] = (matrix[valid_mask] @ query_vec) / (norms[valid_mask] * query_norm)
            scores = np.nan_to_num(scores, nan=0.0, posinf=0.0, neginf=0.0)

        top_indices = np.argsort(scores)[::-1][:top_k]
        results: list[dict[str, Any]] = []
        for idx in top_indices:
            hit = {k: v for k, v in chunks[int(idx)].items() if k != "embedding"}
            hit["score"] = float(scores[int(idx)])
            results.append(hit)
        return results