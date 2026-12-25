# V7-03 round 20 independent read-only review

Use a fresh independent read-only session. Each tool call must output exactly one contiguous interval. Do not combine intervals, truncate evidence, or spawn nested agents. No external CLI banner proof is required in sandbox. Read all design segments and all 51 files, with source segments at most 80 lines.

## Design segments
Total lines: 1454

- 1-25: 2881 bytes
- 26-50: 1720 bytes
- 51-75: 1094 bytes
- 76-100: 2355 bytes
- 101-125: 3418 bytes
- 126-150: 5911 bytes
- 151-175: 1922 bytes
- 176-200: 2089 bytes
- 201-225: 2008 bytes
- 226-250: 2218 bytes
- 251-275: 1797 bytes
- 276-300: 1588 bytes
- 301-325: 1829 bytes
- 326-350: 2237 bytes
- 351-375: 1215 bytes
- 376-400: 1724 bytes
- 401-425: 1347 bytes
- 426-450: 1241 bytes
- 451-475: 2606 bytes
- 476-500: 1252 bytes
- 501-525: 2136 bytes
- 526-550: 4866 bytes
- 551-575: 2854 bytes
- 576-600: 2120 bytes
- 601-625: 1895 bytes
- 626-650: 2269 bytes
- 651-675: 3817 bytes
- 676-700: 5325 bytes
- 701-725: 4992 bytes
- 726-750: 4929 bytes
- 751-775: 5219 bytes
- 776-800: 6863 bytes
- 801-825: 3900 bytes
- 826-850: 4498 bytes
- 851-875: 5706 bytes
- 876-900: 6280 bytes
- 901-925: 4399 bytes
- 926-950: 6284 bytes
- 951-975: 3905 bytes
- 976-1000: 5969 bytes
- 1001-1025: 2597 bytes
- 1026-1050: 2509 bytes
- 1051-1075: 3845 bytes
- 1076-1100: 3848 bytes
- 1101-1125: 4160 bytes
- 1126-1150: 3103 bytes
- 1151-1175: 4161 bytes
- 1176-1200: 1668 bytes
- 1201-1225: 1925 bytes
- 1226-1250: 1564 bytes
- 1251-1275: 1821 bytes
- 1276-1300: 1449 bytes
- 1301-1325: 1695 bytes
- 1326-1350: 3328 bytes
- 1351-1375: 2510 bytes
- 1376-1400: 2236 bytes
- 1401-1425: 2932 bytes
- 1426-1450: 4610 bytes
- 1451-1454: 687 bytes

## 51 files

- 1. `app/runtime/agent_runtime.py`: 1855 lines
- 2. `app/runtime/models.py`: 115 lines
- 3. `app/runtime/context.py`: 71 lines
- 4. `app/runtime/refund_checkpoint.py`: 185 lines
- 5. `app/graph/state.py`: 127 lines
- 6. `app/graph/specialists/refund/builder.py`: 919 lines
- 7. `app/domain/refunds.py`: 437 lines
- 8. `app/tools/implementations/refunds.py`: 250 lines
- 9. `app/tools/policy.py`: 200 lines
- 10. `app/tools/executor.py`: 798 lines
- 11. `app/workflows/approvals.py`: 406 lines
- 12. `app/infrastructure/checkpoint.py`: 81 lines
- 13. `migrations/001_sessions.sql`: 7 lines
- 14. `migrations/002_deferred_thread_uniqueness.sql`: 5 lines
- 15. `migrations/003_demo_orders.sql`: 12 lines
- 16. `migrations/004_refund_approvals.sql`: 59 lines
- 17. `migrations/005_approval_subject_constraint.sql`: 6 lines
- 18. `migrations/006_knowledge_vectors.sql`: 34 lines
- 19. `migrations/007_knowledge_sparse.sql`: 12 lines
- 20. `migrations/008_context_archive.sql`: 19 lines
- 21. `migrations/009_context_compaction.sql`: 38 lines
- 22. `migrations/010_context_revision.sql`: 15 lines
- 23. `migrations/011_preference_control.sql`: 14 lines
- 24. `app/infrastructure/sessions.py`: 59 lines
- 25. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/aio.py`: 791 lines
- 26. `.venv/Lib/site-packages/langgraph/checkpoint/postgres/__init__.py`: 677 lines
- 27. `app/streaming/subscription.py`: 64 lines
- 28. `app/streaming/events.py`: 44 lines
- 29. `app/streaming/formatter.py`: 20 lines
- 30. `app/streaming/response.py`: 19 lines
- 31. `app/api/routes/agent.py`: 97 lines
- 32. `app/services/agent_service.py`: 104 lines
- 33. `app/knowledge/embedding.py`: 228 lines
- 34. `app/knowledge/fusion.py`: 91 lines
- 35. `app/knowledge/retriever.py`: 260 lines
- 36. `app/knowledge/reranker.py`: 136 lines
- 37. `app/graph/specialists/knowledge/context_builder.py`: 189 lines
- 38. `app/graph/specialists/knowledge/builder.py`: 655 lines
- 39. `app/context/profiles.py`: 449 lines
- 40. `app/context/builder.py`: 142 lines
- 41. `app/context/models.py`: 146 lines
- 42. `app/runtime/model_gateway.py`: 605 lines
- 43. `app/graph/nodes/supervisor.py`: 257 lines
- 44. `docs/v7/v7-01-prompt-profile-and-kv-cache-design.md`: 293 lines
- 45. `docs/STATE.md`: 277 lines
- 46. `app/context/archive_store.py`: 105 lines
- 47. `app/context/compaction.py`: 212 lines
- 48. `app/context/maintenance.py`: 473 lines
- 49. `app/context/manager.py`: 599 lines
- 50. `app/context/migration.py`: 65 lines
- 51. `app/context/repository.py`: 781 lines

## Review contract

Assess the migration SQL, identity proof, cross-generation keys, transaction ordering, all 39 fault scenarios, SSE seven-hop flow and whitelist, all Saver methods, Mermaid nesting and reconcile-binding-v1 vector.
Separate STATIC_DESIGN_VERIFIED, SOURCE_CONTRACT_VERIFIED and IMPLEMENTATION_NOT_VERIFIED. Report PASS or FAIL for static design and source contract and count P1/P2/P3 findings. If not performed, real PostgreSQL 012 migration, triggers and all 39 dual-instance fault injections remain IMPLEMENTATION_NOT_VERIFIED.
Produce 12 global regression rows with eight columns: check / design section / source / reading range / invariant / evidence / result / unresolved issue. Cite exact files and lines.
