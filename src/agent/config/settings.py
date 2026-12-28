"""Pydantic settings loaded from environment and `.env`."""

import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def load_env() -> None:
    """Load environment variables from the nearest `.env` file."""
    env_file = find_dotenv()
    if env_file:
        load_dotenv(env_file, override=False)


load_env()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_parse_none_str="",
    )

    discord_bot_token: str = Field(default="", validation_alias="DISCORD_BOT_TOKEN")
    discord_guild_id: int | None = None
    discord_alert_channel_id: int | None = None
    discord_status_channel_id: int | None = None
    discord_reports_channel_id: int | None = None
    discord_log_channel_id: int | None = None
    discord_incident_channel_id: int | None = None
    discord_test_scenarios_channel_id: int | None = None

    monitored_endpoints: str = ""
    monitor_interval_seconds: int = 60
    prometheus_alert_rules: str = ""

    llm_provider: str = Field(
        default="google",
        validation_alias="LLM_PROVIDER",
    )
    llm_base_url: str = "https://llm.marconilab.org/v1"
    llm_model: str = "gemma-4-31b-it"
    llm_summarizer_model: str = ""
    llm_api_key: str = Field(
        default="",
        validation_alias="LLM_API_KEY",
    )
    google_api_key: str = Field(
        default="",
        validation_alias="GEMINI_API_KEY",
    )

    @property
    def model_id(self) -> str:
        """The ``provider:model`` identifier ``init_chat_model`` takes."""
        provider = "google_genai" if self.llm_provider == "google" else "openai"
        return f"{provider}:{self.llm_model}"

    @property
    def summarizer_model_id(self) -> str:
        """``model_id`` for the cheaper summarization model, if one is set."""
        provider = "google_genai" if self.llm_provider == "google" else "openai"
        return f"{provider}:{self.llm_summarizer_model or self.llm_model}"

    prometheus_url: str = ""
    loki_url: str = ""
    prometheus_token: str = ""
    loki_token: str = ""

    max_tool_steps: int = 20
    # Runs of the agent at once, across threads; a person's message goes ahead of the tick's work for a free slot.
    max_concurrent_runs: int = 2
    # Model calls allowed across every run in the last hour; the hook in agent/policy.py ends a run at the cap.
    max_model_calls_per_hour: int = 120
    # Runs started with a new message on one thread in the last hour, so one channel cannot use up the model-call cap.
    max_runs_per_thread_per_hour: int = 20
    # Follow-ups one conversation may have waiting at once (schedule_run's rows on its thread). 0 also turns off set_goal.
    max_follow_ups_per_thread: int = 5
    # How long an action held for a person may still be approved, and how long its approval holds. 0: for good.
    approval_expires_minutes: int = 60
    max_context_tokens: int = 12000
    # Every step of a conversation is kept this long; after that, only what its transcript needs. 0: all of it for good.
    checkpoint_keep_days: int = 7
    # Stored on every run, so the runs of a lab and of production are told apart in one log.
    agent_env: str = "production"
    loki_max_limit: int = 500
    range_max_hours: int = 6

    report_hour_utc: int = 5
    status_interval_hours: int = 2
    weekly_report_weekday: int = 0
    digest_lookback_days: int = 7

    docker_monitor: bool = False
    docker_name_filter: str = ""

    # "name=target" pairs, one per machine, as in the testbed's hosts.env. A target is a
    # Docker URL (unix://, tcp://, ssh://) or a bare host, reached as ssh://NODE_SSH_USER@host.
    # Empty: one unnamed node at DOCKER_HOST, and container names stay unqualified.
    nodes: str = ""
    node_ssh_user: str = ""
    node_ssh_key: str = ""

    # Security tools (agent/tools/security.py). "node=name,name;..." with "*" for every node.
    expected_containers: str = ""
    # SHA256:... fingerprints of operators' SSH keys, besides the agent's own (NODE_SSH_KEY).
    known_key_fingerprints: str = ""
    # Where the agent's own SSH logins come from (ctl: loopback, cable, wifi, tailnet). Its key from anywhere
    # else is flagged. The security responses never block, isolate from or end a session from these.
    agent_source_addresses: str = "127.0.0.1 192.168.88.10 192.168.88.20 100.69.79.54"

    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_key: str = Field(default="", validation_alias="API_KEY")
    # The Discord bot's own key: it can ask, read what the bot shows, post the outbox and stop the agent, nothing more.
    bot_api_key: str = Field(default="", validation_alias="BOT_API_KEY")

    database_url: str = "sqlite:///data/agent.db"

    # The operating policy (agent/policy.py). Relative to the repo root; missing means observe-only.
    policy_file: str = "policy.toml"

    # Network tools (agent/tools/network.py). An access level is the credential the agent
    # holds, the hard limit: router off | read | write, tailnet off | local | read | write.
    router_access: str = "off"
    router_host: str = ""
    router_user: str = ""
    router_password: str = ""
    # Operators' devices and anything else no block, isolation or kill_session may touch, besides
    # ctl, the router and the nodes: addresses or networks. Default: Able's laptop on the testbed tailnet.
    protected_addresses: str = "100.100.162.105"
    tailnet_access: str = "off"
    tailscale_tailnet: str = "-"
    tailscale_client_id: str = ""
    tailscale_client_secret: str = ""
    # Device names tailnet_deauthorize_device never touches, besides the agent's own host.
    tailnet_protected: str = "ctl"

    # The power service (power/service.py). Blank leaves the power tools, the web's mains and
    # battery panel and the outage fallback off.
    power_url: str = ""

    @model_validator(mode="before")
    @classmethod
    def _blank_env_to_empty_string(cls, data):
        if isinstance(data, dict):
            for name, field in cls.model_fields.items():
                if field.annotation is not str:
                    continue
                alias = (
                    field.validation_alias
                    if isinstance(field.validation_alias, str)
                    else None
                )
                for key in (name, alias):
                    if key in data and data[key] is None:
                        data[key] = ""
        return data


settings = Settings()

DB_PATH = Path(settings.database_url.replace("sqlite:///", ""))
if not DB_PATH.is_absolute():
    DB_PATH = Path(__file__).resolve().parents[3] / DB_PATH
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

MEMORY_DB_PATH = DB_PATH.with_name("memory.db")

# The agent every run, audit row and memory file belongs to; one agent writes this database.
AGENT_ID = "power-aiops"
# Who the runs and actions nobody sent are for: schedules, incidents, the dream, the outage fallback.
SERVICE = f"service:{AGENT_ID}"

POLICY_PATH = Path(settings.policy_file)
if not POLICY_PATH.is_absolute():
    POLICY_PATH = Path(__file__).resolve().parents[3] / POLICY_PATH


def _export_provider_env() -> None:
    """Publish the configured credentials/endpoint into the environment."""
    for name, value in (
        ("OPENAI_API_KEY", settings.llm_api_key),
        ("OPENAI_API_BASE", settings.llm_base_url),
        ("GOOGLE_API_KEY", settings.google_api_key),
    ):
        if value:
            os.environ[name] = value


_export_provider_env()
