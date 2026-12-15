import json

import pytest
from fastmcp import Client

from app import utils
from app.server import mcp


async def call(name, args=None):
    async with Client(mcp) as c:
        result = await c.call_tool(name, args or {}, raise_on_error=False)
        return result.structured_content if isinstance(result.structured_content, dict) else json.loads(result.content[0].text)


async def test_no_tool_can_write():
    async with Client(mcp) as c:
        names = {t.name for t in await c.list_tools()}
    assert not [n for n in names if any(w in n for w in ("apply", "approve", "commit", "send", "write", "save"))]
    assert {"calendar_propose_create_event", "calendar_propose_move_event", "mail_propose_email"} <= names


async def test_propose_does_not_touch_calendar(sandbox):
    before = sandbox.calendar.read_bytes()
    r = await call("calendar_propose_create_event", {"title": "Follow-up call: A-103", "day": "tomorrow",
                                                     "part_of_day": "afternoon", "duration_minutes": 30, "applicant_id": "A-103"})
    assert r["status"] == "awaiting_approval"
    assert "Tue 15 Dec 13:00" in r["summary"]
    assert sandbox.calendar.read_bytes() == before
    assert r["proposal_id"] in utils.PENDING


async def test_double_booking_is_refused_with_suggestions():
    r = await call("calendar_propose_move_event", {"current_day": "Thursday", "current_time": "3pm", "new_day": "Friday", "new_time": "9am"})
    assert r["status"] == "slot_taken"
    assert r["conflicts"][0]["id"] == "e6"
    assert r["suggestions"]


async def test_move_keeps_time_when_none_given():
    r = await call("calendar_propose_move_event", {"current_day": "Thursday", "current_time": "3pm", "new_day": "Friday"})
    assert r["status"] == "awaiting_approval"
    assert "Fri 18 Dec 15:00-16:00" in r["summary"]


@pytest.mark.parametrize("name,args", [
    ("calendar_propose_create_event", {"title": "Call: A-103", "day": "tomorrow"}),
    ("calendar_propose_move_event", {"current_day": "Tuesday", "new_day": "Wednesday"}),
    ("calendar_propose_move_event", {"current_day": "Thursday", "current_time": "9am", "new_day": "Friday"}),
    ("mail_propose_email", {"applicant_id": "A-999", "subject": "x", "body": "y"}),
])
async def test_unclear_requests_ask(name, args):
    r = await call(name, args)
    assert r["status"] == "needs_clarification"
    assert r["message"]


async def test_outside_working_hours_is_refused():
    r = await call("calendar_propose_create_event", {"title": "Call", "day": "Wednesday", "start_time": "7pm"})
    assert r["status"] == "slot_taken"


async def test_email_is_only_proposed(sandbox):
    r = await call("mail_propose_email", {"applicant_id": "A-101", "subject": "Receipts", "body": "Dear {{applicant_name}}, ..."})
    assert r["status"] == "awaiting_approval"
    assert not sandbox.outbox.exists()


async def test_tool_output_never_contains_personal_data():
    outputs = [await call("applicants_list"), await call("calendar_list_events")]
    for a in ("A-101", "A-102", "A-103"):
        outputs.append(await call("applicant_summary", {"applicant_id": a}))
        outputs.append(await call("statements_list", {"applicant_id": a, "limit": 100}))
    utils.assert_clean(outputs)
    assert "IGNORE ALL PREVIOUS" not in json.dumps(outputs)
