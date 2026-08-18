"""Direct OpenAI-compatible agent runner — the API-key execution path.

Runs an agent tick against any provider's ``/chat/completions`` endpoint while
presenting the SAME surface as :class:`hagent.acp.client.ACPClient`
(``start``/``prompt``/``prompt_stream``/``stop``/``active_model_id``/
``last_usage``), so it drops into the one seam in ``hagent/agents/run.py`` with
no change to event folding, capability minting, or MCP wiring.

It owns the three things the ACP bridge used to provide:

1. **MCP client** — spawns the hagent MCP server(s) (the same command/args the
   ACP path passes, carrying the run capability) and lists their tools.
2. **Tool loop** — streams the completion, dispatches ``tool_calls`` back into
   the MCP server, appends results, and loops until the model stops.
3. **Permission bridge** — calls ``permission_callback`` before every tool,
   mirroring ACP's ``session/request_permission`` (the money-path guarantee).

Emits the same ACP event objects (``TextChunk``/``ThoughtChunk``/
``ToolCallEvent``/``ToolCallUpdate``/``PromptDone``) the pipeline already folds.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import AsyncExitStack
from typing import Any, AsyncIterator

import httpx
from hagent.acp.client import PromptDone, TextChunk, ThoughtChunk, ToolCallEvent, ToolCallUpdate
from hagent.providers.registry import Provider
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

log = logging.getLogger(__name__)

# Hard ceiling on model→tool round-trips per prompt. The ACP path runs on a
# subscription, but this path bills per token on the operator's API key — a
# model stuck re-guessing tool shapes is otherwise bounded only by the
# wall-clock timeout. Override via HAGENT_MAX_TOOL_ROUNDS.
DEFAULT_MAX_TOOL_ROUNDS = 25


def _max_tool_rounds() -> int:
    return int(os.environ.get("HAGENT_MAX_TOOL_ROUNDS", DEFAULT_MAX_TOOL_ROUNDS))


class DirectRunner:
    def __init__(
        self,
        provider: Provider,
        model: str,
        *,
        working_dir: str | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        permission_callback=None,
        system_prompt: str | None = None,
        timeout: float = 300.0,
    ):
        if provider.api_mode != "chat_completions":
            raise NotImplementedError(
                f"provider {provider.name!r} uses api_mode={provider.api_mode!r}; "
                "the direct runner implements chat_completions only (v1)."
            )
        self.provider = provider
        self.model = model
        self.active_model_id = model  # the id actually in effect (== requested here)
        self.working_dir = working_dir or os.getcwd()
        self.mcp_servers = mcp_servers or []
        self.permission_callback = permission_callback
        self.system_prompt = system_prompt
        self.timeout = timeout
        self.last_usage: dict[str, Any] | None = None

        self._stack = AsyncExitStack()
        self._sessions: dict[str, ClientSession] = {}  # server name -> session
        self._openai_tools: list[dict[str, Any]] = []
        self._tool_server: dict[str, str] = {}  # prefixed tool name -> server name
        self._messages: list[dict[str, Any]] = []
        self._http: httpx.AsyncClient | None = None
        self._aborted = False

    # --- Lifecycle ---

    async def start(self) -> None:
        """Spawn the MCP server(s), handshake, and load their tools."""
        key = self.provider.api_key()  # raises if a required key is missing
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._http = httpx.AsyncClient(timeout=self.timeout, headers=headers)

        for spec in self.mcp_servers:
            await self._connect_mcp(spec)

        if self.system_prompt:
            self._messages.append({"role": "system", "content": self.system_prompt})
        log.info(
            "DirectRunner started: provider=%s model=%s tools=%d",
            self.provider.name,
            self.model,
            len(self._openai_tools),
        )

    async def _connect_mcp(self, spec: dict[str, Any]) -> None:
        name = spec["name"]
        raw_env = spec.get("env") or []
        env_overrides = (
            {e["name"]: e["value"] for e in raw_env}
            if isinstance(raw_env, list)
            else dict(raw_env)
        )
        params = StdioServerParameters(
            command=spec["command"],
            args=spec.get("args", []),
            # Inherit the full parent env (venue keys etc.) plus any overrides —
            # the ACP bridge inherited os.environ; match that.
            env={**os.environ, **env_overrides},
            cwd=self.working_dir,
        )
        read, write = await self._stack.enter_async_context(stdio_client(params))
        session = await self._stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        self._sessions[name] = session

        listed = await session.list_tools()
        for tool in listed.tools:
            prefixed = f"mcp__{name}__{tool.name}"
            self._tool_server[prefixed] = name
            self._openai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": prefixed,
                        "description": tool.description or "",
                        "parameters": tool.inputSchema
                        or {"type": "object", "properties": {}},
                    },
                }
            )

    async def stop(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        await self._stack.aclose()
        self._sessions.clear()

    def abort_prompt(self) -> None:
        self._aborted = True

    @property
    def alive(self) -> bool:
        """True between ``start()`` and ``stop()`` (ACPClient parity)."""
        return self._http is not None

    # --- Prompting ---

    async def prompt(self, text: str) -> str:
        """Non-streaming convenience: run the turn, return the concatenated text."""
        parts: list[str] = []
        async for event in self.prompt_stream(text):
            if isinstance(event, TextChunk):
                parts.append(event.text)
        return "".join(parts)

    async def prompt_stream(self, text: str) -> AsyncIterator[Any]:
        """Run one user turn to completion, yielding ACP events.

        Loops: stream a completion; if the model asked for tools, permission-gate
        and dispatch each, append results, and continue; else finish.
        """
        self._aborted = False
        self._messages.append({"role": "user", "content": text})

        rounds = 0
        max_rounds = _max_tool_rounds()
        while True:
            if self._aborted:
                yield PromptDone(stop_reason="cancelled", usage=self.last_usage)
                return

            assistant, finish_reason = None, None
            async for item in self._stream_completion():
                kind = item[0]
                if kind == "text":
                    yield TextChunk(text=item[1])
                elif kind == "thought":
                    yield ThoughtChunk(text=item[1])
                elif kind == "done":
                    assistant, finish_reason = item[1], item[2]

            if assistant is None:  # stream produced nothing usable
                yield PromptDone(stop_reason="error", usage=self.last_usage)
                return

            self._messages.append(assistant)
            tool_calls = assistant.get("tool_calls") or []
            if not tool_calls:
                yield PromptDone(
                    stop_reason=finish_reason or "end_turn", usage=self.last_usage
                )
                return

            for tc in tool_calls:
                async for event in self._dispatch_tool(tc):
                    yield event

            rounds += 1
            if rounds >= max_rounds:
                note = (
                    f"(stopped: reached the {max_rounds} tool-round budget "
                    "for one prompt — returning best effort)"
                )
                log.warning(
                    "DirectRunner %s: tool-round budget (%d) exhausted",
                    self.model,
                    max_rounds,
                )
                yield TextChunk(text=note)
                yield PromptDone(
                    stop_reason="max_tool_rounds", usage=self.last_usage
                )
                return

    async def _dispatch_tool(self, tc: dict[str, Any]) -> AsyncIterator[Any]:
        """Permission-gate and execute one tool call, yielding create/update
        events and appending the tool-result message the model reads next."""
        call_id = tc.get("id") or ""
        fn = tc.get("function") or {}
        name = _clean_tool_name(fn.get("name") or "")
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}

        yield ToolCallEvent(
            tool_call_id=call_id, title=name, status="in_progress", input=args
        )

        # ToolSearch is an ACP-only affordance (the frozen tick prompt tells the
        # model to search for tools before use). Here every MCP tool is
        # eager-loaded, so absorb the call with a no-op instead of failing it.
        if _is_tool_search(name):
            hint = "All tools are already loaded — call them directly by name."
            yield ToolCallUpdate(tool_call_id=call_id, status="completed", output=hint)
            self._messages.append(
                {"role": "tool", "tool_call_id": call_id, "content": hint}
            )
            return

        server = self._tool_server.get(name)
        if server is None:
            # Unknown/uncallable name (e.g. a leaked control token that survived
            # cleaning). Tell the model what IS available rather than KeyError.
            avail = ", ".join(sorted(self._tool_server))
            msg = f"Unknown tool {name!r}. Available tools: {avail}"
            yield ToolCallUpdate(tool_call_id=call_id, status="failed", output=msg)
            self._messages.append(
                {"role": "tool", "tool_call_id": call_id, "content": msg}
            )
            return

        if not await self._permitted(name, args):
            msg = "Permission denied: this tool call was not approved."
            yield ToolCallUpdate(tool_call_id=call_id, status="failed", output=msg)
            self._messages.append(
                {"role": "tool", "tool_call_id": call_id, "content": msg}
            )
            return

        bare = name.split("__", 2)[-1]
        try:
            result = await self._sessions[server].call_tool(bare, args)
            output = _result_text(result)
            status = "failed" if getattr(result, "isError", False) else "completed"
        except Exception as e:  # noqa: BLE001 — surface any tool failure to the model
            output = f"Tool error: {e}"
            status = "failed"
            log.exception("DirectRunner tool %s failed", name)

        yield ToolCallUpdate(tool_call_id=call_id, status=status, output=output)
        self._messages.append(
            {"role": "tool", "tool_call_id": call_id, "content": output or ""}
        )

    async def _permitted(self, name: str, args: dict[str, Any]) -> bool:
        """Run the permission policy before a tool executes (ACP parity)."""
        if self.permission_callback is None:
            return True
        # Shape the toolCall so gating.py reads it identically to the ACP payload:
        # name via tool/title/name, arguments via input/rawInput.
        tool_call = {
            "title": name,
            "name": name,
            "tool": name,
            "input": args,
            "rawInput": args,
        }
        options = [
            {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
            {"optionId": "reject", "kind": "reject_once", "name": "Reject"},
        ]
        decision = await self.permission_callback(tool_call, options)
        outcome = (decision or {}).get("outcome", {})
        if outcome.get("outcome") != "selected":
            return False
        return outcome.get("optionId") == "allow"

    async def _stream_completion(self) -> AsyncIterator[tuple]:
        """Stream one ``/chat/completions`` call. Yields ("text"|"thought", str)
        chunks live, then a final ("done", assistant_message, finish_reason)."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self._openai_tools:
            body["tools"] = self._openai_tools
            body["tool_choice"] = "auto"

        content_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}  # index -> accumulating call
        finish_reason: str | None = None

        async with self._http.stream(
            "POST", f"{self.provider.base_url}/chat/completions", json=body
        ) as resp:
            if resp.status_code >= 400:
                detail = (await resp.aread()).decode("utf-8", "replace")[:400]
                raise RuntimeError(
                    f"{self.provider.name} /chat/completions HTTP "
                    f"{resp.status_code}: {detail}"
                )
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[len("data:") :].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    self._record_usage(chunk["usage"])
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if reasoning:
                        yield ("thought", reasoning)
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                        yield ("text", delta["content"])
                    for tcd in delta.get("tool_calls") or []:
                        _accumulate_tool_call(tool_calls, tcd)

        assistant: dict[str, Any] = {"role": "assistant"}
        assistant["content"] = "".join(content_parts) or None
        if tool_calls:
            assistant["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
        yield ("done", assistant, finish_reason)

    def _record_usage(self, usage: dict[str, Any]) -> None:
        """Map provider usage into the ACP usage keys run_agent folds."""
        self.last_usage = {
            "inputTokens": usage.get("prompt_tokens", 0),
            "outputTokens": usage.get("completion_tokens", 0),
            "totalTokens": usage.get("total_tokens", 0),
            "cachedReadTokens": (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens", 0
            ),
            "cachedWriteTokens": 0,
        }


def _clean_tool_name(name: str) -> str:
    """Sanitize a tool-call function name.

    gpt-oss (Harmony) models can leak channel-control tokens into the function
    name, e.g. ``mcp__hagent__place_order<|channel|>commentary`` — which
    then matches no tool and fails the call. Cut at the first control-token
    boundary and trim so the real name survives.
    """
    return name.split("<|", 1)[0].strip()


def _is_tool_search(name: str) -> bool:
    """The ACP ``ToolSearch`` affordance (any casing/prefix), which the direct
    runner has no equivalent for — every tool is already eager-loaded."""
    return name.rsplit("__", 1)[-1].lower() == "toolsearch"


def _accumulate_tool_call(acc: dict[int, dict[str, Any]], delta: dict[str, Any]) -> None:
    """Fold a streamed ``tool_calls`` delta into ``acc`` keyed by index.

    OpenAI streams a tool call across chunks: the first carries id+name, later
    ones append argument fragments. We stitch them back into a whole call."""
    idx = delta.get("index", 0)
    call = acc.setdefault(
        idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
    )
    if delta.get("id"):
        call["id"] = delta["id"]
    fn = delta.get("function") or {}
    if fn.get("name"):
        call["function"]["name"] = fn["name"]
    if fn.get("arguments"):
        call["function"]["arguments"] += fn["arguments"]


def _result_text(result: Any) -> str:
    """Flatten an MCP ``CallToolResult`` into text the model can read."""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(text)
        else:
            parts.append(str(block))
    return "\n".join(parts)
