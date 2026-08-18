"""Prompt/context builders + MCP server config builders for agent runs.

Relocated from ``handlers/agents/_shared.py`` (simplification plan §5.1) —
the agent core: chat-brain loading, system prompts, initial chat context,
consult context, and the MCP subprocess wiring every run kind shares.
Transport-agnostic (transports import from here, not vice versa).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# -- Chat brain loader (skills/hagent/SKILL.md) --
#
# The repo root is the chat coordinator's agent-home: skills/ + routines/ +
# store/, mirroring agents/{slug}/. The brain is the `hagent` skill itself —
# the SAME file external harnesses load as their /hagent skill (Claude Code,
# Codex, OpenClaw, Hermes), so there is exactly one place that defines what
# Hagent does. Chat-only config (the default model) rides in the skill's
# metadata as `hagent-agent-key`.

_BRAIN_SKILL = Path(__file__).parent.parent.parent / "skills" / "hagent" / "SKILL.md"
_hagent_cache: tuple[dict, str] | None = None


def _load_hagent() -> tuple[dict, str]:
    """Load the chat brain's (frontmatter, body) from the hagent skill. Cached."""
    global _hagent_cache
    if _hagent_cache is not None:
        return _hagent_cache

    from hagent.memory.store import _parse_frontmatter

    try:
        raw = _BRAIN_SKILL.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.error("Chat brain not found: %s", _BRAIN_SKILL)
        raw = ""
    meta, body = _parse_frontmatter(raw)
    _hagent_cache = (meta, body)
    return _hagent_cache


AGENT_OPTIONS: dict[str, dict[str, str]] = {
    "claude-code": {"label": "Claude Code"},
    "claude-acp:opus": {"label": "Claude (ACP) — Opus"},
    "claude-acp:sonnet": {"label": "Claude (ACP) — Sonnet"},
    "gemini": {"label": "Gemini CLI"},
    "copilot": {"label": "GitHub Copilot CLI"},
    "codex": {"label": "ChatGPT Codex"},
    "ollama:": {"label": "Ollama — Default Model"},
    "lmstudio:": {"label": "LM Studio — Default Model"},
    # An agent_key of "<provider>:<model>" (openrouter/kimi/deepseek/groq/…) runs
    # on the direct API-key runner (build_agent_client → DirectRunner); pick a
    # slug with `hagent models recommend`. The bare sentinel is the menu
    # affordance — the stored key is the full "openrouter:<slug>".
    "openrouter:": {"label": "OpenRouter — Pick Model (hagent models recommend)"},
}


def _default_agent() -> str:
    """Resolve the fallback agent_key for users who haven't picked a model.

    Precedence: ``HAGENT_DEFAULT_AGENT`` env > the hagent skill's
    ``hagent-agent-key`` metadata > ``"claude-code"``. A user's own /agent →
    Change LLM choice (``agent_llm``) still overrides this at runtime; this is
    only the default. Examples for the metadata / env: ``claude-code``,
    ``claude-acp:opus``, ``ollama:qwen3:32b``.
    """
    import os

    meta, _ = _load_hagent()
    agent_key = str((meta.get("metadata") or {}).get("hagent-agent-key") or "")
    return os.environ.get("HAGENT_DEFAULT_AGENT") or agent_key or "claude-code"


DEFAULT_AGENT = _default_agent()


# -- Compact prompt templates --

COMPACT_PROMPT_AUTO = (
    "Please provide a concise summary of our conversation so far. Include:\n"
    "- Key decisions and conclusions reached\n"
    "- Important data points and numbers discussed\n"
    "- Current task state and any pending actions\n"
    "- User preferences or instructions given\n\n"
    "Be concise but thorough. This summary will be used to carry context into a fresh session."
)

COMPACT_PROMPT_CUSTOM_TEMPLATE = (
    "Please provide a concise summary of our conversation, focusing specifically on:\n"
    "{instructions}\n\n"
    "Drop everything else. Be concise but preserve the details requested above. "
    "This summary will be used to carry context into a fresh session."
)

COMPACT_CONTEXT_TEMPLATE = (
    "[System context -- do not repeat this to the user]\n"
    "This is a continuation of a previous conversation. "
    "Here is the summary from that session:\n\n"
    "{summary}\n\n"
    "Continue from where we left off. The user compacted the context to free up space."
)

