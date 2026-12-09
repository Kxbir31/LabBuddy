"""SQLite-backed vector store for semantic laboratory-report chunks."""

from __future__ import annotations

import datetime
import json
import math
from pathlib import Path

from database.connection import open_connection
from database.schema import initialize_schema
from retrieval.embeddings import EmbeddingProvider, create_embedding_provider
from retrieval.schemas import (
    ChunkContentType,
    ChunkMetadata,
    RetrievedChunk,
    SemanticChunk,
)


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class VectorStore:
    """Manages embedding generation, idempotent chunk indexing, and scoped retrieval."""

    def __init__(
        self,
        db_path: Path,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.db_path = db_path
        self.embedding_provider = embedding_provider or create_embedding_provider()
        connection = open_connection(self.db_path)
        try:
            initialize_schema(connection)
        finally:
            connection.close()

    def upsert_report_chunks(
        self,
        user_id: str,
        report_id: int,
        chunks: list[SemanticChunk],
    ) -> int:
        """Index chunks for (user_id, report_id) idempotently, avoiding duplicate rows.

        Returns the number of indexed chunks stored for the report.
        """
        for chunk in chunks:
            if chunk.metadata.user_id != user_id or chunk.metadata.report_id != report_id:
                raise ValueError(
                    "Chunk metadata user_id/report_id does not match target report."
                )

        connection = open_connection(self.db_path)
        try:
            existing_rows = connection.execute(
                "SELECT content_hash FROM report_chunks "
                "WHERE user_id = ? AND report_id = ? ORDER BY chunk_index ASC;",
                (user_id, report_id),
            ).fetchall()
            existing_hashes = [row["content_hash"] for row in existing_rows]
            incoming_hashes = [chunk.content_hash for chunk in chunks]
            if existing_hashes == incoming_hashes and len(existing_hashes) == len(chunks):
                return len(chunks)

            embeddings = (
                self.embedding_provider.embed_texts([c.text for c in chunks])
                if chunks
                else []
            )
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

            with connection:
                connection.execute(
                    "DELETE FROM report_chunks WHERE user_id = ? AND report_id = ?;",
                    (user_id, report_id),
                )
                for chunk, vector in zip(chunks, embeddings):
                    meta = chunk.metadata
                    connection.execute(
                        """
                        INSERT INTO report_chunks (
                            chunk_id, user_id, report_id, chunk_index, section_name,
                            document_type, content_type, source_reference, report_date,
                            test_ids_json, content_hash, chunk_text, metadata_json,
                            embedding_json, embedding_model, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            chunk.chunk_id,
                            user_id,
                            report_id,
                            meta.chunk_index,
                            meta.section_name,
                            meta.document_type,
                            meta.content_type.value,
                            meta.source_reference,
                            meta.report_date,
                            json.dumps(meta.test_ids),
                            chunk.content_hash,
                            chunk.text,
                            meta.model_dump_json(),
                            json.dumps(vector),
                            self.embedding_provider.model_name,
                            now_iso,
                        ),
                    )
            return len(chunks)
        finally:
            connection.close()

    def get_chunks(
        self,
        user_id: str,
        *,
        report_id: int | None = None,
        include_excluded: bool = False,
    ) -> list[SemanticChunk]:
        """Return persisted semantic chunks scoped strictly to user_id (and optional report_id)."""
        connection = open_connection(self.db_path)
        try:
            sql = (
                "SELECT rc.chunk_id, rc.chunk_text, rc.content_hash, rc.metadata_json "
                "FROM report_chunks rc "
                "JOIN reports rp ON rp.id = rc.report_id "
                "WHERE rc.user_id = ? AND rp.user_id = ? "
            )
            params: list[object] = [user_id, user_id]
            if report_id is not None:
                sql += "AND rc.report_id = ? "
                params.append(report_id)
            if not include_excluded:
                sql += "AND rp.is_excluded = 0 "
            sql += "ORDER BY rp.report_date ASC, rc.report_id ASC, rc.chunk_index ASC;"

            rows = connection.execute(sql, tuple(params)).fetchall()
            return [
                SemanticChunk(
                    chunk_id=row["chunk_id"],
                    text=row["chunk_text"],
                    content_hash=row["content_hash"],
                    metadata=ChunkMetadata.model_validate_json(row["metadata_json"]),
                )
                for row in rows
            ]
        finally:
            connection.close()

    def query_chunks(
        self,
        user_id: str,
        query_text: str,
        *,
        report_id: int | None = None,
        top_k: int = 5,
        content_types: list[ChunkContentType] | None = None,
        include_excluded: bool = False,
    ) -> list[RetrievedChunk]:
        """Retrieve top-k dense-similar chunks strictly within user or report scope."""
        if not query_text.strip() or top_k <= 0:
            return []

        query_vec = self.embedding_provider.embed_texts([query_text])[0]
        connection = open_connection(self.db_path)
        try:
            sql = (
                "SELECT rc.chunk_id, rc.chunk_text, rc.metadata_json, rc.embedding_json "
                "FROM report_chunks rc "
                "JOIN reports rp ON rp.id = rc.report_id "
                "WHERE rc.user_id = ? AND rp.user_id = ? "
            )
            params: list[object] = [user_id, user_id]
            if report_id is not None:
                sql += "AND rc.report_id = ? "
                params.append(report_id)
            if not include_excluded:
                sql += "AND rp.is_excluded = 0 "
            if content_types:
                placeholders = ", ".join("?" for _ in content_types)
                sql += f"AND rc.content_type IN ({placeholders}) "
                params.extend(ct.value for ct in content_types)

            rows = connection.execute(sql, tuple(params)).fetchall()
            scored: list[RetrievedChunk] = []
            for row in rows:
                emb = [float(x) for x in json.loads(row["embedding_json"])]
                score = _cosine_similarity(query_vec, emb)
                meta = ChunkMetadata.model_validate_json(row["metadata_json"])
                scored.append(
                    RetrievedChunk(
                        chunk_id=row["chunk_id"],
                        text=row["chunk_text"],
                        score=round(score, 6),
                        metadata=meta,
                    )
                )
            scored.sort(key=lambda item: (-item.score, item.metadata.chunk_index))
            return scored[:top_k]
        finally:
            connection.close()

    def delete_report_chunks(self, user_id: str, report_id: int) -> int:
        """Delete all indexed chunks for one owned report."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "DELETE FROM report_chunks WHERE user_id = ? AND report_id = ?;",
                    (user_id, report_id),
                )
                return int(cursor.rowcount)
        finally:
            connection.close()

    def delete_user_chunks(self, user_id: str) -> int:
        """Delete all indexed chunks belonging to user_id."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "DELETE FROM report_chunks WHERE user_id = ?;",
                    (user_id,),
                )
                return int(cursor.rowcount)
        finally:
            connection.close()
