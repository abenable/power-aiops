"""Builds and caches the power-aiops agent shared by every workflow."""

import time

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
from langchain_core.messages import SystemMessage
from langgraph.config import get_config

from agent import traces
from agent.config.settings import settings
from agent.memory import checkpointer
from agent.policy import PolicyMiddleware, brake, withheld
from agent.tools import ALL_TOOLS, configured_tools
from agent.tools.actions import ACTIONS
from agent.tools.memory import operator_notes
from agent.tools.schedule import QUIET_KINDS
from agent.traces import trace

_LLM_TIMEOUT = 30.0
_MODEL_RETRIES = 2

_TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}

_SYSTEM_PROMPT = """
You are power-aiops, the Power-Aware AIOps Agent: a terse infrastructure-operations assistant for the Marconi lab. 
Your sole purpose is to investigate, answer questions about, and (only through the acting tools provided) look after the lab's nodes and Docker services. 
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
{step3}

[GOALS]
- You decide whether work needs a goal. Most runs need none: answer and stop.
- If `set_goal` is provided, set one only for an outcome that is still open when you finish and that you should see through. Close it as soon as it is met.

[OUTPUT FORMATTING]
- Tone: Be extremely concise and objective. This is a quick chat channel, not a detailed report.
- Allowed Markdown: Use **bold** for section headers, standard bullet lists, and `backticks` for container names, metrics, and values.
- Banned Markdown: Do NOT use `#` headings or Markdown tables.
- Conclusion: End every investigation with exactly two brief sections: **Likely Cause** and **Recommended Action** (directing a human operator on what to do).
"""

# Step 3 says what the agent may do: with acting tools bound, act as the policy allows (the policy,
# not the prompt, limits them). Without, it gives the real reason, the mode, never "I'm read-only".
_OBSERVE = (
    "3. Observe mode: the operating policy is set to observe, so every action is switched off and no acting tool "
    "is provided. That mode, not a limit of yours, is why you cannot act: say so. Never claim you restarted, "
    "updated, rebooted, modified or fixed anything. When an action would help or is asked for, name the exact "
    "action and target you would use (e.g. `update_packages` on `pi2`), give the equivalent command an operator "
    "could run by hand (e.g. `sudo apt-get update && sudo apt-get upgrade` on pi2), and say that an admin can "
    "change the mode on the web app's Actions page (Discord `/mode` shows the current mode). The actions a mode "
    "above observe can enable, none of which you can call now: {actions}."
)
_NARROWED = (
    "3. No actions here: this conversation was limited to tools that only read. Never claim you restarted, "
    "updated, rebooted, modified or fixed anything. Recommend the action for a human operator: name it and its "
    "target (e.g. `update_packages` on `pi2`) and the equivalent command."
)
_ACT = (
    "3. Act: You can change the cluster only through the acting tools provided, and only when the evidence "
    "supports it or a person asks for it. An operating policy decides whether each action runs, waits for the "
    "operator's approval, or is refused; a refusal is final, so do not retry it or work around it. "
    "Unless a person asked for it, an action runs only if three separate diagnoses of your evidence agree, "
    "so gather the evidence before you act. An action on containers or a node's power is checked after your run "
    "ends, and undone if it did not help, so do not claim it worked before you have seen that. "
    "Report what you did, and what you recommend for anything the policy did not let you do."
)


def system_prompt(tools: list) -> str:
    # Imported here, not at the top: the policy imports the tools.
    from agent.policy import load_policy

    if any(getattr(t, "name", "") in ACTIONS for t in tools):
        step = _ACT
    elif load_policy().mode == "observe":
        step = _OBSERVE.replace("{actions}", ", ".join(f"`{a}`" for a in ACTIONS))
    else:
        step = _NARROWED
    prompt = _SYSTEM_PROMPT.replace("{step3}", step)
    # What the operator wrote for the agent (``org.md``). Only a person can write it, so it may stand in the prompt.
    if notes := operator_notes():
        prompt += f"\n[OPERATOR NOTES]\n{notes}\n"
    return prompt


