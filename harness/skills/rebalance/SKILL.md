---
name: rebalance
description: "Rebalance an account to a target token/USDC allocation via spot swaps on Hyperliquid (unified account). An attended chat operation: read state with the rebalance_state routine, place one swap at a time (a market order_executor on the session engine), verify the fill, repeat until within tolerance. Use when the user asks to rebalance an account to target percentages, or asks how far it has drifted."
compatibility: "Requires the Hagent MCP server (manage_routines, place_order/swap) connected"
metadata: {"hagent-source": "shared", "hagent-created": "2026-07-25", "hagent-updated-by": "2026-07-25 chat", "hagent-changelog": "[2026-07-25 chat] Created from the retired wallet_rebalancer agent — rebalancing has zero per-tick judgment (the routine computes the suggested swap), so it is an attended skill + routine, not an agent; generalized from Solana-only to venue-aware (solana | hyperliquid)"}
---

# Rebalance

## Operating rule

Operate Hagent only through the connected Hagent MCP tools. Do not import
Hagent's Python modules, edit runtime stores, or invoke private HTTP/control
endpoints from the host assistant. Repository file paths in this guide explain
ownership and persistence; they are not an alternate control surface.

Bring an account to a target token/USDC allocation (e.g. "90% SOL / 10% USDC",
"50% HYPE / 50% USDC"), then report. This is an attended, minutes-long chat
operation — the `rebalance_state` routine does the arithmetic and suggests each
swap; you place it, verify it, and repeat. Do not speculate, time markets, or
trade anything not needed for the rebalance.

## Inputs to confirm with the user

- **Connector** — `hyperliquid` (spot, any TOKEN/USDC pair). The account is
  whatever the hummingbot keystore's hyperliquid credentials point at.
- **Targets** — fractions summing to 1, exactly one non-USDC token plus USDC.
- **Tolerance** — default 1 percentage point absolute drift.

## Procedure

1. **Read state**:
   `manage_routines(action="run", name="rebalance_state", config={"connector": "hyperliquid", "targets": {...}})`.
   (It reads balances from the session engine's snapshot — start one via
   `manage_executors(action="session_status")` if none is running.)
   It returns balances, USD values, current vs target allocation, per-asset
   drift, `goal_met`, and ONE `suggested_swap`.
2. **If `goal_met`**: report the closing allocation, total value, and any swaps
   made. Done.
3. **Otherwise place EXACTLY ONE swap** using the suggestion:
   - Place it with `swap(base_token, quote_token, amount, side, run_id=...)`
     — a market order_executor on the session engine's `hyperliquid` spot
     connector. The executor id comes back; the fill lands in `trades`.
   - Round amounts to 4 decimals. Never swap more than the suggested amount.
4. **Verify before claiming**: once the order reports filled, re-run
   `rebalance_state` and confirm the drift actually closed. If an order is
   still working, wait — never stack a second swap on an unsettled one.
5. Repeat 1–4 until within tolerance (large drifts on thin books may take a
   few passes), then report: closing allocation, what was swapped, total value.

## Hard rules

- **One swap at a time**, only between the two assets named in the targets.
- Solana/Jupiter rebalancing is RETIRED (left scope with the direct lane) —
  hyperliquid spot is the only rebalance venue.
- **Hyperliquid is a unified account**: spot USDC is also perp margin. Never
  propose a spot→perp "transfer" (there is none), and if the account has open
  perp positions, tell the user how the rebalance changes the margin backing
  them BEFORE swapping away USDC.
- If a create fails, re-fetch the schema, fix the config, retry ONCE, then
  stop and report the error.
- If the routine errors twice in a row, stop and report — never place a swap
  against stale or missing state.
- Identity and endpoints come from the platform (accounts store, environment)
  — never hardcode addresses or RPC URLs, and never echo an RPC URL (it may
  embed a credential).

## Why this is a skill, not an agent

The judgment content of a rebalance is zero: the routine computes the drift
and the suggested swap; the operator's job is careful execution and honest
verification. Unattended/scheduled rebalancing is deliberately unsupported —
deterministic code that trades without attendance would bypass the judgment
this playbook requires around unified-account margin and unsettled fills.
