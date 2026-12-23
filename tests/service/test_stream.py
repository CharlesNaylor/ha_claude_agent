"""Test the NDJSON events the service emits. Run with service/requirements.txt."""
import asyncio
import json
import os
import sys
from pathlib import Path

os.environ.update(HA_LLAT="x", BRIDGE_SHARED_SECRET="s")
sys.path.insert(0, str(Path(__file__).parents[2] / "service"))

import main  # noqa: E402
from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)


def text(value):
    return StreamEvent(
        uuid="u",
        session_id="s",
        event={
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": value},
        },
    )


def result(subtype="success"):
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=subtype != "success",
        num_turns=1,
        session_id="s",
    )


def run(monkeypatch, messages, fail=None, language=None):
    async def fake_query(prompt, options):
        for message in messages:
            yield message
        if fail:
            raise fail

    async def no_tools():
        return [main.HA_ALL_TOOLS]

    monkeypatch.setattr(main, "query", fake_query)
    monkeypatch.setattr(main, "ha_disallowed_tools", no_tools)

    async def collect():
        return [json.loads(line) async for line in main._stream_events("hi", None, language)]

    return asyncio.run(collect())


def test_event_order_and_no_tool_payloads(monkeypatch):
    events = run(
        monkeypatch,
        [
            text("Let me check."),
            AssistantMessage(content=[TextBlock("Let me check.")], model="m"),
            AssistantMessage(
                content=[ToolUseBlock("t1", "WebSearch", {"query": "private"})], model="m"
            ),
            UserMessage(content=[ToolResultBlock("t1", "private", None)]),
            text("Rain."),
            result(),
        ],
    )
    assert [e["type"] for e in events] == [
        "delta", "tool_call", "tool_result", "delta", "done",
    ]
    assert events[1] == {"type": "tool_call", "id": "t1", "name": "WebSearch"}
    assert events[2]["error"] is False
    assert "private" not in json.dumps(events)


def test_max_turns_and_crash_report_errors(monkeypatch):
    events = run(monkeypatch, [text("Hm."), result("error_max_turns")])
    assert [e["type"] for e in events] == ["delta", "error", "done"]
    events = run(monkeypatch, [text("Hm.")], fail=RuntimeError("boom"))
    assert [e["type"] for e in events] == ["delta", "error", "done"]


def test_slow_lookup_is_announced_once_and_only_in_english(monkeypatch):
    def call(id_, name, **tool_input):
        return AssistantMessage(content=[ToolUseBlock(id_, name, tool_input)], model="m")

    def deltas(messages, language=None):
        events = run(monkeypatch, messages, language=language)
        return [e["text"] for e in events if e["type"] == "delta"]

    two = [call("1", "WebSearch"), call("2", "WebFetch"), text("Rain."), result()]
    assert deltas(two, "en-US") == ["Let me check.", "Rain."]
    assert deltas(two, "de") == ["Rain."]

    ha = "mcp__home_assistant__"
    weather = call("1", ha + "ha_get_state", entity_id="weather.home")
    assert deltas([weather, result()]) == ["Let me check."]
    light = call("1", ha + "ha_call_service", domain="light", service="turn_on")
    assert deltas([light, text("Done."), result()]) == ["Done."]
    assert deltas([text("Hm. "), call("1", "WebSearch"), result()]) == ["Hm. "]
