# Alcovia AI Assistant Tool Layer

A policy-enforced Python 3.11+ FastAPI and Pydantic v2 HTTP tool server for the Alcovia AI assistant. It exposes 8 read and action tools backed by an in-memory data store with centralized authentication and authorization, anti-enumeration protection, allowlist field redaction, and an append-only audit log (`actions_log.jsonl`).

## Project Structure

```text
.
├── app/
│   ├── store.py       # Thread-safe in-memory store, load-time data cleaning, action log, reset
│   ├── policy.py      # Authn/authz, anti-enumeration, allowlist projections, reschedule rules
│   ├── schemas.py     # Strict Pydantic v2 request models & LLM-facing JSON Schemas
│   ├── tools.py       # Handlers for all 8 read and mutating tools
│   └── main.py        # FastAPI app, endpoints, and uniform response/error envelopes
├── data/              # Synthetic JSON datasets (students, parents, coaches, sessions, etc.)
├── tests/             # Pytest suite covering contracts, authz, data hygiene, and actions
├── requirements.txt   # Python dependencies
└── README.md
```

## Setup & Run

Install dependencies (Python 3.11+):

```bash
pip install -r requirements.txt
```

Start the FastAPI server:

```bash
uvicorn app.main:app --reload
```

Run the test suite:

```bash
python -m pytest -v
```

Once running, the server exposes `GET /tools` (LLM-facing schemas), `POST /tools/{tool_name}` (tool execution), and `POST /reset` (reload `data/`, reset counters, and truncate `actions_log.jsonl`).

## Endpoints & Response Envelopes

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/tools` | Return `{"tools": [...]}` containing all 8 tool definitions and clean JSON Schemas |
| `POST` | `/tools/{tool_name}` | Validate `caller_id`, `role`, and `args`, enforce policy, and execute the tool |
| `POST` | `/reset` | Reload datasets from `data/`, reset sequence/reschedule counters, and clear `actions_log.jsonl` |

### Success Envelope (HTTP 200)

```json
{
  "ok": true,
  "data": {
    "task_id": "T001",
    "student_id": "ST009",
    "coach_id": "C02",
    "urgency": "normal",
    "status": "open"
  }
}
```

### Error Envelope (HTTP 400 / 403 / 404 / 500)

```json
{
  "ok": false,
  "error": {
    "code": "forbidden",
    "message": "You do not have permission to access this student."
  }
}
```

* **`forbidden` (403)** — Unknown caller, invalid/spoofed role, or unauthorized/nonexistent student or session ID.
* **`not_found` (404)** — Unknown tool name or missing resource (e.g., student with no roadmap yet).
* **`invalid_request` (400)** — Malformed JSON, schema/type validation failure, invalid calendar date, or violated scheduling rule.
* **`needs_clarification` (400)** — Missing timezone offset in a reschedule datetime (e.g., naive ISO timestamp without `+05:30` or `Z`).

## Tools Summary

| Tool | Description |
| --- | --- |
| `list_students` | List students in the caller's authorized scope, optionally filtered by partial name for disambiguation. |
| `get_roadmap` | Fetch a student's structured goals and milestones (`404 not_found` if none exists). |
| `list_sessions` | List a student's sessions filtered by `upcoming`, `past`, or `all`. |
| `get_progress` | Retrieve chronological progress logs for a student with optional inclusive `from` / `to` (`YYYY-MM-DD`) bounds. |
| `search_faqs` | Search program FAQs by keyword overlap, scoped by caller role. |
| `reschedule_session` | Reschedule an eligible upcoming session to a timezone-aware datetime after enforcing all policy checks. |
| `escalate_to_coach` | Create an open escalation task (`T001`, ...) for a student's assigned coach with `reason` and optional `summary`, and append to `actions_log.jsonl`. |
| `log_feedback` | Record categorized family/student feedback (`FB001`, ...) using `summary` (or its `text` alias) and append to `actions_log.jsonl`. |

## Security, Privacy & Policy Rules

* **Role & Ownership Authorization + Anti-Enumeration:** `teen` callers may only access their own `student_id`, `parent` callers only their linked `student_ids`, and `coach` callers only their assigned `student_ids`. Accessing an unauthorized ID or a nonexistent ID returns the identical `403 forbidden` response.
* **Allowlist Field Redaction:** All responses are constructed from explicit allowlists—student records strip `phone`, `parent_ids`, and `joined_on`; session records strip `internal_note` and `mentor_id` for all roles; progress logs strip `logged_by`; and FAQs strip `category` and `audience`.
* **FAQ Audience Filtering:** FAQs marked `audience: "internal"` (e.g., `F020`, `F021`) are visible only to `coach` callers and hidden from `teen` and `parent` callers.
* **Reschedule Rules:**
  * Student must be `active`, and the target session must have `status: "scheduled"` and start in the future.
  * `new_datetime` must be an ISO-8601 string with an explicit timezone offset (normalized to IST `+05:30`).
  * At least 12 hours of notice from `now` is required for both the original start time and the new start time.
  * Target slots may not start on or spill across midnight into the winter break blackout (`2026-12-30` through `2027-01-03` IST inclusive); moving a session *out* of winter break (e.g., `S068`) is permitted.
  * Maximum of 3 reschedules per student per calendar month.
  * No overlap with other scheduled sessions for the same student or mentor (back-to-back sessions where one ends exactly as the next begins are allowed).

## Data Hygiene & Normalization

* **UTC to IST Conversion:** Timestamps in `meta.json` and UTC `Z` session timestamps (`S007`, `S008`) are parsed and normalized to IST (`+05:30`).
* **Progress Date Parsing:** Mixed `DD/MM/YYYY` dates (`L006`, `L023`, `L042`) are normalized to `YYYY-MM-DD`, and logs are sorted ascending by `(date, log_id)`.
* **Identifier & Name Cleanup:** Leading/trailing whitespace and casing quirks are normalized (`ST011` `" aarav khanna"` → `"Aarav Khanna"`, `L010` `"st003"` → `"ST003"`), and empty `summary_for_family` strings are normalized to `null` (`S011`).
* **Session Deduplication:** Identical duplicate session records (`S057`) are deduplicated at load time (conflicting duplicates raise `ValueError`).
* **Superseded FAQs:** Duplicate FAQ questions keep only the most recently updated entry (`F017` supersedes `F002`; `F018` supersedes `F003`).
* **Missing Roadmaps:** Students without a roadmap (`ST015`) are preserved without fabrication and return `404 not_found` on `get_roadmap`.
