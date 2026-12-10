"""Public evidence retrieval; identity and scopes are supplied only by trusted callers."""

import asyncio
from collections.abc import Sequence
from time import perf_counter

from langsmith import trace

from app.knowledge.chunking import token_count
from app.knowledge.fusion import fuse
from app.knowledge.models import (
    HybridCandidates,
    HybridSearchResult,
    KnowledgeError,
    RetrievalProfile,
    SearchQuery,
    SearchResult,
    SparseIndexProfile,
    canonical,
    digest,
)
from app.runtime.context import DemoIdentity


def local_rerank_order(
    scores: Sequence[float], identities: Sequence[tuple[str, str, str, str]]
) -> tuple[int, ...]:
    """Return RRF indices with only its first three ordered by raw BGE score."""
    pairs = list(zip(scores, identities, strict=True))
    prefix = sorted(range(min(3, len(pairs))), key=lambda i: (-pairs[i][0], pairs[i][1]))
    return tuple(prefix) + tuple(range(3, len(pairs)))


class VectorRetriever:
    def __init__(self, repository, embeddings, profile: str):
        self.repository = repository
        self.embeddings = embeddings
        self.profile = profile

    async def search(self, query: SearchQuery, *, identity: DemoIdentity) -> SearchResult:
        if "knowledge:read" not in identity.permission_scopes:
            raise KnowledgeError("policy_denied")
        if not query.query.strip() or token_count(query.query) > 512:
            raise ValueError("Query must contain 1..512 cl100k_base tokens")
        started = perf_counter()
        try:
            async with asyncio.timeout(15):
                vector = await self.embeddings.aembed_query(query.query)
                candidates = await self.repository.search(vector, self.profile, query.domain)
        except TimeoutError:
            raise KnowledgeError("retrieval_timeout") from None
        with trace(
            "context_packing",
            run_type="chain",
            inputs={
                "input_candidate_count": len(candidates),
                "requested_top_k": query.top_k,
                "token_budget": 2400,
                "byte_budget": 24 * 1024,
            },
        ) as pack_run:
            selected = []
            context = "[]"
            truncated = False
            for candidate in candidates[: query.top_k]:
                packed = canonical([item.model_dump() for item in [*selected, candidate]])
                if token_count(packed) > 2400 or len(packed.encode("utf-8")) > 24 * 1024:
                    truncated = True
                    continue
                selected.append(candidate)
                context = packed
            packed_tokens = token_count(context)
            pack_run.end(
                outputs={
                    "final_evidence_count": len(selected),
                    "context_tokens": packed_tokens,
                    "token_budget": 2400,
                    "truncated": truncated,
                    "selected_chunk_ids": [item.chunk_id for item in selected],
                }
            )
        return SearchResult(
            status="found" if selected else "empty",
            evidence=tuple(selected),
            embedding_profile=self.profile,
            query_fingerprint=digest(query.query),
            context_tokens=packed_tokens,
            truncated=truncated,
            embedding_request_attempts=1,
            candidate_count=len(candidates),
            elapsed_ms=(perf_counter() - started) * 1000,
            context=context,
        )

    async def validate_evidence(self, refs, *, identity: DemoIdentity):
        if "knowledge:read" not in identity.permission_scopes:
            raise KnowledgeError("policy_denied")
        return await self.repository.validate_evidence(refs)


class HybridCandidateRetriever:
    """Retrieve candidates only; reranking and public Graph wiring are separate tasks."""

    def __init__(self, repository, embeddings, profile: str):
        self.repository = repository
        self.embeddings = embeddings
        self.profile = profile

    async def search(self, query: SearchQuery, *, identity: DemoIdentity) -> HybridCandidates:
        if "knowledge:read" not in identity.permission_scopes:
            raise KnowledgeError("policy_denied")
        if not query.query.strip() or token_count(query.query) > 512:
            raise ValueError("Query must contain 1..512 cl100k_base tokens")
        vector = await self.embeddings.aembed_query(query.query)
        watermark, dense, sparse = await self.repository.hybrid_candidates(
            vector, query.query, self.profile, query.domain
        )
        candidates = fuse(dense, sparse)
        return HybridCandidates(
            status="found" if candidates else "empty",
            embedding_profile=self.profile,
            sparse_profile=SparseIndexProfile().key,
            index_watermark=watermark,
            candidates=candidates,
        )


