"""Discord-specific helpers, and the bot's calls to the API, where the agent runs."""

import httpx2 as httpx

from agent.config.settings import settings


async def api_request(method: str, path: str, *, timeout=10, by: str | None = None, **kwargs) -> httpx.Response:
    """Call the API on this host; an error status raises. ``by`` is the audit log's who."""
    headers = {"X-Operator": by} if by else {}
    if key := settings.bot_api_key or settings.api_key:  # its own, which opens only what the bot needs, when there is one
        headers["X-API-Key"] = key
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.request(method, f"http://127.0.0.1:{settings.api_port}{path}", headers=headers, **kwargs)
    r.raise_for_status()
    return r


def who(user, guild) -> dict:
    """The actor and surface a run gets from Discord: the person, and whether it is their DM or a shared channel.
    In a shared channel the agent has no tool that acts and no network tool."""
    return {"actor": f"user:discord:{user.id}", "surface": "discord-dm" if guild is None else "discord-channel"}


async def submit(question: str, thread_id: str, reply_to: list[int] = (), **who) -> None:
    """Queue a question on the agent through the API and return at once; the reply comes back on the outbox.
    ``reply_to``: the messages it answers, which may be posts of the agent."""
    await api_request("POST", "/investigate", json={"question": question, "thread_id": thread_id, "wait": False,
                                                    "reply_to": list(reply_to), **who})


def refusal(exc: Exception) -> str:
    """What the API said when it refused a request, or the error itself."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            return str(exc.response.json()["detail"])
        except Exception:  # noqa: BLE001 - not the API's JSON: its text
            return exc.response.text[:300]
    return str(exc)


async def ask(question: str, thread_id: str | None = None, **who) -> str:
    """Put a question to the agent through the API and wait for the answer, however long the run takes."""
    r = await api_request(
        "POST", "/investigate", json={"question": question, "thread_id": thread_id, **who},
        timeout=httpx.Timeout(10, read=None),
    )
    return r.json()["answer"]


def format_container_list(items: list[dict]) -> str:
    """Render the API's container rows (``name``, ``state``, ``status``) grouped by state (running, exited, etc.)."""
    groups: dict[str, list[dict]] = {}
    for c in items:
        state = (c.get("state") or "unknown").lower()
        groups.setdefault(state, []).append(c)

    order = sorted(groups.keys(), key=lambda s: (0 if s == "running" else 1, s))

    lines: list[str] = []
    for state in order:
        containers = groups[state]
        lines.append(f"**{state.capitalize()}** ({len(containers)})")
        for c in containers:
            lines.append(f"- `{c['name']}` — {c.get('status', '')}")
        lines.append("")
    return "\n".join(lines).strip()


def split_discord_text(text: str, max_len: int = 1900) -> list[str]:
    """Split a long message into chunks that fit Discord's 2000-character limit."""
    if not text:
        return []

    chunks: list[str] = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break

        split_at = text.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")

    return chunks
