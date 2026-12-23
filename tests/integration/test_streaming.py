"""Test the bridge's event handling against Home Assistant's own chat log."""
import json
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.helpers import chat_session
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.claude_bridge.conversation import ERROR_SPEECH

CHECK = {"type": "delta", "text": "Let me check."}
CALL = {"type": "tool_call", "id": "t1", "name": "WebSearch"}
RESULT = {"type": "tool_result", "id": "t1", "name": "WebSearch", "error": False}
ANSWER = {"type": "delta", "text": "Rain at four."}
DONE = {"type": "done"}


class FakeResponse:
    """Stands in for the aiohttp response."""

    def __init__(self, events, fail=None, reply=None):
        self.headers = {
            "Content-Type": "application/json" if reply else "application/x-ndjson"
        }
        self._events, self._fail, self._reply = events, fail, reply

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def raise_for_status(self):
        return None

    async def json(self):
        return {"reply": self._reply}

    @property
    def content(self):
        return self._lines()

    async def _lines(self):
        for event in self._events:
            yield (json.dumps(event) + "\n").encode()
        if self._fail:
            raise self._fail


@pytest.fixture
async def ask(hass):
    """Return a function that runs one turn and captures the live deltas."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    entry = MockConfigEntry(
        domain="claude_bridge", data={"url": "http://x/converse", "secret": "s"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    agent_id = hass.states.async_entity_ids("conversation")
    agent_id = next(e for e in agent_id if "claude" in e)

    async def _ask(response, conversation_id=None):
        deltas = []
        http = MagicMock()
        if isinstance(response, Exception):
            http.post.side_effect = response
        else:
            http.post.return_value = response
        user_input = conversation.ConversationInput(
            text="hi",
            context=Context(),
            conversation_id=conversation_id,
            device_id=None,
            satellite_id=None,
            language="en",
            agent_id=agent_id,
        )
        agent = conversation.async_get_agent(hass, agent_id)
        with (
            patch(
                "custom_components.claude_bridge.conversation.async_get_clientsession",
                return_value=http,
            ),
            chat_session.async_get_chat_session(hass, conversation_id) as session,
            conversation.async_get_chat_log(
                hass,
                session,
                user_input,
                chat_log_delta_listener=lambda _log, delta: deltas.append(delta),
            ) as chat_log,
        ):
            result = await agent._async_handle_message(user_input, chat_log)
            content = list(chat_log.content)
        speech = result.response.speech["plain"]["speech"]
        return speech, deltas, content, session.conversation_id

    return _ask


async def test_reports_streaming(hass, ask):
    entity_id = next(e for e in hass.states.async_entity_ids("conversation") if "claude" in e)
    assert conversation.async_get_agent_info(hass, entity_id).supports_streaming


async def test_interim_speech_is_flushed_before_tool_call(ask):
    speech, deltas, content, _ = await ask(
        FakeResponse([CHECK, CALL, RESULT, ANSWER, DONE])
    )
    assert speech == "Rain at four."
    kinds = [next(k for k in ("role", "content", "tool_calls") if k in d) for d in deltas]
    assert kinds[:4] == ["role", "content", "content", "tool_calls"]
    assert deltas[2]["content"] == "\n\n"
    # The answer is a separate message, after the tool result.
    assert [c.role for c in content[-3:]] == ["assistant", "tool_result", "assistant"]
    assert content[-3].tool_calls[0].external


async def test_parallel_and_consecutive_tools_without_text(ask):
    call2, result2 = {**CALL, "id": "t2"}, {**RESULT, "id": "t2", "error": True}
    call3, result3 = {**CALL, "id": "t3"}, {**RESULT, "id": "t3"}
    speech, deltas, content, _ = await ask(
        FakeResponse([CALL, call2, RESULT, result2, call3, result3, ANSWER, DONE])
    )
    assert speech == "Rain at four."
    assert "\n\n" not in [d.get("content") for d in deltas]
    assert [len(c.tool_calls) for c in content if getattr(c, "tool_calls", None)] == [2, 1]


async def test_old_service_stream_still_works(ask):
    speech, *_ = await ask(FakeResponse([CHECK, ANSWER, DONE]))
    assert speech == "Let me check.Rain at four."


@pytest.mark.parametrize(
    ("events", "fail"),
    [
        ([CHECK, CALL, {"type": "error", "message": "secret detail"}], None),
        ([CHECK, CALL, RESULT], aiohttp.ClientPayloadError("dropped")),
        ([CHECK, CALL], TimeoutError()),
        ([CHECK], None),
    ],
)
async def test_failure_after_speech_started_is_streamed(ask, events, fail):
    speech, deltas, *_ = await ask(FakeResponse(events, fail))
    assert ERROR_SPEECH in speech
    assert "secret detail" not in speech
    assert ERROR_SPEECH in deltas[-1]["content"]


async def test_connection_failure(ask):
    speech, *_ = await ask(aiohttp.ClientConnectionError("10.0.0.1 refused"))
    assert speech == ERROR_SPEECH


async def test_non_streaming_reply(ask):
    speech, *_ = await ask(FakeResponse([], reply="Hello."))
    assert speech == "Hello."


async def test_empty_reply_does_not_repeat_previous_turn(ask):
    *_, conversation_id = await ask(FakeResponse([ANSWER, DONE]))
    speech, *_ = await ask(FakeResponse([DONE]), conversation_id)
    assert speech == ""
