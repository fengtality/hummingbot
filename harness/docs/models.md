# Models — running Hagent and its agents on any brain

Hagent agents run on whatever model fits the job: a subscription model
through an ACP bridge, or any OpenAI-compatible model behind an API key.
This doc explains how model selection works today and what remains open
(goal 2 in [`goals.md`](goals.md)).

## Two subjects, different model sources

Do not conflate these — they answer different "who runs on what":

| Subject | Model source |
| --- | --- |
| **Main Hagent assistant** (operator chat) — in a coding harness | The **harness default**. Hagent runs as a skill + MCP tools inside the harness's own model; it spawns no brain, so there is nothing to pick. |
| **Main Hagent assistant** — web dashboard (roadmap, not yet functional) | The **user picks** (no host harness supplies a model). The dashboard spawns the runner with the chosen `agent_key`, defaulting to `DEFAULT_AGENT`. |
| **Hagent trading agents** (autonomous ticks) | **Per-agent selectable** via `agent_key`, frozen into the run spec at launch. |

## Two execution paths, one `agent_key` grammar

`agent_key = <base>:<model>`. The resolver
(`build_agent_client`) branches on what `<base>` names:

| Path | Bases | Auth | Model mechanism |
| --- | --- | --- | --- |
| **ACP bridge** (subscription) | `claude-acp`, `codex` (later `gemini`, `copilot`) | operator's Claude / ChatGPT **subscription** (the bridge's own login) | ACP `session/set_model` within that provider's catalog |
| **Direct API-key runner** (OpenAI-compatible) | registry names: `openrouter`, `kimi`, `deepseek`, `groq`, `ollama`, … | **API key** (`key_env` from the registry) | model slug passed straight through (chat_completions) |

Rule of thumb: have a Claude/Codex subscription → ACP bridge, no key.
Want Kimi / DeepSeek / OpenRouter / a local model → set the provider's
API key in `.env`, address it as `<provider>:<model>`.

Verified end to end: a `memecoin_trender` tick ran on
`openrouter:openai/gpt-4o-mini` through `run_agent` with real OpenRouter
billing.

### Why the API-key path is a direct runner, not another bridge

Tested in anger: both mapped ACP bridges bind to the operator's
subscription auth and ignore per-invocation provider/model injection.
`codex-acp` also speaks only the Responses wire API, while Kimi/DeepSeek
are chat_completions-only, and no generic OpenAI-compatible ACP bridge
exists. So the API-key path is a **direct runner inside Hagent**
(`hagent/providers/runner.py`) that matches the `ACPClient` surface and
drops into the one seam in `hagent/agents/run.py` — it owns the MCP
client (spawned with the same run-capability args the ACP path passes),
the chat_completions tool loop, and the **permission bridge** (the
money-path guarantees ride here; `run_agent`'s folding, capability
minting, and risk wiring are unchanged).

## The provider registry

`hagent/providers/registry.py` loads a small config of OpenAI-compatible
providers (schema borrowed from Hermes' `custom_providers`):

```yaml
providers:
  openrouter: { base_url: https://openrouter.ai/api/v1, key_env: OPENROUTER_API_KEY, api_mode: chat_completions }
  kimi:       { base_url: https://api.moonshot.ai/v1,   key_env: KIMI_API_KEY,       api_mode: chat_completions }
  deepseek:   { base_url: https://api.deepseek.com,     key_env: DEEPSEEK_API_KEY,    api_mode: chat_completions }
  groq:       { base_url: https://api.groq.com/openai/v1, key_env: GROQ_API_KEY,      api_mode: chat_completions }
  ollama:     { base_url: http://localhost:11434/v1,    key_env: "",                  api_mode: chat_completions }
```

- `key_env` names the env var holding the key — keys live in `.env`/env,
  never in this file, argv, or chat. Empty `key_env` = local / keyless
  (Ollama, LM Studio).
- A missing key raises a clear error at resolve time; no silent fallback.
  (This also closed a latent trap: `ollama:` / `lmstudio:` keys used to
  fall through silently to Claude.)

## Picking a model

`hagent models recommend` ranks OpenRouter's live catalog (~338 models)
by price, context, tool-calling, and modality; `hagent models list` /
`show` browse it. The `agent-builder` skill's "Pick the model" step wires
the advisor into the agent-create flow — a cheap capable model often
beats a premium one for a mechanical tick loop.

## Cost accounting

Runs deliberately track **tokens only, no USD cost**: most agents run on
a subscription bridge where a per-tick dollar figure is meaningless, and
a mix of subscription and API-key ticks would make any run-total
misleading. Token counts are the honest, uniform unit across providers.

## Future work

- **`responses` wire mode** — some codex-family endpoints speak only the
  Responses API; only chat_completions is implemented today.
- **Web dashboard provider/model picker** — today a user sets `agent_key`
  via `update_agent` or AGENT.md; the registry should surface in the UI,
  and the `ollama:` / `lmstudio:` menu affordances need their catalogs
  wired.
- **Per-tick USD cost for direct providers** — meaningful only where an
  API key is billed per token; must never be mixed into subscription runs.
