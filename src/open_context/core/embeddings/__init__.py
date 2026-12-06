"""Embedders: a real sentence-transformers model and a deterministic fake for tests."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from open_context.core.config import EmbeddingConfig
from open_context.core.interfaces import Embedder

_TOKEN = re.compile(r"[a-z0-9]+")


def _normalise(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else v


class FakeEmbedder:
    """Deterministic hashing-trick embedder (bag of words + bigrams).

    Not semantically meaningful, but stable and fast, with lexical overlap
    producing similarity. Use only for tests and offline development.
    """

    def __init__(self, dim: int = 384) -> None:
        self._dim = dim

    @property
    def model_id(self) -> str:
        """See ``Embedder.model_id``."""
        return f"fake-hash-{self._dim}"

    @property
    def dim(self) -> int:
        """See ``Embedder.dim``."""
        return self._dim

    def _embed(self, text: str) -> list[float]:
        v = [0.0] * self._dim
        toks = _TOKEN.findall(text.lower())
        for feat in [*toks, *(f"{a} {b}" for a, b in pairwise(toks))]:
            h = hashlib.blake2b(feat.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % self._dim
            v[idx] += 1.0 if h[4] & 1 else -1.0
        return _normalise(v)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """See ``Embedder.embed_documents``."""
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        """See ``Embedder.embed_query``."""
        return self._embed(text)


class SentenceTransformerEmbedder:
    """Local open embedding model via sentence-transformers (``ml`` extra)."""

    def __init__(self, model: str, dim: int, query_prefix: str = "", batch_size: int = 32) -> None:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as e:  # pragma: no cover - depends on install
            raise RuntimeError("the real embedder needs the 'ml' extra: uv sync --extra ml") from e
        self._model: Any = SentenceTransformer(model, device="cpu")
        actual = self._model.get_embedding_dimension()
        if actual != dim:
            raise ValueError(f"model {model} has dim {actual}, config says {dim}")
        self._name = model
        self._dim = dim
        self._prefix = query_prefix
        self._batch = batch_size

    @property
    def model_id(self) -> str:
        """See ``Embedder.model_id``."""
        return self._name

    @property
    def dim(self) -> int:
        """See ``Embedder.dim``."""
        return self._dim

    def _encode(self, texts: list[str]) -> list[list[float]]:
        arr = self._model.encode(
            texts, batch_size=self._batch, normalize_embeddings=True, convert_to_numpy=True
        )
        return [[float(x) for x in row] for row in arr]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """See ``Embedder.embed_documents``."""
        return self._encode(list(texts)) if texts else []

    def embed_query(self, text: str) -> list[float]:
        """See ``Embedder.embed_query``."""
        return self._encode([self._prefix + text])[0]


def build_embedder(cfg: EmbeddingConfig) -> Embedder:
    """Construct the configured embedder."""
    if cfg.provider == "fake":
        return FakeEmbedder(cfg.dim)
    return SentenceTransformerEmbedder(cfg.model, cfg.dim, cfg.query_prefix, cfg.batch_size)
