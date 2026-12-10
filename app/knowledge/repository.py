"""Current-version publication and exact cosine search using bound PostgreSQL SQL."""

import asyncio

import psycopg
from langsmith import traceable
from psycopg.rows import dict_row
from psycopg_pool import PoolClosed, PoolTimeout

from app.knowledge.embedding import validate_vectors
from app.knowledge.models import Document, EvidenceChunk, KnowledgeError, digest
from app.knowledge.sparse import INDEX_NAME, check_sparse_ready, lock_publication, search_text

HYBRID_DATABASE_TIMEOUT_SECONDS = 5


def _dense_trace_inputs(top_k: int):
    return lambda inputs: {
        "top_k": top_k,
        "embedding_profile": inputs.get("profile"),
        "domain": inputs.get("domain"),
    }


def _dense_trace_outputs(top_k: int):
    return lambda output: (
        {
            "top_k": top_k,
            "recall_count": len(output),
            "scores": [item.retrieval_score for item in output],
            "chunk_ids": [item.chunk_id for item in output],
            "evidence_ids": [item.evidence_id for item in output],
        }
        if output is not None
        else {}
    )


class KnowledgeRepository:
    def __init__(self, pool):
        self.pool = pool

    async def check_ready(self, profile: str) -> None:
        """Check the current index without embedding, DDL or publishing any documents."""
        try:
            async with self.pool.connection() as connection, connection.transaction():
                await connection.execute("SET LOCAL statement_timeout = '5s'")
                # Exercise the vector operator and column type even for an empty corpus.
                await connection.execute(
                    "SELECT c.embedding <=> c.embedding FROM knowledge_chunks c LIMIT 0"
                )
                column = await (
                    await connection.execute(
                        "SELECT format_type(atttypid,atttypmod) FROM pg_attribute "
                        "WHERE attrelid='knowledge_chunks'::regclass AND attname='embedding' "
                        "AND NOT attisdropped"
                    )
                ).fetchone()
                if column != ("vector(1024)",):
                    raise KnowledgeError("embedding_profile_mismatch")
                row = await (
                    await connection.execute(
                        "SELECT EXISTS(SELECT 1 FROM knowledge_documents "
                        "WHERE embedding_profile<>%s)",
                        (profile,),
                    )
                ).fetchone()
                if row[0]:
                    raise KnowledgeError("embedding_profile_mismatch")
        except (psycopg.Error, PoolClosed, PoolTimeout):
            raise KnowledgeError("knowledge_index_unavailable") from None

    async def check_hybrid_ready(self) -> None:
        """Check sparse readiness without publishing or changing the index."""
        try:
            async with asyncio.timeout(HYBRID_DATABASE_TIMEOUT_SECONDS):
                async with self.pool.connection() as connection, connection.transaction():
                    await connection.execute("SET TRANSACTION READ ONLY")
                    await connection.execute("SET LOCAL statement_timeout = '5s'")
                    await check_sparse_ready(connection)
        except (psycopg.Error, PoolClosed, PoolTimeout, TimeoutError):
            raise KnowledgeError("knowledge_index_unavailable") from None

    async def is_complete(self, document: Document) -> bool:
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT d.document_version,d.content_hash,d.embedding_profile,d.chunk_count,"
                "count(c.chunk_id) FROM knowledge_documents d LEFT JOIN knowledge_chunks c "
                "ON c.document_id=d.document_id AND c.document_version=d.document_version "
                "WHERE d.document_id=%s GROUP BY d.document_id",
                (document.entry.document_id,),
            )
            row = await cursor.fetchone()
            return row == (
                document.document_version,
                document.content_hash,
                document.embedding_profile,
                len(document.chunks),
                len(document.chunks),
            )

    async def replace(self, document: Document, vectors: list[list[float]]) -> bool:
        vectors = validate_vectors(vectors, len(document.chunks))
        async with self.pool.connection() as connection, connection.transaction():
            await lock_publication(connection)
            # Advisory lock covers first publication too; no lock is held during embedding.
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("knowledge:" + document.entry.document_id,),
            )
            cursor = await connection.execute(
                "SELECT document_version,chunk_count FROM knowledge_documents "
                "WHERE document_id=%s FOR UPDATE",
                (document.entry.document_id,),
            )
            current = await cursor.fetchone()
            if current == (document.document_version, len(document.chunks)):
                cursor = await connection.execute(
                    "SELECT count(*) FROM knowledge_chunks WHERE document_id=%s",
                    (document.entry.document_id,),
                )
                if (await cursor.fetchone())[0] == len(document.chunks):
                    return False
            await connection.execute(
                "DELETE FROM knowledge_chunks WHERE document_id=%s", (document.entry.document_id,)
            )
            await connection.execute(
                "INSERT INTO knowledge_documents(document_id,document_version,content_hash,domain,"
                "source_title,public_source_key,embedding_profile,chunk_count) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(document_id) DO UPDATE SET "
                "document_version=EXCLUDED.document_version,content_hash=EXCLUDED.content_hash,"
                "domain=EXCLUDED.domain,source_title=EXCLUDED.source_title,"
                "public_source_key=EXCLUDED.public_source_key,embedding_profile=EXCLUDED.embedding_profile,"
                "chunk_count=EXCLUDED.chunk_count,updated_at=now()",
                (
                    document.entry.document_id,
                    document.document_version,
                    document.content_hash,
                    document.entry.domain,
                    document.entry.source_title,
                    document.entry.public_source_key,
                    document.embedding_profile,
                    len(document.chunks),
                ),
            )
            for chunk, vector in zip(document.chunks, vectors, strict=True):
                await connection.execute(
                    "INSERT INTO knowledge_chunks(chunk_id,document_id,document_version,ordinal,"
                    "section,page,line_start,line_end,content,content_hash,token_count,"
                    "embedding,search_text) "
                    "VALUES (%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,%s,%s::vector,%s)",
                    (
                        chunk.chunk_id,
                        chunk.document_id,
                        chunk.document_version,
                        chunk.ordinal,
                        chunk.section,
                        chunk.line_start,
                        chunk.line_end,
                        chunk.content,
                        chunk.content_hash,
                        chunk.token_count,
                        str(vector),
                        search_text(document.entry.source_title, chunk.section, chunk.content),
                    ),
                )
            await connection.execute(
                "UPDATE knowledge_index_state SET watermark=watermark+1 WHERE singleton"
            )
            return True

    async def remove(self, document_id: str):
        async with self.pool.connection() as connection, connection.transaction():
            await lock_publication(connection)
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("knowledge:" + document_id,),
            )
            await connection.execute(
                "DELETE FROM knowledge_chunks WHERE document_id=%s", (document_id,)
            )
            cursor = await connection.execute(
                "DELETE FROM knowledge_documents WHERE document_id=%s", (document_id,)
            )
            if cursor.rowcount:
                await connection.execute(
                    "UPDATE knowledge_index_state SET watermark=watermark+1 WHERE singleton"
                )

    @traceable(
        name="dense_search",
        run_type="retriever",
        process_inputs=_dense_trace_inputs(5),
        process_outputs=_dense_trace_outputs(5),
    )
    async def search(self, vector, profile: str, domain: str | None):
        vector = validate_vectors([vector], 1)[0]
        try:
            async with self.pool.connection() as connection, connection.transaction():
                await connection.execute("SET LOCAL statement_timeout = '5s'")
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        "SELECT c.chunk_id,c.document_id,c.document_version,"
                        "c.content_hash,c.content,"
                        "c.section,c.line_start,c.line_end,d.source_title,d.public_source_key,d.domain,"
                        "1-(c.embedding <=> %s::vector) AS retrieval_score "
                        "FROM knowledge_chunks c JOIN knowledge_documents d "
                        "ON c.document_id=d.document_id AND c.document_version=d.document_version "
                        "WHERE d.embedding_profile=%s AND (%s::text IS NULL OR d.domain=%s) "
                        "ORDER BY c.embedding <=> %s::vector,c.chunk_id LIMIT 5",
                        (str(vector), profile, domain, domain, str(vector)),
                    )
                    rows = await cursor.fetchall()
                    await cursor.execute(
                        "SELECT EXISTS(SELECT 1 FROM knowledge_documents "
                        "WHERE embedding_profile<>%s)",
                        (profile,),
                    )
                    if (await cursor.fetchone())["exists"]:
                        raise KnowledgeError("embedding_profile_mismatch")
            return tuple(EvidenceChunk(evidence_id=digest(row["chunk_id"]), **row) for row in rows)
        except psycopg.errors.QueryCanceled:
            raise KnowledgeError("retrieval_timeout") from None
        except psycopg.Error:
            raise KnowledgeError("knowledge_index_unavailable") from None

    async def hybrid_candidates(self, vector, query: str, profile: str, domain: str | None):
        """Read readiness and both filtered rankings from one read-only snapshot."""
        vector = validate_vectors([vector], 1)[0]
        fields = (
            "c.chunk_id,c.document_id,c.document_version,c.content_hash,c.content,"
            "c.section,c.line_start,c.line_end,d.source_title,d.public_source_key,d.domain,"
        )
        source = (
            " FROM knowledge_chunks c JOIN knowledge_documents d "
            "ON c.document_id=d.document_id AND c.document_version=d.document_version "
            "WHERE d.embedding_profile=%s AND (%s::text IS NULL OR d.domain=%s) "
        )
        tie = "c.document_id,c.document_version,c.chunk_id,c.content_hash"
        try:
            async with asyncio.timeout(HYBRID_DATABASE_TIMEOUT_SECONDS):
                async with self.pool.connection() as connection, connection.transaction():
                    await connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                    )
                    await connection.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (f"{HYBRID_DATABASE_TIMEOUT_SECONDS}s",),
                    )
                    watermark = await check_sparse_ready(connection)
                    async with connection.cursor(row_factory=dict_row) as cursor:
                        await cursor.execute(
                            "SELECT EXISTS(SELECT 1 FROM knowledge_documents "
                            "WHERE embedding_profile<>%s)",
                            (profile,),
                        )
                        if (await cursor.fetchone())["exists"]:
                            raise KnowledgeError("embedding_profile_mismatch")
                        dense_chunks = await self._fetch_dense_candidates(
                            cursor,
                            fields=fields,
                            source=source,
                            tie=tie,
                            vector=vector,
                            profile=profile,
                            domain=domain,
                        )
                        sparse_chunks = await self._fetch_sparse_candidates(
                            cursor,
                            fields=fields,
                            source=source,
                            tie=tie,
                            query=query,
                            profile=profile,
                            domain=domain,
                            watermark=watermark,
                        )

            return watermark, dense_chunks, sparse_chunks
        except (TimeoutError, PoolTimeout, psycopg.errors.QueryCanceled):
            raise KnowledgeError("retrieval_timeout") from None
        except (psycopg.Error, PoolClosed):
            raise KnowledgeError("knowledge_index_unavailable") from None

    @staticmethod
    def _convert_rows(rows) -> tuple[EvidenceChunk, ...]:
        return tuple(EvidenceChunk(evidence_id=digest(row["chunk_id"]), **row) for row in rows)

    @traceable(
        name="dense_search",
        run_type="retriever",
        process_inputs=_dense_trace_inputs(10),
        process_outputs=_dense_trace_outputs(10),
    )
    async def _fetch_dense_candidates(
        self,
        cursor,
        *,
        fields: str,
        source: str,
        tie: str,
        vector,
        profile: str,
        domain: str | None,
    ) -> tuple[EvidenceChunk, ...]:
        await cursor.execute(
            "SELECT "
            + fields
            + "1-(c.embedding <=> %s::vector) AS retrieval_score"
            + source
            + "ORDER BY c.embedding <=> %s::vector,"
            + tie
            + " LIMIT 10",
            (str(vector), profile, domain, domain, str(vector)),
        )
        return self._convert_rows(await cursor.fetchall())

    @traceable(
        name="sparse_search",
        run_type="retriever",
        process_inputs=lambda inputs: {
            "top_k": 10,
            "query_length": len(inputs.get("query") or ""),
            "domain": inputs.get("domain"),
            "sparse_ready": True,
            "index_watermark": inputs.get("watermark"),
        },
        process_outputs=lambda output: (
            {
                "top_k": 10,
                "recall_count": len(output),
                "bm25_scores": [item.retrieval_score for item in output],
                "chunk_ids": [item.chunk_id for item in output],
                "evidence_ids": [item.evidence_id for item in output],
            }
            if output is not None
            else {}
        ),
    )
    async def _fetch_sparse_candidates(
        self,
        cursor,
        *,
        fields: str,
        source: str,
        tie: str,
        query: str,
        profile: str,
        domain: str | None,
        watermark: int,
    ) -> tuple[EvidenceChunk, ...]:
        await cursor.execute(
            "SELECT "
            + fields
            + "c.search_text <@> to_bm25query(%s,%s) AS retrieval_score"
            + source
            + "AND c.search_text <@> to_bm25query(%s,%s) < 0 "
            + "ORDER BY retrieval_score,"
            + tie
            + " LIMIT 10",
            (
                query,
                "public." + INDEX_NAME,
                profile,
                domain,
                domain,
                query,
                "public." + INDEX_NAME,
            ),
        )
        return self._convert_rows(await cursor.fetchall())

    async def validate_evidence(self, refs):
        invalid = []
        try:
            async with self.pool.connection() as connection, connection.transaction():
                await connection.execute("SET LOCAL statement_timeout = '5s'")
                for ref in refs:
                    cursor = await connection.execute(
                        "SELECT 1 FROM knowledge_chunks c JOIN knowledge_documents d "
                        "ON c.document_id=d.document_id AND c.document_version=d.document_version "
                        "WHERE c.document_id=%s AND c.document_version=%s AND c.chunk_id=%s "
                        "AND c.content_hash=%s",
                        (ref.document_id, ref.document_version, ref.chunk_id, ref.content_hash),
                    )
                    if await cursor.fetchone() is None:
                        invalid.append(digest(ref.chunk_id))
        except psycopg.Error:
            raise KnowledgeError("knowledge_index_unavailable") from None
        return {"valid": not invalid, "invalid_evidence_ids": invalid}
