# app/policy.py
"""Authentication, authorization, redaction, and business-rule checks.

Centralizes all security and domain policy enforcement for the Alcovia AI
assistant tool layer before handlers in ``app/tools.py`` read or mutate state.
"""

from datetime import date, datetime, timedelta
from typing import Any

from app.store import IST, store

VALID_ROLES = frozenset({"teen", "parent", "coach"})

WINTER_BREAK_START = date(2026, 12, 30)
WINTER_BREAK_END = date(2027, 1, 3)
RESCHEDULE_NOTICE_WINDOW = timedelta(hours=12)
MAX_MONTHLY_RESCHEDULES = 3

_CODE_TO_HTTP_STATUS: dict[str, int] = {
    "forbidden": 403,
    "not_found": 404,
    "invalid_request": 400,
    "needs_clarification": 400,
}


class PolicyError(Exception):
    """Structured error raised when an authorization or policy rule fails."""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int | None = None,
    ) -> None:
        if code not in _CODE_TO_HTTP_STATUS:
            raise ValueError(f"Unsupported PolicyError code: {code!r}")
        self.code = code
        self.message = message
        self.http_status = (
            http_status if http_status is not None else _CODE_TO_HTTP_STATUS[code]
        )
        super().__init__(message)


def authenticate_caller(caller_id: str, role: str) -> set[str]:
    """Verify caller identity and role, returning the set of allowed student IDs.

    Never trusts a spoofed role: the caller must exist in the lookup table
    corresponding to ``role``.
    """
    if not isinstance(caller_id, str) or not isinstance(role, str):
        raise PolicyError("forbidden", "Invalid caller credentials.", 403)

    normalized_id = caller_id.strip().upper()
    normalized_role = role.strip().lower()

    if not normalized_id or normalized_role not in VALID_ROLES:
        raise PolicyError("forbidden", "Invalid caller credentials or role.", 403)

    if normalized_role == "teen":
        if normalized_id not in store.students:
            raise PolicyError("forbidden", "Caller is not a recognized student.", 403)
        return {normalized_id}

    if normalized_role == "parent":
        parent = store.parents.get(normalized_id)
        if parent is None:
            raise PolicyError("forbidden", "Caller is not a recognized parent.", 403)
        return set(parent.get("student_ids", []))

    coach = store.coaches.get(normalized_id)
    if coach is None:
        raise PolicyError("forbidden", "Caller is not a recognized coach.", 403)
    return set(coach.get("student_ids", []))


def authorize_student(caller_id: str, role: str, student_id: str) -> dict[str, Any]:
    """Authorize access to a student record using anti-enumeration semantics."""
    allowed_students = authenticate_caller(caller_id, role)
    if not isinstance(student_id, str):
        raise PolicyError(
            "forbidden",
            "You do not have permission to access this student.",
            403,
        )

    normalized_student_id = student_id.strip().upper()
    if (
        normalized_student_id not in allowed_students
        or normalized_student_id not in store.students
    ):
        raise PolicyError(
            "forbidden",
            "You do not have permission to access this student.",
            403,
        )
    return store.students[normalized_student_id]


def authorize_session(caller_id: str, role: str, session_id: str) -> dict[str, Any]:
    """Authorize access to a session record using anti-enumeration semantics."""
    allowed_students = authenticate_caller(caller_id, role)
    if not isinstance(session_id, str):
        raise PolicyError(
            "forbidden",
            "You do not have permission to access this session.",
            403,
        )

    normalized_session_id = session_id.strip().upper()
    session = store.sessions.get(normalized_session_id)
    if session is None or session["student_id"] not in allowed_students:
        raise PolicyError(
            "forbidden",
            "You do not have permission to access this session.",
            403,
        )
    return session


def project_student(student: dict[str, Any]) -> dict[str, Any]:
    """Return an allowlisted view of a student without PII (phone, parent_ids, joined_on)."""
    return {
        "student_id": student["student_id"],
        "name": student["name"],
        "grade": student["grade"],
        "coach_id": student["coach_id"],
        "status": student["status"],
    }


def project_session(session: dict[str, Any]) -> dict[str, Any]:
    """Return an allowlisted view of a session without internal_note or mentor_id."""
    return {
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "mentor_name": session["mentor_name"],
        "type": session["type"],
        "start": session["start"],
        "duration_min": session["duration_min"],
        "status": session["status"],
        "summary_for_family": session.get("summary_for_family"),
    }


def project_progress_log(log: dict[str, Any]) -> dict[str, Any]:
    """Return an allowlisted view of a progress log without logged_by."""
    return {
        "log_id": log["log_id"],
        "student_id": log["student_id"],
        "date": log["date"],
        "text": log["text"],
    }


def project_faq(faq: dict[str, Any]) -> dict[str, Any]:
    """Return an allowlisted view of an FAQ without category or audience."""
    return {
        "faq_id": faq["faq_id"],
        "question": faq["question"],
        "answer": faq["answer"],
        "updated_at": faq["updated_at"],
    }


