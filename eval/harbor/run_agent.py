import asyncio
import json
import os
import sys
from pathlib import Path

from langchain_core.messages import messages_to_dict

from agent import policy
from agent.agent import get_agent
from agent.memory import close_memory, thread_config
from agent.workflows import investigate as workflow

OUT = Path(os.environ.get("AGENT_OUT", "/logs/agent/power-aiops"))


async def main() -> None:
    question = sys.stdin.read().strip()
    thread = os.environ.get("AGENT_THREAD", "harbor")
    # The deployed agent has no wall-clock cap; AGENT_TIMEOUT sets one for an ablation.
    timeout = float(os.environ["AGENT_TIMEOUT"]) if os.environ.get("AGENT_TIMEOUT") else None
    try:
        try:
            answer = await asyncio.wait_for(workflow.investigate(question, thread_id=thread), timeout)
        except TimeoutError:
            answer = f"Investigation timed out after {timeout:.0f}s."
        state = await (await get_agent()).aget_state(thread_config(thread))
        messages = messages_to_dict(state.values.get("messages", []))
        audit = policy.audit_log(thread)
    finally:
        await close_memory()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "answer.md").write_text(answer)
    (OUT / "trajectory.json").write_text(json.dumps(messages, default=str, indent=1))
    (OUT / "audit.json").write_text(json.dumps(audit, indent=1))
    print(answer)


asyncio.run(main())
