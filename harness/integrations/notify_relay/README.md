# Notification relay

Tails `store/notifications.jsonl` and forwards each entry through any
CLI you configure (`HAGENT_NOTIFY_CMD`, a JSON argv template — never
shell-interpolated).

```bash
export HAGENT_NOTIFY_CMD='["openclaw","message","send","--channel","discord","--target","<YOUR_CHANNEL>","--text","{text}"]'
python -m integrations.notify_relay.relay
```

Full documentation (templates for OpenClaw/Hermes/anything, behavior
contract): [`docs/notifications.md`](../../docs/notifications.md).
