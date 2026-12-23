"""External Claude Agent SDK service for the Claude Bridge HA integration.

The `/converse` endpoint negotiates on the request `Accept` header:

* `application/x-ndjson` (what the HA integration sends) -> stream the answer as
  newline-delimited JSON events (`{"type": "delta", "text": ...}`, `tool_call`
  and `tool_result` around each tool, then a final `{"type": "done"}`), so Home Assistant can push tokens into streaming TTS as
  the agent produces them.
* anything else -> the original single `{"reply": "..."}` JSON object.
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

import dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    ResultMessage,
    StreamEvent,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from memory_tool import memory_server

dotenv.load_dotenv()

# uvicorn only configures its own loggers; without this, INFO from the root
# logger is dropped.
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger()

WORKDIR = Path(os.environ.get("AGENT_WORKDIR", "."))  # contains .claude/skills/
MEMORY = WORKDIR / "memory" / "home_memory.md"
HA_LLAT = os.environ["HA_LLAT"]
HA_MCP_URL = os.environ.get("HA_MCP_URL", "http://homeassistant.local:8123/api/mcp")
SHARED_SECRET = os.environ["BRIDGE_SHARED_SECRET"]
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

# The HA MCP server exposes ~80 tools, including admin ones (restart, delete
# entities, backups, HACS). Only these are offered to the voice agent; every
# other HA tool is passed as disallowed so it's removed from the model's context.
HA_ALLOWED_TOOLS = {
    "ha_search",
    "ha_get_state",
    "ha_list_floors_areas",
    "ha_get_history",
    "ha_get_todo",
    "ha_set_todo_item",
    "ha_config_get_calendar_events",
    "ha_get_zone",
    "ha_call_service",  # restricted to CALL_SERVICE_DOMAINS by a PreToolUse hook
}
CALL_SERVICE_DOMAINS = {
    "light",
    "switch",
    "fan",
    "cover",
    "climate",
    "humidifier",
    "water_heater",
    "media_player",
    "vacuum",
    "scene",
    "script",
    "button",
    "input_boolean",
    "input_number",
    "input_select",
    "timer",
    "todo",
}

app = FastAPI()

logger = logging.getLogger()

# Maps a Home Assistant conversation_id to the SDK session id of its last turn,
# so follow-up utterances resume the same agent session (multi-turn context).
_sessions: dict[str, str] = {}


class Turn(BaseModel):
    text: str
    conversation_id: str | None = None
    language: str | None = None


def load_memory() -> str:
    return MEMORY.read_text() if MEMORY.exists() else "# Home memory\n(empty)\n"


_ha_disallowed: list[str] | None = None
_ha_last_failure: float = 0.0
HA_ALL_TOOLS = "mcp__home_assistant__*"
# A dead HA MCP endpoint must not stall voice requests: bound the listing call
# and, after a failure, skip retrying for a while.
HA_LIST_TIMEOUT_S = 3.0
HA_RETRY_AFTER_S = 60.0


async def _list_ha_tools() -> list[Any]:
    async with streamablehttp_client(
        HA_MCP_URL,
        headers={"Authorization": f"Bearer {HA_LLAT}"},
        timeout=HA_LIST_TIMEOUT_S,
    ) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return (await session.list_tools()).tools


async def ha_disallowed_tools() -> list[str]:
    """List HA MCP tools outside HA_ALLOWED_TOOLS (cached after first success).

    If HA can't be listed, disallow every HA tool rather than expose admin ones.
    """
    global _ha_disallowed, _ha_last_failure
    if _ha_disallowed is None:
        if time.monotonic() - _ha_last_failure < HA_RETRY_AFTER_S:
            return [HA_ALL_TOOLS]
        try:
            tools = await asyncio.wait_for(_list_ha_tools(), HA_LIST_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - includes TimeoutError
            _ha_last_failure = time.monotonic()
            logger.exception(
                "Could not list HA MCP tools at %s; disabling them for %ds",
                HA_MCP_URL,
                HA_RETRY_AFTER_S,
            )
            return [HA_ALL_TOOLS]
        _ha_disallowed = [
            f"mcp__home_assistant__{t.name}"
            for t in tools
            if t.name not in HA_ALLOWED_TOOLS
        ]
    return _ha_disallowed


async def guard_call_service(
    input_data: dict[str, Any], tool_use_id: str | None, context: Any
) -> dict[str, Any]:
    """Deny ha_call_service outside device-control domains or as a raw WS command."""
    tool_input = input_data.get("tool_input") or {}
    domain = tool_input.get("domain")
    if tool_input.get("ws_command") or domain not in CALL_SERVICE_DOMAINS:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Service domain {domain!r} is not available to the voice "
                    "assistant. Tell the user you can't do that."
                ),
            }
        }
    return {}


def build_system_prompt() -> str:
    return (
        "You are a voice assistant for a home running Home Assistant. Your replies "
        "are read aloud by text-to-speech, as you write them.\n\n"
        "Reply in one or two short, plain spoken sentences. No markdown, bullet "
        "points, URLs, or source citations. Everything you write is spoken "
        "verbatim, so say only the answer itself: never comment on tool results, "
        "instructions, formatting, or why you left something out. (Web search "
        "results ask for source links - don't add them, and don't mention them.)\n"
        "Say nothing until you have the result: the listener is told "
        "automatically when a lookup is under way.\n"
        "Use the Home Assistant tools to query and control devices. Find entity "
        "IDs with ha_search before acting on them, and briefly confirm what you did.\n"
        "For questions that need current information, use WebSearch and answer from "
        "the snippets when possible; use WebFetch only if they're insufficient, and "
        "fetch at most one page per request.\n"
        "If a request is ambiguous, ask one short clarifying question.\n\n"
        "Persistent knowledge about this home and the user:\n"
        f"<memory>\n{load_memory()}\n</memory>\n"
        "When you learn a durable new fact or preference, call the `remember` tool "
        "to update memory. Do NOT store raw conversation transcripts."
    )


def build_options(
    disallowed_tools: list[str],
    include_partial_messages: bool = False,
    resume: str | None = None,
) -> ClaudeAgentOptions:
    mcp_servers: dict[str, Any] = {"memory": memory_server}
    # When HA's tools couldn't be listed, don't attach the server at all: the
    # CLI would otherwise stall trying to connect to it before the first turn.
    if HA_ALL_TOOLS not in disallowed_tools:
        mcp_servers["home_assistant"] = {
            "type": "http",
            "url": HA_MCP_URL,
            "headers": {"Authorization": f"Bearer {HA_LLAT}"},
        }
    return ClaudeAgentOptions(
        model=MODEL,
        cwd=str(WORKDIR),
        include_partial_messages=include_partial_messages,
        resume=resume,  # resume a prior SDK session for multi-turn continuity
        setting_sources=["project"],  # REQUIRED to load .claude/skills/
        # Custom prompt instead of the claude_code preset, which is written for
        # coding and adds ~20k tokens per turn.
        system_prompt=build_system_prompt(),
        mcp_servers=mcp_servers,
        # Restrict the built-in tool set. With the full Claude Code set (~30 tools)
        # the CLI defers WebSearch/WebFetch behind ToolSearch, costing an extra
        # turn per tool and pushing simple web questions into max_turns.
        tools=["Skill", "Read", "Grep", "Glob", "WebSearch", "WebFetch"],
        allowed_tools=[
            "Skill",
            "Read",
            "Grep",
            "Glob",
            "WebSearch",  # native web search
            "WebFetch",  # fetch full page content from search results
            "mcp__home_assistant__*",  # narrowed by disallowed_tools below
            "mcp__memory__remember",  # durable memory updates
        ],
        disallowed_tools=disallowed_tools,
        hooks={
            "PreToolUse": [
                HookMatcher(
                    matcher="mcp__home_assistant__ha_call_service",
                    hooks=[guard_call_service],
                )
            ]
        },
        # Wait for MCP servers to connect before the first turn. Otherwise HA's
        # tools arrive late and are deferred behind ToolSearch, costing extra turns.
        env={"MCP_CONNECTION_NONBLOCKING": "false"},
        permission_mode="acceptEdits",
        max_turns=6,  # cap loop for voice latency
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


# Spoken by the service, not the model, which only says it some of the time.
LOOKUP_SPEECH = "Let me check."
SLOW_TOOLS = {
    "WebSearch",
    "WebFetch",
    "mcp__home_assistant__ha_get_history",
    "mcp__home_assistant__ha_config_get_calendar_events",
}


def is_slow_lookup(name: str, tool_input: dict[str, Any]) -> bool:
    """Whether a tool call is worth announcing. Weather goes through generic tools."""
    return name in SLOW_TOOLS or (
        name.startswith("mcp__home_assistant__")
        and "weather" in json.dumps(tool_input).lower()
    )


def _ndjson(event: dict) -> bytes:
    return (json.dumps(event) + "\n").encode("utf-8")


async def _stream_events(
    text: str, conversation_id: str | None = None, language: str | None = None
) -> AsyncIterator[bytes]:
    """Run the agent loop and emit NDJSON delta events as text is generated.

    Partial messages surface the raw Anthropic streaming events; we forward only
    `text_delta`s (spoken text), so thinking blocks and tool-call JSON never
    reach the voice pipeline. Tools are announced by id and name only.
    """
    start = time.monotonic()
    first_text: float | None = None
    can_announce = (language or "en").lower().startswith("en")
    tool_names: dict[str, str] = {}
    resume = _sessions.get(conversation_id) if conversation_id else None
    options = build_options(
        await ha_disallowed_tools(), include_partial_messages=True, resume=resume
    )
    try:
        logger.info("Trying prompt: %s", text)
        async for message in query(prompt=text, options=options):
            if not isinstance(message, StreamEvent):  # skip per-token events
                logger.info("Got message: %s", message)
            if isinstance(message, StreamEvent):
                event = message.event
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        if first_text is None:
                            first_text = time.monotonic() - start
                            logger.info("Timing: first text at %.2fs", first_text)
                        yield _ndjson({"type": "delta", "text": delta["text"]})
            elif isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        tool_names[block.id] = block.name
                        logger.info(
                            "Timing: %s called at %.2fs",
                            block.name,
                            time.monotonic() - start,
                        )
                        if (
                            can_announce
                            and first_text is None
                            and is_slow_lookup(block.name, block.input)
                        ):
                            first_text = time.monotonic() - start
                            logger.info("Timing: announced lookup at %.2fs", first_text)
                            yield _ndjson({"type": "delta", "text": LOOKUP_SPEECH})
                        yield _ndjson(
                            {"type": "tool_call", "id": block.id, "name": block.name}
                        )
            elif isinstance(message, UserMessage) and isinstance(message.content, list):
                for block in message.content:
                    if (
                        isinstance(block, ToolResultBlock)
                        and block.tool_use_id in tool_names
                    ):
                        name = tool_names[block.tool_use_id]
                        logger.info(
                            "Timing: %s finished at %.2fs",
                            name,
                            time.monotonic() - start,
                        )
                        yield _ndjson(
                            {
                                "type": "tool_result",
                                "id": block.tool_use_id,
                                "name": name,
                                "error": bool(block.is_error),
                            }
                        )
            elif isinstance(message, ResultMessage):
                if conversation_id and message.session_id:
                    _sessions[conversation_id] = message.session_id
                if message.subtype != "success":
                    yield _ndjson({"type": "error", "message": message.subtype})
    except Exception as err:  # noqa: BLE001
        logger.exception("Agent run failed")
        yield _ndjson({"type": "error", "message": str(err)})
    logger.info("Timing: done at %.2fs", time.monotonic() - start)
    yield _ndjson({"type": "done"})


@app.post("/converse")
async def converse(
    turn: Turn,
    authorization: str = Header(default=""),
    accept: str = Header(default=""),
):
    if authorization != f"Bearer {SHARED_SECRET}":
        raise HTTPException(401, "unauthorized")

    if "application/x-ndjson" in accept:
        return StreamingResponse(
            _stream_events(turn.text, turn.conversation_id, turn.language),
            media_type="application/x-ndjson",
        )

    # Non-streaming fallback: run the loop and return the whole reply at once.
    resume = _sessions.get(turn.conversation_id) if turn.conversation_id else None
    final = ""
    options = build_options(await ha_disallowed_tools(), resume=resume)
    async for message in query(prompt=turn.text, options=options):
        if isinstance(message, ResultMessage):
            if turn.conversation_id and message.session_id:
                _sessions[turn.conversation_id] = message.session_id
            if message.subtype == "success":
                final = message.result
    return {"reply": final}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("SERVER_PORT", "8090")))

