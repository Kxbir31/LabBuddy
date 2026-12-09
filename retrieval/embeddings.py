"""Embedding provider abstractions and deterministic / LiteLLM implementations."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from config.settings import Settings, get_settings

TOKEN_PATTERN = re.compile(r"[a-z0-9_]+(?:[./-][a-z0-9_]+)?")


class EmbeddingProvider(Protocol):
    """Protocol for generating dense vector embeddings from text chunks."""

    model_name: str
    dimension: int

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Return one L2-normalized embedding vector per input text."""


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0.0:
        return vector
    return [v / norm for v in vector]


class DeterministicHashEmbeddingProvider:
    """Zero-dependency L2-normalized feature-hashing embedding provider.

    Captures word unigrams, word bigrams, and character 3-grams so semantic
    similarity works deterministically in offline/test environments without
    external API calls.
    """

    def __init__(
        self,
        dimension: int = 256,
        model_name: str = "deterministic-hash-256",
    ) -> None:
        if dimension <= 0:
            raise ValueError("Embedding dimension must be positive.")
        self.dimension = dimension
        self.model_name = model_name

    def _hash_feature(self, feature: str, weight: float, vector: list[float]) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        raw_int = int.from_bytes(digest, "little")
        bucket = raw_int % self.dimension
        sign = 1.0 if ((raw_int >> 63) & 1) == 0 else -1.0
        vector[bucket] += sign * weight

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        tokens = TOKEN_PATTERN.findall(text.lower())
        if not tokens:
            return vector

        for idx, tok in enumerate(tokens):
            self._hash_feature(f"w:{tok}", 1.5, vector)
            if idx + 1 < len(tokens):
                self._hash_feature(f"bg:{tok}_{tokens[idx + 1]}", 1.0, vector)
            if len(tok) >= 4:
                for pos in range(len(tok) - 2):
                    self._hash_feature(f"c3:{tok[pos:pos + 3]}", 0.35, vector)

        return _l2_normalize(vector)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Generate deterministic embeddings for all input texts."""
        return [self._embed_one(text) for text in texts]


class LiteLLMEmbeddingProvider:
    """Optional LiteLLM embedding provider when an external embedding model is configured."""

    def __init__(self, model_name: str, api_key: str | None = None) -> None:
        self.model_name = model_name
        self.api_key = api_key
        self.dimension = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Call litellm.embedding for each batch of texts."""
        if not texts:
            return []
        import litellm

        kwargs: dict[str, object] = {"model": self.model_name, "input": texts}
        if self.api_key:
            kwargs["api_key"] = self.api_key
        response = litellm.embedding(**kwargs)
        vectors = [_l2_normalize([float(x) for x in item["embedding"]]) for item in response["data"]]
        if vectors and self.dimension == 0:
            self.dimension = len(vectors[0])
        return vectors


def create_embedding_provider(
    settings: Settings | None = None,
    embedding_model: str | None = None,
) -> EmbeddingProvider:
    """Return configured LiteLLM embedding provider or deterministic local fallback."""
    active_settings = settings or get_settings()
    if embedding_model and embedding_model.strip():
        return LiteLLMEmbeddingProvider(
            model_name=embedding_model.strip(),
            api_key=active_settings.groq_api_key,
        )
    return DeterministicHashEmbeddingProvider()
