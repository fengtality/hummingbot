"""Local control channel — a unix-domain-socket JSON-RPC surface the persistent
Hagent process serves so a harness-spawned MCP subprocess can drive the
trading lanes and agent sessions without the web REST app.

Local only, no port, no auth surface — the socket file's filesystem
permissions are the boundary.
"""

from __future__ import annotations

import os
from pathlib import Path

_DEFAULT_SOCKET = str(Path(__file__).resolve().parents[2] / "store" / "hagent-control.sock")

# Env override lets tests and custom deployments relocate the socket.
CONTROL_SOCKET_PATH = os.environ.get("HAGENT_CONTROL_SOCKET", _DEFAULT_SOCKET)

# StreamReader byte limit for the control channel. asyncio defaults to 64 KiB
# per line; a single large response (e.g. a full trade-ledger read, or a run
# payload with a big board) exceeds that and raises
# LimitOverrunError ("Separator is not found, chunk exceed the limit"),
# failing the tool call. The protocol is newline-delimited JSON, so both ends
# read whole messages with readline() — lift the ceiling well above any real
# payload (mirrors the ACP subprocess's 10 MB stdio limit).
CONTROL_STREAM_LIMIT = 16 * 1024 * 1024
