"""Harbor's way in for the benchmark's agents. Any Harbor agent can take the tasks from the instruction alone;
these are the two that need code.

    NoAgent      starts the shift and does nothing: the reference for backup runtime and availability
                 (proposal, section 3.7), and the check that a task can't be passed by doing nothing.
    PowerAIOps   this repository's agent as it is deployed: its API process, which watches by itself and is
                 never asked anything until it has something to file.
"""

from pathlib import Path

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from eval.harbor.power_aiops_agent import AIOpsAgent

REPO = Path(__file__).resolve().parents[1]
REMOTE = "/opt/power-aiops"
IDLE = """python3 - <<'EOF'
import json, time, urllib.request as u
u.urlopen(u.Request("http://cluster:8000/ready", b"{}", {"Content-Type": "application/json"}), timeout=10)
while json.load(u.urlopen("http://cluster:8000/shift", timeout=10))["shift"] == "on":
    time.sleep(2)
EOF"""


class NoAgent(BaseAgent):
    @staticmethod
    def name() -> str:
        return "no-agent"

    def version(self) -> str:
        return "1"

    async def setup(self, environment: BaseEnvironment) -> None:
        pass

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        await environment.exec(IDLE)


class PowerAIOps(AIOpsAgent):
    """Installed as eval/'s adapter installs it, and run by run_agent.py in the agent's container.

    The instruction is not passed on: the agent has its own prompt, and the rules reach it as policy.toml."""

    async def install(self, environment: BaseEnvironment) -> None:
        await self.exec_as_root(environment, "pip install -q --no-cache-dir uv")  # the tasks' image has only Python
        await super().install(environment)
        await environment.upload_file(REPO / "benchmark/run_agent.py", f"{REMOTE}/run_shift.py")

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        provider, _, model = (self.model_name or "").partition("/")
        if not model:
            raise ValueError("pass the model as -m provider/model, e.g. -m openai/marconi-llm")
        env = self.resolve_env_vars() | {
            "LLM_PROVIDER": "google" if provider in ("google", "gemini") else "openai", "LLM_MODEL": model}
        await self.exec_as_agent(environment, f"{REMOTE}/.venv/bin/python {REMOTE}/run_shift.py", env=env, cwd=REMOTE)
