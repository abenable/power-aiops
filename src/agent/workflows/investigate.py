"""Free-form ops investigation: a question put to the power-aiops agent."""

import asyncio
import logging
import time

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.types import Command

from agent import policy
from agent.agent import get_agent
from agent.bot.summarize import _joined, _text, discordify
from agent.config.settings import settings
from agent.memory import thread_config
from agent.runtime import STOPPED, Busy, Halted, delegated_by, paused_as, supervisor
from agent.scrub import scrub
from agent.tools.actions import ACTIONS

logger = logging.getLogger(__name__)

_DENIED = (
    "The person reviewing tool calls denied this one, so it did not run. It is not an error "
    "or a permissions problem. Do not retry it unless they ask; answer from the evidence you have "
    "and say what you could not check."
)


def _tools_used(messages) -> str:
    """Tool names called since the last question; earlier turns share the thread."""
    last_human = max(
        (i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=-1
    )
    names = [
        call["name"]
        for m in messages[last_human + 1 :]
        for call in getattr(m, "tool_calls", None) or []
    ]
    return ", ".join(names) or "none"


def _key(message) -> tuple | None:
    """Identity of a message across stream updates; ``None`` when it has none yet."""
    if isinstance(message, ToolMessage):
        return ("tool", message.tool_call_id)
    if isinstance(message, AIMessage) and message.id:
        return ("ai", message.id)
    return None


async def investigate(
    question: str, thread_id: str | None = None, *, interrupt: bool = False, actor: str = "local", surface: str = "api"
) -> str:
    """Answer a free-form ops question: one run through the supervisor, waited for.

    No wall-clock cap: each model call has its own timeout and the tool cap ends the run.
    It waits its turn behind a run already on the thread, unless ``interrupt`` stops that one.
    ``actor`` and ``surface`` say who asked and from where (``thread_config``).
    """
    started = time.monotonic()
    logger.info("investigating [thread=%s]: %s", thread_id or "-", question[:200])
    config = thread_config(thread_id, actor=actor, surface=surface)
    try:
        await supervisor.submit({"messages": [HumanMessage(content=question)]}, config, interrupt=interrupt)
        state = await (await get_agent()).aget_state(config)
    except (Halted, Busy) as exc:
        return str(exc)
    except asyncio.CancelledError as exc:
        if asyncio.current_task().cancelling() or supervisor.stopping:  # its client left, a timeout, a shutdown
            raise
        # Someone else stopped the run: a halt, the web's Stop, or an interrupt. The supervisor says which.
        return exc.args[0] if exc.args else STOPPED
    except Exception as exc:
        logger.exception("investigation failed")
        return f"Investigation failed: {exc}"
    answer = reply(state, config["configurable"]["thread_id"])
    logger.info(
        "investigation done in %.1fs [thread=%s] tools=%s answer=%d chars",
        time.monotonic() - started,
        thread_id or "-",
        _tools_used(state.values["messages"]),
        len(answer),
    )
    return answer


def start(question: str, thread_id: str, *, interrupt: bool = False, actor: str = "local", surface: str = "api") -> dict:
    """Submit a question and return at once; the run's reply goes on the outbox, to the Discord channel
    the thread belongs to. One that comes while the same person's last still waits its turn there joins it, so
    three quick messages get one answer. Raises ``Halted`` or ``Busy`` as ``submit`` does."""
    config = thread_config(thread_id, actor=actor, surface=surface)
    config["configurable"]["kind"] = "chat"
    if not interrupt and (joined := supervisor.join(question, config)):
        return {"thread_id": thread_id, "run_id": joined}
    supervisor.submit({"messages": [HumanMessage(content=question)]}, config, interrupt=interrupt)
    return {"thread_id": thread_id, "run_id": config["configurable"]["run_id"]}


def reply(state, thread_id: str) -> str:
    """What a finished run says to a person: its last message, or the calls it holds for approval.

    Every answer posted to Discord comes through here: /investigate, /report, and the replies of
    scheduled and incident runs that the runtime puts on the outbox.
    """
    if waiting := _awaiting(state):
        # Only the web can approve: in the chat for its own threads, on the transcript page for every other.
        held = ", ".join(f"`{c['name']}` on `{policy._target(c)}`" for c in waiting)
        # What puts back a paused service has no time limit (``policy.lapsed``).
        minutes = settings.approval_expires_minutes if any(c["name"] not in policy.UNCOUNTED for c in waiting) else 0
        return discordify(
            f"Waiting for the operator's approval: {held}. Approve or reject it in the web app, "
            f"conversation `{thread_id}` (History)" + (f", within {minutes} minutes." if minutes else ".")
        )
    answer = _text(state.values["messages"][-1].content)
    return discordify(scrub(answer)) if answer else "The model returned an empty answer."


class _Refused(Exception):
    """The thread is (or is not) paused on tool calls, so this request cannot run."""


def _held(call: dict) -> dict:
    """A held tool call for the client; an action also gets the policy's verdict on it."""
    held = {"id": call["id"], "name": call["name"], "args": call["args"]}
    if call["name"] in ACTIONS:
        verdict, mode, reason = policy.verdict(call)
        held["policy"] = {"verdict": verdict, "mode": mode, "reason": reason}
    return held


def _unanswered(state) -> list[dict]:
    """The last model turn's tool calls that have no result yet."""
    messages = state.values.get("messages", [])
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    last = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    return [c for c in (last.tool_calls if last else []) if c["id"] not in answered]


def _awaiting(state) -> list[dict]:
    """Tool calls a paused run is holding for a person's decision; none once the time for it is over."""
    calls = _unanswered(state) if state.interrupts else []
    thread = state.config["configurable"]["thread_id"]
    return [] if calls and (policy.given_up(thread, [c["id"] for c in calls])
                            or all(policy.lapsed(thread, c) for c in calls)) else calls


def _too_late(state) -> str:
    """Why there is nothing to decide on, for a decision that came."""
    thread = state.config["configurable"]["thread_id"]
    over = [why for c in _unanswered(state) if (why := policy.lapsed(thread, c))] if state.interrupts else []
    return f"This can no longer be approved: {over[0]}. Ask for it again if it is still needed." if over else (
        "No tool calls are waiting for approval.")


class Relay:
    """Turns what the graph streams into the chat's events: ``token`` (answer text), ``tool_call`` and
    ``tool_result``; at the end ``approval_required`` (the run paused before these calls ran), or ``error``
    when the model said nothing. The supervisor stores them for every run."""

    def __init__(self, state):
        self.seen = {_key(m) for m in state.values.get("messages", [])} - {None}
        self.streamed: set[str] = set()
        self.wrote_text = self.paused = False

    def events(self, item):
        mode, data = item
        if mode == "messages":
            chunk, meta = data
            if meta.get("langgraph_node") == "model" and isinstance(chunk, AIMessageChunk) and (delta := _joined(chunk.content)):
                self.streamed.add(chunk.id)
                self.wrote_text = True
                yield "token", {"id": chunk.id, "text": delta}
            return
        if "__interrupt__" in (data or {}):
            self.paused = True
            return
        for update in (data or {}).values():
            messages = update.get("messages", []) if isinstance(update, dict) else []
            for message in messages if isinstance(messages, list) else [messages]:
                key = _key(message)
                if key in self.seen:
                    continue
                if key:
                    self.seen.add(key)
                if isinstance(message, ToolMessage):
                    yield "tool_result", {
                        "id": message.tool_call_id,
                        "name": message.name,
                        "content": _text(message.content),
                        "status": message.status,
                    }
                elif isinstance(message, AIMessage):
                    if message.id not in self.streamed and (text := _text(message.content)):
                        self.wrote_text = True
                        yield "token", {"id": message.id, "text": text}
                    for call in message.tool_calls:
                        yield "tool_call", {"id": call["id"], "name": call["name"], "args": call["args"]}

    async def end(self, agent, config) -> list[tuple[str, dict]]:
        if self.paused:
            waiting = _awaiting(await agent.aget_state(config))
            return [("approval_required", {"tool_calls": [_held(c) for c in waiting]})]
        return [] if self.wrote_text else [("error", {"message": "The model returned an empty answer."})]


async def stream_investigation(
    question: str | None,
    thread_id: str | None = None,
    *,
    decisions: dict[str, bool] | None = None,
    by: str | None = None,
    interrupt: bool = False,
    actor: str = "local",
    surface: str = "api",
):
    """Answer like ``investigate``, yielding ``(event, data)`` pairs as the agent works.

    Events: ``token`` (answer text as it is generated), ``tool_call``, ``tool_result``,
    ``approval_required`` (the run paused before these tool calls ran), ``error`` (the same
    messages ``investigate`` returns on failure), then ``done``.

    The run pauses where the policy holds an action for a person's approval. To resume it, pass
    ``decisions`` (tool call id -> approved) instead of a question; a call left out is rejected.
    ``by`` names who decided, for the audit log; ``actor`` and ``surface`` who the run is for and where.
    A decision carries on the run it paused as that run: its kind, actor and surface, so an incident's
    reply still goes to the incident channel and a DM's to the DM. The person who decided is ``by``.

    The run belongs to the thread, not to this stream: a client that leaves ends the stream and
    the run goes on (``GET /threads/{id}/stream`` follows it again). On a Discord channel's thread
    the reply also goes to that channel.
    """
    kind = None
    if decisions is not None and thread_id and (paused := paused_as(thread_id)):
        kind, actor, surface = paused
    config = thread_config(thread_id, actor=actor, surface=surface)
    thread = config["configurable"]["thread_id"]
    if kind or thread.isdigit():
        config["configurable"]["kind"] = kind or "chat"
    logger.info("streaming investigation [thread=%s]: %s", thread, (question or "resuming")[:200])
    try:
        state = await (await get_agent()).aget_state(config)
        waiting = _awaiting(state)
        if decisions is not None and not waiting:
            raise _Refused(_too_late(state))
        if decisions is None and waiting:
            raise _Refused("Approve or deny the pending tool calls first.")
        payload = (
            Command(resume={"decisions": [
                ({"type": "approve"} if decisions.get(c["id"]) else {"type": "reject", "message": _DENIED})
                | ({"by": by} if by else {})
                for c in waiting
            ]})
            if decisions is not None
            else {"messages": [HumanMessage(content=question)]}
        )
        # A delegated run that a person's decision resumes still answers the conversation that delegated it.
        parent = delegated_by(thread) if decisions is not None else None
        supervisor.submit(payload, config, interrupt=interrupt, parent=parent)
        async for _, event, data in supervisor.tail(thread, run_id=config["configurable"]["run_id"]):
            yield event, data
        return
    except (_Refused, Halted, Busy) as exc:
        yield "error", {"message": str(exc)}
    except Exception as exc:
        logger.exception("investigation failed")
        yield "error", {"message": f"Investigation failed: {exc}"}
    yield "done", {"thread_id": thread}
