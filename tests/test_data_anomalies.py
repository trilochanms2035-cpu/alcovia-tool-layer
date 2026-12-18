# tests/test_data_anomalies.py
"""Tests verifying load-time data cleaning, normalization, and edge cases."""

import re
from datetime import timedelta

from conftest import call_tool

from app.store import store


def test_st011_name_normalized_and_disambiguated(client) -> None:
    assert store.students["ST011"]["name"] == "Aarav Khanna"

    # Search as ST011 for "Aarav" -> returns normalized "Aarav Khanna"
    st011_resp = call_tool(client, "list_students", "ST011", "teen", {"name": "aarav"})
    assert st011_resp.status_code == 200
    assert st011_resp.json()["data"]["students"][0]["name"] == "Aarav Khanna"

    # Verify both Aarav Mehta and Aarav Khanna exist and can be disambiguated
    aaravs = [s for s in store.students.values() if "aarav" in s["name"].lower()]
    assert {s["name"] for s in aaravs} >= {"Aarav Khanna", "Aarav Mehta"}

    # Check disambiguation within a coach scope containing multiple Aaravs, if applicable
    for coach_id, coach in store.coaches.items():
        coach_aaravs = [
            store.students[sid]
            for sid in coach["student_ids"]
            if "aarav" in store.students[sid]["name"].lower()
        ]
        if len(coach_aaravs) >= 2:
            broad = call_tool(
                client, "list_students", coach_id, "coach", {"name": "Aarav"}
            )
            assert len(broad.json()["data"]["students"]) >= 2

            narrow = call_tool(
                client, "list_students", coach_id, "coach", {"name": "Aarav Khanna"}
            )
            assert [s["student_id"] for s in narrow.json()["data"]["students"]] == [
                "ST011"
            ]
            break


def test_session_utc_conversion_past_cancelled_dedup_and_nulls(client) -> None:
    # 69 raw sessions deduplicated to 68 unique (S057 appears twice identically)
    assert len(store.sessions) == 68
    assert "S057" in store.sessions

    s057_sid = store.sessions["S057"]["student_id"]
    s057_resp = call_tool(
        client, "list_sessions", s057_sid, "teen", {"student_id": s057_sid}
    )
    assert s057_resp.status_code == 200
    s057_matches = [
        s for s in s057_resp.json()["data"]["sessions"] if s["session_id"] == "S057"
    ]
    assert len(s057_matches) == 1

    # S007 and S008 converted from UTC Z to IST (+05:30)
    for sid in ("S007", "S008"):
        sess = store.sessions[sid]
        assert sess["start"].endswith("+05:30")
        assert sess["start_dt"].utcoffset() == timedelta(hours=5, minutes=30)

        student_id = sess["student_id"]
        resp = call_tool(
            client, "list_sessions", student_id, "teen", {"student_id": student_id}
        )
        assert resp.status_code == 200
        api_sess = next(
            s for s in resp.json()["data"]["sessions"] if s["session_id"] == sid
        )
        assert api_sess["start"].endswith("+05:30")

    # S006 (stale scheduled in the past) appears in "past", NOT "upcoming"
    s006_student = store.sessions["S006"]["student_id"]
    past_resp = call_tool(
        client,
        "list_sessions",
        s006_student,
        "teen",
        {"student_id": s006_student, "status": "past"},
    )
    upcoming_resp = call_tool(
        client,
        "list_sessions",
        s006_student,
        "teen",
        {"student_id": s006_student, "status": "upcoming"},
    )
    assert "S006" in {s["session_id"] for s in past_resp.json()["data"]["sessions"]}
    assert "S006" not in {
        s["session_id"] for s in upcoming_resp.json()["data"]["sessions"]
    }

    # S009 (cancelled) appears in "past", NOT "upcoming"
    s009_student = store.sessions["S009"]["student_id"]
    s009_past = call_tool(
        client,
        "list_sessions",
        s009_student,
        "teen",
        {"student_id": s009_student, "status": "past"},
    )
    s009_upcoming = call_tool(
        client,
        "list_sessions",
        s009_student,
        "teen",
        {"student_id": s009_student, "status": "upcoming"},
    )
    assert any(
        s["session_id"] == "S009" and s["status"] == "cancelled"
        for s in s009_past.json()["data"]["sessions"]
    )
    assert "S009" not in {
        s["session_id"] for s in s009_upcoming.json()["data"]["sessions"]
    }

    # S011 null summary_for_family preserved as None and internal_note redacted
    s011_student = store.sessions["S011"]["student_id"]
    s011_resp = call_tool(
        client, "list_sessions", s011_student, "teen", {"student_id": s011_student}
    )
    s011_api = next(
        s for s in s011_resp.json()["data"]["sessions"] if s["session_id"] == "S011"
    )
    assert s011_api["summary_for_family"] is None
    assert "internal_note" not in s011_api


