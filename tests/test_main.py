import json

import pytest
from fastmcp import Client

from app import utils
from app.main import ChatSession
from app.server import mcp
from tests.conftest import FakeLLM, text, tool_use

BOOK = tool_use("calendar_propose_create_event", {"title": "Follow-up call: A-103", "day": "tomorrow",
                                                  "part_of_day": "afternoon", "duration_minutes": 30, "applicant_id": "A-103"})


async def run(llm, message, approve=lambda p: True):
    asked = []

    def approver(p):
        asked.append(p)
        return approve(p)

    async with Client(mcp) as client:
        session = ChatSession(client, llm, approve=approver, log=lambda s: None)
        reply = await session.send(message)
    return reply, asked


async def test_rejected_proposal_changes_nothing(sandbox):
    before = sandbox.calendar.read_bytes()
    llm = FakeLLM([BOOK], [text("Okay, not booked.")])
    reply, asked = await run(llm, "Book a 30-minute follow-up call with A-103 tomorrow afternoon.", approve=lambda p: False)
    assert len(asked) == 1
    assert sandbox.calendar.read_bytes() == before
    last_tool_result = json.loads(llm.requests[1]["messages"][-1]["content"])
    assert last_tool_result["officer_decision"]["status"] == "rejected_by_officer"


async def test_approved_proposal_is_applied(sandbox):
    llm = FakeLLM([BOOK], [text("Booked for 13:00.")])
    await run(llm, "Book a 30-minute follow-up call with A-103 tomorrow afternoon.")
    events = utils.load_calendar()
    new = [e for e in events if e.title == "Follow-up call: A-103"]
    assert len(new) == 1 and new[0].start.strftime("%Y-%m-%d %H:%M") == "2026-12-15 13:00"
    assert new[0].attendees == ["a103@example.com"]


async def test_model_saying_done_does_not_do_anything(sandbox):
    before = sandbox.calendar.read_bytes()
    reply, asked = await run(FakeLLM([text("Done, I booked it and emailed them.")]), "Book something with A-103")
    assert asked == []
    assert sandbox.calendar.read_bytes() == before
    assert not sandbox.outbox.exists()


