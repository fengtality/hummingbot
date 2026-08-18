"""A failed ACP start must raise something the caller can CATCH (issue #1).

The dashboard hung forever on "Starting session..." because every failure mode
of ``ACPClient.start()`` was invisible to its caller:

- a missing bridge binary died in the shell (exit 127), stdout hit EOF, and the
  pending handshake future was ``cancel()``-ed — surfacing as ``CancelledError``,
  a ``BaseException`` that sails straight through ``except Exception``;
- a bridge that started but never answered ``initialize`` waited forever, since
  the request had no timeout at all.

Either way ``_handle_start_session`` never sent an event and the spinner spun.
"""

import asyncio

import pytest
from hagent.acp.client import ACPClient
from hagent.acp.jsonrpc import JSONRPCPeer, PeerDisconnected, RequestTimeout


@pytest.mark.asyncio
async def test_missing_binary_raises_before_spawning():
    client = ACPClient(command="hagent-bridge-that-does-not-exist", working_dir="/tmp")
    with pytest.raises(RuntimeError, match="not found on PATH"):
        await client.start()
    assert not client.alive


@pytest.mark.asyncio
async def test_dead_subprocess_raises_catchable_error_with_stderr():
    """The reason the process died must reach the caller, not just the DEBUG log."""
    client = ACPClient(
        command="sh -c 'echo bridge-blew-up >&2; exit 127'", working_dir="/tmp"
    )
    try:
        with pytest.raises(PeerDisconnected) as exc:
            await client.start()
    finally:
        await client.stop()
    assert "127" in str(exc.value)
    assert "bridge-blew-up" in str(exc.value)


@pytest.mark.asyncio
async def test_silent_bridge_times_out_instead_of_hanging(monkeypatch):
    """A bridge that never answers `initialize` must fail, not wait forever."""
    monkeypatch.setattr("hagent.acp.client.HANDSHAKE_TIMEOUT", 0.5)
    client = ACPClient(command="sh -c 'sleep 30'", working_dir="/tmp")
    try:
        with pytest.raises(RequestTimeout, match="initialize"):
            await asyncio.wait_for(client.start(), timeout=10)
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_fail_all_is_catchable_where_cancel_all_was_not():
    """The core of the bug: `except Exception` must see a peer death."""
    peer = JSONRPCPeer()
    future: asyncio.Future = asyncio.get_event_loop().create_future()
    peer._pending[1] = future

    peer.fail_all(PeerDisconnected("agent exited"))

    caught = None
    try:
        await future
    except Exception as e:  # noqa: BLE001 — the point is that this catches it
        caught = e
    assert isinstance(caught, PeerDisconnected)
