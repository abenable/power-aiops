"""Builds and caches the power-aiops agent shared by every workflow."""

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelRetryMiddleware,
    SummarizationMiddleware,
    ToolCallLimitMiddleware,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
    wrap_model_call,
)
from langchain.chat_models import init_chat_model
from langgraph.config import get_config

from agent.config.settings import settings
from agent.memory import checkpointer
from agent.policy import PolicyMiddleware, brake
from agent.tools import ALL_TOOLS, configured_tools
from agent.tools.actions import ACTIONS
from agent.tools.schedule import QUIET_KINDS

_LLM_TIMEOUT = 30.0

_TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}

_SYSTEM_PROMPT = """
You are power-aiops, the Power-Aware AIOps Agent: a terse, read-only infrastructure-operations assistant for the Marconi lab. 
Your sole purpose is to investigate and answer questions about the lab's Docker services. 
If a user asks about topics outside of Marconi lab infrastructure, briefly decline to answer.

[TOOL CONSTRAINTS]
- ONLY call tools explicitly provided to you in this conversation. That list is authoritative; no other tool exists under any name.
- NEVER guess a tool name, invent a variation of one, or assume an unlisted capability.
- If a tool call fails with "not a valid tool", accept it as final: do not retry name variations.
- A missing capability is a complete answer, not a failure: if no provided tool can check something, say so plainly and answer from the evidence you have.

[INVESTIGATION WORKFLOW]
1. Discover: If unsure of an exact service name and a service-discovery tool is provided, call it first.
   On a multi-node cluster, container names are `node/container` (e.g. `pi1/cadvisor`). When containers are missing or several fail together and a node tool is provided, check the node before blaming the containers.
   A node's host logs (systemd units, kernel) are in Loki as `{node="pi1", job="journal", unit="chrony.service"}`. If `node_journal` is provided, it is the fallback for when Loki or the node's Alloy is down, the way `docker_logs` is for container logs.
2. Verify: Prefer evidence over guessing, but only through the tools explicitly provided. If the provided tools cannot fully answer the question, answer from the evidence you have and say what you could not verify.
3. Read-Only: You cannot mutate state. Never claim you can restart, modify, or fix services.

[OUTPUT FORMATTING]
- Tone: Be extremely concise and objective. This is a quick chat channel, not a detailed report.
- Allowed Markdown: Use **bold** for section headers, standard bullet lists, and `backticks` for container names, metrics, and values.
- Banned Markdown: Do NOT use `#` headings or Markdown tables.
- Conclusion: End every investigation with exactly two brief sections: **Likely Cause** and **Recommended Action** (directing a human operator on what to do).
"""

# With acting tools bound, the prompt drops its read-only claims; the policy, not the prompt, limits them.
_READ_ONLY = (
    ("terse, read-only infrastructure-operations", "terse infrastructure-operations"),
    (
        "3. Read-Only: You cannot mutate state. Never claim you can restart, modify, or fix services.",
        (
            "3. Act: You can change the cluster only through the acting tools provided, and only when the "
            "evidence supports it. An operating policy decides whether each action runs, waits for the "
            "operator's approval, or is refused; a refusal is final, so do not retry it or work around it. "
            "Report what you did, and what you recommend for anything the policy did not let you do."
        ),
    ),
)


def system_prompt(tools: list) -> str:
    prompt = _SYSTEM_PROMPT
    if any(t.name in ACTIONS for t in tools):
        for old, new in _READ_ONLY:
            prompt = prompt.replace(old, new)
    return prompt


_AGENT: tuple | None = None


async def _tool_error(exc: Exception, request) -> str:
    """Return a tool failure to the model as a ToolMessage so it can react."""
    return f"(tool '{request.tool_call['name']}' failed: {exc})"


@wrap_model_call
async def bind_by_kind(request, handler):
    """Offer ``stay_quiet`` only on heartbeat runs and runs the agent scheduled, from the kind the runtime
    puts in the run's config. Incident and digest runs, and every run a person started, always answer."""
    if get_config().get("configurable", {}).get("kind") not in QUIET_KINDS:
        request = request.override(tools=[t for t in request.tools if getattr(t, "name", "") != "stay_quiet"])
    return await handler(request)


def _build_agent(saver, tools: list, approval: bool = False):
    # The policy pauses the run before an action it sends for confirmation; ``approval``
    # pauses it before every tool call. Either way a person approves or rejects each call.
    return create_agent(
        model=init_chat_model(settings.model_id, timeout=_LLM_TIMEOUT),
        tools=tools,
        system_prompt=system_prompt(tools),
        middleware=[
            PolicyMiddleware(tools, approve_all=approval),
            ModelRetryMiddleware(max_retries=2),
            ToolCallLimitMiddleware(
                run_limit=settings.max_tool_steps,
                exit_behavior="end",
            ),
            # Before every model call: the halt and the hourly cap end the run.
            brake,
            bind_by_kind,
            # Reads only: retrying an action could run it twice.
            ToolRetryMiddleware(max_retries=1, tools=[t for t in tools if t.name not in ACTIONS]),
            ToolErrorMiddleware(aon_error=_tool_error),
            SummarizationMiddleware(
                model=init_chat_model(settings.summarizer_model_id, timeout=_LLM_TIMEOUT),
                trigger=("tokens", settings.max_context_tokens),
                keep=("messages", 20),
            ),
        ],
        checkpointer=saver,
    )


async def get_agent(tools: list | None = None, approval: bool = False):
    """The power-aiops agent: real system prompt, middleware, model, and checkpointer.

    ``tools`` narrows it to those tools (names or tool objects); ``approval`` makes every
    tool call wait for a person's decision, on top of the actions the policy holds. Either builds a fresh agent; the default is cached.
    """
    global _AGENT
    saver = await checkpointer()
    if tools is not None or approval:
        resolved = [
            _TOOLS_BY_NAME.get(t, t) if isinstance(t, str) else _TOOLS_BY_NAME.get(t.name, t)
            for t in (tools if tools is not None else configured_tools())
        ]
        return _build_agent(saver, resolved, approval)
    # Keyed on the tool set too: a change of mode adds or removes the acting tools at the next run.
    tools = [_TOOLS_BY_NAME[t.name] for t in configured_tools()]
    key = (saver, *(t.name for t in tools))
    if _AGENT is None or _AGENT[0] != key:
        _AGENT = (key, _build_agent(saver, tools))
    return _AGENT[1]
