# app/schemas.py
"""Pydantic v2 request schemas and LLM-facing tool definitions for Alcovia."""

import re
from datetime import date
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_iso_date(value: str | None) -> str | None:
    """Validate optional YYYY-MM-DD date strings."""
    if value is None:
        return None
    if not _ISO_DATE_RE.fullmatch(value):
        raise ValueError("Date must be in YYYY-MM-DD format.")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            "Date must be a valid calendar date in YYYY-MM-DD format."
        ) from exc
    return value


class StrictArgs(BaseModel):
    """Base model for tool argument payloads with strict type and key checking."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        populate_by_name=True,
        strict=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_none_values(cls, data: Any) -> Any:
        """Drop keys whose value is None so nulls match omitted optional fields."""
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data


class ToolRequest(BaseModel):
    """Top-level envelope for POST /tools/{tool_name}."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        strict=True,
    )

    caller_id: str = Field(
        ...,
        min_length=1,
        description="Authenticated caller ID (student_id, parent_id, or coach_id).",
    )
    role: str = Field(
        ...,
        min_length=1,
        description="Caller role: 'teen', 'parent', or 'coach'.",
    )
    args: dict[str, Any] = Field(
        default_factory=dict,
        description="Tool-specific arguments object.",
    )


class ListStudentsArgs(StrictArgs):
    """Arguments for listing students within the caller's authorized scope."""

    name: str | None = Field(
        default=None,
        description=(
            "Optional partial or full student name filter (case-insensitive). "
            "Omit to list all students accessible to the caller."
        ),
    )


class GetRoadmapArgs(StrictArgs):
    """Arguments for fetching a student's learning roadmap."""

    student_id: str = Field(
        ...,
        min_length=1,
        description="Exact student ID (e.g., 'ST001'). Resolve via list_students first if unknown.",
    )


class ListSessionsArgs(StrictArgs):
    """Arguments for listing mentoring or coaching sessions for a student."""

    student_id: str = Field(
        ...,
        min_length=1,
        description="Exact student ID (e.g., 'ST001').",
    )
    status: Literal["upcoming", "past", "all"] = Field(
        default="all",
        description="Filter sessions by timing relative to now: 'upcoming', 'past', or 'all'.",
    )


class GetProgressArgs(StrictArgs):
    """Arguments for fetching chronological progress logs for a student."""

    student_id: str = Field(
        ...,
        min_length=1,
        description="Exact student ID (e.g., 'ST001').",
    )
    from_date: str | None = Field(
        default=None,
        alias="from",
        description="Optional inclusive start date filter in YYYY-MM-DD format.",
    )
    to_date: str | None = Field(
        default=None,
        alias="to",
        description="Optional inclusive end date filter in YYYY-MM-DD format.",
    )

    @field_validator("from_date", "to_date")
    @classmethod
    def _check_dates(cls, value: str | None) -> str | None:
        return _validate_iso_date(value)


class SearchFaqsArgs(StrictArgs):
    """Arguments for searching Alcovia program FAQs and policies."""

    query: str = ""


class RescheduleSessionArgs(StrictArgs):
    """Arguments for rescheduling an existing scheduled session."""

    session_id: str = Field(
        ...,
        min_length=1,
        description="Exact session ID (e.g., 'S007'). Resolve via list_sessions first.",
    )
    new_datetime: str = Field(
        ...,
        min_length=1,
        description=(
            "New start timestamp in ISO-8601 format with an explicit timezone offset, "
            "such as '2026-12-27T16:00:00+05:30' (IST) or '2026-12-27T10:30:00Z'."
        ),
    )


class EscalateToCoachArgs(StrictArgs):
    """Arguments for escalating an issue or request to a student's coach."""

    student_id: str = Field(
        ...,
        min_length=1,
        description="Exact student ID (e.g., 'ST001'). Confirm exact ID before calling.",
    )
    reason: str = Field(
        ...,
        min_length=1,
        description="Clear summary of why the coach's attention is needed.",
    )
    summary: str | None = Field(
        default=None,
        description="Optional detailed summary or context for the coach.",
    )
    urgency: Literal["low", "normal", "high"] = Field(
        default="normal",
        description="Urgency level for the coach task: 'low', 'normal', or 'high'.",
    )