def filter_faqs_for_role(faqs: list[dict[str, Any]], role: str) -> list[dict[str, Any]]:
    """Filter FAQs by caller role so internal entries are visible only to coaches."""
    if not isinstance(role, str):
        raise PolicyError("forbidden", "Invalid role.", 403)

    normalized_role = role.strip().lower()
    if normalized_role not in VALID_ROLES:
        raise PolicyError("forbidden", "Invalid role.", 403)

    if normalized_role == "coach":
        allowed_audiences = {"all", "internal"}
    else:
        allowed_audiences = {"all"}

    return [faq for faq in faqs if faq.get("audience") in allowed_audiences]


def parse_aware_datetime(value: str) -> datetime:
    """Parse an ISO-8601 datetime string with an explicit timezone and convert to IST."""
    if not isinstance(value, str) or not value.strip():
        raise PolicyError("invalid_request", "Invalid datetime format.", 400)

    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PolicyError("invalid_request", "Invalid datetime format.", 400) from exc

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise PolicyError(
            "needs_clarification",
            "Please include a timezone offset in the datetime (for example, +05:30 or Z).",
            400,
        )

    return dt.astimezone(IST)


def validate_reschedule(
    session: dict[str, Any],
    student: dict[str, Any],
    new_dt: datetime,
    now: datetime,
) -> None:
    """Enforce all domain and scheduling rules before rescheduling a session."""
    if new_dt.tzinfo is None or new_dt.utcoffset() is None:
        raise PolicyError(
            "needs_clarification",
            "Please include a timezone offset in the datetime (for example, +05:30 or Z).",
            400,
        )

    now_ist = now.astimezone(IST)
    new_start = new_dt.astimezone(IST)
    session_start = session["start_dt"].astimezone(IST)
    duration = timedelta(minutes=int(session["duration_min"]))
    new_end = new_start + duration

    # 1. Student must be active.
    if student.get("status") != "active":
        raise PolicyError(
            "invalid_request",
            "Cannot reschedule sessions for a paused or inactive student.",
            400,
        )

    # 2. Session must currently be scheduled.
    if session.get("status") != "scheduled":
        raise PolicyError(
            "invalid_request",
            f"Cannot reschedule a session with status '{session.get('status')}'.",
            400,
        )

    # 3. Existing session must be in the future.
    if session_start <= now_ist:
        raise PolicyError(
            "invalid_request",
            "Cannot reschedule a session that has already started or passed.",
            400,
        )

    # 4. Target time must be in the future.
    if new_start <= now_ist:
        raise PolicyError(
            "invalid_request",
            "New session time must be in the future.",
            400,
        )

    # 5. Enforce 12-hour notice window on both existing and target times.
    if session_start - now_ist < RESCHEDULE_NOTICE_WINDOW:
        raise PolicyError(
            "invalid_request",
            "Sessions cannot be rescheduled within 12 hours of their scheduled start time.",
            400,
        )
    if new_start - now_ist < RESCHEDULE_NOTICE_WINDOW:
        raise PolicyError(
            "invalid_request",
            "New session time must be at least 12 hours from now.",
            400,
        )

    # 6. Block target slots that start or spill into winter break (IST dates).
    effective_end = (
        new_end - timedelta(seconds=1) if duration > timedelta(0) else new_start
    )
    if (
        WINTER_BREAK_START <= new_start.date() <= WINTER_BREAK_END
        or WINTER_BREAK_START <= effective_end.date() <= WINTER_BREAK_END
    ):
        raise PolicyError(
            "invalid_request",
            "Cannot reschedule into the winter break blackout (2026-12-30 through 2027-01-03).",
            400,
        )

    # 7. Enforce monthly reschedule cap per student.
    year_month = now_ist.strftime("%Y-%m")
    if (
        store.get_reschedule_count(student["student_id"], year_month)
        >= MAX_MONTHLY_RESCHEDULES
    ):
        raise PolicyError(
            "invalid_request",
            "Monthly reschedule limit (3 per month) has been reached for this student.",
            400,
        )

    # 8. Check overlap against all other scheduled sessions for the student or mentor.
    target_student_id = student["student_id"]
    target_mentor_id = session.get("mentor_id")

    for other in list(store.sessions.values()):
        if other["session_id"] == session["session_id"]:
            continue
        if other.get("status") != "scheduled":
            continue

        same_student = other.get("student_id") == target_student_id
        same_mentor = (
            target_mentor_id is not None and other.get("mentor_id") == target_mentor_id
        )
        if not (same_student or same_mentor):
            continue

        other_start = other["start_dt"].astimezone(IST)
        other_end = other_start + timedelta(minutes=int(other["duration_min"]))

        if new_start < other_end and other_start < new_end:
            if same_student:
                raise PolicyError(
                    "invalid_request",
                    f"New time conflicts with existing student session {other['session_id']}.",
                    400,
                )
            raise PolicyError(
                "invalid_request",
                f"New time conflicts with mentor's existing session {other['session_id']}.",
                400,
            )
