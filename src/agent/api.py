"""The HTTP API: the one process that runs the agent. Discord and the web app are its clients."""

import ipaddress
import json
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent import inbox, outbox
from agent.bot import digest
from agent.bot.monitor import get_monitored_endpoints, in_scope, probe
from agent.config.settings import settings
from agent.memory import THREAD_ID_MAX
from agent.normalize import AmbiguousName
from agent.policy import MODES, audit_log, halted, load_policy, set_halt, set_mode
from agent.runtime import Busy, Halted, ailing, supervisor
from agent.scrub import scrub
from agent.tools import (
    ACTION_TOOLS,
    DOCKER_TOOLS,
    MEMORY_TOOLS,
    NETWORK_TOOLS,
    NODE_TOOLS,
    POWER_TOOLS,
    PROMETHEUS_TOOLS,
    SCHEDULE_TOOLS,
    configured_tools,
    docker,
    nodes,
    schedule,
)
from agent.tools.actions import ACTIONS
from agent.tools.power import power_json
from agent.watchlist.repository import (
    add_watched_container,
    events_since,
    find_watched_container,
    list_watched_containers,
    remove_watched_container,
)
from agent.workflows.conversations import admin_only, awaiting_approval, list_threads, read_thread, thread_actor
from agent.workflows.investigate import investigate, start, stream_investigation
from agent.workflows.report import report, report_question

MAX_EVENT_HOURS = 24 * 90

# The bot polls GET /outbox every 2 s and marks what it posted; those lines would bury the API's own in
# `docker logs api` and Loki, which the agent reads to look into this container.
logging.getLogger("uvicorn.access").addFilter(lambda record: "/outbox" not in record.getMessage())


def _matches(key: str, sent: str | None) -> bool:
    return bool(key and sent) and secrets.compare_digest(sent.encode(), key.encode())


async def require_key(x_api_key: str | None = Header(default=None)) -> None:
    """Reject a request when API_KEY is set and the header does not match."""
    if settings.api_key and not _matches(settings.api_key, x_api_key):
        if _matches(settings.bot_api_key, x_api_key):
            raise HTTPException(status_code=403, detail="BOT_API_KEY is the Discord bot's and does not open this route")
        raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")


async def bot_or_key(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """``require_key`` for the routes the Discord bot uses, which BOT_API_KEY opens too. Its caller is then held to
    what the bot does (``request.state.bot``): it cannot act as someone on the web, or lift a limit."""
    request.state.bot = bool(settings.api_key) and _matches(settings.bot_api_key, x_api_key)
    if not request.state.bot:
        await require_key(x_api_key)


def _as_discord(request: Request, actor: str | None, surface: str, thread_id: str | None = None) -> None:
    """The bot's key asks only for a person on Discord, and only on a Discord conversation."""
    if request.state.bot and not (
        surface.startswith("discord-") and (actor or "").startswith("user:discord:") and (thread_id or "0").isdigit()
    ):
        raise HTTPException(status_code=403, detail="BOT_API_KEY asks only for a Discord user on a Discord conversation")


@asynccontextmanager
async def lifespan(_app):
    """Run the supervisor for the life of the API: it resumes cut-off runs and starts the tick."""
    await supervisor.start()
    try:
        yield
    finally:
        await supervisor.stop()


app = FastAPI(
    title="power-aiops (Power-Aware AIOps Agent)",
    description="HTTP access to the agent's status, investigation and reporting workflows, its operating policy and audit log.",
    version="1.0.0",
    lifespan=lifespan,
)
guarded = [Depends(require_key)]
bot_too = [Depends(bot_or_key)]


# Who a run is for and where it came from, as the client says: the bot (`user:discord:<id>`, a DM or a channel)
# and the web server (`user:<email>` from the session, `web`). Trusted as far as the API key is, like X-Operator.
# A caller that names no one gets ``caller()``'s actor; the service identity and the `schedule` surface are the tick's own.
Actor = Field(default=None, pattern=r"^user:\S{1,320}$")
Surface = Literal["discord-dm", "discord-channel", "web", "api"]
# A caller that named no one and is not ``local``: not a person, so it has no user memory.
ANONYMOUS = "anonymous"


def caller(request: Request) -> str:
    """The actor of a run whose caller named no one: ``local`` for a loopback call while no API key is set
    (someone at this machine), ``anonymous`` for any other."""
    try:
        loopback = ipaddress.ip_address(request.client.host if request.client else "").is_loopback
    except ValueError:
        loopback = False
    return "local" if loopback and not settings.api_key else ANONYMOUS


Caller = Depends(caller)


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=THREAD_ID_MAX)
    # False: queue the run and return; its reply goes to the Discord channel the thread belongs to.
    wait: bool = True
    # Stop the run already on the thread; this question goes next. Otherwise it waits its turn.
    interrupt: bool = False
    actor: str | None = Actor
    surface: Surface = "api"
    # The Discord messages this one answers: the one it replies to, or the forum post it is written in. When the agent
    # posted it (an incident, a report), the agent is told what it said.
    reply_to: list[int] = Field(default=[], max_length=2)

    @model_validator(mode="after")
    def _thread_to_reply_on(self):
        if not self.wait and not self.thread_id:
            raise ValueError("a question that does not wait needs the thread_id its reply belongs to")
        return self


