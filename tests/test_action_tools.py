# tests/test_action_tools.py
"""Tests for mutating action tools: reschedule_session, escalate_to_coach, log_feedback."""

from datetime import datetime, timedelta

from conftest import call_tool, read_action_log

from app.store import IST, store


def _find_eligible_session() -> dict:
    """Return an active student's scheduled future session >=12h out and outside winter break."""
    for sess in sorted(store.sessions.values(), key=lambda s: s["session_id"]):
        student = store.students[sess["student_id"]]
        if (
            student["status"] == "active"
            and sess["status"] == "scheduled"
            and sess["start_dt"] - store.now >= timedelta(hours=12)
            and sess["session_id"] != "S068"
        ):
            return sess
    raise AssertionError("No eligible scheduled session found in test dataset")


def _find_conflict_free_slot(
    session: dict,
    start_candidate: datetime,
) -> datetime:
    """Advance by 2 hours until a slot is free for both student and mentor outside winter break."""
    candidate = start_candidate.astimezone(IST)
    duration = timedelta(minutes=int(session["duration_min"]))
    while True:
        end = candidate + duration
        in_winter_break = (
            datetime(2026, 12, 30, tzinfo=IST).date()
            <= candidate.date()
            <= datetime(2027, 1, 3, tzinfo=IST).date()
            or datetime(2026, 12, 30, tzinfo=IST).date()
            <= (end - timedelta(seconds=1)).date()
            <= datetime(2027, 1, 3, tzinfo=IST).date()
        )
        overlaps = any(
            other["session_id"] != session["session_id"]
            and other["status"] == "scheduled"
            and (
                other["student_id"] == session["student_id"]
                or other.get("mentor_id") == session.get("mentor_id")
            )
            and candidate
            < (other["start_dt"] + timedelta(minutes=other["duration_min"]))
            and other["start_dt"] < end
            for other in store.sessions.values()
        )
        if (
            not in_winter_break
            and not overlaps
            and candidate - store.now >= timedelta(hours=12)
        ):
            return candidate
        candidate += timedelta(hours=2)


def test_reschedule_validation_failures_do_not_log(client) -> None:
    eligible = _find_eligible_session()
    sid = eligible["session_id"]
    student_id = eligible["student_id"]

    # 1. Naive datetime -> needs_clarification
    naive_resp = call_tool(
        client,
        "reschedule_session",
        student_id,
        "teen",
        {"session_id": sid, "new_datetime": "2026-12-27T16:00:00"},
    )
    assert naive_resp.status_code == 400
    assert naive_resp.json()["error"]["code"] == "needs_clarification"

    # 2. Paused student ST013 -> invalid_request
    paused_session = next(
        s for s in store.sessions.values() if s["student_id"] == "ST013"
    )
    paused_resp = call_tool(
        client,
        "reschedule_session",
        "ST013",
        "teen",
        {
            "session_id": paused_session["session_id"],
            "new_datetime": "2027-01-06T16:00:00+05:30",
        },
    )
    assert paused_resp.status_code == 400
    assert paused_resp.json()["error"]["code"] == "invalid_request"

    # 3. Cancelled session S009 -> invalid_request
    s009_student = store.sessions["S009"]["student_id"]
    cancelled_resp = call_tool(
        client,
        "reschedule_session",
        s009_student,
        "teen",
        {"session_id": "S009", "new_datetime": "2027-01-06T16:00:00+05:30"},
    )
    assert cancelled_resp.status_code == 400
    assert cancelled_resp.json()["error"]["code"] == "invalid_request"

    # 4. Past session S006 -> invalid_request
    s006_student = store.sessions["S006"]["student_id"]
    past_resp = call_tool(
        client,
        "reschedule_session",
        s006_student,
        "teen",
        {"session_id": "S006", "new_datetime": "2027-01-06T16:00:00+05:30"},
    )
    assert past_resp.status_code == 400
    assert past_resp.json()["error"]["code"] == "invalid_request"

    # 5. <12h notice on target time -> invalid_request
    too_soon_target = (store.now + timedelta(hours=6)).isoformat()
    soon_resp = call_tool(
        client,
        "reschedule_session",
        student_id,
        "teen",
        {"session_id": sid, "new_datetime": too_soon_target},
    )
    assert soon_resp.status_code == 400
    assert soon_resp.json()["error"]["code"] == "invalid_request"

    # <12h notice on existing session (if any scheduled future session <12h exists)
    near_sessions = [
        s
        for s in store.sessions.values()
        if store.students[s["student_id"]]["status"] == "active"
        and s["status"] == "scheduled"
        and timedelta(0) < (s["start_dt"] - store.now) < timedelta(hours=12)
    ]
    if near_sessions:
        near = near_sessions[0]
        near_resp = call_tool(
            client,
            "reschedule_session",
            near["student_id"],
            "teen",
            {
                "session_id": near["session_id"],
                "new_datetime": "2027-01-06T16:00:00+05:30",
            },
        )
        assert near_resp.status_code == 400
        assert near_resp.json()["error"]["code"] == "invalid_request"

    # 6. Winter break blackout (direct date and midnight spillover from Dec 29 23:30)
    for blocked_dt in ("2026-12-31T15:00:00+05:30", "2026-12-29T23:30:00+05:30"):
        wb_resp = call_tool(
            client,
            "reschedule_session",
            student_id,
            "teen",
            {"session_id": sid, "new_datetime": blocked_dt},
        )
        assert wb_resp.status_code == 400
        assert wb_resp.json()["error"]["code"] == "invalid_request"

    assert read_action_log() == []


