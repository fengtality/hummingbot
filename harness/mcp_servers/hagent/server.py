"""Hagent MCP Server -- exposes Hagent capabilities to AI agents.

Thin wrapper layer: tool registration + docstrings only.
All business logic lives in mcp_servers.hagent.tools.*
"""

from mcp.server import MCPServer
from mcp_servers.hagent.middleware import handle_errors
from mcp_servers.hagent.tools import (
    bots as bots_tool,
    consult as consult_tool,
    executors as executors_tool,
    improve as improve_tool,
    memory,
    notification,
    routines,
    skills,
    trading as trading_tool,
    trading_agent,
)


def _build_instructions() -> str:
    """Server-level instructions surfaced to the MCP host on connect.

    Deliberately thin: the single source for HOW to operate Hagent is the
    ``hagent`` skill (``skills/hagent/SKILL.md``) — the same file that is the
    chat brain and the /hagent skill in external harnesses. These instructions
    only (a) point the host at that skill and (b) embed the live skills/agents
    indexes, which are generated data a host can't otherwise see. Duplicating
    the routing/verb prose here is what this design retired — don't add it
    back. Built once at import; cheap and read-only.
    """
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    base = (
        "Hagent exposes reusable **skills** (playbooks, some linked to a runnable "
        "routine) and consultable **domain agents** on top of these tools.\n\n"
        "OPERATING GUIDE — the `hagent` skill is the single source for how to "
        "drive Hagent (routing priority, run vs consult vs dry-run, "
        "run tracking, ops CLI). If your host loaded it (e.g. as /hagent), follow "
        "it. Otherwise, BEFORE any multi-step or trading flow, read it once with "
        '`manage_skill(action="read", name="hagent")` and follow it.\n'
        "Minimal routing kernel until then: prefer (1) a matching SKILL "
        '(`manage_skill(action="read", name="<name>")`, follow its steps) over '
        '(2) a matching AGENT (`consult(agent="<slug>", task="...")`) over '
        "(3) raw tools; never hand-author a routine without reading the "
        "`routine-builder` skill first. Ops/diagnostics have no MCP tool — use "
        f"the `hagent` CLI (on PATH, else `uv run --directory {repo_root} "
        "hagent …`), starting with `hagent doctor`."
    )

    sections = [base]
    try:
        from hagent.memory import SkillStore
        from mcp_servers.hagent.settings import settings

        # Scope to the launched assistant: an agent subprocess (--agent-slug) must
        # advertise ITS OWN skills here, not the chat hagent's global library.
        skills_index = SkillStore(settings.agent_slug or None).list_index()
        if skills_index:
            sections.append(
                "[SKILLS — read the playbook before a matching flow]\n" + skills_index
            )
    except Exception:
        pass  # Advisory — never block server startup on index assembly.
    try:
        from hagent.agents.agent import AgentStore

        agents_index = AgentStore().list_consultable_index()
        if agents_index:
            sections.append("[AGENTS — consult for domain work]\n" + agents_index)
    except Exception:
        pass

    return "\n\n".join(sections)


mcp = MCPServer("hagent", instructions=_build_instructions())


@mcp.tool()
@handle_errors("consult agent")
async def consult(agent: str, task: str, context: str = "") -> dict:
    """Consult a specialized domain agent and get its answer.

    Use this to hand domain work to the expert instead of doing it yourself:
    the agent runs with its own focused tools and domain memory, then returns
    an answer you can summarize for the user. Available agents are listed in
    your [AGENTS] section. The agent may execute actions within its own risk
    caps — so CONFIRM a trade-bearing task with the user BEFORE consulting.
    A consult is a question, not a run — the answer you get back is all
    there is (nothing is recorded, there is no run_id).

    Args:
        agent: Agent slug from your [AGENTS] index (e.g. "perp_market_maker").
        task: The question or task for the agent, in plain language.
        context: Optional extra context (relevant numbers, the user's intent).

    Returns:
        {"agent": "...", "answer": "..."} or {"error": "..."}.
    """
    return await consult_tool.consult(agent, task, context)


@mcp.tool()
@handle_errors("send notification")
async def send_notification(
    text: str,
) -> dict:
    """Notify the user (recorded in the notification outbox).

    Args:
        text: Message text to send.

    Returns:
        {"sent": true} on success, {"error": "..."} on failure.
    """
    return await notification.send_notification(text)


@mcp.tool()
@handle_errors("get notifications")
async def get_notifications(
    limit: int = 30,
    since_ts: float | None = None,
    agent_id: str | None = None,
) -> dict:
    """Read recent Hagent notifications from the outbox (oldest first).

    Every user-facing notification (session ticks, agent pings) is
    recorded in the outbox. Use this to catch up on what
    agents reported — e.g. after starting a session from this harness — or
    to poll for new entries by passing the last seen ``ts`` as ``since_ts``.

    Args:
        limit: Max entries returned.
        since_ts: Only entries with ts strictly greater than this.
        agent_id: Filter to one run id.

    Returns:
        {"notifications": [{ts, agent_id, kind, text, ...}]}
    """
    return await notification.get_notifications(limit, since_ts, agent_id)