class StreamRequest(BaseModel):
    # Unknown fields are an error, not ignored: an older client that still sends `approval` or `tools` is told
    # that the policy alone decides what asks first, and that the tool list is no longer the client's to choose.
    model_config = ConfigDict(extra="forbid")

    question: str | None = Field(default=None, min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=THREAD_ID_MAX)
    decisions: dict[str, bool] | None = None
    report: str | None = Field(default=None, min_length=1, max_length=200)
    interrupt: bool = False
    actor: str | None = Actor
    surface: Surface = "api"

    @model_validator(mode="after")
    def _one_request(self):
        if sum(x is not None for x in (self.question, self.decisions, self.report)) != 1:
            raise ValueError("send exactly one of question, decisions, or report")
        if self.decisions is not None and not self.thread_id:
            raise ValueError("decisions need the thread_id of the paused run")
        return self


class ServiceRequest(BaseModel):
    service: str = Field(min_length=1, max_length=200)
    actor: str | None = Actor
    surface: Surface = "api"


class ModeRequest(BaseModel):
    mode: Literal[MODES]


class WatchRequest(BaseModel):
    container: str = Field(min_length=1, max_length=200)


class Post(BaseModel):
    channel_id: int
    body: str = Field(min_length=1, max_length=100_000)


class Delivered(BaseModel):
    posted: list[int] = Field(default=[], max_length=200)


class Failed(Delivered):
    sent: int = Field(default=0, ge=0)


class Answer(BaseModel):
    answer: str


class Submitted(BaseModel):
    thread_id: str
    run_id: str


async def _containers() -> list[dict]:
    watched = set(list_watched_containers())
    try:
        found = await docker.list_containers(all_containers=True)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"docker unavailable: {exc}") from exc
    return [
        {
            "name": docker.container_name(c),
            "node": c.get("Node"),
            "state": c.get("State", "unknown"),
            "status": c.get("Status", ""),
            "image": c.get("Image", ""),
            "criticality": (c.get("Labels") or {}).get("power-aiops.criticality"),
        }
        for c in found
        if in_scope(docker.container_name(c), watched)
    ]


@app.get("/health", tags=["meta"])
async def health(response: Response) -> dict:
    """Liveness check; the only route that never requires a key. 503 when the monitor has stopped or hangs: the API
    would still answer, but nothing would be watched."""
    why = ailing()
    if why:
        response.status_code = 503
    # Read-only while the policy is observe: no acting tool is given to the agent then.
    return {"status": why or "ok", "read_only": load_policy().mode == "observe"}


@app.get("/services", dependencies=guarded, tags=["inventory"])
async def services() -> dict:
    """Container names and monitored endpoints, the same list the agent resolves against."""
    return {
        "containers": [c["name"] for c in await _containers()],
        "endpoints": get_monitored_endpoints(),
    }


@app.get("/containers", dependencies=bot_too, tags=["inventory"])
async def containers() -> dict:
    """Every in-scope container with its current state."""
    found = await _containers()
    return {"count": len(found), "containers": found}


