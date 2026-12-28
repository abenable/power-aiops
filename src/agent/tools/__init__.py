"""LangChain tools the LLM can call, grouped by backend: docker, nodes, prometheus, loki, network, the acting tools the policy gates, and the agent's own schedule and memory tools."""

from agent.config.settings import settings
from agent.tools import network
from agent.tools.actions import ACTION_TOOLS, NODE_ACTIONS
from agent.tools.docker import docker_logs, docker_status, list_services
from agent.tools.loki import get_loki_label_values, query_loki, query_loki_range
from agent.tools.memory import MEMORY_TOOLS
from agent.tools.nodes import list_nodes, node_inspect, node_journal, node_status, read_node_file
from agent.tools.power import estimate_runtime, get_power_state
from agent.tools.prometheus import (
    get_label_values,
    list_metric_names,
    query_prometheus,
    query_prometheus_range,
)
from agent.tools.schedule import SCHEDULE_TOOLS
from agent.tools.security import node_access_inventory, privilege_events, ssh_logins, unexpected_containers

# The security tools join the backend they read: the journal in Loki, or Docker.
DOCKER_TOOLS = [list_services, docker_status, docker_logs, unexpected_containers]
PROMETHEUS_TOOLS = [query_prometheus, list_metric_names, get_label_values, query_prometheus_range]
LOKI_TOOLS = [get_loki_label_values, query_loki, query_loki_range, ssh_logins, privilege_events]
NODE_TOOLS = [list_nodes, node_status, node_inspect, node_journal, read_node_file, node_access_inventory]
NETWORK_TOOLS = network.NETWORK_TOOLS
POWER_TOOLS = [get_power_state, estimate_runtime]

ALL_TOOLS = [*DOCKER_TOOLS, *NODE_TOOLS, *PROMETHEUS_TOOLS, *LOKI_TOOLS, *NETWORK_TOOLS, *ACTION_TOOLS, *POWER_TOOLS, *SCHEDULE_TOOLS, *MEMORY_TOOLS]


def configured_tools() -> list:
    """``ALL_TOOLS`` minus any backend without a URL, and minus the acting tools while the policy is observe-only.

    A tool that cannot work is worse than an absent one: called, it fails, and
    the model reads that failure as "the backend is down" rather than "it was
    never configured" — which is a wrong diagnosis, not a missing one.
    """
    from agent.policy import load_policy  # here: policy imports the tools package

    tools = [
        *DOCKER_TOOLS,
        *(NODE_TOOLS if settings.nodes else []),
        *(PROMETHEUS_TOOLS if settings.prometheus_url else []),
        *(LOKI_TOOLS if settings.loki_url else []),
        *NETWORK_TOOLS,
        *(ACTION_TOOLS if load_policy().mode != "observe" else []),
        *(POWER_TOOLS if settings.power_url else []),
        *SCHEDULE_TOOLS,
        *MEMORY_TOOLS,
    ]
    # Network tools come only at the access level (and with the settings) each needs; node actions only with NODES.
    return [t for t in tools if network.bound(t.name) and (settings.nodes or t.name not in NODE_ACTIONS)]

__all__ = [
    "ACTION_TOOLS",
    "ALL_TOOLS",
    "DOCKER_TOOLS",
    "LOKI_TOOLS",
    "MEMORY_TOOLS",
    "NETWORK_TOOLS",
    "NODE_TOOLS",
    "POWER_TOOLS",
    "PROMETHEUS_TOOLS",
    "SCHEDULE_TOOLS",
    "configured_tools",
    "docker_logs",
    "docker_status",
    "estimate_runtime",
    "get_label_values",
    "get_loki_label_values",
    "get_power_state",
    "list_metric_names",
    "list_nodes",
    "list_services",
    "node_status",
    "query_loki",
    "query_loki_range",
    "query_prometheus",
    "query_prometheus_range",
]
