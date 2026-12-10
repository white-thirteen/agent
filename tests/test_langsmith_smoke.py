"""Standalone LangSmith addressing, env isolation, and opt-in @traceable smoke test."""

import logging
import os
from pathlib import Path
from uuid import uuid4

import langsmith.address as ls_address
import langsmith.utils as ls_utils
import pytest
from langsmith import Client, traceable
from langsmith.run_helpers import get_current_run_tree

from app.core.config import Settings, configure_langsmith_env


def test_configure_langsmith_env_respects_test_mode_and_only_exports_langsmith_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "AGENT_MODEL_API_KEY=super-secret-model-key",
                "AGENT_DATABASE_URL=postgresql://user:pass@localhost/db",
                "LANGSMITH_TRACING=true",
                "LANGSMITH_API_KEY=ls-secret-test-key",
                "LANGSMITH_ENDPOINT=https://api.smith.langchain.com",
                "LANGSMITH_AGENT_ID=agent",
                "LANGSMITH_AGENT_ENVIRONMENT=local",
                "LANGSMITH_TRACING_SAMPLING_RATE=1.0",
            ]
        ),
        encoding="utf-8",
    )
    for key in (
        "AGENT_MODEL_API_KEY",
        "AGENT_DATABASE_URL",
        "LANGSMITH_TRACING",
        "LANGSMITH_API_KEY",
        "LANGSMITH_ENDPOINT",
        "LANGSMITH_AGENT_ID",
        "LANGSMITH_AGENT_ENVIRONMENT",
        "LANGSMITH_TRACING_SAMPLING_RATE",
        "LANGSMITH_PROJECT",
        "LANGCHAIN_PROJECT",
    ):
        monkeypatch.delenv(key, raising=False)

    # 1) Test mode must NOT export .env LangSmith keys into os.environ.
    test_settings = Settings(_env_file=env_file, app_env="test")
    configure_langsmith_env(test_settings, env_file=env_file)
    assert os.environ.get("LANGSMITH_TRACING") is None
    assert os.environ.get("LANGSMITH_API_KEY") is None

    # 2) Development mode exports only LANGSMITH_*/LANGCHAIN_* without overwriting existing vars.
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", "staging-override")
    dev_settings = Settings(_env_file=env_file, app_env="development")
    configure_langsmith_env(dev_settings, env_file=env_file)
    assert os.environ.get("LANGSMITH_TRACING") == "true"
    assert os.environ.get("LANGSMITH_API_KEY") == "ls-secret-test-key"
    assert os.environ.get("LANGSMITH_AGENT_ID") == "agent"
    assert os.environ.get("LANGSMITH_AGENT_ENVIRONMENT") == "staging-override"
    # Non-LangSmith secrets must NOT be exported into os.environ.
    assert os.environ.get("AGENT_MODEL_API_KEY") is None
    assert os.environ.get("AGENT_DATABASE_URL") is None


def test_agent_address_resolution_without_langsmith_project(monkeypatch: pytest.MonkeyPatch):
    for key in ("LANGSMITH_PROJECT", "LANGCHAIN_PROJECT", "LANGSMITH_SESSION", "LANGCHAIN_SESSION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LANGSMITH_AGENT_ID", "agent")
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", "local")
    ls_utils.get_tracer_project.cache_clear()

    project_name, address = ls_address.resolve_destination()
    assert project_name is None
    assert address == ls_address.agent_address("agent", "local")
    # get_tracer_project() only inspects project/session vars, so it still reports "default".
    assert ls_utils.get_tracer_project() == "default"


def test_opt_in_langsmith_traceable_smoke_upload(caplog: pytest.LogCaptureFixture):
    if os.environ.get("AGENT_RUN_LANGSMITH_SMOKE") != "1":
        pytest.skip("Set AGENT_RUN_LANGSMITH_SMOKE=1 to run live LangSmith smoke upload")

    settings = Settings()
    configure_langsmith_env(settings)
    ls_utils.get_tracer_project.cache_clear()

    assert ls_utils.tracing_is_enabled() is True
    project_name, address = ls_address.resolve_destination()
    assert project_name is None
    assert address == ls_address.agent_address("agent", "local")

    client = Client()
    probe_token = f"smoke-{uuid4().hex[:8]}"
    captured = {}

    @traceable(name="langsmith_v3_smoke", client=client)
    def smoke_step(marker: str) -> dict:
        rt = get_current_run_tree()
        assert rt is not None
        captured["run_id"] = str(rt.id)
        captured["trace_id"] = str(rt.trace_id)
        captured["session_name"] = rt.session_name
        return {"ok": True, "marker": marker}

    with caplog.at_level(logging.WARNING, logger="langsmith.client"):
        result = smoke_step(probe_token)
        assert result == {"ok": True, "marker": probe_token}
        client.flush()

    ingest_errors = [rec.message for rec in caplog.records if "Failed to" in rec.message]
    assert not ingest_errors, f"LangSmith ingest failed: {ingest_errors}"
