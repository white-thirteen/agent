# V7-03 第十轮 Codex 独立只读审查结果

- **审查时间**：2026-12-13
- **审查工具**：OpenAI Codex CLI `v0.175.0`
- **模型 / 推理等级**：`gpt-6.1-terra` / `high`
- **沙盒模式**：`read-only`（`approval: never`，`--strict-config`）
- **独立复审 Session ID**：`01a26dd6-096a-7301-b455-ff903e804a27`（与第一阶段实施 Session `01a26dcf-abc6-77f0-8f5c-8cb7672464f1` 完全隔离）
- **审查输入提示词**：`docs/v7/v7-03-codex-design-review-prompt-round10.md`
- **审查目标文档**：`docs/v7/v7-03-append-only-history-and-epoch-design.md`

---

**FAIL — the implementation gate is not reached.** The revised design addresses the substance of the five round 9 findings, but its recovery diagram contradicts the normative recovery matrix in a way that could direct an implementer to overwrite a committed adoption outcome. The proposed encoder and recovery paths are also not implemented, so their prescribed vectors and crash behavior cannot yet be verified end to end.

### Round 9 findings

| Finding | Closure status | Evidence and limits |
|---|---|---|
| **R9-01: Enum dispatch and serialization** | **Design corrected; end-to-end proof pending** | [Design:406](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:406) puts `Enum` before `str` and `int`; [design:420](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:420) specifies distinct `TaskStatus.COMPLETED` and string encodings. I verified the installed serializer returns the actual `TaskStatus.COMPLETED` with its type and equality preserved. The design gives structured encoding vectors, but no implemented canonical encoder or independently verified final UTF-8 byte/digest vectors exist. The serializer emitted a warning that unregistered-type deserialization will be blocked in a future version. |
| **R9-02: NFC collisions and ordering** | **Closed at design level; implementation tests pending** | [Design:415](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:415) rejects normalized key collisions; [design:417](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:417) does the same for channels. Both insertion orders and collision-free order invariance are required vectors at [design:420](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:420). They cannot yet be run against the proposed encoder. |
| **R9-03: Message projection** | **Closed at design level; full vector proof pending** | The installed `model_fields` exactly match the three lists in [design:416](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:416). The design requires all declared fields, exact classes, rejection of extra fields and unsupported values, and nondefault-field vectors. I verified selected nondefault `HumanMessage` and `AIMessage` instances and a `RemoveMessage` round-trip through real `JsonPlusSerializer`; an extra field also survives the serializer, confirming why the proposed explicit rejection matters. I did not test every field or unknown subclass against an encoder, which does not yet exist. |
| **R9-04: Approval pause recovery** | **Matrix corrected; document consistency remains open** | [Design:445](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:445) specifies association checks, reservation confirmation, bind-or-verify, fenced old-run convergence, re-entry, conflict handling, and explicit resume with the original task. The existing runtime has corresponding inspection, reservation and binding call sites at [agent_runtime.py:1426](/D:/py/agent-project/agent/app/runtime/agent_runtime.py:1426). The proposed fenced recovery and repeated-crash behavior remain untested, and the diagram conflicts with this matrix as described below. |
| **R9-05: Persistent UNKNOWN barrier** | **Closed at design level; fault tests pending** | [Design:355](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:355) requires `UNKNOWN` before terminal publication and readback after an ambiguous barrier write; [design:356](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:356) requires an enqueue result and monotonic conditional update. [Design:359](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:359) keeps the durable diagnostic separate from the 13-field RunView. Current [subscription.py:18](/D:/py/agent-project/agent/app/streaming/subscription.py:18) returns `None`, so this remains planned behavior. |

### New finding

**R10-01 — P2: Recovery diagram routes the failed-outcome action through the HITL branch.**

- **Trigger:** Adoption TX #2 has committed, and the crashed run has a valid persisted approval interrupt.
- **Evidence:** In the Mermaid alternative at [design:616](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:616), the no-HITL branch has no action before the next `else`. The instruction to set the old run to `FAILED / COMMITTED` appears *after* the HITL branch’s `else`, binding it to that branch. This conflicts with [design:445](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:445), which requires `WAITING_APPROVAL / COMMITTED` for a valid association.
- **Impact:** Following the diagram can mark a valid approval pause failed, while leaving the no-HITL branch without its required convergence action. That undermines the stated old-run and resume contract.
- **Minimal correction:** Move the `FAILED / COMMITTED` action under the no-HITL alternative, before the HITL `else`; keep the HITL branch’s bind/verify and `WAITING_APPROVAL / COMMITTED` convergence separate. Recheck the exception branch against preservation of already committed adoption fields.

I found no new P1 in the portions reviewed. The DDL includes the documented SSE values at [design:228](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:228), and the design identifies round 9’s replaced rules at [design:696](/D:/py/agent-project/agent/docs/v7/v7-03-append-only-history-and-epoch-design.md:696). This review did **not** establish whole-document consistency or exhaustively prove V6/V7-02 compatibility, fencing, or concurrency: [STATE.md:3](/D:/py/agent-project/agent/docs/STATE.md:3) records V7-02 as frozen and V7-03 as unimplemented, while the relevant fencing and recovery behavior are design proposals.

I performed read-only source and document inspection and in-memory `.venv` serializer checks; I did not run PostgreSQL, concurrency, fault-injection, or application tests. No files, database state, or Git state were modified. Fix R10-01 and independently recheck the complete recovery/state-machine presentation before treating the design as ready for implementation.
