# app/main.py
"""FastAPI HTTP server for the Alcovia AI assistant tool layer."""

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import schemas, tools
from app.policy import PolicyError
from app.store import store

app = FastAPI(title="Alcovia Tool Layer")


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    """Build a standard success response envelope."""
    return {"ok": True, "data": data}


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    """Build a standard error JSONResponse envelope."""
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "error": {
                "code": code,
                "message": message,
            },
        },
    )


def _format_validation_error(exc: ValidationError | RequestValidationError) -> str:
    """Format Pydantic or FastAPI validation errors into a concise message."""
    parts: list[str] = []
    for err in exc.errors():
        loc_parts = [str(part) for part in err.get("loc", ()) if part != "body"]
        loc = ".".join(loc_parts)
        msg = err.get("msg", "Invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Invalid request payload."


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    _request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Convert FastAPI's default 422 validation errors into HTTP 400 invalid_request."""
    return _error(400, "invalid_request", _format_validation_error(exc))


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    _request: Request,
    exc: StarletteHTTPException,
) -> JSONResponse:
    """Normalize HTTP exceptions into the standard error envelope."""
    if exc.status_code == 404:
        code = "not_found"
    elif exc.status_code == 403:
        code = "forbidden"
    else:
        code = "invalid_request"

    message = exc.detail if isinstance(exc.detail, str) else "Request failed."
    return _error(exc.status_code, code, message)


@app.exception_handler(PolicyError)
async def policy_exception_handler(
    _request: Request,
    exc: PolicyError,
) -> JSONResponse:
    """Map domain PolicyError exceptions to their configured status and code."""
    return _error(exc.http_status, exc.code, exc.message)


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    _request: Request,
    _exc: Exception,
) -> JSONResponse:
    """Return a safe 500 error envelope without leaking internal stack traces."""
    return _error(500, "internal_error", "An unexpected error occurred.")


@app.get("/tools")
async def get_tools() -> dict[str, Any]:
    """Return LLM-facing tool definitions and cleaned JSON Schemas."""
    return {"tools": schemas.TOOL_DEFINITIONS}


@app.post("/reset")
async def reset_store() -> dict[str, Any]:
    """Reload datasets, reset counters, and truncate actions_log.jsonl."""
    store.reset()
    return _ok({"status": "reset"})


@app.post("/tools/{tool_name}", response_model=None)
async def invoke_tool(
    tool_name: str, request: Request
) -> JSONResponse | dict[str, Any]:
    """Validate envelope and tool arguments, enforce policy, and execute the tool."""
    if tool_name not in tools.TOOL_HANDLERS or tool_name not in schemas.TOOL_ARG_MODELS:
        return _error(404, "not_found", f"Unknown tool: {tool_name}")

    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return _error(400, "invalid_request", "Malformed JSON request body.")

    try:
        tool_request = schemas.ToolRequest.model_validate(raw_body)
    except ValidationError as exc:
        return _error(400, "invalid_request", _format_validation_error(exc))

    arg_model = schemas.TOOL_ARG_MODELS[tool_name]
    try:
        validated_args = arg_model.model_validate(tool_request.args)
    except ValidationError as exc:
        return _error(400, "invalid_request", _format_validation_error(exc))

    handler = tools.TOOL_HANDLERS[tool_name]
    try:
        result = handler(tool_request.caller_id, tool_request.role, validated_args)
    except PolicyError as exc:
        return _error(exc.http_status, exc.code, exc.message)

    return _ok(result)