class LogFeedbackArgs(StrictArgs):
    """Arguments for logging feedback about a student's experience."""

    student_id: str = Field(
        ...,
        min_length=1,
        description="Exact student ID (e.g., 'ST001'). Confirm exact ID before calling.",
    )
    summary: str = Field(
        ...,
        min_length=1,
        alias="text",
        description="Concise summary of the feedback provided by the caller.",
    )
    category: Literal["praise", "concern", "suggestion", "other"] = Field(
        default="other",
        description="Feedback category: 'praise', 'concern', 'suggestion', or 'other'.",
    )


TOOL_ARG_MODELS: dict[str, type[StrictArgs]] = {
    "list_students": ListStudentsArgs,
    "get_roadmap": GetRoadmapArgs,
    "list_sessions": ListSessionsArgs,
    "get_progress": GetProgressArgs,
    "search_faqs": SearchFaqsArgs,
    "reschedule_session": RescheduleSessionArgs,
    "escalate_to_coach": EscalateToCoachArgs,
    "log_feedback": LogFeedbackArgs,
}


def _clean_json_schema(model_cls: type[StrictArgs]) -> dict[str, Any]:
    """Generate a clean, flat JSON Schema without Pydantic $defs or title noise."""
    raw = model_cls.model_json_schema(by_alias=True)
    cleaned_properties: dict[str, Any] = {}

    for prop_name, prop_schema in raw.get("properties", {}).items():
        cleaned = dict(prop_schema)
        cleaned.pop("title", None)

        if "anyOf" in cleaned:
            non_null = [
                branch for branch in cleaned["anyOf"] if branch.get("type") != "null"
            ]
            cleaned.pop("anyOf", None)
            if len(non_null) == 1:
                cleaned.update(non_null[0])
            if cleaned.get("default") is None:
                cleaned.pop("default", None)

        cleaned_properties[prop_name] = cleaned

    return {
        "type": "object",
        "properties": cleaned_properties,
        "required": raw.get("required", []),
        "additionalProperties": False,
    }


_TOOL_DESCRIPTIONS: dict[str, str] = {
    "list_students": (
        "List students within the caller's authorized scope, optionally filtered by a partial name. "
        "Use this first to resolve an exact student_id before calling other student-specific tools; "
        "if multiple students match a name query, ask the user to disambiguate before taking action."
    ),
    "get_roadmap": (
        "Fetch the structured learning roadmap (goals and milestones) for an authorized student_id. "
        "Resolve the exact student_id via list_students first if needed. "
        "Returns a 'not_found' error if no roadmap exists for that student yet."
    ),
    "list_sessions": (
        "List mentoring and coaching sessions for an authorized student_id, filtered by 'upcoming', 'past', or 'all'. "
        "Always use this to look up the exact session_id and current start time before attempting to reschedule a session."
    ),
    "get_progress": (
        "Retrieve chronological progress logs for an authorized student_id, optionally bounded by 'from' and 'to' dates (YYYY-MM-DD). "
        "Use this when asked about recent mentor updates, academic progress, or activity history."
    ),
    "search_faqs": (
        "Search Alcovia program FAQs and operational policies using keywords or a natural-language question. "
        "Results are automatically scoped to the caller's role (internal coach policies are hidden from teens and parents)."
    ),
    "reschedule_session": (
        "Reschedule an upcoming scheduled session to a new date and time using an exact session_id and an ISO-8601 new_datetime with an explicit timezone offset (e.g., +05:30 for IST or Z). "
        "Requires an active student, at least 12 hours notice from now for both old and new times, no winter break dates (2026-12-30 through 2027-01-03 IST), max 3 reschedules per student per month, and no student or mentor schedule conflicts."
    ),
    "escalate_to_coach": (
        "Create an escalation task for an authorized student's assigned coach with a clear reason and urgency ('low', 'normal', or 'high'). "
        "Confirm the exact student_id via list_students first and use this when a request needs human coach follow-up or falls outside automated policy."
    ),
    "log_feedback": (
        "Record structured feedback ('praise', 'concern', 'suggestion', or 'other') for an authorized student_id. "
        "Confirm the exact student_id via list_students first before logging feedback."
    ),
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": tool_name,
        "description": _TOOL_DESCRIPTIONS[tool_name],
        "parameters": _clean_json_schema(model_cls),
    }
    for tool_name, model_cls in TOOL_ARG_MODELS.items()
]
