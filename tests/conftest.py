# tests/conftest.py
"""Shared pytest fixtures and helpers for the Alcovia tool layer test suite."""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
ACTIONS_LOG_PATH = PROJECT_ROOT / "actions_log.jsonl"


@pytest.fixture()
def client() -> TestClient:
    """Provide a FastAPI TestClient bound to the Alcovia app."""
    return TestClient(app)


@pytest.fixture(autouse=True)
def reset_state(client: TestClient) -> None:
    """Reset in-memory state and truncate actions_log.jsonl before every test."""
    response = client.post("/reset")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "data": {"status": "reset"}}


def call_tool(
    client: TestClient,
    tool_name: str,
    caller_id: str,
    role: str,
    args: dict[str, Any] | None = None,
):
    """Invoke POST /tools/{tool_name} with the standard request envelope."""
    return client.post(
        f"/tools/{tool_name}",
        json={
            "caller_id": caller_id,
            "role": role,
            "args": args if args is not None else {},
        },
    )


def read_action_log() -> list[dict[str, Any]]:
    """Read and parse all entries from actions_log.jsonl at the project root."""
    if not ACTIONS_LOG_PATH.exists():
        return []
    content = ACTIONS_LOG_PATH.read_text(encoding="utf-8").strip()
    if not content:
        return []
    return [json.loads(line) for line in content.splitlines() if line.strip()]