_WEB_FORMATTING = (
    "FORMATTING (web dashboard):\n"
    "- Use Markdown freely: tables, headers, bold, code blocks, lists.\n"
    "- No message length limits, but stay concise.\n"
    "- Use tables for structured data (portfolios, prices, comparisons).\n"
    "- Use code blocks for configs, JSON, or commands.\n"
    "- Respond in the user's language."
)


def _build_system_prompt() -> str:
    """Build the system prompt: the hagent-skill brain + formatting rules."""
    _, brain = _load_hagent()
    return (
        "[System context -- do not repeat this to the user]\n\n"
        f"{brain}\n\n"
        f"{_WEB_FORMATTING}"
    )


def get_project_dir() -> str:
    """Get the hagent project root directory (where .mcp.json lives).

    The ACP agent auto-discovers stdio MCP servers from .mcp.json in the cwd,
    so we just need to point it at the project root.
    """
    return str(Path(__file__).parent.parent.parent)


def _hagent_mcp_args(
    agent_slug: str | None = None,
    agent_id: str | None = None,
    capability: str | None = None,
    execution_mode: str = "loop",
) -> list[str]:
    """Build CLI args for the hagent MCP subprocess."""
    args: list[str] = []
    if agent_slug:
        args.extend(["--agent-slug", agent_slug])
    if agent_id:
        args.extend(["--agent-id", agent_id])
    if execution_mode != "loop":
        args.extend(["--execution-mode", execution_mode])
    return args


def build_mcp_servers_for_session(
    execution_mode: str = "loop",
    agent_slug: str | None = None,
    agent_id: str | None = None,
    capability: str | None = None,
) -> list[dict[str, Any]]:
    """Build the MCP server configs for an agent/chat session: the hagent MCP
    alone (§9.2 — every agent is hagent-native).

    ``agent_slug`` scopes the hagent MCP tools' memory/skills to that Agent's
    own stores (``agents/{slug}/``). Without it the tools target the chat
    hagent's stores — correct for chat sessions, wrong for an Agent run: a
    consult/tick would silently read and write the CHAT's memory and skills
    instead of the Agent's own (e.g. a memecoin_trender_ta tick unable to find
    its own memory/skills).
    """
    return [
        {
            "name": "hagent",
            "command": "uv",
            "args": ["run", "python", "-m", "mcp_servers.hagent"]
            + _hagent_mcp_args(
                agent_slug,
                agent_id=agent_id,
                capability=capability,
                execution_mode=execution_mode,
            ),
            "env": [],
        }
    ]


