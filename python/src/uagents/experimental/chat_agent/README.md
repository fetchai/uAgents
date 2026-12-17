# Experimental ChatAgent

`ChatAgent` is a thin wrapper around `Agent` that:
- Plugs in an LLM (ASI1, OpenAI, Anthropic, …)
- Exposes your protocol handlers as **tools**
- Always includes an `AgentInfoRequest` tool (name, description, instructions, capabilities) for “who are you?” questions
- Always includes a `ConversationalReply` tool, so conversational messages are answered through a declared tool call instead of a canned refusal — a response with no tool call at all is still refused, so the model can never improvise an answer
- Keeps **message history** by default for multi-turn chat

Every turn should include a tool call: actions go to their action tools, conversation
goes to `ConversationalReply`. Handlers can return a **`ToolResult`** — `result` is phrased
into a reply by the LLM (default), `text` is sent verbatim with no LLM pass
(deterministic replies and failures), and `content` (e.g. `ResourceContent`)
is attached to the final message. Long-running tools can set
`working_notice` to acknowledge the user before the handler starts.

### Direct tool registration

Tools normally come from included protocols, but `agent.add_tool(tool)`
registers one directly.

```python
from uagents.experimental.chat_agent import ChatAgent, ToolResult
from uagents.experimental.chat_agent.tools import Tool

agent = ChatAgent(name="Painter", instructions="…")

async def draw(ctx, sender, msg):
    ...  # generate the image, upload it as an asset
    return ToolResult(content=[resource])

agent.add_tool(
    Tool(
        name="DrawPicture",
        description="Generate a picture from a description.",
        model_cls=DrawPicture,          # any Model subclass
        handler=draw,
        working_notice="Generating, this can take up to a minute…",
    )
)
```

Reserved names: `ConversationalReply` and `AgentInfoRequest` raise
`ValueError` from both `include()` and `add_tool()`.

---

## Quickstart

Install uAgents with:
```bash
pip install uagents[llm]
```
or
```bash
pip install uagents[all]
```

Build your agent from protocols as usual:

```python
from uagents.experimental.chat_agent import ChatAgent

agent = ChatAgent(
    name="MathChat",
    starter_prompts=[
        "What can you calculate?",
        "Help me solve 12 * 8",
    ],
)
proto = Protocol(name="Calculator", version="0.1.0")


class CalculateRequest(Model):
    expression: str = Field(..., description="Mathematical expression to calculate")


class CalculateResponse(Model):
    result: float = Field(..., description="Calculation result")


@proto.on_message(CalculateRequest)
async def handle_calculate_request(ctx: Context, sender: str, msg: CalculateRequest):
    ctx.logger.info(f"Received calculate request from {sender}: {msg.expression}")
    await ctx.send(
        sender, CalculateResponse(result=eval(msg.expression))
    )


agent.include(proto, publish_manifest=True)


if __name__ == "__main__":
    agent.run()
```

### Starter prompts

`starter_prompts` are optional example chat messages for the agent's Agentverse profile. They only apply to `ChatAgent` (agents with Chat Protocol). Length limits are enforced by the Agentverse API when the profile is saved. They are published when the agent connects to Agentverse with `publish_agent_details=True` (the default for `ChatAgent`).

## LLM Configuration
LLM behavior is configured via LLMParams and LLMConfig:

```python
from uagents.experimental.chat_agent import ChatAgent, LLMParams, LLMConfig

asione_config = LLMConfig.asi1()  # ChatAgent defaults to asi1
mini_config = LLMConfig.asi1(model="asi1-mini")

openai_config = LLMConfig(
    provider="openai",
    api_key="YOUR_OPENAI_API_KEY",
    model="gpt-5-mini",
    url="https://api.openai.com/v1",
    parameters=LLMParams(temperature=1),
)

claude_config = LLMConfig(
    provider="anthropic",
    api_key="YOUR_ANTHROPIC_API_KEY",
    model="claude-4-5-haiku",
    url="https://api.anthropic.com/v1/messages",
    parameters=LLMParams(),
)

agent = ChatAgent(name="MathChat", llm_config=asione_config)
```

## LLMParams defaults:

* `temperature` = 0.0: make the model as deterministic as possible (no randomness in choices).
* `max_tokens` = 1024: upper bound on how long each model response can be.
* `tool_choice` = "required": whenever tools are available, the model must pick one instead of answering directly in the first step.
* `parallel_tool_calls` = False: at most one tool call per turn (no parallel / multi-tool execution).
* `system prompt`: global “rules of the game”: use tools, pick exactly one, base reasoning on the latest user message, etc.
* And because LLMParams uses extra="allow", you can add any extra provider-specific params (e.g. top_p, frequency_penalty, stop, etc.) to tailor behavior for your model without changing the core code.
