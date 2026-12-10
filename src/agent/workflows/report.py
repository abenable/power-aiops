"""Structured incident report: the same investigation loop, fixed prompt."""

from langchain_core.prompts import ChatPromptTemplate

from agent.workflows.investigate import investigate

_REPORT_TEMPLATE = ChatPromptTemplate.from_template(
    """Write a structured incident report for the service `{service}`.

Use the tools to check its container state, recent logs, and metrics before
writing anything. Then answer with exactly these sections:

**Summary** — one or two sentences.
**What happened** — observed behavior and timeline.
**Evidence** — the log lines / metric values that back it up.
**Likely cause** — your best-supported hypothesis.
**Recommended next steps** — actions for a human operator.

If the service looks healthy, say so plainly in the Summary and keep the rest short."""
)


def report_question(service: str) -> str:
    """The incident-report prompt for one service, as the question the agent is asked."""
    return _REPORT_TEMPLATE.format_messages(service=service)[0].content


async def report(service: str, *, actor: str = "local", surface: str = "api") -> str:
    """Generate a structured incident report for one service, on its own thread ``report:{service}``."""
    return await investigate(report_question(service), thread_id=f"report:{service}", actor=actor, surface=surface)
