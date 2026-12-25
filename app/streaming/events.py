"""Public SSE event envelope; individual payload schemas will evolve with the graph."""

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

EventType = Literal["token", "status", "done", "error", "workflow_paused", "workflow_resumed"]


class StreamEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: EventType
    data: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    kind: EventType
    run_id: str
    task_id: str
    sequence: int
    data: dict

    def __post_init__(self):
        status = self.data.get("context_commit_status")
        reconcilable = self.data.get("reconcilable")
        invalid = (
            (
                self.kind not in ("error", "done")
                and ("context_commit_status" in self.data or "reconcilable" in self.data)
            )
            or (reconcilable is not None and type(reconcilable) is not bool)
            or (status is not None and not isinstance(status, str))
            or (reconcilable is True and status != "PENDING")
            or (status == "PENDING" and reconcilable is not True)
            or (
                self.kind == "done"
                and status == "PENDING"
                and str(self.data.get("run_status")) != "failed"
            )
        )
        if invalid:
            raise ValueError("Invalid reconcilable SSE event payload")

    def public_event(self) -> StreamEvent:
        fields = {
            "status": {"run_status", "task_status", "code", "snapshot", "view"},
            "token": {"content", "sources"},
            "error": {"code", "message", "usage_complete", "context_commit_status", "reconcilable"},
            "done": {"run_status", "task_status", "context_commit_status", "reconcilable"},
            "workflow_paused": {"application_id", "approval_id", "reason"},
            "workflow_resumed": {"previous_run_id"},
        }
        return StreamEvent(
            event=self.kind,
            data={
                **{key: value for key, value in self.data.items() if key in fields[self.kind]},
                "run_id": self.run_id,
                "task_id": self.task_id,
                "workflow_id": self.task_id,
                "sequence": self.sequence,
            },
        )
