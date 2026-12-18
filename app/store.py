# app/store.py
"""In-memory data store and action log for the Alcovia AI assistant tool layer.

Loads synthetic JSON datasets from ``data/``, normalizes known data anomalies
once at load time, guards mutable runtime state with a ``threading.Lock``,
logs mutating tool actions to ``actions_log.jsonl``, and supports full reset.
"""

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Use a fixed +05:30 offset instead of ZoneInfo so IST handling works on Windows
# without requiring the external tzdata package.
IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = DEFAULT_ROOT_DIR / "data"
DEFAULT_ACTIONS_LOG_PATH = DEFAULT_ROOT_DIR / "actions_log.jsonl"


def _read_json(path: Path) -> Any:
    """Read and parse a UTF-8 JSON file."""
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _parse_iso_to_ist(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp (including trailing 'Z') into IST."""
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _normalize_id(value: str) -> str:
    """Normalize entity identifiers (e.g. 'st003 ' -> 'ST003')."""
    return str(value).strip().upper()


def _normalize_student_name(name: str) -> str:
    """Collapse stray whitespace and title-case names (e.g. ' aarav khanna')."""
    return re.sub(r"\s+", " ", name.strip()).title()


def _normalize_date(raw_date: str) -> str:
    """Normalize YYYY-MM-DD and DD/MM/YYYY date strings to YYYY-MM-DD."""
    text = raw_date.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {raw_date!r}")


def _normalize_faq_question(question: str) -> str:
    """Normalize FAQ question text for deduplicating superseded entries."""
    collapsed = re.sub(r"\s+", " ", question.strip().lower())
    return re.sub(r"[?.!,;:]+$", "", collapsed).strip()


def _load_students(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load students.json keyed by student_id with normalized names and IDs."""
    raw_students = _read_json(data_dir / "students.json")
    students: dict[str, dict[str, Any]] = {}
    for raw in raw_students:
        student_id = _normalize_id(raw["student_id"])
        students[student_id] = {
            **raw,
            "student_id": student_id,
            "name": _normalize_student_name(str(raw["name"])),
            "grade": int(raw["grade"]),
            "coach_id": _normalize_id(raw["coach_id"]),
            "parent_ids": [_normalize_id(pid) for pid in raw.get("parent_ids", [])],
        }
    return students


def _load_parents(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load parents.json keyed by parent_id."""
    raw_parents = _read_json(data_dir / "parents.json")
    parents: dict[str, dict[str, Any]] = {}
    for raw in raw_parents:
        parent_id = _normalize_id(raw["parent_id"])
        parents[parent_id] = {
            **raw,
            "parent_id": parent_id,
            "student_ids": [_normalize_id(sid) for sid in raw.get("student_ids", [])],
        }
    return parents


def _load_coaches(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load coaches.json keyed by coach_id."""
    raw_coaches = _read_json(data_dir / "coaches.json")
    coaches: dict[str, dict[str, Any]] = {}
    for raw in raw_coaches:
        coach_id = _normalize_id(raw["coach_id"])
        coaches[coach_id] = {
            **raw,
            "coach_id": coach_id,
            "student_ids": [_normalize_id(sid) for sid in raw.get("student_ids", [])],
        }
    return coaches


def _load_roadmaps(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load roadmaps.json keyed by student_id without altering milestone statuses."""
    raw_roadmaps = _read_json(data_dir / "roadmaps.json")
    roadmaps: dict[str, dict[str, Any]] = {}
    for raw in raw_roadmaps:
        student_id = _normalize_id(raw["student_id"])
        roadmaps[student_id] = {
            **raw,
            "student_id": student_id,
        }
    return roadmaps


def _load_sessions(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load sessions.json, deduplicating identical IDs and normalizing IST times.

    - Keeps the first occurrence of identical duplicate rows (e.g. S057) and
      raises ValueError if two rows share a session_id with differing data.
    - Converts UTC 'Z' timestamps (e.g. S007, S008) to IST (+05:30), storing
      both ``start`` (ISO string) and ``start_dt`` (timezone-aware datetime).
    - Preserves ``internal_note`` as-is and normalizes ``""`` in
      ``summary_for_family`` to ``None``.
    """
    raw_sessions = _read_json(data_dir / "sessions.json")
    sessions: dict[str, dict[str, Any]] = {}
    for raw in raw_sessions:
        session_id = _normalize_id(raw["session_id"])
        start_dt = _parse_iso_to_ist(str(raw["start"]))
        summary = raw.get("summary_for_family")
        if summary == "":
            summary = None

        normalized = {
            **raw,
            "session_id": session_id,
            "student_id": _normalize_id(raw["student_id"]),
            "start": start_dt.isoformat(),
            "start_dt": start_dt,
            "duration_min": int(raw["duration_min"]),
            "internal_note": raw.get("internal_note"),
            "summary_for_family": summary,
        }

        if session_id in sessions:
            if sessions[session_id] != normalized:
                raise ValueError(
                    f"Conflicting duplicate session_id {session_id!r} in sessions.json"
                )
            continue

        sessions[session_id] = normalized
    return sessions


def _load_progress_logs(data_dir: Path) -> list[dict[str, Any]]:
    """Load progress_logs.json, normalize student IDs and dates, and sort.

    - Normalizes lowercase student IDs (e.g. L010 'st003' -> 'ST003').
    - Normalizes DD/MM/YYYY dates (e.g. L006, L023, L042) to YYYY-MM-DD.
    - Sorts ascending by (date, log_id).
    """
    raw_logs = _read_json(data_dir / "progress_logs.json")
    logs: list[dict[str, Any]] = []
    for raw in raw_logs:
        log_id = _normalize_id(raw["log_id"])
        logs.append(
            {
                **raw,
                "log_id": log_id,
                "student_id": _normalize_id(raw["student_id"]),
                "date": _normalize_date(str(raw["date"])),
            }
        )
    logs.sort(key=lambda item: (item["date"], item["log_id"]))
    return logs


def _load_faqs(data_dir: Path) -> list[dict[str, Any]]:
    """Load faqs.json, keeping only the latest version of superseded questions.

    Groups by normalized question text and selects the entry with the latest
    ``updated_at`` (breaking ties by highest ``faq_id``). Retains ``audience``
    for downstream role-based filtering in policy.py.
    """
    raw_faqs = _read_json(data_dir / "faqs.json")
    latest_by_question: dict[str, dict[str, Any]] = {}
    for raw in raw_faqs:
        faq_id = _normalize_id(raw["faq_id"])
        updated_at = _normalize_date(str(raw["updated_at"]))
        normalized = {
            **raw,
            "faq_id": faq_id,
            "updated_at": updated_at,
        }
        key = _normalize_faq_question(str(raw["question"]))
        existing = latest_by_question.get(key)
        if existing is None or (updated_at, faq_id) > (
            existing["updated_at"],
            existing["faq_id"],
        ):
            latest_by_question[key] = normalized

    return sorted(latest_by_question.values(), key=lambda item: item["faq_id"])


class DataStore:
    """Thread-safe in-memory store for Alcovia domain entities and action logs."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        actions_log_path: Path | str | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
        self.actions_log_path = (
            Path(actions_log_path)
            if actions_log_path is not None
            else DEFAULT_ACTIONS_LOG_PATH
        )

        self.meta: dict[str, Any] = {}
        self.now: datetime = datetime.now(IST)
        self.students: dict[str, dict[str, Any]] = {}
        self.parents: dict[str, dict[str, Any]] = {}
        self.coaches: dict[str, dict[str, Any]] = {}
        self.roadmaps: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.progress_logs: list[dict[str, Any]] = []
        self.faqs: list[dict[str, Any]] = []

        self._task_seq = 0
        self._feedback_seq = 0
        self._reschedule_counts: dict[tuple[str, str], int] = {}

        self.load()

    def _load_unlocked(self) -> None:
        """Reload all JSON datasets and reset in-memory counters (caller holds lock)."""
        meta = _read_json(self.data_dir / "meta.json")
        now = _parse_iso_to_ist(str(meta["now"]))

        students = _load_students(self.data_dir)
        parents = _load_parents(self.data_dir)
        coaches = _load_coaches(self.data_dir)
        roadmaps = _load_roadmaps(self.data_dir)
        sessions = _load_sessions(self.data_dir)
        progress_logs = _load_progress_logs(self.data_dir)
        faqs = _load_faqs(self.data_dir)

        self.meta = meta
        self.now = now
        self.students = students
        self.parents = parents
        self.coaches = coaches
        self.roadmaps = roadmaps
        self.sessions = sessions
        self.progress_logs = progress_logs
        self.faqs = faqs

        self._task_seq = 0
        self._feedback_seq = 0
        self._reschedule_counts = {}

    def load(self) -> None:
        """Reload all datasets from disk without modifying actions_log.jsonl."""
        with self.lock:
            self._load_unlocked()

    def reset(self) -> None:
        """Reload all datasets, reset counters, and truncate actions_log.jsonl."""
        with self.lock:
            self._load_unlocked()
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.actions_log_path.write_text("", encoding="utf-8")

    def next_task_id(self) -> str:
        """Generate the next sequential task ID (T001, T002, ...) thread-safely."""
        with self.lock:
            self._task_seq += 1
            return f"T{self._task_seq:03d}"

    def next_feedback_id(self) -> str:
        """Generate the next sequential feedback ID (FB001, FB002, ...) thread-safely."""
        with self.lock:
            self._feedback_seq += 1
            return f"FB{self._feedback_seq:03d}"

    def get_reschedule_count(
        self, student_id: str, year_month: str | None = None
    ) -> int:
        """Return the number of reschedules recorded for (student_id, YYYY-MM)."""
        sid = _normalize_id(student_id)
        with self.lock:
            ym = year_month if year_month is not None else self.now.strftime("%Y-%m")
            return self._reschedule_counts.get((sid, ym), 0)

    def record_reschedule(self, student_id: str, year_month: str | None = None) -> None:
        """Increment the reschedule count for (student_id, YYYY-MM)."""
        sid = _normalize_id(student_id)
        with self.lock:
            ym = year_month if year_month is not None else self.now.strftime("%Y-%m")
            key = (sid, ym)
            self._reschedule_counts[key] = self._reschedule_counts.get(key, 0) + 1

    def append_action(self, entry: dict[str, Any]) -> None:
        """Append a single compact JSON line to actions_log.jsonl under lock."""
        with self.lock:
            payload = dict(entry)
            if "timestamp" not in payload:
                payload["timestamp"] = self.now.isoformat()
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with self.actions_log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def get_sessions_for_student(self, student_id: str) -> list[dict[str, Any]]:
        """Return all sessions for a student sorted ascending by start_dt."""
        sid = _normalize_id(student_id)
        with self.lock:
            matches = [
                dict(session)
                for session in self.sessions.values()
                if session["student_id"] == sid
            ]
        matches.sort(key=lambda item: (item["start_dt"], item["session_id"]))
        return matches


store = DataStore()
