# Notifications — delivering agent events to wherever you are

Hagent agents emit asynchronous events — session ticks, executor
opens/closes, run endings — that need to reach you even when no chat
session is watching. The design is one **harness-neutral outbox** with
independent consumers:

```
agent tick / executor event / run ending
        │  hagent.notifications.notify()
        ▼
store/notifications.jsonl        (the harness-agnostic spine)
        │
   ┌────┼──────────────────────┬──────────────────────┐
   ▼    ▼                      ▼                      ▼
HTTP API     Claude Code channel        Notify relay        MCP pull
history      (push into session)    (OpenClaw/Hermes/       (get_notifications,
                                     Slack/ntfy/any CLI)     works everywhere)
```

The outbox supports multiple independent consumers — adding one never
moves or hides events from another. Synchronous replies ride the MCP
result back to the caller; only asynchronous events need these paths.

## Pull (works everywhere, zero config)

Any connected harness can call `mcp__hagent__get_notifications`; the
HTTP API serves the same history at `GET /api/v1/notifications` (a web
dashboard view of it is on the roadmap).

## Push into a Claude Code session

`integrations/claude_channel/` is a small MCP server that tails the
outbox and emits each new entry as a one-way
[Claude Code channel](https://code.claude.com/docs/en/channels) event, so
agent pings land in the same session you drive Hagent from:

```bash
cd integrations/claude_channel && bun install
claude --dangerously-load-development-channels server:hagent-notifications
```

(The server is already registered in the repo's `.mcp.json` as
`hagent-notifications`; channels are a research preview, hence the flag.
Requires [Bun](https://bun.sh).) Entries arrive as:

```
<channel source="hagent-notifications" agent_id="memecoin_trender_ta" kind="session">
Memecoin Trender — Tick 3: opened FEBU position, TP +1% / SL -1% / TTL 10m
</channel>
```

It tails from end-of-file (history via `get_notifications`), is one-way
(the session already has the full toolset to act on what it reads), and
fail-soft (a bad poll logs and retries; outbox rotation is handled).

## Push to any other harness or service

`integrations/notify_relay/` tails the same outbox and forwards each
entry through *any CLI you configure* — the harness's own send
primitive, a Slack `curl`, `ntfy`, a shell script. Set
`HAGENT_NOTIFY_CMD` to a **JSON argv template** — placeholders substitute
as *whole argv elements*, never shell-interpolated, so notification text
cannot inject arguments (verified in tests). Available: `{text}`
`{agent_id}` `{kind}` `{ts}` `{json}` (the full entry).

```bash
# OpenClaw — send to the conversation you use with it
export HAGENT_NOTIFY_CMD='["openclaw","message","send","--channel","discord","--target","<YOUR_CHANNEL>","--text","{text}"]'
python -m integrations.notify_relay.relay

# Hermes — POST the full entry to your hermes-api-server ingress
export HAGENT_NOTIFY_CMD='["curl","-sS","-X","POST","http://localhost:8000/message","-H","Content-Type: application/json","--data-binary","{json}"]'
python -m integrations.notify_relay.relay
```

Same behavior contract as the channel: tails from end-of-file, fail-soft
(a delivery that errors is logged and skipped, the relay never dies),
poll interval `HAGENT_NOTIFY_POLL_S` (default 2s), runs alongside any
other consumers.

## Future work

- **Zero-config push.** Today push is configured per-install
  (`HAGENT_NOTIFY_CMD`, or the Claude Code dev flag); pull works
  everywhere. A zero-config push story is open.
- **Dynamic reply routing.** For a single-user install the target you
  configure *is* the conversation you drive the harness from. Making the
  target dynamic — a run started from harness X notifies back through X
  automatically — means threading a reply-route from the MCP caller onto
  the run; a deliberate follow-up.