class HybridRetriever:
    """Fuse, rerank and pack complete evidence under one retrieval deadline."""

    def __init__(self, repository, embeddings, reranker, profile: str, timeout: float):
        from app.knowledge.reranker import BGE_REVISION

        self.candidate_retriever = HybridCandidateRetriever(repository, embeddings, profile)
        self.repository = repository
        self.reranker = reranker
        self.profile = profile
        self.retrieval_profile = RetrievalProfile(
            embedding_profile=profile,
            sparse_profile=SparseIndexProfile().key,
            reranker_revision=BGE_REVISION,
            reranker_tokenizer_revision=BGE_REVISION,
        ).key
        self.timeout = timeout

    async def search(self, query: SearchQuery, *, identity: DemoIdentity) -> HybridSearchResult:
        started = perf_counter()
        try:
            async with asyncio.timeout(self.timeout):
                found = await self.candidate_retriever.search(query, identity=identity)
                candidates = found.candidates
                from app.knowledge.reranker import BGE_REVISION

                rerank_window = min(3, len(candidates))
                score_window = min(max(3, query.top_k), len(candidates))
                rerank_candidates = candidates[:score_window]
                with trace(
                    "bge_reranker",
                    run_type="chain",
                    inputs={
                        "model": "BAAI/bge-reranker-base",
                        "revision": BGE_REVISION,
                        "rerank_order_policy": "rrf-top3-bge-local-v1",
                        "scored_candidate_count": score_window,
                        "rerank_window_size": rerank_window,
                        "before_chunk_ids": [c.scores.chunk_id for c in candidates],
                    },
                ) as rerank_run:
                    scores = (
                        await self.reranker.score(
                            query.query, [c.evidence for c in rerank_candidates]
                        )
                        if rerank_candidates
                        else []
                    )
                    order = local_rerank_order(
                        scores,
                        [
                            (
                                c.scores.document_id,
                                c.scores.document_version,
                                c.scores.chunk_id,
                                c.scores.content_hash,
                            )
                            for c in rerank_candidates
                        ],
                    ) + tuple(range(score_window, len(candidates)))
                    rerank_run.end(
                        outputs={
                            "raw_scores": list(scores),
                            "after_chunk_ids": [candidates[i].scores.chunk_id for i in order],
                            "reordered": list(order) != list(range(len(candidates))),
                        }
                    )
                with trace(
                    "context_packing",
                    run_type="chain",
                    inputs={
                        "input_candidate_count": len(candidates),
                        "requested_top_k": query.top_k,
                        "token_budget": 2400,
                        "byte_budget": 24 * 1024,
                    },
                ) as pack_run:
                    selected = []
                    context = "[]"
                    truncated = False
                    diagnostics = []
                    for index in order:
                        candidate = candidates[index]
                        score = scores[index] if index < score_window else None
                        diagnostics.append(
                            candidate.scores.model_copy(update={"reranker_score": score})
                        )
                        if score is None or len(selected) >= query.top_k:
                            continue
                        evidence = candidate.evidence.model_copy(update={"retrieval_score": score})
                        packed = canonical([item.model_dump() for item in [*selected, evidence]])
                        if token_count(packed) > 2400 or len(packed.encode("utf-8")) > 24 * 1024:
                            truncated = True
                            continue
                        selected.append(evidence)
                        context = packed
                    if candidates and not selected:
                        raise KnowledgeError("retrieval_context_budget_exceeded")
                    packed_tokens = token_count(context)
                    pack_run.end(
                        outputs={
                            "final_evidence_count": len(selected),
                            "context_tokens": packed_tokens,
                            "token_budget": 2400,
                            "truncated": truncated,
                            "selected_chunk_ids": [item.chunk_id for item in selected],
                        }
                    )
                return HybridSearchResult(
                    contract_version=2,
                    mode="hybrid",
                    retrieval_profile=self.retrieval_profile,
                    sparse_profile=found.sparse_profile,
                    index_watermark=found.index_watermark,
                    candidates=tuple(diagnostics),
                    status="found" if selected else "empty",
                    evidence=tuple(selected),
                    embedding_profile=self.profile,
                    query_fingerprint=digest(query.query),
                    context_tokens=packed_tokens,
                    truncated=truncated,
                    embedding_request_attempts=1,
                    candidate_count=len(candidates),
                    elapsed_ms=(perf_counter() - started) * 1000,
                    context=context,
                )
        except TimeoutError:
            raise KnowledgeError("retrieval_timeout") from None

    async def validate_evidence(self, refs, *, identity: DemoIdentity):
        if "knowledge:read" not in identity.permission_scopes:
            raise KnowledgeError("policy_denied")
        return await self.repository.validate_evidence(refs)
