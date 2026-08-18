# Learnings

- [2026-07-28 02:49] In dry-run mode, manage_routines(action="run") fails with "unknown run: {agent_slug}/{run_id}" because dry runs do not register a live run record; the routine executor cannot attribute its call. This is platform-expected — it does not indicate a strategy or config error.
