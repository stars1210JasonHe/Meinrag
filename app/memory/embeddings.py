"""Client memory's own embedding dependency.

A client's verbatim words need not go through the main app's embedding provider:
  CLIENT_MEMORY_EMBEDDING_PROVIDER=openai (default) -- reuse the app's embeddings object
  CLIENT_MEMORY_EMBEDDING_PROVIDER=local  -- a sentence-transformers model named by
                                             CLIENT_MEMORY_EMBEDDING_MODEL, on this host

The local package is imported on first USE, never at import time, so the default path
and the test suite do not need it installed. Provider + model are recorded in every
client index (index.py meta.json); an index built under another pair refuses to load.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from langchain_core.embeddings import Embeddings

from app.config import Settings
from app.dependencies import get_embeddings, get_settings


class MemoryEmbeddingUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class MemoryEmbedder:
    embeddings: Embeddings
    provider: str
    model: str


def embedding_model_name(embeddings: Embeddings, fallback: str) -> str:
    """The model the embeddings object actually uses; the setting only as fallback."""
    m = getattr(embeddings, "model", None)
    return m if isinstance(m, str) and m else fallback


class LocalSentenceTransformerEmbeddings(Embeddings):
    """sentence-transformers on this host. Loaded lazily on the first embed call.

    `local_files_only=True` (the default setting) means a model missing from the
    local cache is an error rather than a download from the Hugging Face hub.
    """

    def __init__(self, model_name: str, local_files_only: bool = True):
        self.model = model_name
        self.local_files_only = local_files_only
        self._st = None

    def _load(self):
        if self._st is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as e:
                raise MemoryEmbeddingUnavailable(
                    "CLIENT_MEMORY_EMBEDDING_PROVIDER=local needs the sentence-transformers "
                    "package, which is not installed in this environment.") from e
            self._st = SentenceTransformer(self.model, local_files_only=self.local_files_only)
        return self._st

    def embed_documents(self, texts):
        vecs = self._load().encode(list(texts), normalize_embeddings=True)
        return [list(map(float, v)) for v in vecs]

    def embed_query(self, text):
        return self.embed_documents([text])[0]


def get_client_memory_embedder(
    request: Request,
    settings: Settings = Depends(get_settings),
    app_embeddings: Embeddings = Depends(get_embeddings),
) -> MemoryEmbedder:
    provider = settings.client_memory_embedding_provider
    if provider == "openai":
        return MemoryEmbedder(app_embeddings, "openai",
                              embedding_model_name(app_embeddings, settings.openai_embedding_model))
    if provider == "local":
        model = settings.client_memory_embedding_model
        cache = getattr(request.app.state, "client_memory_local_embeddings", None)
        if cache is None:
            cache = request.app.state.client_memory_local_embeddings = {}
        emb = cache.get(model)
        if emb is None:
            emb = cache[model] = LocalSentenceTransformerEmbeddings(
                model, local_files_only=settings.client_memory_embedding_local_files_only)
        return MemoryEmbedder(emb, "local", model)
    raise HTTPException(status_code=500, detail=f"unknown client memory embedding provider {provider!r}")
