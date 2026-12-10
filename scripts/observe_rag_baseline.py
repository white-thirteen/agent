"""Offline Hybrid RAG quality, timing, and context-engineering baseline observer."""

import argparse
import asyncio
import json
import logging
import math
import statistics
import uuid
from pathlib import Path

import httpx
import uvicorn
from langchain_core.messages import (
    ToolMessage,
    message_to_dict,
)
from langchain_core.tracers.langchain import wait_for_all_tracers
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langsmith import RunTree

from app.core.config import Settings, configure_langsmith_env
from app.infrastructure.checkpoint import checkpoint_serializer, open_checkpoint_pool
from app.infrastructure.postgres import open_pool, validate_test_target
from app.knowledge.embedding import create_embeddings
from app.knowledge.models import SearchQuery
from app.knowledge.repository import KnowledgeRepository
from app.knowledge.reranker import BGEReranker
from app.knowledge.retriever import HybridRetriever
from app.main import create_app
from app.runtime.context import DemoIdentity
from app.runtime.model_gateway import ModelGateway

FIXTURE_PATH = Path("docs/v2/v2-01/evidence/v2-01-task132-evidence/fixture.json")


def _dcg(grades: list[int]) -> float:
    return sum((2**g - 1) / math.log2(idx + 2) for idx, g in enumerate(grades))


def _eval_ranking(ranked_ids: list[str], qrel: dict[str, int], k: int) -> tuple[float, float]:
    positives = {cid for cid, g in qrel.items() if g > 0}
    if not positives:
        return 0.0, 0.0
    top = ranked_ids[:k]
    hits = sum(1 for cid in top if cid in positives)
    recall = hits / len(positives)
    ideal = sorted((g for g in qrel.values() if g > 0), reverse=True)[:k]
    idcg = _dcg(ideal)
    ndcg = _dcg([qrel.get(cid, 0) for cid in top]) / idcg if idcg > 0 else 0.0
    return recall, ndcg


