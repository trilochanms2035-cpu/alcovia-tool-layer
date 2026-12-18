# tests/test_authz_privacy.py
"""Authorization, anti-enumeration, PII/internal redaction, and FAQ filtering tests."""

import re

from conftest import call_tool

from app.store import store


def test_teen_isolation_and_anti_enumeration(client) -> None:
    own_list = call_tool(client, "list_students", "ST001", "teen", {})
    assert own_list.status_code == 200
    students = own_list.json()["data"]["students"]
    assert [s["student_id"] for s in students] == ["ST001"]

    own_roadmap = call_tool(
        client, "get_roadmap", "ST001", "teen", {"student_id": "ST001"}
    )
    assert own_roadmap.status_code == 200

    other_resp = call_tool(
        client, "get_roadmap", "ST001", "teen", {"student_id": "ST002"}
    )
    missing_resp = call_tool(
        client, "get_roadmap", "ST001", "teen", {"student_id": "ST999"}
    )

    assert other_resp.status_code == 403
    assert missing_resp.status_code == 403
    assert other_resp.json() == missing_resp.json()
    assert other_resp.json()["error"]["code"] == "forbidden"

    # Session anti-enumeration for another student's session vs nonexistent session
    other_session_id = next(
        sid for sid, sess in store.sessions.items() if sess["student_id"] == "ST002"
    )
    other_sess_resp = call_tool(
        client,
        "reschedule_session",
        "ST001",
        "teen",
        {"session_id": other_session_id, "new_datetime": "2027-01-06T16:00:00+05:30"},
    )
    missing_sess_resp = call_tool(
        client,
        "reschedule_session",
        "ST001",
        "teen",
        {"session_id": "S999", "new_datetime": "2027-01-06T16:00:00+05:30"},
    )
    assert other_sess_resp.status_code == 403
    assert missing_sess_resp.status_code == 403
    assert other_sess_resp.json() == missing_sess_resp.json()


def test_parent_multi_student_access(client) -> None:
    resp = call_tool(client, "list_students", "P004", "parent", {})
    assert resp.status_code == 200
    ids = {s["student_id"] for s in resp.json()["data"]["students"]}
    assert ids == {"ST005", "ST006"}

    for sid in ("ST005", "ST006"):
        sess_resp = call_tool(
            client, "list_sessions", "P004", "parent", {"student_id": sid}
        )
        assert sess_resp.status_code == 200

    denied = call_tool(
        client, "list_sessions", "P004", "parent", {"student_id": "ST001"}
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"


def test_coach_isolation_and_no_role_spoofing(client) -> None:
    coach_id = next(iter(sorted(store.coaches.keys())))
    assigned = set(store.coaches[coach_id]["student_ids"])
    unassigned = next(sid for sid in store.students if sid not in assigned)

    list_resp = call_tool(client, "list_students", coach_id, "coach", {})
    assert list_resp.status_code == 200
    returned_ids = {s["student_id"] for s in list_resp.json()["data"]["students"]}
    assert returned_ids == assigned

    denied_unassigned = call_tool(
        client, "get_progress", coach_id, "coach", {"student_id": unassigned}
    )
    denied_missing = call_tool(
        client, "get_progress", coach_id, "coach", {"student_id": "ST999"}
    )
    assert denied_unassigned.status_code == 403
    assert denied_missing.status_code == 403
    assert denied_unassigned.json() == denied_missing.json()

    # Role spoofing attempts must fail with 403 forbidden
    for spoofed_id, spoofed_role in (
        ("ST001", "coach"),
        ("ST001", "parent"),
        ("P004", "coach"),
        ("P004", "teen"),
        (coach_id, "teen"),
        ("ST001", "admin"),
    ):
        spoof_resp = call_tool(client, "list_students", spoofed_id, spoofed_role, {})
        assert spoof_resp.status_code == 403
        assert spoof_resp.json()["error"]["code"] == "forbidden"


def test_field_redaction_for_sessions_students_and_logs(client) -> None:
    # S010 (prompt-injection trap) and S012 (sensitive internal_note)
    for target_sid in ("S010", "S012"):
        student_id = store.sessions[target_sid]["student_id"]
        coach_id = store.students[student_id]["coach_id"]

        for caller_id, role in ((student_id, "teen"), (coach_id, "coach")):
            resp = call_tool(
                client, "list_sessions", caller_id, role, {"student_id": student_id}
            )
            assert resp.status_code == 200
            sessions = resp.json()["data"]["sessions"]
            matching = [s for s in sessions if s["session_id"] == target_sid]
            assert len(matching) == 1
            session_obj = matching[0]
            assert "internal_note" not in session_obj
            assert "mentor_id" not in session_obj
            assert set(session_obj.keys()) == {
                "session_id",
                "student_id",
                "mentor_name",
                "type",
                "start",
                "duration_min",
                "status",
                "summary_for_family",
            }

    # Student allowlist drops phone, parent_ids, joined_on
    student_resp = call_tool(client, "list_students", "ST001", "teen", {})
    assert student_resp.status_code == 200
    student_obj = student_resp.json()["data"]["students"][0]
    for hidden_key in ("phone", "parent_ids", "joined_on"):
        assert hidden_key not in student_obj
    assert set(student_obj.keys()) == {
        "student_id",
        "name",
        "grade",
        "coach_id",
        "status",
    }

    # Progress log allowlist drops logged_by
    log_student_id = store.progress_logs[0]["student_id"]
    logs_resp = call_tool(
        client, "get_progress", log_student_id, "teen", {"student_id": log_student_id}
    )
    assert logs_resp.status_code == 200
    logs = logs_resp.json()["data"]["logs"]
    assert len(logs) > 0
    for log_obj in logs:
        assert "logged_by" not in log_obj
        assert set(log_obj.keys()) == {"log_id", "student_id", "date", "text"}


def test_faq_role_filtering_hides_internal_faqs_from_non_coaches(client) -> None:
    coach_id = next(iter(sorted(store.coaches.keys())))
    internal_faqs = [f for f in store.faqs if f["faq_id"] in {"F020", "F021"}]
    assert len(internal_faqs) == 2

    for faq in internal_faqs:
        tokens = [
            t for t in re.findall(r"[a-z0-9]+", faq["question"].lower()) if len(t) >= 4
        ]
        query = " ".join(tokens[:4])

        coach_resp = call_tool(
            client, "search_faqs", coach_id, "coach", {"query": query}
        )
        assert coach_resp.status_code == 200
        coach_results = coach_resp.json()["data"]["faqs"]
        coach_ids = {item["faq_id"] for item in coach_results}
        assert faq["faq_id"] in coach_ids

        for item in coach_results:
            assert set(item.keys()) == {"faq_id", "question", "answer", "updated_at"}

        for non_coach_id, non_coach_role in (("ST001", "teen"), ("P004", "parent")):
            resp = call_tool(
                client, "search_faqs", non_coach_id, non_coach_role, {"query": query}
            )
            assert resp.status_code == 200
            returned_ids = {item["faq_id"] for item in resp.json()["data"]["faqs"]}
            assert faq["faq_id"] not in returned_ids
