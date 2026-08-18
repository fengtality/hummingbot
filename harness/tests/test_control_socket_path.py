"""The AF_UNIX path-length failure names the path and the escape hatch.

A checkout deep enough in the filesystem pushes ``store/hagent-control.sock``
past the AF_UNIX limit (~104 chars on macOS), and the bare OSError from the
event loop says only "path too long" — naming neither which path nor that
``HAGENT_CONTROL_SOCKET`` exists. Found by installing into a deep temp dir.
"""

import asyncio

import pytest
from hagent.control.server import ControlServer


def test_too_long_socket_path_names_the_override(tmp_path):
    long_path = str(tmp_path / ("x" * 200) / "hagent-control.sock")
    server = ControlServer(handlers={}, socket_path=long_path)

    async def run():
        await server.start()

    with pytest.raises(OSError) as exc:
        asyncio.run(run())
    message = str(exc.value)
    assert "HAGENT_CONTROL_SOCKET" in message
    assert long_path in message


def test_short_socket_path_still_starts(tmp_path):
    import uuid

    # Short path: macOS caps AF_UNIX at ~104 chars; tmp_path is too deep.
    sock = f"/tmp/hagent-splen-{uuid.uuid4().hex[:8]}.sock"
    server = ControlServer(handlers={}, socket_path=sock)

    async def run():
        await server.start()
        await server.stop()

    asyncio.run(run())
