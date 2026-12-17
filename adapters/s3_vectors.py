"""S3 JSON + NumPy cosine similarity vector store with /tmp and local caching.


Storage: S3 JSON embeddings/chunks per shop_id, cached in /tmp on AWS Lambda
         and ./local_data/vectors during local development.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class S3VectorAdapter:
    """Stub for per-shop S3 JSON vector storage and NumPy cosine similarity search."""

    def __init__(
        self,
        bucket_name: str,
        cache_dir: Path,
        region_name: str = "us-east-1",
    ) -> None:
        self.bucket_name = bucket_name
        self.cache_dir = cache_dir
        self.region_name = region_name

    def save_chunks(
        self,
        shop_id: str,
        chunks: list[dict[str, Any]],
        updated_at: str,
    ) -> None:
        """Persist shop chunks + 512-dim embeddings JSON to S3 and refresh local cache."""
        raise NotImplementedError("TODO: implement save_chunks in adapters/s3_vectors.py")

    def search(
        self,
        shop_id: str,
        query_embedding: list[float],
        top_k: int = 5,
        shop_updated_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run NumPy cosine similarity search for shop_id using /tmp or ./local_data/vectors cache."""
        raise NotImplementedError("TODO: implement search in adapters/s3_vectors.py")
