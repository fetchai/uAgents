import json
from datetime import datetime, timezone
from typing import cast

from pydantic.v1 import ValidationError
from pydantic.v1.json import pydantic_encoder
from uagents_core.contrib.protocols.chat import (
    AgentContent,
    ChatAcknowledgement,
    ChatMessage,
    EndSessionContent,
    StartSessionContent,
    TextContent,
    chat_protocol_spec,
)
from uagents_core.types import DeliveryStatus, MsgStatus

from uagents import Context, Model
from uagents.config import DEFAULT_ENVELOPE_TIMEOUT_SECONDS
from uagents.context import ExternalContext
from uagents.experimental.chat_agent.llm import LLM, LLMConfig
from uagents.experimental.chat_agent.prompts import (
    AGENT_INFO_FINAL_SYSTEM_PROMPT,
    FINAL_SYSTEM_PROMPT,
)
from uagents.experimental.chat_agent.tools import (
    AGENT_INFO_TOOL_NAME,
    REPLY_TOOL_NAME,
    ReplyToolRequest,
    Tool,
    ToolResult,
)
from uagents.protocol import Protocol

NO_TOOL_RESPONSE = "Sorry, I couldn't answer that request."


def build_llm_message_history(ctx: Context) -> list[dict[str, str]]:
    history: list[dict[str, str]] = []

    for entry in ctx.session_history() or []:
        payload = entry.payload
        if not payload:
            continue

        try:
            hist_msg = ChatMessage.parse_raw(payload)
        except Exception:
            continue

        text = hist_msg.text().strip()
        if not text:
            continue

        role = "assistant" if entry.sender == ctx.agent.address else "user"
        history.append({"role": role, "content": text})

    return history


class ToolContext(ExternalContext):
    def __init__(self, base: ExternalContext, sender: str):
        self.__dict__ = base.__dict__.copy()

        self._tool_sender = sender
        self._captured_messages: list[Model] = []

    @property
    def captured_messages(self) -> list[Model]:
        return self._captured_messages

    async def send(
        self,
        destination: str,
        message: Model,
        timeout: int = DEFAULT_ENVELOPE_TIMEOUT_SECONDS,
    ) -> MsgStatus:
        if destination == self._tool_sender:
            self._captured_messages.append(message)
            return MsgStatus(
                status=DeliveryStatus.DELIVERED,
                detail="Captured tool output",
                destination=destination,
                endpoint="",
                session=self.session,
            )

        return await super().send(destination, message, timeout=timeout)


