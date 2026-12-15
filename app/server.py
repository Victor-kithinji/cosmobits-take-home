from __future__ import annotations

import logging
from typing import Annotated, Any, Callable, Literal

from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app import utils
from app.schema import Category, ToolReply, fmt_slot, settings

mcp = FastMCP("Loan Officer Assistant")
logger = logging.getLogger(__name__)
audit = logging.getLogger("loan.audit")

APPLICANTS = {"loan-officer", "applicants"}
CALENDAR = {"loan-officer", "calendar"}
MAIL = {"loan-officer", "mail"}
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
PROPOSE = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False)

ApplicantId = Annotated[str, Field(description="Applicant id, e.g. A-101.")]
Day = Annotated[str, Field(description="'today', 'tomorrow', a weekday such as 'Thursday', or a date such as 2026-12-17.")]
Duration = Annotated[int, Field(description="Length in minutes.", ge=5, le=480)]
EventId = Annotated[str | None, Field(description="Event id, if known (from calendar_list_events).")]
CurrentDay = Annotated[str | None, Field(description="Day the meeting is on now, e.g. 'Thursday'.")]
CurrentTime = Annotated[str | None, Field(description="Time the meeting is at now, e.g. '3pm'.")]


def _audit(level: int, entry: dict[str, Any], outcome: str, **more: Any) -> None:
    fields = {**entry, "outcome": outcome, **more}
    audit.log(level, " ".join(f"{k}={v}" for k, v in fields.items() if v is not None))


def _answer(tool: str, entry: dict[str, Any], fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run a tool's _data function and audit the outcome. A question or a taken slot is a normal reply; a data file
    that cannot be read is a ToolError. How the agent should behave is set in runbook.md only."""
    entry = {"tool": tool, **entry}
    try:
        result = fn()
    except utils.NeedsClarification as exc:
        _audit(logging.INFO, entry, "needs_clarification")
        return ToolReply(status="needs_clarification", message=str(exc)).model_dump()
    except utils.SlotTaken as exc:
        _audit(logging.INFO, entry, "slot_taken")
        return ToolReply(status="slot_taken", message=str(exc), conflicts=[utils.event_view(c) for c in exc.conflicts],
                         suggestions=[fmt_slot(s) for s in exc.suggestions]).model_dump()
    except utils.DataUnavailable as exc:
        _audit(logging.WARNING, entry, "unavailable")
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        logger.warning("loan tool %s failed: %s", tool, exc)
        _audit(logging.WARNING, entry, "failed")
        raise
    _audit(logging.INFO, entry, result.get("status", "read"), proposal_id=result.get("proposal_id"))
    return result


@mcp.tool(tags=APPLICANTS, annotations=READ_ONLY)
def applicants_list() -> dict[str, Any]:
    """List the applicants: id, loan product, business and amount requested. No personal details."""
    return _answer("applicants_list", {}, utils.applicants_list_data)


@mcp.tool(tags=APPLICANTS, annotations=READ_ONLY)
def applicant_summary(applicant_id: ApplicantId) -> dict[str, Any]:
    """Score, risk band, recommendation, requested and recommended amount, the three main reasons, monthly figures and
    flags for one applicant."""
    return _answer("applicant_summary", {"applicant_id": applicant_id},
                   lambda: utils.applicant_summary_data(applicant_id))


@mcp.tool(tags=APPLICANTS, annotations=READ_ONLY)
def statements_list(
    applicant_id: ApplicantId,
    category: Annotated[Category | None, Field(description="Only this category.")] = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Most recent N transactions.")] = 30,
) -> dict[str, Any]:
    """An applicant's classified transactions, newest first, with personal details redacted."""
    return _answer("statements_list", {"applicant_id": applicant_id},
                   lambda: utils.statements_list_data(applicant_id, category, limit))


@mcp.tool(tags=CALENDAR, annotations=READ_ONLY)
def calendar_list_events(day: Annotated[str | None, Field(description="Only this day. Omit for the whole calendar.")] = None) -> dict[str, Any]:
    """List the loan officer's calendar events."""
    return _answer("calendar_list_events", {}, lambda: utils.calendar_list_events_data(day))


@mcp.tool(tags=CALENDAR, annotations=READ_ONLY)
def calendar_find_free_slots(
    day: Day,
    duration_minutes: Duration = 30,
    part_of_day: Literal["morning", "afternoon", "any"] = "any",
) -> dict[str, Any]:
    """Free start times on a day, inside working hours, on a 30-minute grid."""
    return _answer("calendar_find_free_slots", {},
                   lambda: utils.calendar_find_free_slots_data(day, duration_minutes, part_of_day))


@mcp.tool(tags=CALENDAR, annotations=PROPOSE)
def calendar_propose_create_event(
    title: Annotated[str, Field(description="Short title, e.g. 'Follow-up call: A-103'.")],
    day: Day,
    duration_minutes: Duration = 30,
    start_time: Annotated[str | None, Field(description="Exact start time, if the officer gave one.")] = None,
    part_of_day: Annotated[Literal["morning", "afternoon"] | None, Field(description="If only 'morning' or 'afternoon' was given.")] = None,
    applicant_id: Annotated[str | None, Field(description="Applicant to invite, if any.")] = None,
) -> dict[str, Any]:
    """Propose a new calendar event at start_time, or at the earliest free slot of part_of_day. Nothing is booked
    until the officer approves."""
    return _answer("calendar_propose_create_event", {"applicant_id": applicant_id},
                   lambda: utils.calendar_propose_create_event_data(title, day, duration_minutes, start_time,
                                                                     part_of_day, applicant_id))


@mcp.tool(tags=CALENDAR, annotations=PROPOSE)
def calendar_propose_move_event(
    new_day: Day,
    event_id: EventId = None,
    current_day: CurrentDay = None,
    current_time: CurrentTime = None,
    new_time: Annotated[str | None, Field(description="New start time. Omit to keep the same time.")] = None,
) -> dict[str, Any]:
    """Propose moving an existing event, keeping its length. Nothing changes until the officer approves."""
    return _answer("calendar_propose_move_event", {"event_id": event_id},
                   lambda: utils.calendar_propose_move_event_data(new_day, event_id, current_day, current_time, new_time))


@mcp.tool(tags=CALENDAR, annotations=PROPOSE)
def calendar_propose_cancel_event(
    event_id: EventId = None,
    current_day: CurrentDay = None,
    current_time: CurrentTime = None,
) -> dict[str, Any]:
    """Propose cancelling an event. Nothing changes until the officer approves."""
    return _answer("calendar_propose_cancel_event", {"event_id": event_id},
                   lambda: utils.calendar_propose_cancel_event_data(event_id, current_day, current_time))


@mcp.tool(tags=MAIL, annotations=PROPOSE)
def mail_propose_email(
    applicant_id: ApplicantId,
    subject: Annotated[str, Field(description="Email subject.")],
    body: Annotated[str, Field(description="Plain-text body; {{applicant_name}} is filled in locally.")],
) -> dict[str, Any]:
    """Propose an email to an applicant. It is never sent: once approved it is saved to the outbox/ folder."""
    return _answer("mail_propose_email", {"applicant_id": applicant_id},
                   lambda: utils.mail_propose_email_data(applicant_id, subject, body))


mcp_app = mcp.http_app(path="/mcp", stateless_http=True)
APP = FastAPI(title="Loan Officer Assistant", lifespan=mcp_app.lifespan)
APP.mount("/loan-officer", mcp_app)


@APP.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "today": settings.today.isoformat(), "mcp_path": "/loan-officer/mcp",
            "note": "Over HTTP the tools can read and propose only. Approving happens in the terminal app."}
