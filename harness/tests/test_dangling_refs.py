"""Shipped skills and prompts must not reference things that don't exist.

The failure class (seen live, twice): a routing example naming a nonexistent
specialist agent, an error-recovery instruction naming a nonexistent tool
action, a companion-file pointer at a moved routine. Models follow shipped
instructions verbatim, so a dangling reference is a guaranteed bad tool call.
These checks fail loud when an instruction surface drifts from the product.
"""

import asyncio
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILL_FILES = sorted((REPO / "skills").rglob("*.md"))

EXECUTOR_TYPES = {
    "order_spot", "order_perp", "order_pred",
    "position_spot", "position_perp", "position_pred",
}

# Retired from the product — must never resurface in an instruction surface.
# (hummingbot-executor vocabulary — order_executor, position_executor,
# grid_executor, … — is the CURRENT surface and is fine.)
RETIRED_NAMES = (
    "executor_manager",
    "market_making_expert",
    "manage_controllers",
)


def _registered_tools() -> set[str]:
    import mcp_servers.hagent.server as srv

    return {t.name for t in asyncio.run(srv.mcp.list_tools())}


def _instruction_files() -> list[Path]:
    """Every file whose text a model is told to follow."""
    files = list(SKILL_FILES)
    files += sorted((REPO / "agents").glob("*/AGENT.md"))
    files.append(REPO / "hagent" / "agents" / "prompts.py")
    files += sorted((REPO / "mcp_servers").rglob("*.py"))
    return files


def test_no_retired_names_in_instruction_surfaces():
    offenders = []
    for path in _instruction_files():
        text = path.read_text()
        for name in RETIRED_NAMES:
            if name in text:
                offenders.append(f"{path.relative_to(REPO)}: {name}")
    assert not offenders, f"retired names referenced: {offenders}"


def test_skill_mcp_tool_names_exist():
    tools = _registered_tools()
    offenders = []
    for path in SKILL_FILES + [REPO / "hagent" / "agents" / "prompts.py"]:
        for m in re.finditer(r"mcp__hagent__(\w+)", path.read_text()):
            if m.group(1) not in tools:
                offenders.append(f"{path.relative_to(REPO)}: {m.group(0)}")
    assert not offenders, f"unknown MCP tools referenced: {offenders}"


def test_skill_agent_paths_exist():
    offenders = []
    for path in SKILL_FILES:
        for m in re.finditer(r"agents/([a-z0-9_]+)/", path.read_text()):
            slug = m.group(1)
            if not (REPO / "agents" / slug).is_dir():
                offenders.append(f"{path.relative_to(REPO)}: agents/{slug}/")
    assert not offenders, f"nonexistent agent dirs referenced: {offenders}"


def test_skill_consult_slugs_exist():
    offenders = []
    for path in SKILL_FILES:
        for m in re.finditer(r'consult\(agent="([a-z0-9_]+)"', path.read_text()):
            slug = m.group(1)
            if not (REPO / "agents" / slug / "AGENT.md").is_file():
                offenders.append(f"{path.relative_to(REPO)}: consult({slug})")
    assert not offenders, f"consult examples name missing agents: {offenders}"


def test_skill_companion_files_exist():
    offenders = []
    pattern = re.compile(
        r'manage_skill\(action="read_file",\s*name="([\w-]+)",\s*file="([\w.-]+)"'
    )
    for path in SKILL_FILES:
        for m in pattern.finditer(path.read_text()):
            name, fname = m.groups()
            if not (REPO / "skills" / name / fname).is_file():
                offenders.append(f"{path.relative_to(REPO)}: {name}/{fname}")
    assert not offenders, f"companion files missing: {offenders}"


def test_skill_executor_types_are_real():
    offenders = []
    for path in SKILL_FILES + [REPO / "hagent" / "agents" / "prompts.py"]:
        for m in re.finditer(r'intent_type="([a-z_]+)"', path.read_text()):
            if m.group(1) not in EXECUTOR_TYPES:
                offenders.append(f"{path.relative_to(REPO)}: {m.group(1)}")
    assert not offenders, f"unknown executor types referenced: {offenders}"
