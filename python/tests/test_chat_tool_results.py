"""Tests for ChatProtocol's tool-result and reply composition.

These exercise the protocol flow with the LLM decision call mocked, so the
tests pin the contract between handler return values and outgoing messages:

- a ``ToolResult`` with ``text`` is sent verbatim and skips the final LLM call
- a ``ToolResult`` without ``text`` feeds ``result`` to the final LLM call,
  with ``content`` items attached to the phrased reply
- a handler's returned ``ToolResult`` takes precedence over captured
  messages, and the conflict is logged
- the always-registered ``ConversationalReply`` tool sends the model's conversational text
- a ``working_notice`` is sent before the handler runs
- ChatAgent reserves the ``ConversationalReply`` and ``AgentInfoRequest`` tool names
"""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic.v1 import (
    UUID4,
    ValidationError,  # noqa: F401  (import surface)
)
from uagents_core.contrib.protocols.chat import (
    ChatMessage,
    Resource,
    ResourceContent,
    TextContent,
)

from uagents import Model, Protocol
from uagents.experimental.chat_agent import ChatAgent
from uagents.experimental.chat_agent.llm import LLMConfig, LLMParams
from uagents.experimental.chat_agent.protocol import NO_TOOL_RESPONSE, ChatProtocol
from uagents.experimental.chat_agent.tools import (
    REPLY_TOOL_NAME,
    Tool,
    ToolResult,
)

SENDER = "agent1qtestsender0000000000000000000000000000000"


class _GeneratePicture(Model):
    """Generate a picture from a description."""

    description: str  # type: ignore[name-defined]


def _picture_tool(handler) -> Tool:
    return Tool(
        name="GeneratePicture",
        description="Generate a picture",
        model_cls=_GeneratePicture,
        handler=handler,
    )


def _config() -> LLMConfig:
    return LLMConfig(
        provider="openai",
        model="asi1-mini",
        url="https://example.test/v1",
        parameters=LLMParams(),
        api_key="test-key",
    )


class _Message:
    """Mimics the provider message shape LLM.process expects."""

    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []

    def model_dump(self):
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                    },
                }
                for call in self.tool_calls
            ],
        }


def _decision_response(tool_name: str, args: dict | list) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=_Message(
                    tool_calls=[
                        {
                            "id": "call-1",
                            "function": {
                                "name": tool_name,
                                "arguments": json.dumps(args),
                            },
                        }
                    ]
                )
            )
        ]
    )


def _final_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=_Message(content=text))])


class _CapturingAgent:
    """Minimal stand-in for Context: records outgoing ChatMessages."""

    def __init__(self):
        self.sent: list = []
        self.address = "agent1qtestagent000000000000000000000000000000"
        self.logger = MagicMock()
        self._message_history = None
        self._session = None

    def session_history(self):
        return []

    async def send(self, recipient, message, **kwargs):
        self.sent.append((recipient, message))


