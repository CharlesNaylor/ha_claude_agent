"""Conversation agent that forwards utterances to the external Claude Bridge service.

The external service may reply in one of two ways:

* **Non-streaming** — a single JSON object ``{"reply": "..."}`` with
  ``Content-Type: application/json``. Simplest; the whole answer arrives at once.
* **Streaming** — newline-delimited JSON (NDJSON, ``Content-Type:
  application/x-ndjson``) where each line is one event::

      {"type": "delta", "text": "Let me check."}
      {"type": "tool_call", "id": "t1", "name": "WebSearch"}
      {"type": "tool_result", "id": "t1", "name": "WebSearch", "error": false}
      {"type": "delta", "text": "It will rain at four."}
      {"type": "error", "message": "..."}     # optional, mid-stream failure
      {"type": "done"}                          # optional, terminates the stream

  Streaming lets Home Assistant push tokens into the voice pipeline as they
  arrive, so streaming TTS can start speaking before the agent has finished.
  Tool events are recorded as *external* tool calls, which Home Assistant logs
  but never runs. A tool call that follows text also makes it start speaking
  at once instead of waiting for more than 60 characters.
"""
from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp

from homeassistant.components.conversation import (
    AssistantContent,
    ChatLog,
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent, llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SECRET, CONF_URL

_LOGGER = logging.getLogger(__name__)

ERROR_SPEECH = "Sorry, something went wrong with the assistant."

# Piper holds a sentence back until it sees the next one start, or a blank line.
# Without this, "Let me check." would only be spoken once the lookup is over.
FLUSH_SPEECH = "\n\n"


def _tool_result_delta(event: dict[str, Any]) -> dict[str, Any]:
    """Build the chat log delta for a finished external tool call."""
    failed = bool(event.get("error"))
    data = {"status": "failed" if failed else "done"}
    delta: dict[str, Any] = {
        "role": "tool_result",
        "tool_call_id": event["id"],
        "tool_name": event["name"],
    }
    if hasattr(llm, "ToolResult"):
        delta["result"] = llm.ToolResult(data=data, error=failed)
    else:  # older Home Assistant
        delta["tool_result"] = data
    return delta


async def _stream_deltas(
    resp: aiohttp.ClientResponse,
) -> AsyncGenerator[dict[str, Any]]:
    """Translate the service's NDJSON events into chat log deltas."""
    in_message = False  # an assistant message is open
    unflushed = False  # it ends in text that TTS may be holding back
    try:
        async for raw in resp.content:
            line = raw.decode("utf-8").strip()
            if not line:
                continue
            event = json.loads(line)
            match event.get("type"):
                case "delta":
                    if not (text := event.get("text")):
                        continue
                    if not in_message:
                        yield {"role": "assistant"}
                        in_message = True
                    yield {"content": text}
                    unflushed = True
                case "tool_call":
                    if not in_message:
                        yield {"role": "assistant"}
                        in_message = True
                    if unflushed:
                        yield {"content": FLUSH_SPEECH}
                        unflushed = False
                    yield {
                        "tool_calls": [
                            llm.ToolInput(
                                id=event["id"],
                                tool_name=event["name"],
                                tool_args={},
                                external=True,
                            )
                        ]
                    }
                case "tool_result":
                    yield _tool_result_delta(event)
                    in_message = unflushed = False
                case "error":
                    _LOGGER.error("Service reported: %s", event.get("message"))
                    break
                case "done":
                    return
        else:
            _LOGGER.error("The service closed the stream before finishing")
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
        _LOGGER.exception("The reply stream failed")

    # Spoken through the stream: once speech has started, Home Assistant ignores
    # any text that arrives another way.
    if not in_message:
        yield {"role": "assistant"}
    yield {"content": f"{FLUSH_SPEECH if unflushed else ''}{ERROR_SPEECH}"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Claude Bridge conversation entity from a config entry."""
    async_add_entities([ClaudeBridgeAgent(entry)])


class ClaudeBridgeAgent(ConversationEntity):
    """A conversation agent that forwards each utterance to the external service."""

    _attr_has_entity_name = True
    _attr_name = "Claude Bridge"
    _attr_supported_features = ConversationEntityFeature.CONTROL
    _attr_supports_streaming = True

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize the agent from its config entry."""
        self.entry = entry
        self._attr_unique_id = entry.entry_id

    @property
    def supported_languages(self) -> list[str] | str:
        """Return the list of supported languages."""
        return "*"

    async def _async_handle_message(
        self, user_input: ConversationInput, chat_log: ChatLog
    ) -> ConversationResult:
        """Forward the utterance to the external service and speak the reply."""
        history = len(chat_log.content)
        try:
            await self._async_forward(user_input, chat_log)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Request to the assistant service failed")
            chat_log.async_add_assistant_content_without_tools(
                AssistantContent(
                    agent_id=user_input.agent_id,
                    content=ERROR_SPEECH,
                )
            )

        # The last thing said this turn; anything before a tool call was interim.
        speech = next(
            (
                item.content.strip()
                for item in reversed(chat_log.content[history:])
                if isinstance(item, AssistantContent) and item.content
            ),
            "",
        )
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_speech(speech)
        return ConversationResult(
            conversation_id=user_input.conversation_id,
            response=response,
            continue_conversation=False,
        )

    async def _async_forward(
        self, user_input: ConversationInput, chat_log: ChatLog
    ) -> None:
        """POST the utterance and feed the reply (streamed or not) into the chat log."""
        session = async_get_clientsession(self.hass)
        payload = {
            "text": user_input.text,
            "conversation_id": user_input.conversation_id,
            "language": user_input.language,
        }
        headers = {
            "Authorization": f"Bearer {self.entry.data[CONF_SECRET]}",
            "Accept": "application/x-ndjson, application/json",
        }
        # No overall total timeout: a streaming reply can legitimately run long.
        # Cap connect and per-chunk read so a stalled service still fails fast.
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=60)

        async with session.post(
            self.entry.data[CONF_URL], json=payload, headers=headers, timeout=timeout
        ) as resp:
            resp.raise_for_status()

            if resp.headers.get("Content-Type", "").startswith("application/json"):
                # Non-streaming service: one JSON object with the whole reply.
                data = await resp.json()
                chat_log.async_add_assistant_content_without_tools(
                    AssistantContent(
                        agent_id=user_input.agent_id, content=data["reply"]
                    )
                )
                return

            # Streaming service: feed NDJSON deltas into the chat log so the
            # voice pipeline can start speaking before the answer is complete.
            async for _content in chat_log.async_add_delta_content_stream(
                user_input.agent_id, _stream_deltas(resp)
            ):
                pass
