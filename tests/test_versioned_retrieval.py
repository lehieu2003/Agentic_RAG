"""Two versions of one document can coexist in the indexes and be removed one at a time."""

from src.models import DocumentChunk
from src.retrieval.bm25 import BM25Retriever
from src.retrieval.hybrid import HybridRetriever
from src.retrieval.local import LocalRetriever
from src.vector_store.qdrant_store import QdrantVectorStore

DIM = 8


class _FakeEmbedder:
    def embed_texts(self, texts):
        return [[1.0] + [0.0] * (DIM - 1) for _ in texts]

    def embed_query(self, query):
        return [1.0] + [0.0] * (DIM - 1)


def _chunk(version, chunk_id="c1", doc="tài liệu.pdf"):
    return DocumentChunk(
        chunk_id=chunk_id, doc_name=doc, page_number=1,
        text=f"bơm ly tâm phiên bản {version}", metadata={"doc_version": version},
    )


def _store():
    return QdrantVectorStore(storage_path=":memory:", collection_name="t", vector_size=DIM)


def _versions_in(store):
    points, _ = store.client.scroll(collection_name="t", limit=100, with_payload=True)
    return sorted(p.payload["metadata"]["doc_version"] for p in points)


def test_same_chunk_id_two_versions_coexist():
    store = _store()
    vec = _FakeEmbedder().embed_texts(["x"])
    store.upsert_chunks_with_vectors([_chunk(1)], vec)
    store.upsert_chunks_with_vectors([_chunk(2)], vec)
    assert _versions_in(store) == [1, 2]


def test_delete_by_doc_version_keeps_other_version():
    store = _store()
    vec = _FakeEmbedder().embed_texts(["x"])
    store.upsert_chunks_with_vectors([_chunk(1)], vec)
    store.upsert_chunks_with_vectors([_chunk(2)], vec)
    store.delete_by_doc_version("tài liệu.pdf", 2)
    assert _versions_in(store) == [1]


def test_bm25_delete_by_doc_version():
    bm25 = BM25Retriever()
    bm25.index_chunks([_chunk(1), _chunk(2)])
    assert bm25.delete_by_doc_version("tài liệu.pdf", 2) == 1
    assert [c.metadata["doc_version"] for c in bm25.chunks] == [1]


def test_hybrid_delete_by_doc_version():
    store = _store()
    bm25 = BM25Retriever()
    hybrid = HybridRetriever(LocalRetriever(_FakeEmbedder(), store), bm25)
    hybrid.index_chunks([_chunk(1)])
    hybrid.index_chunks([_chunk(2)])
    hybrid.delete_by_doc_version("tài liệu.pdf", 1)
    assert _versions_in(store) == [2]
    assert [c.metadata["doc_version"] for c in bm25.chunks] == [2]


def test_unversioned_chunk_keeps_legacy_point_id():
    import uuid

    store = _store()
    legacy = DocumentChunk(chunk_id="c9", doc_name="a.pdf", page_number=1, text="x")
    store.upsert_chunks_with_vectors([legacy], _FakeEmbedder().embed_texts(["x"]))
    points, _ = store.client.scroll(collection_name="t", limit=10)
    assert str(points[0].id) == str(uuid.uuid5(uuid.NAMESPACE_DNS, "c9"))


def test_delete_unversioned_chunks_only():
    store = _store()
    bm25 = BM25Retriever()
    hybrid = HybridRetriever(LocalRetriever(_FakeEmbedder(), store), bm25)
    legacy = DocumentChunk(chunk_id="old", doc_name="tài liệu.pdf", page_number=1, text="cũ")
    hybrid.index_chunks([legacy, _chunk(1)])
    hybrid.delete_by_doc_version("tài liệu.pdf", None)
    assert _versions_in(store) == [1]
    assert [c.metadata.get("doc_version") for c in bm25.chunks] == [1]


def test_get_indexed_versions():
    store = _store()
    vec = _FakeEmbedder().embed_texts(["x"])
    store.upsert_chunks_with_vectors([_chunk(1), _chunk(2, chunk_id="c2")], vec + vec)
    legacy = DocumentChunk(chunk_id="old", doc_name="b.pdf", page_number=1, text="x")
    store.upsert_chunks_with_vectors([legacy], vec)
    hybrid = HybridRetriever(LocalRetriever(_FakeEmbedder(), store), BM25Retriever())
    assert hybrid.get_indexed_versions() == {("tài liệu.pdf", 1), ("tài liệu.pdf", 2), ("b.pdf", None)}
