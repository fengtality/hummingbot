---
name: hyperliquid-tokenized-perps
description: "Hyperliquid facts that are not visible from the API alone: (1) the configured account is a UNIFIED account, so its spot USDC balance IS perp margin and clearinghouseState.accountValue does NOT show available collateral; (2) tokenized perp contracts (equities/pre-IPO names like SPCX-USD) require an issuer prefix in the pair (e.g. XYZ:SPCX-USD, not SPCX-USD). Use when sizing, checking margin, or reporting capital for a Hyperliquid perp, and when a plain tokenized pair can't be found. Triggers — \"how much margin do I have on hyperliquid\", \"is there enough collateral\", \"withdrawable is 0\", \"trade SPCX on hyperliquid\", \"can't find <TICKER>-USD on hyperliquid\"; ES — \"cuánto margen tengo en hyperliquid\", \"no encuentro <TICKER>-USD en hyperliquid\"."
compatibility: "Requires the Hagent MCP server (mcp__hagent__* tools) connected"
metadata: {"hagent-source": "builtin", "hagent-created": "2026-07-02"}
---

## Margin: the account is unified — spot USDC IS perp margin

The configured Hyperliquid account (custody
`0x9fa3156b802ea7ecfe55173eafc296f509a28777`) is a **unified account**. Its
spot USDC balance **is** available as perp margin. There is no spot→perp
transfer to make, and no sense in which the spot balance is "not serving as"
perp collateral.

**`clearinghouseState` does not tell you the available margin.** Its
`accountValue` and `withdrawable` describe only the perp wallet's own balance,
and will read small — `accountValue` 10.145, `withdrawable` 0.100 — while
`spotClearinghouseState` holds hundreds of USDC. **That is not a shortfall.**

```
spotClearinghouseState  USDC 247.50   ← this is the margin
clearinghouseState      accountValue 10.145, withdrawable 0.100
                        ↑ NOT the capital constraint. Never quote it as one.
```

Never infer "underfunded", "only $X of collateral", or "the agent's
`max_net_usd` exceeds available margin" from those fields. To state tradeable
capital, read the **spot USDC** balance and treat it as available perp margin.

This has been mis-stated twice (2026-07-25, 2026-07-26) by reading
`clearinghouseState` alone. It is written here so it is not a third time.

---

On `hyperliquid_perpetual`, **tokenized perpetual contracts** (equities / pre-IPO
names such as `SPCX-USD`) are **not listed directly**. They are issued by a
provider, and the issuer's prefix is part of the trading pair symbol.

## The tokenized-pair rule

Prepend the issuer prefix to the pair:

```
XYZ:SPCX-USD      ✅ correct
SPCX-USD          ❌ not found
```

The biggest issuer is **XYZ**, so `XYZ:` is the default prefix to try.

## When to apply

When a user asks to trade a tokenized perp on `hyperliquid_perpetual` and the
plain pair (e.g. `SPCX-USD`) can't be found:

1. Check whether the underlying is a **tokenized asset** (equity / pre-IPO
   ticker, not a native crypto).
2. If so, retry with the issuer prefix — `XYZ:<TICKER>-USD` by default — **before**
   concluding the pair is unavailable.
3. Only report "not available on hyperliquid_perpetual" after the prefixed form
   also fails.

This applies anywhere a hyperliquid perp pair is resolved — quoting, placing an
order, or deploying a controller.

## Operating rule (host deployments)

Hagent's `agents/` tree, `skills/`, and root `store/` are its runtime state. Operate
Hagent ONLY via the `mcp__hagent__*` tools — never by reading or editing
those files directly. If the Hagent MCP server is not connected, tell the
user to connect it instead of improvising against the filesystem.
