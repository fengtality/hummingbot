"""The MCP surface is explicit, narrowly typed tools — the mega-dispatcher
and its satellites are gone, and the tool list matches the harness plan's
enumeration (everything trades through the hummingbot session engine)."""

import asyncio

EXPECTED_TOOLS = {
    # agent CRUD + lifecycle (explicit, §8)
    "create_agent",
    "update_agent",
    "delete_agent",
    "run_agent",
    "get_run",
    "get_agent",
    "list_agents",
    "list_runs",
    "control_run",
    "complete_run",
    "shutdown_agent",
    # trading verbs — hummingbot executors via the session engine (§3.2)
    "place_order",
    "cancel_order",
    "open_orders",
    "positions",
    "trades",
    "swap",
    "manage_executors",
    # bot lane (§3.3)
    "deploy_bot",
    "update_bot_config",
    "stop_bot",
    "bot_status",
    "job_status",
    # retained verbs the other surfaces have
    "consult",
    "get_notifications",
    "manage_memory",
    "record_learning",
    "manage_skill",
    "manage_routines",
    "send_notification",
    # improvement loop (S3 R0) — gates stay in ExperimentStore.apply_experiment
    "run_optimize",
    "manage_experiments",
}

RETIRED_TOOLS = {
    "delegate",  # delegations removed from the product
    "manage_observations",  # died with the direct lane's observation store
    "manage_trading_agent",
    "trading_agent_journal_read",
    "trading_agent_journal_write",
    "manage_servers",
    "get_user_context",
    "manage_notes",
}


def test_tool_list_is_the_explicit_surface():
    import mcp_servers.hagent.server as srv

    names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
    assert names == EXPECTED_TOOLS
    assert len(EXPECTED_TOOLS) == 32
    assert not (names & RETIRED_TOOLS)