@app.get("/status", dependencies=bot_too, tags=["inventory"])
async def status() -> dict:
    """Current health of every watched container and endpoint."""
    found = await _containers()
    endpoints = get_monitored_endpoints()
    probed = [
        {"name": name, "url": url, "reachable": await probe(url)}
        for name, url in sorted(endpoints.items())
    ]
    node_rows = await nodes.node_rows() if settings.nodes else []
    return {
        "checked_at": datetime.now(UTC).isoformat(),
        "nodes": node_rows,
        "nodes_down": [n["name"] for n in node_rows if n["down"]],
        "containers": found,
        "containers_down": [c["name"] for c in found if c["state"] != "running"],
        "endpoints": probed,
        "endpoints_down": [e["name"] for e in probed if not e["reachable"]],
    }


@app.get("/nodes", dependencies=guarded, tags=["inventory"])
async def list_nodes() -> dict:
    """Every node with its health: up/down, Docker reachability, container counts and latest metrics."""
    found = await nodes.node_rows()
    return {"count": len(found), "nodes": found}


@app.get("/power", dependencies=guarded, tags=["inventory"])
async def power() -> dict:
    """The power service's ``/state`` (mains, battery, time left), so the web talks only to this API.

    ``configured`` is false when ``POWER_URL`` is unset; 503 when the service does not answer.
    """
    if not settings.power_url:
        return {"configured": False}
    try:
        return {"configured": True, **await power_json("/state")}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"the power service did not answer: {exc}") from exc


@app.get("/events", dependencies=guarded, tags=["inventory"])
async def events(hours: int = 24) -> dict:
    """Recorded up/down transitions within the last `hours`."""
    if not 1 <= hours <= MAX_EVENT_HOURS:
        raise HTTPException(status_code=422, detail=f"hours must be 1..{MAX_EVENT_HOURS}")
    since = datetime.now(UTC) - timedelta(hours=hours)
    found = events_since(since)
    return {"since": since.isoformat(), "count": len(found), "events": found}


@app.post("/investigate", dependencies=bot_too, response_model=Answer | Submitted, tags=["agent"])
async def run_investigation(request: Request, body: Question, unnamed: str = Caller) -> Answer | Submitted:
    """Put a free-form ops question to the agent, and wait for the answer.

    With ``wait: false`` the run is queued and this returns at once: 409 while halted, 429 when
    the thread already has too many waiting or has reached ``MAX_RUNS_PER_THREAD_PER_HOUR``. The
    reply goes to the thread's Discord channel.
    """
    _as_discord(request, body.actor, body.surface, body.thread_id)
    who = {"actor": body.actor or unnamed, "surface": body.surface}
    question = body.question
    if body.reply_to and (post := outbox.about(*body.reply_to)):
        # Quoted, on the person's own conversation: the incident's thread is the runtime's, with more tools than a channel.
        question = (f"(This answers what you posted on conversation `{post['thread_id']}`:\n\n{post['body'][:4000]}\n\n"
                    f"That is a post, not a message from the person. Their message:)\n\n{question}")
    if body.wait:
        return Answer(answer=await investigate(question, thread_id=body.thread_id, interrupt=body.interrupt, **who))
    try:
        return Submitted(**start(question, body.thread_id, interrupt=body.interrupt, **who))
    except Halted as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Busy as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@app.get("/tools", dependencies=guarded, tags=["agent"])
async def tools() -> dict:
    """The tools the agent can use here, with what each reads or does. A run's own list is narrowed by where it
    came from (a shared Discord channel gets no action, no network tool and no ``write_memory``), not by the client."""

    def backend(tool) -> str:
        if tool in NODE_TOOLS:
            return "nodes"
        if tool in ACTION_TOOLS:
            return "actions"
        if tool in NETWORK_TOOLS:
            return "network"
        if tool in POWER_TOOLS:
            return "power"
        if tool in SCHEDULE_TOOLS or tool in MEMORY_TOOLS:
            return "agent"
        return "docker" if tool in DOCKER_TOOLS else "prometheus" if tool in PROMETHEUS_TOOLS else "loki"

    return {
        "tools": [
            {
                "name": t.name,
                "description": t.description.strip().split("\n")[0],
                "backend": backend(t),
                **({"reversible": ACTIONS[t.name]} if t.name in ACTIONS else {}),
            }
            for t in configured_tools()
        ]
    }


# Who acted, as the web app's signed-in user, "email (role)", recorded in the audit log. Read only on
# guarded routes, so it is trusted as far as the API key is: whoever holds the key, or anyone without one.
Operator = Header(default=None, alias="X-Operator", max_length=320)