async def observe_quality_and_timings(settings: Settings) -> dict:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    questions = fixture["questions"]
    qrels = fixture["qrels"]

    runs: dict[str, dict] = {}
    orig_post, orig_patch = RunTree.post, RunTree.patch

    def spy_post(self, *args, **kwargs):
        runs[str(self.id)] = {
            "id": str(self.id),
            "name": self.name,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "inputs": self.inputs,
            "outputs": self.outputs,
            "metadata": dict(self.extra.get("metadata", {})),
        }
        return orig_post(self, *args, **kwargs)

    def spy_patch(self, *args, **kwargs):
        entry = runs.setdefault(str(self.id), {"id": str(self.id)})
        entry.update(
            {
                "name": self.name,
                "end_time": self.end_time,
                "inputs": self.inputs,
                "outputs": self.outputs,
                "metadata": dict(self.extra.get("metadata", {})),
            }
        )
        return orig_patch(self, *args, **kwargs)

    RunTree.post, RunTree.patch = spy_post, spy_patch
    pool = await open_pool(settings)
    emb = create_embeddings(settings)
    reranker = BGEReranker(settings)
    await emb.initialize()
    await reranker.initialize()

    stage_names = (
        "query_embedding",
        "dense_search",
        "sparse_search",
        "rrf_fusion",
        "bge_reranker",
        "context_packing",
    )
    timings: dict[str, list[float]] = {name: [] for name in stage_names}
    metrics_agg = {
        stage: {"recall_3": [], "ndcg_3": [], "recall_10": [], "ndcg_10": []}
        for stage in ("dense", "sparse", "rrf", "bge")
    }
    packing_cov: list[float] = []
    truncated_count = 0
    sparse_unique_positive_q = 0
    bge_reordered_q = 0
    rank_samples: list[dict] = []

    try:
        async with pool.connection() as conn:
            db_name = (await (await conn.execute("SELECT current_database()")).fetchone())[0]
            db_chunk_ids = {
                r[0]
                for r in await (
                    await conn.execute("SELECT chunk_id FROM knowledge_chunks")
                ).fetchall()
            }
            db_doc_count = (
                await (await conn.execute("SELECT count(*) FROM knowledge_documents")).fetchone()
            )[0]

        all_pos_cids = {cid for m in qrels.values() for cid, grade in m.items() if grade > 0}
        missing_pos_cids = sorted(all_pos_cids - db_chunk_ids)

        retriever = HybridRetriever(KnowledgeRepository(pool), emb, reranker, emb.profile.key, 30.0)
        identity = DemoIdentity("dev-user", frozenset({"knowledge:read"}))
        unanswerable_ids = []
        for q in questions:
            qid, text = q["id"], q["text"]
            raw_qrel = qrels.get(qid, {})
            # Only evaluate positive qrels that actually exist in the target corpus.
            qrel = {cid: g for cid, g in raw_qrel.items() if cid in db_chunk_ids}
            if not any(g > 0 for g in qrel.values()):
                unanswerable_ids.append(qid)
                continue
            runs.clear()
            res = await retriever.search(SearchQuery(query=text, top_k=3), identity=identity)
            wait_for_all_tracers()

            by_name = {r.get("name"): r for r in runs.values() if r.get("name") in stage_names}
            for name in stage_names:
                r = by_name.get(name)
                if r and r.get("start_time") and r.get("end_time"):
                    timings[name].append((r["end_time"] - r["start_time"]).total_seconds() * 1000)

            dense_ids = list(
                (by_name.get("dense_search") or {}).get("outputs", {}).get("chunk_ids", [])
            )
            sparse_ids = list(
                (by_name.get("sparse_search") or {}).get("outputs", {}).get("chunk_ids", [])
            )
            rrf_ids = list(
                (by_name.get("bge_reranker") or {}).get("inputs", {}).get("before_chunk_ids", [])
            )
            bge_ids = list(
                (by_name.get("bge_reranker") or {}).get("outputs", {}).get("after_chunk_ids", [])
            )
            packed_ids = [e.chunk_id for e in res.evidence]
            if res.truncated:
                truncated_count += 1

            positives = {cid for cid, g in qrel.items() if g > 0}
            if (set(sparse_ids) & positives) - set(dense_ids):
                sparse_unique_positive_q += 1
            if by_name.get("bge_reranker", {}).get("outputs", {}).get("reordered"):
                bge_reordered_q += 1

            for stage, ids in (
                ("dense", dense_ids),
                ("sparse", sparse_ids),
                ("rrf", rrf_ids),
                ("bge", bge_ids),
            ):
                r3, n3 = _eval_ranking(ids, qrel, 3)
                r10, n10 = _eval_ranking(ids, qrel, 10)
                metrics_agg[stage]["recall_3"].append(r3)
                metrics_agg[stage]["ndcg_3"].append(n3)
                metrics_agg[stage]["recall_10"].append(r10)
                metrics_agg[stage]["ndcg_10"].append(n10)

            cov, _ = _eval_ranking(packed_ids, qrel, 3)
            packing_cov.append(cov)

            if len(rank_samples) < 3 or by_name.get("bge_reranker", {}).get("outputs", {}).get(
                "reordered"
            ):
                if len(rank_samples) < 5:
                    rank_samples.append(
                        {
                            "qid": qid,
                            "dense_top3": dense_ids[:3],
                            "sparse_top3": sparse_ids[:3],
                            "rrf_top3": rrf_ids[:3],
                            "bge_top3": bge_ids[:3],
                            "packed_top3": packed_ids,
                            "reordered": bool(
                                by_name.get("bge_reranker", {}).get("outputs", {}).get("reordered")
                            ),
                        }
                    )
    finally:
        RunTree.post, RunTree.patch = orig_post, orig_patch
        await reranker.aclose()
        await emb.aclose()
        await pool.close()

    def summarize_ms(vals: list[float]) -> dict:
        if not vals:
            return {}
        return {
            "count": len(vals),
            "cold_first_ms": round(vals[0], 2),
            "warm_mean_ms": round(statistics.mean(vals[1:]), 2)
            if len(vals) > 1
            else round(vals[0], 2),
            "warm_median_ms": round(statistics.median(vals[1:]), 2)
            if len(vals) > 1
            else round(vals[0], 2),
            "max_ms": round(max(vals), 2),
        }

    return {
        "boundary": {
            "database": db_name,
            "sample_count": len(packing_cov),
            "statistical_basis": "isolated_test_corpus_multi_question_baseline",
        },
        "corpus": {
            "database": db_name,
            "documents_in_db": db_doc_count,
            "chunks_in_db": len(db_chunk_ids),
            "total_questions": len(questions),
            "evaluated_answerable_questions": len(packing_cov),
            "excluded_unanswerable_or_unmatched": unanswerable_ids,
            "positive_qrel_cids_total": len(all_pos_cids),
            "missing_positive_qrel_cids": missing_pos_cids,
        },
        "timings_ms": {k: summarize_ms(v) for k, v in timings.items()},
        "quality": {
            stage: {k: round(statistics.mean(v), 4) for k, v in vals.items()}
            for stage, vals in metrics_agg.items()
        },
        "context_packing": {
            "evidence_coverage_at_3": round(statistics.mean(packing_cov), 4),
            "truncated_count": truncated_count,
        },
        "observations": {
            "sparse_unique_positive_questions": sparse_unique_positive_q,
            "bge_reordered_questions": bge_reordered_q,
        },
        "rank_samples": rank_samples,
    }