def test_move_s068_out_of_winter_break_and_utc_z_normalization(client) -> None:
    s068 = store.sessions["S068"]
    s068_student = s068["student_id"]
    target_slot = _find_conflict_free_slot(
        s068, datetime(2027, 1, 6, 16, 0, tzinfo=IST)
    )

    # Pass target as UTC 'Z' and assert response is normalized to +05:30
    utc_str = target_slot.astimezone(
        datetime.fromisoformat("2027-01-01T00:00:00+00:00").tzinfo
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    resp = call_tool(
        client,
        "reschedule_session",
        s068_student,
        "teen",
        {"session_id": "S068", "new_datetime": utc_str},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["new_start"] == target_slot.isoformat()
    assert data["new_start"].endswith("+05:30")
    assert data["session"]["start"] == target_slot.isoformat()

    log_entries = read_action_log()
    assert len(log_entries) == 1
    assert log_entries[0]["tool"] == "reschedule_session"
    assert log_entries[0]["session_id"] == "S068"


def test_overlap_blocked_and_back_to_back_allowed(client) -> None:
    # Find two scheduled future sessions for the same student (or same mentor)
    candidates = [
        s
        for s in store.sessions.values()
        if store.students[s["student_id"]]["status"] == "active"
        and s["status"] == "scheduled"
        and s["start_dt"] - store.now >= timedelta(hours=12)
    ]

    pair = None
    for i, first in enumerate(candidates):
        for second in candidates[i + 1 :]:
            if first["student_id"] == second["student_id"] or (
                first.get("mentor_id")
                and first.get("mentor_id") == second.get("mentor_id")
            ):
                pair = (first, second)
                break
        if pair is not None:
            break

    assert pair is not None, (
        "Expected at least one pair of sessions sharing student or mentor"
    )
    first, second = pair

    # Move first session to a clean slot
    slot_a = _find_conflict_free_slot(first, datetime(2027, 1, 10, 10, 0, tzinfo=IST))
    first_coach = store.students[first["student_id"]]["coach_id"]
    r1 = call_tool(
        client,
        "reschedule_session",
        first_coach,
        "coach",
        {"session_id": first["session_id"], "new_datetime": slot_a.isoformat()},
    )
    assert r1.status_code == 200

    # Overlapping second session (+30 min) must be rejected
    second_coach = store.students[second["student_id"]]["coach_id"]
    overlap_dt = slot_a + timedelta(minutes=30)
    r_overlap = call_tool(
        client,
        "reschedule_session",
        second_coach,
        "coach",
        {"session_id": second["session_id"], "new_datetime": overlap_dt.isoformat()},
    )
    assert r_overlap.status_code == 400
    assert r_overlap.json()["error"]["code"] == "invalid_request"

    # Back-to-back session starting exactly when first ends must succeed
    back_to_back_dt = slot_a + timedelta(minutes=int(first["duration_min"]))
    r_b2b = call_tool(
        client,
        "reschedule_session",
        second_coach,
        "coach",
        {
            "session_id": second["session_id"],
            "new_datetime": back_to_back_dt.isoformat(),
        },
    )
    assert r_b2b.status_code == 200


def test_monthly_reschedule_limit_blocks_fourth_attempt(client) -> None:
    sess = _find_eligible_session()
    student_id = sess["student_id"]
    sid = sess["session_id"]

    base = datetime(2027, 1, 12, 9, 0, tzinfo=IST)
    slots: list[datetime] = []
    cursor = base
    for _ in range(4):
        slot = _find_conflict_free_slot(sess, cursor)
        slots.append(slot)
        cursor = slot + timedelta(days=1)

    for idx in range(3):
        resp = call_tool(
            client,
            "reschedule_session",
            student_id,
            "teen",
            {"session_id": sid, "new_datetime": slots[idx].isoformat()},
        )
        assert resp.status_code == 200

    fourth_resp = call_tool(
        client,
        "reschedule_session",
        student_id,
        "teen",
        {"session_id": sid, "new_datetime": slots[3].isoformat()},
    )
    assert fourth_resp.status_code == 400
    assert fourth_resp.json()["error"]["code"] == "invalid_request"
    assert len(read_action_log()) == 3


def test_escalate_log_feedback_and_reset(client) -> None:
    esc1 = call_tool(
        client,
        "escalate_to_coach",
        "ST001",
        "teen",
        {
            "student_id": "ST001",
            "reason": "Need help picking project topic",
            "urgency": "high",
        },
    )
    assert esc1.status_code == 200
    assert esc1.json()["data"] == {
        "task_id": "T001",
        "student_id": "ST001",
        "coach_id": store.students["ST001"]["coach_id"],
        "urgency": "high",
        "status": "open",
    }

    esc2 = call_tool(
        client,
        "escalate_to_coach",
        "ST001",
        "teen",
        {"student_id": "ST001", "reason": "Follow-up request"},
    )
    assert esc2.status_code == 200
    assert esc2.json()["data"]["task_id"] == "T002"

    fb1 = call_tool(
        client,
        "log_feedback",
        "P004",
        "parent",
        {
            "student_id": "ST005",
            "summary": "Great mentor session!",
            "category": "praise",
        },
    )
    assert fb1.status_code == 200
    assert fb1.json()["data"] == {
        "feedback_id": "FB001",
        "student_id": "ST005",
        "category": "praise",
        "status": "logged",
    }

    fb2 = call_tool(
        client,
        "log_feedback",
        "P004",
        "parent",
        {"student_id": "ST006", "summary": "Would like more practice problems."},
    )
    assert fb2.status_code == 200
    assert fb2.json()["data"]["feedback_id"] == "FB002"

    log_entries = read_action_log()
    assert len(log_entries) == 4
    assert [e["tool"] for e in log_entries] == [
        "escalate_to_coach",
        "escalate_to_coach",
        "log_feedback",
        "log_feedback",
    ]

    # Reset clears counters and truncates actions_log.jsonl
    reset_resp = client.post("/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json() == {"ok": True, "data": {"status": "reset"}}
    assert read_action_log() == []

    esc_after_reset = call_tool(
        client,
        "escalate_to_coach",
        "ST001",
        "teen",
        {"student_id": "ST001", "reason": "Post-reset task"},
    )
    assert esc_after_reset.status_code == 200
    assert esc_after_reset.json()["data"]["task_id"] == "T001"
