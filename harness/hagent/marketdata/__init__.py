"""Public (unauthenticated) market-data helpers for routines.

Execution and account state live behind the hbot CLI (the session engine);
what routines need directly is read-only public REST — candles, books,
funding — with no credentials and no SDK. One module per venue API.
"""