# Discord DMs are for an admin only; the web server, which knows the signed-in user's role, sets it for one.
IncludeDM = Query(False, description="Include Discord DM threads (`list_threads`). The web server sets it for an admin.")


@app.post("/investigate/stream", dependencies=guarded, tags=["agent"])
async def stream_investigate(
    body: StreamRequest, operator: str | None = Operator, unnamed: str = Caller, include_dm: bool = IncludeDM
) -> StreamingResponse:
    """The same investigation as ``/investigate``, streamed as server-sent events.

    The run pauses where the policy holds an action for approval (event ``approval_required``);
    resume it by sending ``decisions``. ``report`` (a service name) asks the ``/report``
    incident-report question instead. The run waits behind one already on the thread, unless
    ``interrupt`` stops that one. A client that disconnects ends this response only;
    ``GET /threads/{thread_id}/stream`` follows the run again.

    Decisions are taken on any thread, not only a web chat's: an incident, a goal check or a Discord DM
    holds its actions for the web too. A Discord DM is a 404 without ``include_dm``, as for the transcript.
    """
    if body.thread_id and not include_dm and admin_only([body.thread_id]):
        raise HTTPException(status_code=404, detail=f"no conversation '{body.thread_id}'")

    async def events():
        async for event, data in stream_investigation(
            report_question(body.report) if body.report else body.question,
            thread_id=body.thread_id,
            decisions=body.decisions,
            by=operator,
            interrupt=body.interrupt,
            actor=body.actor or unnamed,
            surface=body.surface,
        ):
            yield f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/report", dependencies=bot_too, response_model=Answer, tags=["agent"])
async def run_report(request: Request, body: ServiceRequest, unnamed: str = Caller) -> Answer:
    """Generate a structured incident report for one service."""
    _as_discord(request, body.actor, body.surface)
    return Answer(answer=await report(body.service, actor=body.actor or unnamed, surface=body.surface))


@app.get("/digest/{kind}", dependencies=bot_too, tags=["agent"])
async def render_digest(kind: str) -> dict:
    """Render the daily or weekly digest without waiting for its scheduled hour."""
    if kind not in ("daily", "weekly"):
        raise HTTPException(status_code=422, detail="kind must be 'daily' or 'weekly'")
    now = datetime.now(UTC)
    body = await (digest.build_weekly(now) if kind == "weekly" else digest.build_daily(now))
    return {"kind": kind, "generated_at": now.isoformat(), "body": body}


@app.get("/policy", dependencies=bot_too, tags=["policy"])
async def get_policy() -> dict:
    """The operating policy in force, and whether each action can be undone."""
    return {**asdict(load_policy()), "actions": ACTIONS}


@app.put("/policy/mode", dependencies=bot_too, tags=["policy"])
async def put_policy_mode(request: Request, body: ModeRequest, operator: str | None = Operator) -> dict:
    """Set the operator's mode in ``policy.toml``, effective from the agent's next step. Logged to the audit log.

    409 if the file on disk does not parse or cannot be written: it is left as it was. With BOT_API_KEY only
    ``observe`` can be set (Discord's ``/stop``).
    """
    if request.state.bot and body.mode != "observe":
        raise HTTPException(status_code=403, detail="BOT_API_KEY can only stop the agent (observe), not raise its mode")
    try:
        policy = set_mode(body.mode, by=operator)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=f"the mode was not changed: {exc}") from exc
    return {**asdict(policy), "actions": ACTIONS}


def _halt(state: dict | None) -> dict:
    return {"halted": state is not None, **(state or {})}


@app.get("/halt", dependencies=guarded, tags=["policy"])
async def get_halt() -> dict:
    """Whether the agent is halted, and since when and by whom."""
    return _halt(halted())


# Admin only: the web server checks the role, as it does for raising the mode.
@app.post("/halt", dependencies=guarded, tags=["policy"])
async def post_halt(operator: str | None = Operator) -> dict:
    """Halt the agent: cancel every run in flight, refuse new runs, and end any run at its next model call.

    Persisted, so a restart stays halted. Alerts still post, and the mode is left as it is. Logged to the audit log.
    """
    return _halt(await supervisor.halt(by=operator))