async def observe_context_and_cache(settings: Settings) -> dict:
    llm_calls: list[dict] = []
    orig_call = ModelGateway._call

    async def spy_call(self, runnable, messages, *, context, model_usage, structured):
        res = await orig_call(
            self,
            runnable,
            messages,
            context=context,
            model_usage=model_usage,
            structured=structured,
        )
        msg = res.message
        resp_meta = getattr(msg, "response_metadata", {}) or {}
        token_usage = resp_meta.get("token_usage") or {}
        usage_meta = getattr(msg, "usage_metadata", {}) or {}
        input_details = usage_meta.get("input_token_details") or {}
        prompt_details = token_usage.get("prompt_tokens_details") or {}
        cache_hit = (
            token_usage.get("prompt_cache_hit_tokens")
            or input_details.get("cache_read")
            or prompt_details.get("cached_tokens")
            or 0
        )
        inp = res.usage.input_tokens or 0
        out = res.usage.output_tokens or 0
        cache_miss = token_usage.get("prompt_cache_miss_tokens")
        if cache_miss is None and inp:
            cache_miss = max(0, inp - cache_hit)
        llm_calls.append(
            {
                "agent": context.agent_type.value,
                "structured": structured,
                "msg_count": len(messages),
                "input_tokens": inp,
                "output_tokens": out,
                "cache_hit_tokens": cache_hit,
                "cache_miss_tokens": cache_miss,
                "cache_hit_rate": round(cache_hit / inp, 4) if inp else 0.0,
            }
        )
        return res

    ModelGateway._call = spy_call
    conv_id = f"v3-ctx-baseline-{uuid.uuid4().hex[:8]}"
    app = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18001, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:18001", timeout=120.0, trust_env=False
        ) as client:
            for _ in range(120):
                await asyncio.sleep(0.5)
                try:
                    if (await client.get("/health")).status_code == 200:
                        break
                except Exception:
                    pass
            async with client.stream(
                "POST",
                "/agent/chat",
                json={
                    "user_id": "dev-user",
                    "conversation_id": conv_id,
                    "message": "聊天可以直接批准退款吗？",
                },
            ) as resp:
                await resp.aread()
            wait_for_all_tracers()
    finally:
        ModelGateway._call = orig_call
        server.should_exit = True
        await task

    # Inspect persisted checkpoint state sizes (read-only)
    cp_pool = await open_checkpoint_pool(settings)
    state_sizes = {}
    msg_stats: dict[str, dict[str, int]] = {}
    dup_evidence = {}
    try:
        saver = AsyncPostgresSaver(cp_pool, serde=checkpoint_serializer())
        # Find thread_id from sessions
        pool = await open_pool(settings)
        try:
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT thread_id FROM sessions WHERE user_id=%s AND conversation_id=%s",
                        ("dev-user", conv_id),
                    )
                ).fetchone()
                thread_id = str(row[0]) if row else None
        finally:
            await pool.close()

        if thread_id:
            tuples = [t async for t in saver.alist({"configurable": {"thread_id": thread_id}})]
            # Latest parent checkpoint + latest child knowledge checkpoint
            for t in tuples[:5]:
                vals = t.checkpoint.get("channel_values", {})
                if "retrieval_observation" in vals:
                    for key in (
                        "messages",
                        "call_records",
                        "retrieval_observation",
                        "evidence_assessment",
                    ):
                        if key in vals:
                            encoded = json.dumps(
                                [message_to_dict(m) for m in vals[key]]
                                if key == "messages"
                                else vals[key],
                                ensure_ascii=False,
                                default=str,
                            ).encode("utf-8")
                            state_sizes[key] = len(encoded)
                    for m in vals.get("messages", []):
                        mtype = type(m).__name__
                        entry = msg_stats.setdefault(mtype, {"count": 0, "bytes": 0})
                        entry["count"] += 1
                        entry["bytes"] += len(
                            json.dumps(message_to_dict(m), ensure_ascii=False).encode("utf-8")
                        )
                    obs = vals.get("retrieval_observation") or {}
                    ev_bytes = len(
                        json.dumps(obs.get("evidence", []), ensure_ascii=False).encode("utf-8")
                    )
                    ctx_str_bytes = len((obs.get("context") or "").encode("utf-8"))
                    cand_bytes = len(
                        json.dumps(obs.get("candidates", []), ensure_ascii=False).encode("utf-8")
                    )
                    tool_msg_bytes = sum(
                        len((m.content or "").encode("utf-8"))
                        for m in vals.get("messages", [])
                        if isinstance(m, ToolMessage)
                    )
                    dup_evidence = {
                        "tool_message_content_bytes": tool_msg_bytes,
                        "obs_evidence_bytes": ev_bytes,
                        "obs_context_str_bytes": ctx_str_bytes,
                        "obs_candidates_bytes": cand_bytes,
                        "note": (
                            "ToolMessage contains evidence[] and context; "
                            "assess/draft HumanMessage repeats evidence[]; "
                            "call_records stores full ToolExecutionResult"
                        ),
                    }
                    break
    finally:
        await cp_pool.close()

    from psycopg.conninfo import conninfo_to_dict

    db_label = (
        conninfo_to_dict(settings.database_url.get_secret_value()).get("dbname", "unknown")
        if settings.database_url is not None
        else "unknown"
    )
    return {
        "boundary": {
            "database": db_label,
            "sample_count": 1,
            "statistical_basis": "single_request_observation_not_stable_average",
        },
        "llm_calls": llm_calls,
        "knowledge_state_sizes_bytes": state_sizes,
        "message_stats_by_type": msg_stats,
        "duplicate_evidence_bytes": dup_evidence,
    }


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Observe V4 RAG quality, timing, and context baselines."
    )
    parser.add_argument(
        "--mode",
        choices=("quality", "context", "all"),
        default="quality",
        help=(
            "quality: 18-doc/22-query test DB baseline; "
            "context: single-request LLM/State/KV observation; all: both"
        ),
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    settings = Settings()
    configure_langsmith_env(settings)
    if settings.test_database_url is None:
        raise ValueError("AGENT_TEST_DATABASE_URL is required for isolated baseline observation")
    validate_test_target(settings.test_database_url, settings.database_url)
    test_settings = settings.model_copy(update={"database_url": settings.test_database_url})
    output: dict = {}
    if args.mode in ("quality", "all"):
        output["quality_and_timings"] = await observe_quality_and_timings(test_settings)
    if args.mode in ("context", "all"):
        output["context_and_cache"] = await observe_context_and_cache(test_settings)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    from scripts import run_async

    raise SystemExit(run_async(main()))
