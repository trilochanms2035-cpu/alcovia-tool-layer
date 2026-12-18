# tests/test_sample_calls.py
"""Contract tests for GET /tools, data/sample_calls.json, and validation errors."""

import json

from conftest import DATA_DIR, call_tool

EXPECTED_TOOLS = {
    "list_students",
    "get_roadmap",
    "list_sessions",
    "get_progress",
    "search_faqs",
    "reschedule_session",
    "escalate_to_coach",
    "log_feedback",
}


def test_get_tools_returns_all_eight_definitions(client) -> None:
    response = client.get("/tools")
    assert response.status_code == 200

    body = response.json()
    assert "tools" in body
    tools_list = body["tools"]
    assert len(tools_list) == 8
    assert {tool["name"] for tool in tools_list} == EXPECTED_TOOLS

    for tool in tools_list:
        assert isinstance(tool["name"], str) and tool["name"]
        assert isinstance(tool["description"], str) and len(tool["description"]) > 20
        params = tool["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        assert isinstance(params["required"], list)
        assert params["additionalProperties"] is False
        assert "$defs" not in params


def test_sample_calls_json_behavior(client) -> None:
    sample_path = DATA_DIR / "sample_calls.json"
    raw = json.loads(sample_path.read_text(encoding="utf-8"))
    calls = raw if isinstance(raw, list) else raw.get("calls", raw.get("examples", []))
    assert len(calls) > 0

    for idx, entry in enumerate(calls):
        tool_name = (
            entry.get("tool")
            or entry.get("tool_name")
            or entry.get("name")
            or str(entry.get("endpoint", "")).removeprefix("/tools/")
        )
        assert tool_name in EXPECTED_TOOLS, (
            f"Unexpected tool in sample_calls[{idx}]: {entry}"
        )

        request_body = entry.get("request") or {
            "caller_id": entry["caller_id"],
            "role": entry["role"],
            "args": entry.get("args", {}),
        }

        response = client.post(f"/tools/{tool_name}", json=request_body)
        expected_ok = entry.get("expected_ok", entry.get("ok", True))

        if expected_ok:
            assert response.status_code == 200, (
                f"sample_calls[{idx}] failed: {response.text}"
            )
            payload = response.json()
            assert payload["ok"] is True
            assert isinstance(payload["data"], dict)
            for expected_key in entry.get("expected_keys", []):
                assert expected_key in payload["data"]
        else:
            assert response.status_code in (400, 403, 404)
            payload = response.json()
            assert payload["ok"] is False
            assert "error" in payload
            assert "detail" not in payload


def test_malformed_json_returns_400_envelope(client) -> None:
    response = client.post(
        "/tools/list_students",
        content=b"{not-valid-json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "invalid_request"
    assert "detail" not in body


def test_missing_caller_id_and_role_return_400_envelope(client) -> None:
    missing_caller = client.post(
        "/tools/list_students",
        json={"role": "teen", "args": {}},
    )
    assert missing_caller.status_code == 400
    assert missing_caller.json()["ok"] is False
    assert missing_caller.json()["error"]["code"] == "invalid_request"
    assert "detail" not in missing_caller.json()

    missing_role = client.post(
        "/tools/list_students",
        json={"caller_id": "ST001", "args": {}},
    )
    assert missing_role.status_code == 400
    assert missing_role.json()["ok"] is False
    assert missing_role.json()["error"]["code"] == "invalid_request"
    assert "detail" not in missing_role.json()


def test_unknown_tool_returns_404_envelope(client) -> None:
    response = call_tool(client, "does_not_exist", "ST001", "teen", {})
    assert response.status_code == 404
    body = response.json()
    assert body == {
        "ok": False,
        "error": {
            "code": "not_found",
            "message": "Unknown tool: does_not_exist",
        },
    }
    assert "detail" not in body


def test_extra_unknown_arg_and_wrong_type_rejected_without_422(client) -> None:
    extra_resp = call_tool(
        client,
        "list_students",
        "ST001",
        "teen",
        {"name": "Aarav", "unexpected_field": True},
    )
    assert extra_resp.status_code == 400
    extra_body = extra_resp.json()
    assert extra_body["ok"] is False
    assert extra_body["error"]["code"] == "invalid_request"
    assert "detail" not in extra_body

    wrong_type_resp = call_tool(
        client,
        "get_roadmap",
        "ST001",
        "teen",
        {"student_id": 123},
    )
    assert wrong_type_resp.status_code == 400
    wrong_body = wrong_type_resp.json()
    assert wrong_body["ok"] is False
    assert wrong_body["error"]["code"] == "invalid_request"
    assert "detail" not in wrong_body


def test_null_optional_args_treated_as_omitted(client) -> None:
    list_resp = call_tool(client, "list_students", "ST001", "teen", {"name": None})
    assert list_resp.status_code == 200
    list_body = list_resp.json()
    assert list_body["ok"] is True
    assert len(list_body["data"]["students"]) == 1
    assert list_body["data"]["students"][0]["student_id"] == "ST001"

    progress_resp = call_tool(
        client,
        "get_progress",
        "ST001",
        "teen",
        {"student_id": "ST001", "from": None, "to": None},
    )
    assert progress_resp.status_code == 200
    assert progress_resp.json()["ok"] is True