async def test_email_goes_to_outbox_with_real_name_locally(sandbox):
    draft = tool_use("mail_propose_email", {"applicant_id": "A-101", "subject": "Receipts for the last three months",
                                            "body": "Dear {{applicant_name}},\n\nPlease send your receipts.\n\nLoan Officer"})
    llm = FakeLLM([draft], [text("Saved to the outbox.")])
    await run(llm, "Email A-101 asking for their last three months of receipts.")
    files = list(sandbox.outbox.glob("A-101_*.md"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "To: a101@example.com" in body and "Dear Wanjiru," in body
    utils.assert_clean(llm.requests)


async def test_officer_typing_a_name_is_redacted_before_the_llm():
    llm = FakeLLM([text("Sure.")])
    await run(llm, "Summarise Joseph Mwangi, phone 0700 000 102")
    sent = llm.requests[0]["messages"][1]["content"]
    assert "A-102" in sent and "Joseph" not in sent and "0700" not in sent


async def test_leak_in_history_blocks_the_call():
    llm = FakeLLM([text("never")])
    with pytest.raises(utils.PIIError):
        await utils.guarded_create(llm, tools=[], messages=[{"role": "user", "content": "a102@example.com"}])
    assert llm.requests == []



import httpx2
import openai

from app.main import GEMINI_SKIP_SIGNATURE, GeminiLLM, NoLLMAvailable, _openai_schema, gemini_models
from app.schema import settings


def _error(cls, status: int, headers: dict | None = None):
    response = httpx2.Response(status, headers=headers or {}, request=httpx2.Request("POST", "http://llm.test/v1"))
    return cls("boom", response=response, body=None)


class FakeGemini:
    """Stands in for the AsyncOpenAI client: each model either raises the given error or answers."""

    def __init__(self, errors: dict):
        self.errors, self.calls = errors, []
        self.chat = self.completions = self

    async def create(self, **request):
        self.calls.append(request)
        if request["model"] in self.errors:
            raise self.errors[request["model"]]
        return await FakeLLM([text("hello")])(**request)


def _gemini(monkeypatch, errors: dict, models=("flash-lite", "flash")):
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    llm = GeminiLLM(list(models))
    llm.client = FakeGemini(errors)
    return llm


async def test_rate_limited_model_rests_and_the_next_one_answers(monkeypatch):
    llm = _gemini(monkeypatch, {"flash-lite": _error(openai.RateLimitError, 429, {"retry-after": "30"})})
    response = await llm(messages=[{"role": "user", "content": "hi"}])
    assert response.choices[0].message.content == "hello" and llm.last_used == "flash"
    await llm(messages=[{"role": "user", "content": "again"}])
    assert [c["model"] for c in llm.client.calls] == ["flash-lite", "flash", "flash"]


async def test_every_model_over_its_limit_says_so(monkeypatch):
    limit = _error(openai.RateLimitError, 429)
    llm = _gemini(monkeypatch, {"flash-lite": limit, "flash": limit})
    with pytest.raises(NoLLMAvailable, match="free-tier limit"):
        await llm(messages=[{"role": "user", "content": "hi"}])


async def test_rejected_key_stops_with_a_clear_message(monkeypatch):
    llm = _gemini(monkeypatch, {"flash-lite": _error(openai.AuthenticationError, 401)})
    with pytest.raises(NoLLMAvailable, match="GEMINI_API_KEY"):
        await llm(messages=[{"role": "user", "content": "hi"}])


def test_no_key_explains_what_to_set(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", None)
    assert gemini_models() == []
    with pytest.raises(NoLLMAvailable, match="GEMINI_API_KEY"):
        GeminiLLM([])


def test_earlier_tool_calls_get_a_thought_signature():
    history = [{"role": "assistant", "tool_calls": [tool_use("applicants_list", {})]}]
    patched = GeminiLLM.with_signatures(history)
    assert patched[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == GEMINI_SKIP_SIGNATURE
    assert "extra_content" not in history[0]["tool_calls"][0]


def test_tool_schemas_are_simplified():
    schema = {"type": "object", "properties": {"t": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}}}
    assert _openai_schema(schema) == {"type": "object", "properties": {"t": {"type": "string"}}}


async def test_bad_tool_arguments_go_back_to_the_model_as_an_error(sandbox):
    broken = {"id": "call_1", "type": "function", "function": {"name": "applicants_list", "arguments": "{not json"}}
    llm = FakeLLM([broken], [text("Sorry.")])
    await run(llm, "List applicants")
    assert json.loads(llm.requests[1]["messages"][-1]["content"])["status"] == "error"


def test_runbook_is_the_system_prompt_and_is_complete():
    from app.main import SYSTEM_PROMPT, load_runbook

    prompt = load_runbook()
    assert prompt == SYSTEM_PROMPT
    assert "${" not in prompt
    assert "Monday 14 December 2026" in prompt and "A-101, A-102, A-103" in prompt
    for section in ("## Role", "## Rules", "## Tools", "## Workflow", "## Replies", "Applicant summary",
                    "Completed change", "Officer said no", "Clash", "Unclear request", "Email to an applicant"):
        assert section in prompt
    assert "{{applicant_name}}" in prompt
    utils.assert_clean({"messages": [{"role": "system", "content": prompt}]})
    tools = {"applicants_list", "applicant_summary", "statements_list", "calendar_list_events",
                   "calendar_find_free_slots", "calendar_propose_create_event", "calendar_propose_move_event",
                   "calendar_propose_cancel_event", "mail_propose_email"}
    assert all(f"`{name}`" in prompt for name in tools), "every tool must be in the runbook's tool table"


async def test_proposals_say_who_the_meeting_involves():
    from fastmcp import Client

    async with Client(mcp) as c:
        r = await c.call_tool("calendar_propose_cancel_event", {"event_id": "e6"})
    assert r.structured_content["attendees"] == ["A-102"]