@mcp.tool()
@handle_errors("manage routines")
async def manage_routines(
    action: str,
    name: str | None = None,
    config: dict | None = None,
    agent_slug: str | None = None,
    code: str | None = None,
) -> dict:
    """Manage and run Hagent routines (auto-discoverable Python scripts).

    Two tiers, one merged view (same model as skills): the shared BASE
    (repo-root routines/) is visible to everyone but read/run-only for
    agents; an agent's own tier (agents/<slug>/routines) is its to create
    and iterate on, and shadows the base on a name clash — for that agent
    only. REUSE FIRST: before creating a routine, "list" and "read_routine"
    the closest match; prefer a distinct name over shadowing a base routine.

    Actions -- Discovery & Execution:
    - "list": List routines visible to this session — your own tier
      plus the shared base, merged (name, description, type, scope)
    - "describe": Show config schema for a routine (requires name)
    - "run": Execute a one-shot routine in a disposable worker and return its
      result (requires name, optional config; hard 120s timeout)
    - "schedule_routine": Create a durable cron schedule for a routine
      (requires name; config carries "cron" (5-field) and optional "tz",
      remaining keys are the routine config). Missed fires are skipped.
    - "unschedule_routine": Remove a schedule (pass the schedule_id as name)
    - "list_schedules": List durable routine schedules
    - "backtest": Rehearse a STRATEGY routine (one that exports
      ``decide(candles, ctx)``) against Hyperliquid history — fills through
      the real order-intent vocabulary, real fees + funding, no orders placed.
      Requires name; config: {coin, interval="1h", days=30} for a live
      fetch or {fixture: <recorded dir>} for deterministic replay, plus
      optional warmup and strategy PARAMS overrides. ALWAYS backtest a new
      strategy before launching the agent that trades it.

    Actions -- Routine CRUD (your own tier):
    - "create_routine": Create a new routine (requires name, code) — only
      after "list" shows no existing routine covers the need
    - "read_routine": Read source code of a routine (requires name)
    - "edit_routine": Update a routine (requires name, code)
    - "delete_routine": Delete a routine (requires name)

    Authoring targets YOUR tier: an agent session creates/edits/deletes in
    its own agents/<slug>/routines dir only — base routines are read/run-only
    for agents (changing one requires the user in a chat session; notify
    them instead of working around it). The chat may target an agent's tier
    explicitly via agent_slug.

    Routines follow one pattern: a Config(BaseModel) class and an async
    run(config, context) function.

    Args:
        action: The action to perform.
        name: Routine name (required for all except list/list_schedules).
            For "unschedule_routine", pass the schedule_id as name.
        config: Config overrides for run/schedule (optional, merged with
            defaults; for schedule_routine also carries "cron"/"tz").
        agent_slug: For "run"/"schedule_routine": attribution (which
            agent's history the report books to). For CRUD from the CHAT:
            targets that agent's tier; agent sessions always author their own.
        code: Python source code for create_routine / edit_routine.

    Returns:
        Action-specific result dict.
    """
    return await routines.manage_routines(action, name, config, agent_slug, code)


# ---------------------------------------------------------------------------
# Direct-lane trading tools (§ phase 2): plain place/cancel/swap intents over
# the standard venue surfaces, guards in front, the ledger as the record.
# Stateless (§3.8): every call names agent/run_id/venue explicitly.
# ---------------------------------------------------------------------------


