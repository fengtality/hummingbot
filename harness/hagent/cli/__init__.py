"""Hagent command-line interface (``hagent`` on PATH, or ``python -m hagent.cli``).

One module per command under ``commands/``; the output contract (Markdown +
``--json`` + stable exit codes) lives in ``output.py``.
"""

from hagent.cli.main import app, main

__all__ = ["app", "main"]
