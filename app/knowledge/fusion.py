"""Fuse route rankings without mixing their native score scales."""

from langsmith import traceable
from langsmith.run_helpers import get_current_run_tree

from app.knowledge.models import HybridCandidate, RankedScore, RetrievalCandidate


def _rrf_inputs(inputs: dict) -> dict:
    dense = inputs.get("dense") or ()
    sparse = inputs.get("sparse") or ()
    return {
        "dense_count": len(dense),
        "sparse_count": len(sparse),
        "rrf_k": 60,
        "total_input_count": len(dense) + len(sparse),
        "dense_chunk_ids": [item.chunk_id for item in dense],
        "sparse_chunk_ids": [item.chunk_id for item in sparse],
    }


def _rrf_outputs(output) -> dict:
    if output is None:
        return {}
    return {
        "fused_count": len(output),
        "ranked_results": [
            {
                "rank": idx,
                "chunk_id": item.scores.chunk_id,
                "rrf_score": item.scores.rrf_score,
                "dense_rank": item.scores.dense.rank if item.scores.dense else None,
                "sparse_rank": item.scores.sparse.rank if item.scores.sparse else None,
            }
            for idx, item in enumerate(output, 1)
        ],
    }


@traceable(
    name="rrf_fusion",
    run_type="chain",
    process_inputs=_rrf_inputs,
    process_outputs=_rrf_outputs,
)
def fuse(dense, sparse):
    entries = {}
    for route, rows in (("dense", dense), ("sparse", sparse)):
        for rank, evidence in enumerate(rows, 1):
            key = (
                evidence.document_id,
                evidence.document_version,
                evidence.chunk_id,
                evidence.content_hash,
            )
            if key not in entries:
                entries[key] = {"evidence": evidence, "dense": None, "sparse": None}
            entries[key][route] = RankedScore(rank=rank, score=evidence.retrieval_score)
    if rt := get_current_run_tree():
        overlap = len(dense) + len(sparse) - len(entries)
        rt.metadata.update(
            {
                "dedup_count": overlap,
                "overlap_count": overlap,
                "dense_only_count": len(dense) - overlap,
                "sparse_only_count": len(sparse) - overlap,
                "unique_candidate_count": len(entries),
            }
        )
    result = []
    for key, entry in entries.items():
        score = sum(1 / (60 + item.rank) for item in (entry["dense"], entry["sparse"]) if item)
        result.append(
            (
                key,
                HybridCandidate(
                    evidence=entry["evidence"],
                    scores=RetrievalCandidate(
                        document_id=key[0],
                        document_version=key[1],
                        chunk_id=key[2],
                        content_hash=key[3],
                        dense=entry["dense"],
                        sparse=entry["sparse"],
                        rrf_score=score,
                    ),
                ),
            )
        )
    result.sort(key=lambda item: (-item[1].scores.rrf_score, item[0]))
    return tuple(item[1] for item in result[:10])
