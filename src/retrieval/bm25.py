"""Sparse BM25 retriever with technical symbol tokenization and score normalization."""

import math
import re
from typing import List, Optional
import unicodedata
import numpy as np
from rank_bm25 import BM25Okapi

from src.models import DocumentChunk, RetrievalResult
from src.retrieval.base import BaseRetriever

TOKEN_PATTERN = re.compile(r"[\w]+|[^\s\w]+")


class SafeBM25Okapi(BM25Okapi):
    """Subclass of BM25Okapi ensuring strictly positive IDF values.

    Standard BM25Okapi can assign 0 or negative IDF when corpus size is small
    (e.g., N <= 2) or for very frequent terms. This subclass applies Lucene-style
    smoothing (log(1 + (N - n + 0.5) / (n + 0.5))) to guarantee positive IDF floor.
    """

    def _calc_idf(self, nd):
        super()._calc_idf(nd)
        for word, val in self.idf.items():
            if val <= 0:
                freq = nd[word]
                self.idf[word] = math.log(1.0 + (self.corpus_size - freq + 0.5) / (freq + 0.5))


class BM25Retriever(BaseRetriever):
    """Sparse retriever utilizing BM25Okapi with symbol-aware tokenization."""

    def __init__(self, chunks: Optional[List[DocumentChunk]] = None) -> None:
        self.chunks: List[DocumentChunk] = []
        self.bm25: Optional[SafeBM25Okapi] = None
        if chunks:
            self.index_chunks(chunks)

    @staticmethod
    def _remove_accents(text: str) -> str:
        """Convert accented Vietnamese string into unaccented ASCII equivalent."""
        s = text.replace("đ", "d").replace("Đ", "D")
        nfkd = unicodedata.normalize("NFKD", s)
        return "".join(c for c in nfkd if not unicodedata.combining(c))

    @classmethod
    def tokenize(cls, text: str, expand_accents: bool = False) -> List[str]:
        """Tokenize text preserving alphanumeric terms, symbols, and optionally expanding Vietnamese accents.

        Preserves technical identifiers such as TCVN 9222:2012, ISO 9906:1999,
        and model codes like TKE-380. When expand_accents is True, generates both
        accented and unaccented tokens for Vietnamese words to ensure high recall
        against noisy OCR text.
        """
        if not text or not isinstance(text, str):
            return []
        norm_text = unicodedata.normalize("NFC", text).lower()
        base_tokens = TOKEN_PATTERN.findall(norm_text)
        if not expand_accents:
            return base_tokens
        tokens: List[str] = []
        for tok in base_tokens:
            tokens.append(tok)
            unacc = cls._remove_accents(tok)
            if unacc != tok:
                tokens.append(unacc)
        return tokens

    def index_chunks(self, chunks: List[DocumentChunk]) -> int:
        """Index a batch of document chunks into the BM25 model.

        Updates existing chunks with the same identity (chunk_id + doc_version,
        as for Qdrant point ids) or appends new chunks, then rebuilds the
        tokenized corpus index.
        """
        if not chunks:
            return 0

        def key(c: DocumentChunk):
            return (c.chunk_id, (c.metadata or {}).get("doc_version"))

        existing_ids = {key(c): idx for idx, c in enumerate(self.chunks)}
        for chunk in chunks:
            if key(chunk) in existing_ids:
                self.chunks[existing_ids[key(chunk)]] = chunk
            else:
                existing_ids[key(chunk)] = len(self.chunks)
                self.chunks.append(chunk)

        tokenized_corpus = [self.tokenize(c.text, expand_accents=True) for c in self.chunks]
        self.bm25 = SafeBM25Okapi(tokenized_corpus)
        return len(chunks)

    def delete_by_doc_name(self, doc_name: str) -> int:
        """Delete all chunks belonging to doc_name and rebuild BM25 index."""
        import unicodedata
        nfc_target = unicodedata.normalize("NFC", doc_name)
        initial_len = len(self.chunks)
        self.chunks = [
            c for c in self.chunks
            if unicodedata.normalize("NFC", c.doc_name) != nfc_target
        ]
        deleted_count = initial_len - len(self.chunks)
        if self.chunks:
            tokenized_corpus = [self.tokenize(c.text, expand_accents=True) for c in self.chunks]
            self.bm25 = SafeBM25Okapi(tokenized_corpus)
        else:
            self.bm25 = None
        return deleted_count

    def delete_by_doc_version(self, doc_name: str, version: int) -> int:
        """Delete the chunks of one version of doc_name and rebuild the BM25 index."""
        import unicodedata
        nfc_target = unicodedata.normalize("NFC", doc_name)
        before = len(self.chunks)
        self.chunks = [
            c for c in self.chunks
            if not (
                unicodedata.normalize("NFC", c.doc_name) == nfc_target
                and (c.metadata or {}).get("doc_version") == version
            )
        ]
        if self.chunks:
            self.bm25 = SafeBM25Okapi([self.tokenize(c.text, expand_accents=True) for c in self.chunks])
        else:
            self.bm25 = None
        return before - len(self.chunks)

    def replace_document(self, doc_name: str, chunks: List[DocumentChunk]) -> None:
        """Make ``chunks`` the only indexed chunks of ``doc_name`` (empty = drop it).

        The new corpus and model are built before being swapped in, so a
        concurrent search sees either the old or the new document, never none.
        """
        import unicodedata
        target = unicodedata.normalize("NFC", doc_name)
        kept = [c for c in self.chunks if unicodedata.normalize("NFC", c.doc_name) != target]
        new_chunks = kept + list(chunks)
        new_bm25 = (
            SafeBM25Okapi([self.tokenize(c.text, expand_accents=True) for c in new_chunks]) if new_chunks else None
        )
        self.chunks, self.bm25 = new_chunks, new_bm25

    def clear(self) -> None:
        """Clear all indexed chunks."""
        self.chunks = []
        self.bm25 = None

    def get_indexed_doc_names(self) -> set:
        """Return distinct document names currently indexed."""
        import unicodedata
        return {unicodedata.normalize("NFC", c.doc_name) for c in self.chunks if c.doc_name}

    def search(self, query: str, top_k: int = 10) -> List[RetrievalResult]:
        """Search for top_k relevant DocumentChunks matching the query.

        Normalizes raw BM25 scores to [0.0, 1.0] relative to the maximum score,
        and returns results ordered descending by score.
        """
        if not query or not isinstance(query, str) or not query.strip():
            return []
        if top_k <= 0 or not self.chunks or self.bm25 is None:
            return []

        tokens = self.tokenize(query, expand_accents=True)
        if not tokens:
            return []

        raw_scores = self.bm25.get_scores(tokens)
        max_score = float(np.max(raw_scores)) if len(raw_scores) > 0 else 0.0
        if max_score <= 0.0:
            return []

        scored = []
        for chunk, raw_score in zip(self.chunks, raw_scores):
            if raw_score > 0.0:
                norm_score = min(1.0, max(0.0, float(raw_score / max_score)))
                scored.append((chunk, norm_score))

        scored.sort(key=lambda item: item[1], reverse=True)
        return [
            RetrievalResult(chunk=chunk, score=score)
            for chunk, score in scored[:top_k]
        ]