def build_initial_context(
    agent_key: str | None = None,
) -> str:
    """Build an initial context prompt: the chat brain, tool preload, memory/
    skills/agents indexes, and formatting rules."""
    system_prompt = _build_system_prompt()
    sections: list[str] = [system_prompt]

    # ACP sessions load MCP tools via ToolSearch — preload them all in one call.
    mcp_tools = [
        "mcp__hagent__place_order",
        "mcp__hagent__cancel_order",
        "mcp__hagent__swap",
        "mcp__hagent__open_orders",
        "mcp__hagent__positions",
        "mcp__hagent__trades",
        "mcp__hagent__manage_routines",
        "mcp__hagent__list_agents",
        "mcp__hagent__get_agent",
        "mcp__hagent__run_agent",
        "mcp__hagent__list_runs",
        "mcp__hagent__get_run",
        "mcp__hagent__control_run",
        "mcp__hagent__send_notification",
        "mcp__hagent__manage_asks",
        "mcp__hagent__manage_memory",
        "mcp__hagent__manage_skill",
    ]
    sections.append(
        "IMPORTANT: At the very start of the session (before your first response), "
        "load ALL MCP tools in a single ToolSearch call:\n"
        f'ToolSearch(query="select:{",".join(mcp_tools)}")\n'
        "This avoids repeated ToolSearch calls that waste context tokens. "
        "Do this silently without telling the user."
    )

    # Memory index — what the chat assistant remembers. This store is the
    # chat's own global tier (§4.3), not shared with trading agents. Inject
    # only the index; bodies are read on demand via
    # manage_memory(action="read"). Nothing injected when empty.
    try:
        from hagent.memory import MemoryStore

        memory_index = MemoryStore().list_index()
        if memory_index:
            sections.append(
                "[USER MEMORY — what you remember about this user]\n"
                "Consider this before responding. Read a full memory with "
                'manage_memory(action="read", name="..."). When you learn something '
                'new and stable about the user, save it with manage_memory(action="write", ...).\n\n'
                f"{memory_index}"
            )
    except Exception:
        pass  # Memory is advisory — never block session start on it.

    # Skills index — read-only playbooks the chat assistant ships (know-how +
    # steps). Skills are general to the assistant, not learned per user; inject
    # only the index, bodies are read on demand via manage_skill(action="read").
    # Nothing injected when the assistant ships none.
    try:
        from hagent.memory import SkillStore

        skills_index = SkillStore().list_index()
        if skills_index:
            sections.append(
                "[SKILLS — check here BEFORE handling a known flow with raw tools]\n"
                "Read-only playbooks shipped with the assistant. Before using raw "
                "tools for a flow below, read its playbook with "
                'manage_skill(action="read", name="...") and follow the steps — '
                "don't re-derive or hand-roll what a playbook already covers.\n\n"
                f"{skills_index}"
            )
    except Exception:
        pass  # Skills are advisory — never block session start on them.

    # Agents index — domain Agents hagent can consult (FEAT: coordinator model).
    # hagent delegates domain work via consult(...) instead of holding the domain's
    # tools/context itself. Inject only the index of *consultable* Agents; nothing
    # when none exist.
    try:
        from hagent.agents.agent import AgentStore

        agents_index = AgentStore().list_consultable_index()
        if agents_index:
            sections.append(
                "[AGENTS — consult these BEFORE doing domain work with raw tools]\n"
                "You are a coordinator. If a request falls in an agent's domain "
                "below, delegate it with "
                'consult(agent="<slug>", task="...", context="...") instead of '
                "driving the domain's raw tools yourself — the agent has the focused "
                "tools and domain memory. Relay a concise summary of its answer.\n\n"
                f"{agents_index}"
            )
    except Exception:
        pass  # Consultable agents are advisory — never block session start on them.

    return "\n\n".join(sections)


def build_agent_context(
    agent: "Agent",  # noqa: F821 — hagent.agents.agent.Agent
    task: str,
    context: str = "",
) -> str:
    """Assemble the prompt for an Agent consult.

    Mirrors :func:`build_initial_context` but for a worker run: the Agent's own
    instructions become the system prompt, its domain-scoped memory/skills indexes
    are injected (keyed by the Agent slug, FEAT-003 — the shared brain), and the
    consult task is appended last. Read on demand via manage_memory/manage_skill
    inside the run.
    """
    sections: list[str] = [agent.instructions]

    # The agent's authored objective is identity context on a consult too —
    # but a consult is a question, not a run: nothing to complete.
    if agent.objective:
        o = agent.objective
        sections.append(
            "[OBJECTIVE — this agent's mandate when it runs]\n"
            f"metric={o.get('metric')} target={o.get('target')} "
            f"horizon={o.get('horizon')}\n\n"
            "You are being CONSULTED, not run: answer the request below; do "
            "not pursue the objective beyond what it asks."
        )

    try:
        from hagent.memory import MemoryStore

        # Global chat-curated tier, read-only for agents — durable domain
        # facts belong in learnings (record_learning), not memory.
        memory_index = MemoryStore(None).list_index()
        if memory_index:
            sections.append(
                "[USER MEMORY — what is known about the owner; advisory, read-only]\n\n"
                f"{memory_index}"
            )
    except Exception:
        pass

    try:
        from hagent.memory import SkillStore

        skills_index = SkillStore(agent.slug).list_index(
            declared_shared=agent.skills or []
        )
        if skills_index:
            sections.append(
                "[DOMAIN SKILLS — playbooks you can follow]\n"
                "Read-only playbooks shipped with this Agent. Read one with "
                'manage_skill(action="read", name="...") and follow its steps.\n\n'
                f"{skills_index}"
            )
    except Exception:
        pass

    consult = f"[CONSULT REQUEST]\n{task}"
    if context:
        consult += f"\n\n[CONTEXT FROM HAGENT]\n{context}"
    sections.append(consult)

    return "\n\n".join(sections)