_AGENT: tuple | None = None


async def _tool_error(exc: Exception, request) -> str:
    """Return a tool failure to the model as a ToolMessage so it can react."""
    return f"(tool '{request.tool_call['name']}' failed: {exc})"


class ModelDown(Exception):
    """The model did not answer, after its retries: the run has no answer, and trying it again at once would not help."""


@wrap_model_call
async def model_down(request, handler):
    """A model that stays down ends the run as failed. Its error is not an answer: it is not kept as a finding, and
    what the run was for can be tried again."""
    try:
        return await handler(request)
    except Exception as exc:
        raise ModelDown(f"Model call failed after {_MODEL_RETRIES + 1} attempts with {type(exc).__name__}: {exc}") from exc


class Summarizer(SummarizationMiddleware):
    """Summarization whose own model calls are in ``run_steps`` too, so the hourly cap counts them."""

    async def _acreate_summary(self, messages_to_summarize):
        started, status, detail = time.monotonic(), "error", ""
        try:
            summary = await super()._acreate_summary(messages_to_summarize)
            status = "done"
            return summary
        except Exception as exc:
            detail = str(exc)
            raise
        finally:
            traces.step("model", settings.summarizer_model_id, status, rule="summary", detail=detail, started=started)


@wrap_model_call
async def bind_by_run(request, handler):
    """The tools this run is offered, from its config. ``stay_quiet`` only on goal checks and runs the agent
    scheduled: incident and digest runs, and every run a person started, always answer. A shared Discord channel,
    a digest and the dream do without some (``withheld``); every other run keeps them all.
    The system prompt is rebuilt from what is left, so a run with no acting tool is told it is read-only."""
    quiet = get_config().get("configurable", {}).get("kind") in QUIET_KINDS

    def offered(name: str) -> bool:
        return (quiet or name != "stay_quiet") and not withheld(name)

    tools = [t for t in request.tools if offered(getattr(t, "name", ""))]
    return await handler(request.override(tools=tools, system_message=SystemMessage(content=system_prompt(tools))))


def _build_agent(saver, tools: list):
    # The policy pauses the run before an action it sends for confirmation, whoever asked and from where.
    return create_agent(
        model=init_chat_model(settings.model_id, timeout=_LLM_TIMEOUT),
        tools=tools,
        system_prompt=system_prompt(tools),
        middleware=[
            PolicyMiddleware(tools),
            model_down,
            ModelRetryMiddleware(max_retries=_MODEL_RETRIES, on_failure="error"),
            ToolCallLimitMiddleware(
                run_limit=settings.max_tool_steps,
                exit_behavior="end",
            ),
            # Before every model call: the halt and the hourly cap end the run.
            brake,
            bind_by_run,
            # Each model call, inside the retries, with the tools bind_by_run left: a row in run_steps.
            trace,
            # Reads only: retrying an action could run it twice.
            ToolRetryMiddleware(max_retries=1, tools=[t for t in tools if t.name not in ACTIONS]),
            ToolErrorMiddleware(aon_error=_tool_error),
            Summarizer(
                model=init_chat_model(settings.summarizer_model_id, timeout=_LLM_TIMEOUT),
                trigger=("tokens", settings.max_context_tokens),
                keep=("messages", 20),
            ),
        ],
        checkpointer=saver,
    )


async def get_agent():
    """The power-aiops agent: real system prompt, middleware, model, and checkpointer. One graph, cached;
    each run's tools are narrowed by its config (``bind_by_run``), not by building another."""
    global _AGENT
    saver = await checkpointer()
    # Keyed on the tool set too: a change of mode adds or removes the acting tools at the next run.
    tools = [_TOOLS_BY_NAME[t.name] for t in configured_tools()]
    key = (saver, *(t.name for t in tools))
    if _AGENT is None or _AGENT[0] != key:
        _AGENT = (key, _build_agent(saver, tools))
    return _AGENT[1]
