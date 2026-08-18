"""A start_session that fails must always answer the browser (issue #1).

The dashboard's "Starting session..." spinner only clears on an event. Before
this, a failed start produced none: the ACP handshake raised ``CancelledError``
(a ``BaseException``) past ``except Exception``, so nothing was sent and the
panel spun forever with the real reason buried in a DEBUG log line.
"""

import asyncio

import pytest
from hagent.web.routes import chat_ws


class FakeWS:
    """Collects the JSON events the handler sends."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        import json

        self.sent.append(json.loads(text))


@pytest.fixture(autouse=True)
def clean_slots():
    chat_ws._client_slots.clear()
    yield
    chat_ws._client_slots.clear()


@pytest.mark.asyncio
async def test_start_failure_reports_the_reason(monkeypatch):
    async def boom(**kwargs):
        raise RuntimeError("Agent command 'claude-agent-acp' not found on PATH")

    monkeypatch.setattr(chat_ws, "get_or_create_session", boom)
    ws = FakeWS()

    await chat_ws._handle_start_session(ws, "c" * 32, {"agent_key": "claude-code"})

    assert len(ws.sent) == 1
    event = ws.sent[0]
    assert event["event"] == "session_start_failed"
    assert "not found on PATH" in event["message"]


@pytest.mark.asyncio
async def test_cancelled_start_still_reports_before_propagating(monkeypatch):
    """CancelledError is a BaseException — it used to escape silently."""

    async def cancelled(**kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(chat_ws, "get_or_create_session", cancelled)
    ws = FakeWS()

    with pytest.raises(asyncio.CancelledError):
        await chat_ws._handle_start_session(ws, "c" * 32, {"agent_key": "claude-code"})

    assert [e["event"] for e in ws.sent] == ["session_start_failed"]


@pytest.mark.asyncio
async def test_session_limit_reports_as_a_start_failure(monkeypatch):
    """Hitting the slot cap must clear the spinner too, not just log."""
    client_id = "c" * 32

    class LiveClient:
        alive = True

    class LiveSession:
        client = LiveClient()

    monkeypatch.setattr(chat_ws, "get_session", lambda key: LiveSession())
    chat_ws._client_slots[client_id] = [
        f"slot{i}" for i in range(chat_ws.MAX_SESSIONS_PER_CLIENT)
    ]
    ws = FakeWS()

    await chat_ws._handle_start_session(ws, client_id, {"agent_key": "claude-code"})

    assert ws.sent[0]["event"] == "session_start_failed"