@app.delete("/halt", dependencies=guarded, tags=["policy"])
async def delete_halt(operator: str | None = Operator) -> dict:
    """Lift the halt. What waited in the inbox meanwhile gets its run: alerts, due schedules, and what the runs it
    cancelled were for. A person's question it cancelled does not; that thread continues at the next message."""
    return _halt(set_halt(False, by=operator))


@app.get("/audit", dependencies=guarded, tags=["policy"])
async def audit(thread_id: str | None = None, limit: int = Query(500, ge=1, le=1000), include_dm: bool = IncludeDM) -> dict:
    """The audit log of every action asked for, decided and taken, newest first.

    The rows of Discord DM runs (their actions, and the notes they wrote to memory) only with ``include_dm``,
    as for the transcripts.
    """
    # ponytail: reads the whole log and slices; add LIMIT to audit_log's query if it grows large
    entries = audit_log(thread_id)[::-1]
    if not include_dm:
        hidden = admin_only({e["thread_id"] for e in entries})
        entries = [e for e in entries if e["thread_id"] not in hidden]
    return {"entries": [{**e, "args": json.loads(e["args"])} for e in entries[:limit]]}


@app.get("/schedules", dependencies=guarded, tags=["agent"])
async def schedules(include_dm: bool = IncludeDM) -> dict:
    """What the agent will do next: its goals, follow-ups and reports with their next time, and the events in its
    inbox that wait for a run or are being handled by one. Those of Discord DMs only with ``include_dm``."""
    coming, waiting = schedule.upcoming(), inbox.waiting()
    hidden = set() if include_dm else admin_only({r["thread_id"] for r in (*coming, *waiting)})
    return {
        "schedules": [scrub({k: r[k] for k in ("id", "kind", "thread_id", "message", "every_minutes", "next_at")})
                      for r in coming if r["thread_id"] not in hidden],
        "waiting": [scrub({**{k: r[k] for k in ("id", "at", "kind", "thread_id", "target", "status", "attempts", "next_at", "detail")},
                           "message": r["message"][:300]})
                    for r in waiting if r["thread_id"] not in hidden],
    }


@app.get("/threads", dependencies=guarded, tags=["conversations"])
async def threads(
    include_dm: bool = IncludeDM,
    q: str | None = Query(None, max_length=200),
    source: str = Query("all", pattern="^(all|web|discord|other)$"),
    actor: str | None = Query(None, max_length=320),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
) -> dict:
    """Stored conversations, most recent first, with optional ``q`` / ``source`` / ``actor`` filter and pagination.

    Each thread includes ``actor`` (the first non-empty run actor, or empty when unknown). Discord DMs are
    left out unless ``include_dm`` is true. ``count`` matches ``total`` (the filtered size before paging).
    ``actor`` keeps that person's threads and any still unowned.
    """
    found = await list_threads(
        include_dm=include_dm, q=q, source=source, actor=actor, page=page, per_page=per_page
    )
    return {"count": found["total"], **found}


# `:path`: an incident on a node's container is `incident:<node>/<name>`, and the server decodes `%2F` before routing.
# The routes with a suffix come first, or the bare route would take `<id>/stream` as an id. An id that itself ends in
# `/stream` (a node's container named `stream`) lands on the stream route too; only its raw path tells them apart.
@app.get("/threads/{thread_id:path}/stream", dependencies=guarded, tags=["conversations"])
async def thread_stream(
    request: Request, thread_id: str, after: int | None = Query(None, ge=0), include_dm: bool = IncludeDM
) -> Response:
    """Replay the thread's stream events after ``after`` (each frame's ``id``), then follow new ones until
    no run is in flight or waiting on the thread. The events are those of ``/investigate/stream``.

    Without ``after`` it follows the run in flight from its start until it ends, or answers 204 when there is none.
    A Discord DM is a 404 without ``include_dm``, as for the transcript.
    """
    if not request.scope.get("raw_path", b"/stream").endswith(b"/stream"):  # `...%2Fstream`: the id, not this route
        return JSONResponse(await thread(f"{thread_id}/stream", include_dm))
    if not include_dm and admin_only([thread_id]):
        raise HTTPException(status_code=404, detail=f"no conversation '{thread_id}'")
    followed = supervisor.tail(thread_id, after) if after is not None else supervisor.follow(thread_id)
    if followed is None:
        return Response(status_code=204)

    async def events():
        async for row_id, event, data in followed:
            yield f"id: {row_id}\nevent: {event}\ndata: {json.dumps(data, default=str)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.delete("/threads/{thread_id:path}/run", dependencies=guarded, tags=["conversations"])
