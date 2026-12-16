"""Model and vector store construction shared by the API and the sync worker."""

from __future__ import annotations

from src.vector_store.embedding import EmbeddingModel
from src.vector_store.qdrant_store import QdrantVectorStore


def build_embedding_model(settings) -> EmbeddingModel:
    return EmbeddingModel(
        settings.embedding_model,
        device=settings.embedding_device or None,
        max_seq_length=settings.embedding_max_seq_length,
        batch_size=settings.embedding_batch_size,
    )


def build_vector_store(settings, dimension: int) -> QdrantVectorStore:
    return QdrantVectorStore(
        storage_path=settings.qdrant_path,
        collection_name=settings.qdrant_collection,
        vector_size=dimension,
        url=settings.qdrant_url or None,
        api_key=settings.qdrant_api_key or None,
    )