def test_progress_logs_normalization_sorting_and_date_validation(client) -> None:
    # L010 normalized to uppercase "ST003"
    l010 = next(log for log in store.progress_logs if log["log_id"] == "L010")
    assert l010["student_id"] == "ST003"

    st003_resp = call_tool(
        client, "get_progress", "ST003", "teen", {"student_id": "ST003"}
    )
    assert st003_resp.status_code == 200
    st003_logs = st003_resp.json()["data"]["logs"]
    assert any(log["log_id"] == "L010" for log in st003_logs)

    # L006, L023, L042 normalized from DD/MM/YYYY to YYYY-MM-DD
    for log_id in ("L006", "L023", "L042"):
        row = next(log for log in store.progress_logs if log["log_id"] == log_id)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["date"])

    # Ascending sort by (date, log_id)
    sort_keys = [(log["date"], log["log_id"]) for log in st003_logs]
    assert sort_keys == sorted(sort_keys)

    # Invalid calendar date rejected with 400
    bad_date = call_tool(
        client,
        "get_progress",
        "ST001",
        "teen",
        {"student_id": "ST001", "from": "2026-02-30"},
    )
    assert bad_date.status_code == 400
    assert bad_date.json()["ok"] is False
    assert bad_date.json()["error"]["code"] == "invalid_request"

    # Reversed date bounds rejected with 400
    reversed_bounds = call_tool(
        client,
        "get_progress",
        "ST001",
        "teen",
        {"student_id": "ST001", "from": "2026-12-20", "to": "2026-12-01"},
    )
    assert reversed_bounds.status_code == 400
    assert reversed_bounds.json()["error"]["code"] == "invalid_request"


def test_st015_missing_roadmap_404_and_empty_progress_200(client) -> None:
    roadmap_resp = call_tool(
        client, "get_roadmap", "ST015", "teen", {"student_id": "ST015"}
    )
    assert roadmap_resp.status_code == 404
    assert roadmap_resp.json()["ok"] is False
    assert roadmap_resp.json()["error"]["code"] == "not_found"

    progress_resp = call_tool(
        client,
        "get_progress",
        "ST015",
        "teen",
        {"student_id": "ST015", "from": "2099-01-01"},
    )
    assert progress_resp.status_code == 200
    assert progress_resp.json() == {
        "ok": True,
        "data": {"student_id": "ST015", "logs": []},
    }


def test_superseded_faqs_excluded_and_empty_query_returns_empty(client) -> None:
    faq_ids = {faq["faq_id"] for faq in store.faqs}
    assert "F002" not in faq_ids
    assert "F003" not in faq_ids
    assert "F017" in faq_ids
    assert "F018" in faq_ids

    coach_id = next(iter(sorted(store.coaches.keys())))
    for faq_id in ("F017", "F018"):
        faq = next(item for item in store.faqs if item["faq_id"] == faq_id)
        resp = call_tool(
            client, "search_faqs", coach_id, "coach", {"query": faq["question"]}
        )
        assert resp.status_code == 200
        returned_ids = {item["faq_id"] for item in resp.json()["data"]["faqs"]}
        assert faq_id in returned_ids
        assert "F002" not in returned_ids
        assert "F003" not in returned_ids

    empty_resp = call_tool(client, "search_faqs", "ST001", "teen", {"query": "   "})
    assert empty_resp.status_code == 200
    assert empty_resp.json() == {"ok": True, "data": {"faqs": []}}
