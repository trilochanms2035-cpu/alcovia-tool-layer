# app/tools.py
"""Tool handlers for the Alcovia AI assistant tool layer.

Every handler validates caller authorization and business rules via
``app.policy`` before reading or mutating state in ``app.store``, and returns
allowlisted projections or deep copies so raw internal records never leak.
"""

import copy
import re
import threading
from collections.abc import Callable
from datetime import date
from typing import Any

from app import policy, schemas
from app.policy import PolicyError
from app.store import store

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_FAQ_STOPWORDS = frozenset(
    {
        "the",
        "is",
        "a",
        "an",
        "to",
        "of",
        "in",
        "for",
        "and",
        "or",
        "my",
        "i",
        "can",
        "how",
        "what",
        "do",
        "does",
    }
)

# Serializes reschedule validation + mutation without nesting store.lock calls
# (policy.validate_reschedule and store.record_reschedule acquire store.lock).
_reschedule_lock = threading.Lock()


def _parse_iso_calendar_date(raw: str, field_name: str) -> date:
    """Parse a strict YYYY-MM-DD calendar date or raise PolicyError."""
    text = raw.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        raise PolicyError(
            "invalid_request",
            f"Invalid '{field_name}' date '{raw}'. Expected YYYY-MM-DD.",
            400,
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise PolicyError(
            "invalid_request",
            f"Invalid '{field_name}' calendar date '{raw}'.",
            400,
        ) from exc


def handle_list_students(
    caller_id: str,
    role: str,
    args: schemas.ListStudentsArgs,
) -> dict[str, Any]:
    """List authorized students, optionally filtered by a case-insensitive name match."""
    allowed_ids = policy.authenticate_caller(caller_id, role)
    students = [
        store.students[sid] for sid in sorted(allowed_ids) if sid in store.students
    ]

    if args.name is not None:
        query_name = re.sub(r"\s+", " ", args.name.strip().lower())
        if not query_name:
            return {"students": []}
        students = [
            student
            for student in students
            if query_name in re.sub(r"\s+", " ", student["name"].strip().lower())
        ]

    projected = [policy.project_student(student) for student in students]
    return {"students": projected}


def handle_get_roadmap(
    caller_id: str,
    role: str,
    args: schemas.GetRoadmapArgs,
) -> dict[str, Any]:
    """Fetch a deep copy of an authorized student's roadmap."""
    student = policy.authorize_student(caller_id, role, args.student_id)
    roadmap = store.roadmaps.get(student["student_id"])
    if roadmap is None:
        raise PolicyError(
            "not_found",
            f"No roadmap found for student {student['student_id']}.",
            404,
        )
    return copy.deepcopy(roadmap)


def handle_list_sessions(
    caller_id: str,
    role: str,
    args: schemas.ListSessionsArgs,
) -> dict[str, Any]:
    """List authorized sessions for a student filtered by upcoming, past, or all."""
    student = policy.authorize_student(caller_id, role, args.student_id)
    sessions = store.get_sessions_for_student(student["student_id"])
    now = store.now

    if args.status == "upcoming":
        filtered = [
            session
            for session in sessions
            if session.get("status") == "scheduled" and session["start_dt"] >= now
        ]
    elif args.status == "past":
        filtered = [
            session
            for session in sessions
            if session["start_dt"] < now
            or session.get("status") in ("completed", "cancelled")
        ]
    else:
        filtered = sessions

    projected = [policy.project_session(session) for session in filtered]
    return {"sessions": projected}


def handle_get_progress(
    caller_id: str,
    role: str,
    args: schemas.GetProgressArgs,
) -> dict[str, Any]:
    """Fetch chronological progress logs for a student with optional inclusive date bounds."""
    student = policy.authorize_student(caller_id, role, args.student_id)

    from_dt = (
        _parse_iso_calendar_date(args.from_date, "from")
        if args.from_date is not None
        else None
    )
    to_dt = (
        _parse_iso_calendar_date(args.to_date, "to")
        if args.to_date is not None
        else None
    )

    if from_dt is not None and to_dt is not None and from_dt > to_dt:
        raise PolicyError(
            "invalid_request",
            "'from' date cannot be after 'to' date.",
            400,
        )

    from_str = from_dt.isoformat() if from_dt is not None else None
    to_str = to_dt.isoformat() if to_dt is not None else None

    student_id = student["student_id"]
    matched_logs = []
    for log in store.progress_logs:
        if log["student_id"] != student_id:
            continue
        if from_str is not None and log["date"] < from_str:
            continue
        if to_str is not None and log["date"] > to_str:
            continue
        matched_logs.append(policy.project_progress_log(log))

    return {"student_id": student_id, "logs": matched_logs}


def handle_search_faqs(
    caller_id: str,
    role: str,
    args: schemas.SearchFaqsArgs,
) -> dict[str, Any]:
    """Search role-visible FAQs by keyword overlap."""
    policy.authenticate_caller(caller_id, role)

    normalized_query = re.sub(r"\s+", " ", args.query.strip().lower())
    if not normalized_query:
        return {"faqs": []}

    raw_tokens = re.findall(r"[a-z0-9]+", normalized_query)
    query_tokens = {token for token in raw_tokens if token not in _FAQ_STOPWORDS}
    if not query_tokens:
        return {"faqs": []}

    all_faqs = (
        list(store.faqs.values()) if isinstance(store.faqs, dict) else list(store.faqs)
    )
    visible_faqs = policy.filter_faqs_for_role(all_faqs, role)

    scored: list[tuple[int, str, str, dict[str, Any]]] = []
    for faq in visible_faqs:
        haystack_text = f"{faq['question']} {faq['answer']}".lower()
        haystack_tokens = set(re.findall(r"[a-z0-9]+", haystack_text))

        score = sum(
            1
            for token in query_tokens
            if (token in haystack_tokens if len(token) <= 3 else token in haystack_text)
        )
        if score > 0:
            scored.append((score, faq["updated_at"], faq["faq_id"], faq))

    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    projected = [policy.project_faq(item[3]) for item in scored]
    return {"faqs": projected}


def handle_reschedule_session(
    caller_id: str,
    role: str,
    args: schemas.RescheduleSessionArgs,
) -> dict[str, Any]:
    """Validate scheduling rules and reschedule a session to a new IST datetime."""
    session = policy.authorize_session(caller_id, role, args.session_id)
    student = store.students[session["student_id"]]
    new_dt = policy.parse_aware_datetime(args.new_datetime)

    with _reschedule_lock:
        policy.validate_reschedule(session, student, new_dt, store.now)
        with store.lock:
            old_start = session["start"]
            session["start_dt"] = new_dt
            session["start"] = new_dt.isoformat()
            projected_session = policy.project_session(session)
            year_month = store.now.strftime("%Y-%m")
        store.record_reschedule(student["student_id"], year_month)

    store.append_action(
        {
            "tool": "reschedule_session",
            "caller_id": caller_id.strip().upper(),
            "role": role.strip().lower(),
            "session_id": session["session_id"],
            "student_id": student["student_id"],
            "old_start": old_start,
            "new_start": new_dt.isoformat(),
        }
    )

    return {
        "session": projected_session,
        "old_start": old_start,
        "new_start": new_dt.isoformat(),
    }


def handle_escalate_to_coach(
    caller_id: str,
    role: str,
    args: schemas.EscalateToCoachArgs,
) -> dict[str, Any]:
    """Create an escalation task for an authorized student's coach."""
    student = policy.authorize_student(caller_id, role, args.student_id)
    reason = args.reason.strip()
    if not reason:
        raise PolicyError("invalid_request", "Escalation reason cannot be empty.", 400)

    task_id = store.next_task_id()
    store.append_action(
        {
            "tool": "escalate_to_coach",
            "task_id": task_id,
            "caller_id": caller_id.strip().upper(),
            "role": role.strip().lower(),
            "student_id": student["student_id"],
            "coach_id": student["coach_id"],
            "reason": reason,
            "urgency": args.urgency,
            "summary": args.summary,
        }
    )

    return {
        "task_id": task_id,
        "student_id": student["student_id"],
        "coach_id": student["coach_id"],
        "urgency": args.urgency,
        "status": "open",
    }


def handle_log_feedback(
    caller_id: str,
    role: str,
    args: schemas.LogFeedbackArgs,
) -> dict[str, Any]:
    """Log structured feedback for an authorized student."""
    student = policy.authorize_student(caller_id, role, args.student_id)
    summary = args.summary.strip()
    if not summary:
        raise PolicyError("invalid_request", "Feedback summary cannot be empty.", 400)

    feedback_id = store.next_feedback_id()
    store.append_action(
        {
            "tool": "log_feedback",
            "feedback_id": feedback_id,
            "caller_id": caller_id.strip().upper(),
            "role": role.strip().lower(),
            "student_id": student["student_id"],
            "category": args.category,
            "summary": summary,
        }
    )

    return {
        "feedback_id": feedback_id,
        "student_id": student["student_id"],
        "category": args.category,
        "status": "logged",
    }


TOOL_HANDLERS: dict[str, Callable[[str, str, Any], dict[str, Any]]] = {
    "list_students": handle_list_students,
    "get_roadmap": handle_get_roadmap,
    "list_sessions": handle_list_sessions,
    "get_progress": handle_get_progress,
    "search_faqs": handle_search_faqs,
    "reschedule_session": handle_reschedule_session,
    "escalate_to_coach": handle_escalate_to_coach,
    "log_feedback": handle_log_feedback,
}
