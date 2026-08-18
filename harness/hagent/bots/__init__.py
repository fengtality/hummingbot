"""The bot lane (§ phase 3): hagent supervises hummingbot engines via hbot.

Hummingbot is an **engine, never a library** (§3.1): everything in this
package talks to it through the ``hbot`` CLI (``--json`` + stable exit
codes) as a subprocess — hagent's venv never imports the hummingbot
package, and the engine's SQLite stays behind the CLI contract.
"""