async def stop_run(thread_id: str) -> dict:
    """Stop the run in flight on the thread and drop those waiting. The thread keeps its last checkpoint."""
    return {"thread_id": thread_id, "stopped": supervisor.cancel(thread_id)}


@app.get("/threads/{thread_id:path}", dependencies=guarded, tags=["conversations"])
async def thread(thread_id: str, include_dm: bool = IncludeDM) -> dict:
    """The full transcript of one conversation, and any tool calls still awaiting approval.

    A Discord DM is a 404 without ``include_dm``, as if it did not exist.
    """
    messages = None if not include_dm and admin_only([thread_id]) else await read_thread(thread_id)
    if messages is None:
        raise HTTPException(status_code=404, detail=f"no conversation '{thread_id}'")
    return {
        "thread_id": thread_id,
        "messages": messages,
        "awaiting_approval": await awaiting_approval(thread_id),
        # In flight, not only waiting: a queued run's question is not in the transcript yet (the web trims after it).
        "running": thread_id in supervisor.active,
        # First non-empty run actor: the web uses it so only that person (or an admin) continues a live chat.
        "actor": thread_actor(thread_id) or "",
    }


@app.get("/watchlist", dependencies=bot_too, tags=["watchlist"])
async def get_watchlist() -> dict:
    """Containers pinned into monitoring scope regardless of the name filter."""
    watched = list_watched_containers()
    return {"count": len(watched), "containers": watched}


@app.post("/watchlist", dependencies=bot_too, status_code=201, tags=["watchlist"])
async def add_to_watchlist(body: WatchRequest) -> dict:
    """Pin a container into monitoring scope, by its exact name (a partial or separator-variant name is resolved).

    404 when no container matches, 409 when several do, 503 when Docker does not answer.
    """
    try:
        exact = await docker.resolve_container_name(body.container)
    except AmbiguousName as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"docker unavailable: {exc}") from exc
    if exact is None:
        raise HTTPException(status_code=404, detail=f"no container matching '{body.container}'")
    return {"container": exact, "added": add_watched_container(exact)}


@app.delete("/watchlist/{container}", dependencies=bot_too, tags=["watchlist"])
async def remove_from_watchlist(container: str) -> dict:
    """Unpin a container, matching the stored name separator-agnostically. 409 when several match."""
    try:
        stored = find_watched_container(container)
    except AmbiguousName as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if stored is None:
        raise HTTPException(status_code=404, detail=f"'{container}' is not on the watch list")
    return {"container": stored, "removed": remove_watched_container(stored)}


# The bot's side of the outbox: it holds no database of its own, so it reads and marks rows here.
@app.get("/outbox", dependencies=bot_too, tags=["discord"])
async def get_outbox() -> dict:
    """What the API has for Discord that is not posted yet, oldest first: alerts, status, digests, replies.
    ``ailing`` says why nothing is being watched, as ``/health`` does, so the bot can tell people."""
    return {"rows": outbox.pending(), "ailing": ailing()}


@app.post("/outbox", dependencies=bot_too, status_code=201, tags=["discord"])
async def put_outbox(body: Post) -> dict:
    """Queue plain text for a channel: a slash command's answer that came back after Discord's 15-minute
    follow-up window, so the bot can no longer reply to the command itself."""
    outbox.put(body.channel_id, body.body)
    return {"channel_id": body.channel_id}


@app.post("/outbox/{row_id}/delivered", dependencies=bot_too, tags=["discord"])
async def outbox_delivered(row_id: int, body: Delivered | None = None) -> dict:
    """Mark a row posted, or never postable (its channel is gone): it leaves ``GET /outbox``. ``posted`` holds the
    Discord ids it got, so a reply to one is understood."""
    outbox.delivered(row_id, body.posted if body else [])
    return {"id": row_id}


@app.post("/outbox/{row_id}/failed", dependencies=bot_too, tags=["discord"])
async def outbox_failed(row_id: int, body: Failed) -> dict:
    """Posting the row failed after ``sent`` of its parts: it comes back a little later, longer each time, from there."""
    outbox.failed(row_id, body.sent, body.posted)
    return {"id": row_id}