class ChatProtocol(Protocol):
    def __init__(
        self,
        *,
        llm_config: LLMConfig,
        tools: dict[str, Tool],
        instructions: str | None = None,
        agent_name: str | None = None,
    ):
        super().__init__(spec=chat_protocol_spec)

        self._llm = LLM(
            config=llm_config,
            tools=tools,
            instructions=instructions,
            agent_name=agent_name,
        )
        self._tools = tools

        @self.on_message(ChatAcknowledgement)
        async def _ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
            ctx.logger.debug(
                f"Got an acknowledgement from {sender} for {msg.acknowledged_msg_id}"
            )

        @self.on_message(ChatMessage)
        async def _chat_handler(ctx: Context, sender: str, msg: ChatMessage):
            await ctx.send(
                sender,
                ChatAcknowledgement(
                    timestamp=datetime.now(timezone.utc),
                    acknowledged_msg_id=msg.msg_id,
                ),
            )

            if any(isinstance(item, StartSessionContent) for item in msg.content):
                ctx.logger.info(f"Got a start session message from {sender}")

            msg_text = msg.text().strip()
            if not msg_text:
                return

            msg_dict = {"role": "user", "content": msg_text}
            if ctx._message_history is None:
                messages = [msg_dict]
            else:
                messages = build_llm_message_history(ctx)
                # Session history should already include incoming message
                # if not (e.g. first message edge cases), append so process/complete never see [].
                if (
                    not messages
                    or messages[-1].get("role") != "user"
                    or messages[-1].get("content") != msg_text
                ):
                    messages = [*messages, msg_dict]

            try:
                (
                    tool_name,
                    arg_dict,
                    tool_call_id,
                    assistant_msg,
                ) = await self._llm.process(messages)

            except Exception as e:
                ctx.logger.error(f"LLM failed: {e}")
                return await self.send_text(
                    ctx, sender, f"Sorry, I couldn't process that: {e}"
                )

            if tool_name == "__plain_text__":
                ctx.logger.warning("LLM returned a response without a tool call")
                return await self.send_text(ctx, sender, NO_TOOL_RESPONSE)

            if tool_name == REPLY_TOOL_NAME:
                if not isinstance(arg_dict, dict):
                    return await self.send_text(ctx, sender, NO_TOOL_RESPONSE)
                try:
                    reply_text = ReplyToolRequest.model_validate(arg_dict).text.strip()
                except ValidationError:
                    return await self.send_text(ctx, sender, NO_TOOL_RESPONSE)
                return await self.send_text(ctx, sender, reply_text or NO_TOOL_RESPONSE)

            tool = self._tools.get(tool_name)
            if tool is None:
                return await self.send_text(
                    ctx,
                    sender,
                    f"Sorry, I don't have a handler for '{tool_name}'.",
                )

            try:
                parsed_msg = tool.model_cls.model_validate(arg_dict)
            except ValidationError as ve:
                ctx.logger.error(f"Validation error: {ve}")
                return await self.send_text(
                    ctx,
                    sender,
                    (
                        "I couldn't interpret that into the expected format. "
                        f"Please try again: {arg_dict}"
                    ),
                )

            if tool.working_notice:
                # Long-running tools acknowledge before starting, so the user
                # is not left waiting in silence for the handler to finish.
                await self.send_text(ctx, sender, tool.working_notice)

            try:
                result = await self.use_tool(tool, ctx, sender, parsed_msg)
            except Exception as err:
                ctx.logger.error(f"Handler error: {err}")
                return await self.send_text(
                    ctx,
                    sender,
                    "Sorry, I couldn't process your request. Please try again later.",
                )

            # A ToolResult with text is sent verbatim, skipping the final LLM
            # call; otherwise the final call phrases the result.
            if isinstance(result, ToolResult):
                if result.text is not None:
                    return await self.send_content(
                        ctx, sender, result.text, result.content
                    )
                tool_result = [result.result]
                extra_content = list(result.content)
            else:
                tool_result = result
                extra_content = []

            final_system_prompt = (
                AGENT_INFO_FINAL_SYSTEM_PROMPT
                if tool_name == AGENT_INFO_TOOL_NAME
                else FINAL_SYSTEM_PROMPT
            )
            try:
                result_json = json.dumps(
                    {
                        "executed_tool": tool_name,
                        "result": tool_result,
                        "resource_count": sum(
                            item.type == "resource" for item in extra_content
                        ),
                    },
                    default=pydantic_encoder,
                )
            except (TypeError, ValueError):
                return await self.send_content(
                    ctx,
                    sender,
                    "The tool ran, but I could not summarize its result.",
                    extra_content,
                )
            final_system_prompt += (
                " The tool result records the ONLY tool executed this turn. Report only "
                "its outcome. If the user requested another action, say it remains undone. "
                "A resource_count of zero means no image or file was attached."
            )
            followup_messages = [
                {"role": "system", "content": final_system_prompt},
                msg_dict,
                assistant_msg,
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": result_json,
                },
            ]

            try:
                final_text = await self._llm.complete(followup_messages)
            except Exception as e:
                ctx.logger.error(f"LLM failed after tool use: {e}")
                return await self.send_content(
                    ctx, sender, f"Sorry, I couldn't process that: {e}", extra_content
                )

            return await self.send_content(ctx, sender, final_text, extra_content)

    async def send_text(
        self,
        ctx: Context,
        recipient: str,
        text: str,
        *,
        end_session: bool = False,
    ):
        content: list[AgentContent] = [TextContent(type="text", text=text)]
        if end_session:
            content.append(EndSessionContent(type="end-session"))
        return await ctx.send(recipient, ChatMessage(content=content))

    async def send_content(
        self,
        ctx: Context,
        recipient: str,
        text: str,
        content: list[AgentContent] | None = None,
    ):
        """Send one message combining phrased text with tool-attached content."""
        items: list[AgentContent] = [TextContent(type="text", text=text)]
        items.extend(content or [])
        return await ctx.send(recipient, ChatMessage(content=items))

    async def use_tool(
        self,
        tool: Tool,
        ctx: Context,
        sender: str,
        parsed_msg,
    ):
        tool_ctx = ToolContext(cast(ExternalContext, ctx), sender)
        if tool.handler is None:
            # Unreachable for built-in tools (only the reply tool lacks a handler)
            raise ValueError(f"Tool '{tool.name}' has no handler.")
        handler_result = await tool.handler(tool_ctx, sender, parsed_msg)

        # A ToolResult return takes precedence over captured messages.
        if isinstance(handler_result, ToolResult):
            if tool_ctx.captured_messages:
                ctx.logger.warning(
                    "Tool '%s' returned a ToolResult and also captured "
                    "messages; the ToolResult takes precedence.",
                    tool.name,
                )
            return handler_result

        return [m.model_dump() for m in tool_ctx.captured_messages]