@mcp.tool()
@handle_errors("place order")
async def place_order(
    agent: str,
    run_id: str,
    venue: str,
    pair: str,
    side: str,
    notional_quote: float,
    instrument: str,
    price: float | None = None,
    barriers: dict | None = None,
    expiry_s: float | None = None,
    reduce_only: bool = False,
    leverage: int | None = None,
    slippage_pct: float | None = None,
    tag: str = "",
    meta: dict | None = None,
    order_id: str | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    """Place ONE order — spawned as a hummingbot executor on the session engine.

    Without barriers this is an `order_executor` (LIMIT when `price` is
    given, else MARKET); with barriers it is a `position_executor` whose
    triple-barrier ladder (TP/SL/time-limit/trailing) the engine manages.
    The intent passes the agent's pre-trade guards (order/position notional
    caps, open-order cap, price band) before anything reaches the CLI; a
    guard rejection is an error, nothing is spawned. Only a LIVE run may
    place. Paper mode routes the same call to the paper session engine
    (simulated fills against live books).

    Args:
        agent: Agent slug (attribution + whose risk_limits apply).
        run_id: The live run this order belongs to (rejected if ended).
        venue: Connector name ("hyperliquid", "hyperliquid_perpetual",
            "binance", ...); a spot-named venue with instrument="perp" gets
            the "_perpetual" suffix automatically.
        pair: Trading pair, e.g. "ETH-USD".
        side: "buy" | "sell".
        notional_quote: Quote value of the order (sized at price, else mid).
        instrument: "perp" | "spot".
        price: Limit price (order) / entry price (position); omit for market.
        barriers: Exit rules as FRACTIONS (0.02 = 2%): {take_profit_pct?,
            stop_loss_pct?, time_limit_s?, trailing_stop?: {activation_pct,
            delta_pct}} — enforced by the position executor.
        expiry_s: RETIRED (rejected) — cancel_order the executor instead.
        reduce_only: Perp only — the order may only reduce the position
            (order_executor position_action=CLOSE; incompatible with barriers).
        leverage: Perp only — set leverage before placing.
        slippage_pct: RETIRED (rejected) — market orders fill at the book.
        tag: Label echoed back in views (executor level_id).
        meta: Unused (kept for schema compatibility).
        order_id: Unused (kept for schema compatibility).
        paper_price: RETIRED (rejected) — paper fills come from live books.

    Returns:
        {"id": <executor id>, "type": ..., "controller_id": ...}.
    """
    return await trading_tool.place_order(
        agent=agent,
        run_id=run_id,
        venue=venue,
        pair=pair,
        side=side,
        notional_quote=notional_quote,
        instrument=instrument,
        price=price,
        barriers=barriers,
        expiry_s=expiry_s,
        reduce_only=reduce_only,
        leverage=leverage,
        slippage_pct=slippage_pct,
        tag=tag,
        meta=meta,
        order_id=order_id,
        paper_price=paper_price,
    )


@mcp.tool()
@handle_errors("cancel order")
async def cancel_order(
    agent: str,
    run_id: str,
    venue: str,
    id: str,
    pair: str | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    """Cancel a working order by its id (the executor id `place_order`
    returned) — early-stops the executor, closing anything it opened.
    Works identically in paper mode (paper session engine)."""
    return await trading_tool.cancel_order(
        agent=agent, run_id=run_id, venue=venue, id=id, pair=pair,
        paper_price=paper_price,
    )


@mcp.tool()
@handle_errors("open orders")
async def open_orders(agent: str, venue: str, pair: str | None = None) -> dict | list:
    """Active executors on the session engine — the open working set
    (resting orders and managed positions), from a fresh engine snapshot.

    Args:
        agent: Agent slug (attribution).
        venue: Unused filter placeholder (the session engine is the scope).
        pair: Optional trading-pair filter.
    """
    return await trading_tool.open_orders(agent=agent, venue=venue, pair=pair)


@mcp.tool()
@handle_errors("positions")
async def positions(agent: str, venue: str) -> dict | list:
    """Open positions from the session engine's snapshot (hummingbot's
    position summaries: amount, breakeven price, realized/unrealized pnl,
    fees), flattened across controllers."""
    return await trading_tool.positions(agent=agent, venue=venue)


@mcp.tool()
@handle_errors("trades")
async def trades(
    agent: str, since_ts: float | None = None, run_id: str | None = None
) -> dict | list:
    """Recorded fills from the session engine's own database (`hbot trades`)
    — hummingbot's records ARE the trade record; hagent keeps no trade
    store. Optionally since a unix timestamp. run_id is accepted for schema
    compatibility (filter client-side by the run's window)."""
    return await trading_tool.trades(agent=agent, since_ts=since_ts, run_id=run_id)


@mcp.tool()
@handle_errors("swap")
async def swap(
    agent: str,
    run_id: str,
    base_token: str,
    quote_token: str,
    amount: float,
    side: str,
    slippage_pct: float | None = None,
    paper_price: str | float | None = None,
) -> dict | list:
    """A spot MARKET order on the hyperliquid connector, spawned as an
    order_executor on the session engine (Solana/Jupiter left scope with the
    direct lane). BUY buys `amount` of base; SELL sells it. Guarded
    (notional + slippage caps) before anything reaches the CLI; only a LIVE
    run may swap.

    Args:
        agent: Agent slug (attribution + risk limits).
        run_id: The live run this swap belongs to.
        base_token: Base symbol, e.g. "PURR".
        quote_token: Quote symbol, e.g. "USDC".
        amount: Base amount in UI units.
        side: "BUY" | "SELL".
        slippage_pct: Guard bound only (fills happen at the book).
        paper_price: RETIRED (rejected) — paper fills come from live books.

    Returns:
        {"id": <executor id>, ...}.
    """
    return await trading_tool.swap(
        agent=agent,
        run_id=run_id,
        base_token=base_token,
        quote_token=quote_token,
        amount=amount,
        side=side,
        slippage_pct=slippage_pct,
        paper_price=paper_price,
    )


@mcp.tool()
@handle_errors("manage executors")
async def manage_executors(
    action: str,
    executor_id: str = "",
    config: dict | None = None,
    keep_position: bool = False,
    markets: str = "",
    connector: str = "",
    pair: str = "",
) -> dict | list:
    """The full hummingbot executor catalog + session-engine management.

    `place_order`/`swap` cover one-off orders; this tool exposes the rest of
    the catalog and the session engine itself. Actions:

    - "list": all executors on the session engine (active + recent).
    - "status": one executor's full info (pass executor_id).
    - "stop": early-stop one executor; keep_position=True detaches without
      closing.
    - "spawn": any executor from a typed config dict — {"type":
      "grid_executor" | "twap_executor" | "dca_executor" | "xemm_executor" |
      "arbitrage_executor" | "lp_executor" | "order_executor" |
      "position_executor", "connector_name": ..., "trading_pair": ..., plus
      the type's own fields}. `amount_quote` may replace `amount`. Enum
      fields ("side", order types) take names ("BUY", "LIMIT").
    - "price": current mid from the engine (pass connector + pair).
    - "session_status" | "session_restart" (pass markets, e.g.
      "hyperliquid_perpetual.ETH-USD,BTC-USD" — stops active executors!) |
      "session_stop".

    Paper mode operates the paper session engine throughout.
    """
    return await executors_tool.manage_executors(
        action=action,
        executor_id=executor_id,
        config=config,
        keep_position=keep_position,
        markets=markets,
        connector=connector,
        pair=pair,
    )


# ---------------------------------------------------------------------------
# Bot-lane tools (§ phase 3): hagent as SUPERVISOR of one hummingbot engine —
# deploy, observe, update live config, stop. update_bot_config is the ONLY
# config-change surface (§3.6); everything else is stop + fresh deploy.
# ---------------------------------------------------------------------------


@mcp.tool()
@handle_errors("deploy bot")
async def deploy_bot(
    agent: str,
    config: str,
    sets: dict | None = None,
) -> dict:
    """Deploy and start ONE hummingbot bot (controller config) for this agent.

    Wraps `hbot deploy --json`: creates/imports the config, applies --set
    overrides, starts the detached engine with vault-injected credentials
    (HBOT_PASSWORD + HBOT_CREDENTIALS via env — the prefix keystore stays
    empty), and opens the bot-lane run in the ledger with the config's
    artifact hash. One live bot per agent, permanent constraint.

    Args:
        agent: Agent slug (the run's owner and ledger).
        config: Controller config file name (in the hbot install's
            conf/controllers/).
        sets: Optional {field: value} overrides applied at deploy.

    Returns:
        {run_id, bot_name, artifact_hash, pid, status}.
    """
    return await bots_tool.deploy_bot(agent, config, sets)


@mcp.tool()
@handle_errors("update bot config")
async def update_bot_config(agent: str, key: str, value: str) -> dict:
    """Change ONE live-updatable field of the running bot — the ONLY
    config-change surface (§3.6).

    Wraps `hbot config <key> <value> --json`. Accepted only when hbot
    reports the field applies LIVE (the engine re-reads controller configs
    every ~10s); a field that would apply "on next start" is REFUSED — stop
    the bot and deploy fresh instead. On acceptance the run rolls:
    run_stop{reason:"tuned"} + run_start with the rehashed artifact — no
    engine restart, no order cancellation; later trades carry the new
    run_id.

    Args:
        agent: Agent slug with the open bot run.
        key: Controller config field name.
        value: New value (validated by the controller's pydantic class).

    Returns:
        {run_id, previous_run_id, artifact_hash, applies, key, value}.
    """
    return await bots_tool.update_bot_config(agent, key, value)


@mcp.tool()
@handle_errors("stop bot")
async def stop_bot(
    agent: str,
    reason: str = "stopped",
    detail: str = "",
    force: bool = False,
) -> dict:
    """Stop the running bot gracefully (cancels its orders) and close the
    bot-lane run.

    A final `hbot trades --since` catch-up runs before the run_stop lands,
    so the last fills are never lost. Supervisory guards pass
    reason="objective_breach"; force=True escalates to `hbot stop --force`.

    Args:
        agent: Agent slug with the open bot run.
        reason: Ledger run_stop reason (stopped | objective_breach | ...).
        detail: Free-text detail recorded on the run_stop.
        force: Kill the engine if the graceful stop hangs.

    Returns:
        {run_id, reason, stopped}.
    """
    return await bots_tool.stop_bot(agent, reason=reason, detail=detail, force=force)


@mcp.tool()
@handle_errors("bot status")
async def bot_status(agent: str) -> dict:
    """The bot-lane run + engine status for this agent.

    Combines the ledger's open run record (run_id, artifact_hash, bot_name)
    with `hbot status --json` (engine liveness, strategy state, balances).

    Args:
        agent: Agent slug.

    Returns:
        {run, running, status}.
    """
    return await bots_tool.bot_status(agent)


@mcp.tool()
@handle_errors("list agents")
async def list_agents() -> dict:
    """List agent summaries (slug, name, description, capabilities).

    Summaries only — fetch the full editable spec with get_agent. Live runs
    are listed by list_runs; history by list_runs/get_run.
    """
    return await trading_agent.list_agents()


@mcp.tool()
@handle_errors("get agent")
async def get_agent(agent_slug: str) -> dict:
    """Get one agent's FULL editable spec (the AGENT.md identity, §5.3):
    name, description, instructions, model, tools, objective, thesis,
    risk_limits, denomination, account, default_config, schedule.
    """
    return await trading_agent.get_agent(agent_slug)


@mcp.tool()
@handle_errors("create agent")
async def create_agent(
    name: str,
    description: str = "",
    instructions: str = "",
    agent_key: str = "",
    tools: list[str] | None = None,
    routines: list[str] | None = None,
    skills: list[str] | None = None,
    when_to_consult: str = "",
    objective: dict | None = None,
    thesis: dict | None = None,
    risk_limits: dict | None = None,
    denomination: str = "",
    account: str = "",
    account_label: str = "",
    default_config: dict | None = None,
    schedule: dict | None = None,
) -> dict:
    """Create a new agent (writes agents/{slug}/AGENT.md — the ONE spec).

    Validation is service-owned: risk_limits require a denomination (the
    numeraire the caps are expressed in); a schedule requires a valid
    5-field cron + IANA tz AND a bounded duration (max_ticks > 0 in
    default_config); a tombstoned slug is reserved forever.

    Args:
        name: Display name; the slug is derived from it.
        description: One-line purpose.
        instructions: The strategy/playbook body (markdown).
        agent_key: Model key (default: the platform default).
        tools: Declared tool scope; empty = unrestricted (and therefore
            trading — an agent that can trade must declare risk_limits).
        routines: Declared routine dependencies (global routines/ library);
            ONLY these appear in the agent's tick prompt. Validated to exist.
        skills: Declared shared-skill dependencies (repo-root skills/); only
            these shared playbooks appear in the agent's skills index (its
            own local skills always do). Validated to exist.
        when_to_consult: When the chat brain should consult this agent.
        objective: The engine-enforced goal contract {metric, target,
            horizon, capital_base_quote?}: metric one of return_pct |
            pnl_quote | volume_quote; the run engine stops the run itself as
            achieved/failed. Trading agents created without one get a
            scaffolded +10%/30d default. Qualitative stop conditions belong
            in the instructions body, wired to complete_run.
        thesis: The design rationale the improvement loop reads —
            {edge, market, assumptions, rationale}, one line each. Never
            rendered into tick prompts.
        risk_limits: {max_position_size_quote, max_open_positions,
            max_drawdown_pct?, shutdown_drawdown_pct?}.
        denomination: Numeraire for risk limits (e.g. "USDC", "SOL").
        account: Account display name or custody address. Names are resolved
            immediately and the canonical address is persisted.
        default_config: Launch defaults (frequency_sec, max_ticks, ...).
        schedule: {cron: "m h dom mon dow", tz?: "UTC"} — unattended fires.
    """
    return await trading_agent.create_agent(
        name=name,
        description=description,
        instructions=instructions,
        agent_key=agent_key,
        tools=tools,
        routines=routines,
        skills=skills,
        when_to_consult=when_to_consult,
        objective=objective,
        thesis=thesis,
        risk_limits=risk_limits,
        denomination=denomination,
        account=account,
        account_label=account_label,
        default_config=default_config,
        schedule=schedule,
    )


@mcp.tool()
@handle_errors("update agent")
async def update_agent(
    agent_slug: str,
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    agent_key: str | None = None,
    tools: list[str] | None = None,
    routines: list[str] | None = None,
    skills: list[str] | None = None,
    when_to_consult: str | None = None,
    objective: dict | None = None,
    thesis: dict | None = None,
    risk_limits: dict | None = None,
    denomination: str | None = None,
    account: str | None = None,
    account_label: str | None = None,
    default_config: dict | None = None,
    schedule: dict | None = None,
) -> dict:
    """Update fields of an agent's spec (only the fields you pass change).

    Same validation as create_agent; rejected for tombstoned slugs.
    `objective` and `thesis` replace whole (no deep merge) — pass the full
    block.
    """
    return await trading_agent.update_agent(
        agent_slug,
        name=name,
        description=description,
        instructions=instructions,
        agent_key=agent_key,
        tools=tools,
        routines=routines,
        skills=skills,
        when_to_consult=when_to_consult,
        objective=objective,
        thesis=thesis,
        risk_limits=risk_limits,
        denomination=denomination,
        account=account,
        account_label=account_label,
        default_config=default_config,
        schedule=schedule,
    )


@mcp.tool()
@handle_errors("delete agent")
async def delete_agent(agent_slug: str) -> dict:
    """Delete an agent — a TOMBSTONE, not an erase (§5.2).

    Rejected while the agent has running engines or nonterminal executors.
    Its history stays readable forever and the slug is reserved (a future
    create cannot re-acquire the old attribution).
    """
    return await trading_agent.delete_agent(agent_slug)


@mcp.tool()
@handle_errors("run agent")
async def run_agent(
    agent_slug: str,
    config: dict | None = None,
    dry_run: bool = False,
    trading_context: str = "",
) -> dict:
    """Launch a run of an agent. Returns {"agent_id": <run_id>} immediately.

    dry_run=True is a DRY RUN: one simulated tick fully in memory — every
    mutating action is cancelled and NOTHING is recorded (no run id, no
    history). It blocks for the tick (up to ~5 min) and returns
    {"report": <human-readable markdown>} describing what the agent would
    have done — relay that report to the user.
    Launch config overrides are limited (trading_context, max_ticks) and risk
    overrides are STRICTER-ONLY — widening a baseline cap is rejected (§5.3).

    Args:
        agent_slug: Which agent to run.
        config: Launch overrides (max_ticks and stricter risk_limits only).
        dry_run: Simulate one tick in memory and return a report instead of
            starting a live loop.
        trading_context: Context string for this run.
    """
    return await trading_agent.run_agent(
        agent_slug, config=config, dry_run=dry_run, trading_context=trading_context
    )


@mcp.tool()
@handle_errors("list runs")
async def list_runs(agent_slug: str = "", kind: str = "", limit: int = 20) -> dict:
    """Run history (newest first): sessions and scheduled fires — with
    status and display seq. Running runs carry live engine info under
    "live". (Dry-runs and consults are not runs: they return their
    report/answer inline and leave no history.)

    Args:
        agent_slug: Filter to one agent ("" = all).
        kind: session | scheduled ("" = all).
        limit: Max runs returned.
    """
    return await trading_agent.list_runs(agent_slug, kind=kind, limit=limit)


@mcp.tool()
@handle_errors("get run")
async def get_run(run_id: str, include_events: bool = False) -> dict:
    """One run's status + metadata (live engine info while it runs; the
    durable RunStore record after). include_events=True adds the lifecycle
    event stream (run start/end, permissions). Per-tick detail (tool calls,
    state snapshots) lives in the run folder's {tick}.md files — the CLI
    `hagent runs export <id>` renders the whole run including them.
    """
    return await trading_agent.get_run(run_id, include_events=include_events)


@mcp.tool()
@handle_errors("control run")
async def control_run(run_id: str, verb: str, close: bool = False) -> dict:
    """Run-scoped control: pause | resume | stop.

    stop is position-preserving by default (executors detach; barriers on
    surviving executors keep managing). close=True additionally closes the
    run's remaining owned inventory (never external/manual positions —
    §6.2 owned_net_base). Works for interrupted/terminal runs' surviving
    financial scope too. Agent-wide emergency winddown is shutdown_agent.
    """
    return await trading_agent.control_run(run_id, verb, close=close)


@mcp.tool()
@handle_errors("complete run")
async def complete_run(summary: str = "") -> dict:
    """Declare YOUR task COMPLETE — agent run sessions only.

    Call this when the completion condition in your strategy/session context
    is MET: the run ends gracefully (position-preserving) after the current
    tick, before its max_ticks budget. The summary is your final report to
    the user — state what you did and the outcome in 1-3 sentences. Never
    use it for errors, and it cannot extend a run.

    Args:
        summary: Final report shown to the user (1-3 sentences).
    """
    return await trading_agent.complete_run(summary)


@mcp.tool()
@handle_errors("shutdown agent")
async def shutdown_agent(agent_slug: str) -> dict:
    """AGENT-scoped emergency winddown (§6.2): stops every live run of the
    slug, cancels ALL of the agent's persisted orders (including native
    TP/SL triggers, never external ones), and closes its remaining owned
    inventory per its shutdown policy.
    """
    return await trading_agent.shutdown_agent(agent_slug)


@mcp.tool()
@handle_errors("manage memory")
async def manage_memory(
    action: str,
    name: str | None = None,
    content: str | None = None,
    description: str | None = None,
    type: str = "fact",
    query: str | None = None,
    max_entries: int = 30,
) -> dict:
    """Manage your persistent memory ABOUT THE USER (shared across sessions and agents).

    This is what you remember about the user: their preferences, stable facts,
    feedback they gave you, and reference pointers. It is keyed by the user (not
    the chat), so the /agent chat and the user's trading agents all share it.
    The index of your memories is auto-injected into your context as
    [USER MEMORY]; use "read" to pull the full body of a specific memory.

    WHEN TO WRITE:
    - Save something only when it is NEW and STABLE about the user — a standing
      preference ("always report in USD"), a fact ("default exchange is Binance"),
      a correction the user made, or a reference pointer. Do NOT save ephemeral
      conversation details. One memory = one fact. Keep `description` to one line.

    Actions:
    - "write": Create/overwrite a memory (requires name, content, description; optional type).
    - "read": Get the full body of a memory (requires name).
    - "search": Keyword search over your memories (requires query).
    - "list": Return the memory index (one line per memory).
    - "delete": Remove a memory (requires name).
    - "audit": Recent write/delete events (who changed what).

    Args:
        action: write | read | search | list | delete | audit
        name: Short kebab/snake name for the memory (e.g. "report-in-usd").
        content: The full fact/body (required for write).
        description: One-line summary shown in the index (required for write).
        type: preference | fact | feedback | reference (default "fact").
        query: Search string (for search).
        max_entries: Cap for search/audit results (default 30).

    Returns:
        Action-specific result dict.
    """
    return await memory.manage_memory(
        action, name, content, description, type, query, max_entries
    )


@mcp.tool()
@handle_errors("record learning")
async def record_learning(text: str, replaces: str | None = None) -> dict:
    """Record ONE durable operational learning for this agent (§7.1).

    Learnings are DURABLE LESSONS that transcend the current run — venue
    quirks, platform behavior, strategy rules that will still be true and
    useful in a future session — kept in ``agents/{slug}/learnings.md`` and
    injected into every tick's prompt as [LEARNINGS]. They are NOT a journal:
    what happened this tick (readings, verdicts, position outcomes, PnL) is
    already recorded on the run automatically, and readings you need next
    tick belong in the one-line decision at the top of your response (it
    feeds [RECENT DECISIONS]). Litmus test: a line containing this tick's
    numbers or a tick# is tick state, not a learning. Only record something
    genuinely NEW; to update or merge into an existing entry, pass
    ``replaces``.

    The list is capped at 40: when full, a plain append returns an error
    instead of silently evicting old knowledge — consolidate with
    ``replaces`` instead. This is distinct from user memory, which agents
    read but never write.

    Args:
        text: The learning — one factual sentence, no speculation.
        replaces: Case-insensitive substring identifying exactly ONE existing
            entry to rewrite (consolidation). Errors if it matches zero or
            several entries.

    Returns:
        {"recorded": <normalized text>, "replaced": bool, "total": <count>}
    """
    return await memory.record_learning(text, replaces=replaces)


@mcp.tool()
@handle_errors("manage skill")
async def manage_skill(
    action: str,
    name: str | None = None,
    description: str | None = None,
    body: str | None = None,
    references_routine: str | None = None,
    query: str | None = None,
    max_entries: int = 30,
    agent_slug: str | None = None,
    scope: str | None = None,
    file: str | None = None,
    content: str | None = None,
    old_string: str | None = None,
    new_string: str | None = None,
    changelog: str | None = None,
) -> dict:
    """Manage your SKILLS — playbooks (know-how) you can follow and refine.

    A skill is a markdown *playbook*: a reusable procedure with WHEN to apply it
    and the STEPS to take (e.g. "how to open a grid in a band-walk", "checklist
    before raising leverage"). Skills are GENERAL to the assistant — a shared
    library, the same for everyone using it — distinct from manage_memory, which
    is what YOU learn about a specific USER (per-user). The skills index is
    auto-injected as [SKILLS]; use "read" to pull a full playbook before following
    it, and "create"/"edit" to capture or improve a reusable procedure.

    A skill can REFERENCE a routine: "read" reports `routine_ok` — if false, the
    referenced routine no longer exists; do NOT invoke it. A playbook is advisory
    text; executing what it describes (a routine, an executor) still goes through
    the normal risk/confirmation controls. The skill is NOT a bypass.

    A skill can also BUNDLE companion files (e.g. config templates) beside its
    playbook. "read" lists them under `files`; pull one on demand with
    "read_file" (name + file). This is progressive disclosure — the index shows
    only the playbook, the companions stay out of context until you ask for one.
    Author or update a companion with "write_file" (name + file + content):
    prefer it over a raw filesystem write so the path resolves through the skill
    slug and stays inside the skill folder. ("write_file" only touches companion
    files — edit the playbook body itself with "edit".)

    Skills are scoped per-assistant: a launched agent reads/writes ONLY its own
    library. From the chat you can target a specific agent's local skill library
    with agent_slug — use this to author or inspect an agent's skills while
    building it. Without agent_slug the current assistant's library is used.

    PLACEMENT RULE (two tiers): the repo-root skills/ dir is the single
    shared, HOST-VISIBLE library — any harness opened in the Hagent repo
    (Claude Code, OpenClaw, Hermes) indexes it natively, AND every domain
    agent reads it automatically (local overrides it on a name clash). It is
    the chat's own default library, so knowledge every agent should get
    (executor mechanics, venue quirks, routine authoring) just goes here (no
    agent_slug; scope="shared" targets the same dir explicitly). Knowledge
    meant for ONE agent belongs in that agent's local tier (pass agent_slug).
    Agents read the shared library but can never write it — shared edits
    happen only here in the chat, with the user.
    Skills follow the agentskills.io format: hyphenated names, and the
    description states WHAT the skill does and WHEN to use it.

    Actions:
    - "read": Get a full playbook + routine validation + companion `files` (requires name).
    - "read_file": Get the contents of one bundled companion file (requires name + file).
    - "write_file": Create/overwrite one bundled companion file (requires name + file + content).
    - "search": Keyword search over the skills (requires query).
    - "list": Return the skills index (one line per skill).
    - "create": Add/overwrite a skill (requires name, description, body).
    - "patch": Delta-edit a skill BODY (requires name, old_string, new_string,
      changelog). old_string must match exactly once; provenance is stamped.
    - "edit": Replace fields wholesale (requires name + any of description/body/
      references_routine). Human-directed use; prefer "patch" for incremental
      improvements — full-body rewrites lose detail.
    - "delete": Remove a skill (requires name).

    Args:
        action: read | read_file | write_file | search | list | create | edit | delete
        name: Short kebab-case name (e.g. "grid-en-band-walk").
        description: Single line stating what the skill does AND when to use
            it (create/edit) — the routing trigger, ≤1024 chars.
        body: The steps / playbook text (create/edit).
        references_routine: Optional routine name to link; "" clears it (create/edit).
        query: Search string (for search).
        max_entries: Cap for search results (default 30).
        agent_slug: Target a specific agent's local skill library (chat-side
            authoring).
        scope: "shared" targets the shared tier read by every domain agent
            (chat-only; mutually exclusive with agent_slug).
        file: Bare name of a bundled companion file (for read_file/write_file).
        content: Full contents to write to the companion file (for write_file).
        old_string: Exact existing body text to replace (for patch; must be unique).
        new_string: Replacement text (for patch).
        changelog: One line — what changed and why (required for patch).

    Returns:
        Action-specific result dict.
    """
    return await skills.manage_skill(
        action,
        name=name,
        description=description,
        body=body,
        references_routine=references_routine,
        query=query,
        max_entries=max_entries,
        agent_slug=agent_slug,
        scope=scope,
        file=file,
        content=content,
        old_string=old_string,
        new_string=new_string,
        changelog=changelog,
    )


# ---------------------------------------------------------------------------
# Improvement loop — the S3 R0 stages as tools. The chat session sequences
# them (the improve-loop skill is the playbook); the verdicts and the two
# gates stay deterministic in hagent.improve / ExperimentStore. Operator-only.
# ---------------------------------------------------------------------------


@mcp.tool()
@handle_errors("run optimize")
async def run_optimize(
    agent_slug: str,
    candidate_type: str = "bot-config",
    params: dict | None = None,
    why: str = "",
    windows: list[dict] | None = None,
    resolution: str = "1m",
) -> dict:
    """Submit the sweep stage as a DURABLE JOB and return immediately with
    {job_id, status: "working"} — poll job_status(job_id) for the result,
    which survives this session and backend restarts.

    One candidate type, one evidence chain: "bot-config" — evaluate
    controller-config candidates for the agent's RUNNING bot via
    `hbot backtest --json` over explicit walk-forward windows; when the
    engine cannot model the config the expectation falls back to a short
    evaluation run, recorded as such. Requires params, why, and windows.
    (direct-policy candidates are retired — every candidate is a controller
    config.)

    On success the WHOLE outcome lands on the experiment log as one batch:
    experiment_started, one variant_evaluated per point (each carrying the
    expectation its smoke will be verified against), and baseline_compared
    when a novel candidate was selected. A sweep that fails writes nothing —
    the job record carries the error instead.

    Args:
        agent_slug: The improvement target (needs thesis + objective).
        candidate_type: "bot-config" (anything else errors).
        params: Candidate space over controller-config fields
            (scalar = one config, list = several per key). Required.
        why: Required — goes on the experiment log.
        windows: Walk-forward windows [{"start": ..., "end": ...}, ...]
            (required; unix seconds or ISO dates).
        resolution: Backtest candle resolution (default 1m).
    """
    return await improve_tool.run_optimize(
        agent_slug,
        candidate_type=candidate_type,
        params=params,
        why=why,
        windows=windows,
        resolution=resolution,
    )


@mcp.tool()
@handle_errors("manage experiments")
async def manage_experiments(
    action: str,
    agent_slug: str,
    experiment_id: str = "",
    params: dict | None = None,
    why: str = "",
    ask_id: str = "",
    tolerance_pct: float | None = None,
) -> dict:
    """Read and advance an agent's experiment lineage — stage, verify,
    apply, abandon. The append-only log in data/experiments/ is the
    memory; AGENT.md is only ever rewritten by "apply", which refuses
    without a candidate_verified for the exact spec bytes and a
    baseline_compared for the experiment. Sequencing cannot skip a gate.

    The LONG actions ("stage", "verify") are submitted as durable jobs and
    return {job_id, status: "working"} immediately — poll job_status(job_id)
    for the stage's result. Quick actions return synchronously.

    Actions:
    - "status": experiments newest-first (events, phase, candidate hash) plus
      where each experiment stands. Start here. (sync)
    - "stage": archive the immutable candidate config and run its
      zero-capital smoke — `hbot start --paper` in a scratch prefix (one
      step: a candidate is not staged until it is being proved). Requires
      experiment_id, params (normally the sweep's selected_params), why. (job)
    - "verify": the smoke's observed metrics (priced from its `hbot trades`)
      within the declared tolerance of the recorded expectation;
      candidate_verified or candidate_rejected lands either way. A tolerance
      failure refutes the params (the next sweep excludes them), an
      insufficient_evidence rejection does not. (job)
    - "apply": promote the verified candidate into AGENT.md — and onto the
      running bot (update_bot_config while every field applies live, else
      stop + fresh deploy). OPERATOR APPROVAL FIRST — ask in chat (the
      operator's yes IS the approval; with request_key
      "{experiment_id}:promotion" if they are away) and pass ask_id when one
      exists. (sync)
    - "abandon": close the iteration with its reason on the log. Requires
      experiment_id, why. (sync)

    Args:
        action: status | stage | verify | apply | abandon
        agent_slug: The improvement target.
        experiment_id: The experiment (from the sweep / status).
        params: stage only — the config to stage.
        why: stage/abandon (required), apply (optional override).
        ask_id: apply only — the resolved approval ask, when one exists.
        tolerance_pct: stage only — verification tolerance the smoke's
            metrics must land within (default 20).
    """
    return await improve_tool.manage_experiments(
        action,
        agent_slug,
        experiment_id=experiment_id,
        params=params,
        why=why,
        ask_id=ask_id,
        tolerance_pct=tolerance_pct,
    )


@mcp.tool()
@handle_errors("job status")
async def job_status(job_id: str) -> dict:
    """Poll one durable job submitted by a long improve action (§3.8).

    Returns the job record: {job_id, kind, status, result, error, ...}.
    status "working" = still running (poll again); "completed" = result is
    the stage's return value; "failed" = error carries the exception;
    "interrupted" = the backend restarted mid-run — re-submit the stage.
    Records survive backend restarts and expire after ~48h.
    """
    return await improve_tool.job_status(job_id)


# ---------------------------------------------------------------------------
# Trading-agent journal tools — the canonical interface live tick prompts call
# directly (see hagent/agents/prompts.py). Kept as dedicated top-level tools
# rather than manage_trading_agent actions so the agent's ergonomic, oft-used
# write path is a single named tool.
# ---------------------------------------------------------------------------