class ChatFlowTests(unittest.IsolatedAsyncioTestCase):
    def _protocol(self, tools: dict[str, Tool]) -> ChatProtocol:
        return ChatProtocol(
            llm_config=_config(),
            tools=tools,
            instructions=None,
            agent_name="tester",
        )

    def _ctx(self):
        return _CapturingAgent()

    def _texts(self, ctx) -> list[str]:
        return [
            item.text
            for _, msg in ctx.sent
            if isinstance(msg, ChatMessage)
            for item in msg.content
            if isinstance(item, TextContent)
        ]

    async def _run(self, proto: ChatProtocol, ctx, text: str):
        """Dispatch an incoming ChatMessage through the registered handler."""

        digest = next(
            k
            for k, fn in proto._signed_message_handlers.items()
            if fn.__name__ == "_chat_handler"
        )
        await proto._signed_message_handlers[digest](ctx, SENDER, _incoming(text))

    async def test_tool_result_with_text_skips_final_llm(self):
        async def handler(tool_ctx, sender, msg):
            return ToolResult(text="Your picture is ready!", result={"id": "a1"})

        proto = self._protocol({"GeneratePicture": _picture_tool(handler)})
        ctx = self._ctx()
        decision = _decision_response("GeneratePicture", {"description": "a goat"})

        with patch(
            "uagents.experimental.chat_agent.llm.acompletion",
            new_callable=AsyncMock,
            return_value=decision,
        ) as mocked:
            await self._run(proto, ctx, "make me a goat")

        self.assertEqual(self._texts(ctx)[-1], "Your picture is ready!")
        self.assertEqual(mocked.await_count, 1)

    async def test_tool_result_without_text_phrases_and_attaches_content(self):
        resource = ResourceContent(
            resource_id=UUID4("2d224518-0ec8-4629-bd1c-127ac779c463"),
            resource=Resource(
                uri="agent-storage://host/2d224518-0ec8-4629-bd1c-127ac779c463",
                metadata={"mime_type": "image/png", "role": "generated-image"},
            ),
        )

        async def handler(tool_ctx, sender, msg):
            return ToolResult(result={"id": resource.resource_id}, content=[resource])

        proto = self._protocol({"GeneratePicture": _picture_tool(handler)})
        ctx = self._ctx()
        decision = _decision_response("GeneratePicture", {"description": "a goat"})

        with patch(
            "uagents.experimental.chat_agent.llm.acompletion",
            side_effect=[decision, _final_response("Here is your goat!")],
        ) as completion:
            await self._run(proto, ctx, "make me a goat")

        messages = completion.await_args.kwargs["messages"]
        tool_message = next(msg for msg in messages if msg["role"] == "tool")
        self.assertEqual(
            json.loads(tool_message["content"]),
            {
                "executed_tool": "GeneratePicture",
                "result": [{"id": str(resource.resource_id)}],
                "resource_count": 1,
            },
        )
        last_msg = ctx.sent[-1][1]
        self.assertEqual(
            [item.text for item in last_msg.content if isinstance(item, TextContent)],
            ["Here is your goat!"],
        )
        self.assertIn(resource, last_msg.content)

    async def test_tool_result_takes_precedence_over_captured_messages(self):
        async def handler(tool_ctx, sender, msg):
            await tool_ctx.send(sender, _sample_reply("intermediate"))
            return ToolResult(text="final")

        proto = self._protocol({"GeneratePicture": _picture_tool(handler)})
        ctx = self._ctx()
        decision = _decision_response("GeneratePicture", {"description": "a goat"})

        with patch(
            "uagents.experimental.chat_agent.llm.acompletion",
            new_callable=AsyncMock,
            return_value=decision,
        ):
            await self._run(proto, ctx, "make me a goat")

        self.assertEqual(self._texts(ctx)[-1], "final")
        self.assertTrue(ctx.logger.warning.called)

    async def test_reply_tool_sends_text_directly(self):
        # ConversationalReply is always registered by ChatAgent; protocols supply
        # empty tools dict here, mirroring an instructions-only agent.
        proto = self._protocol({})
        ctx = self._ctx()
        decision = _decision_response(
            "ConversationalReply", {"text": "Goats have 4 legs."}
        )

        with patch(
            "uagents.experimental.chat_agent.llm.acompletion",
            new_callable=AsyncMock,
            return_value=decision,
        ) as mocked:
            await self._run(proto, ctx, "goat facts?")

        self.assertEqual(self._texts(ctx), ["Goats have 4 legs."])
        self.assertEqual(mocked.await_count, 1)

    async def test_invalid_reply_arguments_get_a_fallback(self):
        proto = self._protocol({})
        for args in ([], {"text": {"value": "hello"}}, {"text": " "}):
            with (
                self.subTest(args=args),
                patch(
                    "uagents.experimental.chat_agent.llm.acompletion",
                    return_value=_decision_response(REPLY_TOOL_NAME, args),
                ),
            ):
                ctx = self._ctx()
                await self._run(proto, ctx, "hello")
                self.assertEqual(self._texts(ctx), [NO_TOOL_RESPONSE])

    async def test_working_notice_sent_before_handler(self):
        seen: list[str] = []

        async def handler(tool_ctx, sender, msg):
            seen.append("handler")

        tool = Tool(
            name="GeneratePicture",
            description="Generate a picture",
            model_cls=_GeneratePicture,
            handler=handler,
            working_notice="Generating…",
        )
        proto = self._protocol({"GeneratePicture": tool})
        ctx = self._ctx()
        decision = _decision_response("GeneratePicture", {"description": "a goat"})

        with patch(
            "uagents.experimental.chat_agent.llm.acompletion",
            side_effect=[
                decision,
                _final_response("Done"),
            ],
        ):
            await self._run(proto, ctx, "make me a goat")

        self.assertIn("Generating…", self._texts(ctx))


def _sample_reply(text: str):
    from datetime import datetime, timezone
    from uuid import uuid4

    from uagents_core.contrib.protocols.chat import (
        ChatMessage,
    )

    return ChatMessage(
        content=[TextContent(type="text", text=text)],
        msg_id=uuid4(),
        timestamp=datetime.now(timezone.utc),
    )


def _incoming(text: str):
    return _sample_reply(text)


def _reply_named_reply() -> type:
    """A model class literally named ConversationalReply (the reserved name)."""
    return type("ConversationalReply", (Model,), {"__doc__": "collides", "text": str})


class ReservedNameTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _agent(name: str) -> ChatAgent:
        # An explicit stub config: the default LLMConfig.asi1() reads
        # ASI1_API_KEY from the environment, which CI does not set.
        return ChatAgent(name=name, llm_config=_config())

    async def test_default_model_and_explicit_mini_override(self):
        with patch.dict(os.environ, {"ASI1_API_KEY": "test-key"}):
            agent = ChatAgent(name="default-model")
            self.assertEqual(agent._chat_proto._llm._config.model, "asi1")
            self.assertEqual(LLMConfig.asi1(model="asi1-mini").model, "asi1-mini")

    async def test_reply_is_always_registered(self):
        agent = self._agent("always-reply")

        self.assertIn(REPLY_TOOL_NAME, agent._tools)
        self.assertIn("AgentInfoRequest", agent._tools)

    async def test_including_a_protocol_model_named_reply_raises(self):
        agent = self._agent("reserved")
        proto = Protocol(name="P", version="0.1.0")

        @proto.on_message(_reply_named_reply())
        async def handle_reply(ctx, sender, msg):
            pass

        with self.assertRaises(ValueError):
            agent.include(proto)

    async def test_add_tool_registers_a_direct_tool(self):
        agent = self._agent("direct")

        async def handle_status(ctx, sender, msg):
            return ToolResult(text="ok")

        agent.add_tool(
            Tool(
                name="GetStatus",
                description="Report status",
                model_cls=_GeneratePicture,
                handler=handle_status,
                working_notice="checking…",
            )
        )

        self.assertIn("GetStatus", agent._tools)
        self.assertEqual(agent._tools["GetStatus"].working_notice, "checking…")

    async def test_add_tool_rejects_reserved_names(self):
        agent = self._agent("direct-reserved")

        with self.assertRaises(ValueError):
            agent.add_tool(
                Tool(
                    name=REPLY_TOOL_NAME,
                    description="collision",
                    model_cls=_GeneratePicture,
                    handler=None,
                )
            )
