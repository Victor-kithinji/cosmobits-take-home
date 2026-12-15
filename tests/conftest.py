import copy
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openai.types.chat import ChatCompletion

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import utils
from app.schema import settings


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Every test gets its own copy of the calendar and an empty outbox. data/ is never touched."""
    calendar = tmp_path / "calendar.json"
    shutil.copy(settings.data_dir / "calendar.json", calendar)
    monkeypatch.setattr(settings, "calendar_path", calendar)
    monkeypatch.setattr(settings, "outbox_dir", tmp_path / "outbox")
    utils.PENDING.clear()
    yield SimpleNamespace(calendar=calendar, outbox=tmp_path / "outbox")
    utils.PENDING.clear()


def tool_use(name: str, args: dict[str, Any], id: str = "call_1") -> dict[str, Any]:
    """One OpenAI-format tool call, as a provider would return it."""
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def text(t: str) -> str:
    return t


class FakeLLM:
    """Plays back scripted turns as real ChatCompletion objects and records every request it receives.

    A turn is a list of tool calls (from tool_use) and/or strings (from text).
    """

    def __init__(self, *turns: list[Any]):
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def __call__(self, **request: Any) -> ChatCompletion:
        self.requests.append({**request, "messages": copy.deepcopy(request.get("messages", []))})
        turn = self.turns.pop(0) if self.turns else [text("ok")]
        calls = [b for b in turn if isinstance(b, dict)]
        words = "".join(b for b in turn if isinstance(b, str)) or None
        return ChatCompletion.model_validate({
            "id": "fake", "object": "chat.completion", "created": 0, "model": "fake",
            "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                         "message": {"role": "assistant", "content": words, "tool_calls": calls or None}}],
        })
