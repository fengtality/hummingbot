import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class Config(BaseModel):
    horizon_hours: int = Field(default=24, ge=1, le=48)
    page_size: int = Field(default=200, ge=25, le=500)
    max_pages: int = Field(default=25, ge=1, le=50)
    max_results: int = Field(default=40, ge=3, le=100)


def _list(value):
    if isinstance(value, list):
        return value
    try:
        out = json.loads(value) if value else []
        return out if isinstance(out, list) else []
    except Exception:
        return []


def _float(value):
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def _dt(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc)
    except Exception:
        return None


def _fixture_title(title: str) -> bool:
    text = f" {title.lower()} "
    return " vs " in text or " vs. " in text


def _fixture_key(event: dict) -> str:
    slug = str(event.get("slug") or "").lower().strip()
    for suffix in (
        "-more-markets", "-exact-score", "-total-corners", "-first-to-score",
        "-player-props", "-team-props", "-maps", "-map-markets"
    ):
        if slug.endswith(suffix):
            slug = slug[:-len(suffix)]
    if slug:
        return slug
    title = str(event.get("title") or "").lower()
    title = re.sub(r"\s+-\s+(more markets|exact score|total corners|first team to score|player props|team props).*$", "", title)
    return re.sub(r"[^a-z0-9]+", "-", title).strip("-")


def _market_score(event: dict, market: dict, outcomes: list[str]) -> int:
    title = str(event.get("title") or "").lower().strip()
    q = str(market.get("question") or "").lower().strip()
    blocked = (
        "exact score", "correct score", "o/u", "over/under", "total ", "corners",
        "both teams to score", "first half", "second half", "1st half", "2nd half",
        "first to score", "score first", "odd or even", "golden boot", "golden ball",
        "top goalscorer", "map ", "rounds handicap", "total rounds", "announcer",
        "halftime show", "penalty to be", "player to", "record broken"
    )
    if any(x in q for x in blocked):
        return -1
    generic = {"yes", "no", "over", "under", "odd", "even", "draw"}
    named = [o for o in outcomes if o.strip().lower() not in generic]
    if len(outcomes) != 2:
        return -1
    if len(named) == 2:
        if q == title:
            return 300
        if "team to advance" in q or "to advance" in q:
            return 280
        if "winner" in q:
            return 260
        if "spread:" in q:
            return 220
        return 180
    # Binary Yes/No is allowed only for a team-win question inside a true fixture.
    if set(o.lower() for o in outcomes) == {"yes", "no"} and q.startswith("will ") and " win" in q:
        return 160
    return -1


async def run(config: Config, context: dict):
    from routines.base import RoutineResult

    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(hours=config.horizon_hours)
    sem = asyncio.Semaphore(10)
    headers = {"User-Agent": "Hagent-Polymarket-Idiosyncratic-Sports/1.0"}

    async with httpx.AsyncClient(timeout=25.0, headers=headers) as client:
        async def page(offset):
            async with sem:
                try:
                    r = await client.get("https://gamma-api.polymarket.com/events", params={
                        "limit": config.page_size, "offset": offset, "active": "true",
                        "closed": "false", "tag": "sports", "order": "volume", "ascending": "false"
                    })
                    r.raise_for_status()
                    data = r.json()
                    return data if isinstance(data, list) else []
                except Exception as exc:
                    logger.warning("event page failed at %s: %s", offset, exc)
                    return []

        pages = await asyncio.gather(*[page(i * config.page_size) for i in range(config.max_pages)])
        events, seen = [], set()
        for batch in pages:
            for event in batch:
                eid = str(event.get("id") or event.get("slug") or "")
                if eid and eid not in seen:
                    seen.add(eid)
                    events.append(event)

        fixture_events = 0
        raw_markets = 0
        by_fixture = {}
        for event in events:
            title = str(event.get("title") or "")
            if not _fixture_title(title):
                continue
            fixture_events += 1
            eid = str(event.get("id") or event.get("slug") or "")
            key = _fixture_key(event)
            event_end = _dt(event.get("endDate"))
            for market in event.get("markets") or []:
                if market.get("closed") is True or market.get("active") is False:
                    continue
                end = _dt(market.get("endDate")) or event_end
                if not end or not (now < end <= cutoff):
                    continue
                outcomes = [str(x) for x in _list(market.get("outcomes"))]
                prices = [_float(x) for x in _list(market.get("outcomePrices"))]
                tokens = [str(x) for x in _list(market.get("clobTokenIds"))]
                if len(outcomes) != 2 or len(prices) != 2 or len(tokens) != 2:
                    continue
                raw_markets += 1
                score = _market_score(event, market, outcomes)
                if score < 0:
                    continue
                event_slug = str(event.get("slug") or "")
                item = {
                    "key": key, "event_id": eid, "event": title,
                    "market_id": str(market.get("id") or ""),
                    "condition_id": str(market.get("conditionId") or ""),
                    "question": str(market.get("question") or title),
                    "outcomes": outcomes, "prices": prices, "tokens": tokens,
                    "end": end, "hours": (end - now).total_seconds() / 3600,
                    "liquidity": _float(market.get("liquidity")),
                    "volume": _float(market.get("volume")), "score": score,
                    # The venue's own declared floor, in SHARES. A backtest that
                    # ignores it ranks configs on orders Polymarket would have
                    # refused, and it is per-market — five shares of a 4-cent
                    # longshot and five of a 90-cent favourite are not the same
                    # order. Recorded, never assumed.
                    "order_min_size": _float(market.get("orderMinSize")),
                    "slug": event_slug,
                    "url": f"https://polymarket.com/event/{event_slug}" if event_slug else "",
                }
                old = by_fixture.get(key)
                rank = (score, item["liquidity"], item["volume"])
                if old is None or rank > (old["score"], old["liquidity"], old["volume"]):
                    by_fixture[key] = item

        rows0 = list(by_fixture.values())
        rows0.sort(key=lambda x: (x["score"], x["liquidity"], x["volume"]), reverse=True)
        rows0 = rows0[:config.max_results]

        async def quote(token):
            async with sem:
                try:
                    a, b = await asyncio.gather(
                        client.get("https://clob.polymarket.com/midpoint", params={"token_id": token}),
                        client.get("https://clob.polymarket.com/spread", params={"token_id": token}),
                    )
                    return (
                        _float(a.json().get("mid")) if a.is_success else None,
                        _float(b.json().get("spread")) if b.is_success else None,
                    )
                except Exception:
                    return None, None

        tasks, refs = [], []
        for i, item in enumerate(rows0):
            for j, token in enumerate(item["tokens"]):
                refs.append((i, j)); tasks.append(quote(token))
        for (i, j), (mid, spread) in zip(refs, await asyncio.gather(*tasks) if tasks else []):
            rows0[i].setdefault("quotes", {})[rows0[i]["outcomes"][j]] = {"mid": mid, "spread": spread}

    rows = []
    for x in rows0:
        prices = "; ".join(f"{o}: {100 * x['prices'][i]:.1f}%" for i, o in enumerate(x["outcomes"]))
        clob = "; ".join(
            f"{o} mid {100 * q['mid']:.1f}% / spread {100 * q['spread']:.1f}pp"
            for o, q in x.get("quotes", {}).items() if q["mid"] is not None and q["spread"] is not None
        )
        # Structured first, display second. These rows are persisted as an
        # observation stream and read back by a strategy AND by the backtest's
        # price paths, so every number a consumer needs is a number here. It
        # used to be only the display strings, which meant the entry signal
        # carried regexes to un-format percentages it had just formatted, and
        # the token ids — the only routable identity Polymarket has — were
        # dropped entirely.
        quotes = x.get("quotes", {})
        outcomes = [
            {
                "name": name,
                "token_id": x["tokens"][i],
                "price": x["prices"][i],
                "mid": (quotes.get(name) or {}).get("mid"),
                "spread": (quotes.get(name) or {}).get("spread"),
            }
            for i, name in enumerate(x["outcomes"])
        ]
        rows.append({
            "fixture_key": x["key"], "condition_id": x["condition_id"],
            "order_min_size": x["order_min_size"],
            "market_id": x["market_id"], "question": x["question"],
            "outcomes": outcomes,
            "liquidity_usd": x["liquidity"], "volume_usd": x["volume"],
            "end_ms": int(x["end"].timestamp() * 1000), "hours": x["hours"],
            "Fixture Key": x["key"], "Event ID": x["event_id"], "Event": x["event"],
            "Market": x["question"], "Market ID": x["market_id"], "Condition ID": x["condition_id"],
            "Outcomes": prices, "CLOB": clob or "unavailable", "Ends UTC": x["end"].isoformat(),
            "Hours": f"{x['hours']:.2f}", "Liquidity": f"${x['liquidity']:,.0f}",
            "Volume": f"${x['volume']:,.0f}", "Event Slug": x["slug"], "URL": x["url"],
        })

    summary = (
        f"Scanned {fixture_events} fixture events / {raw_markets} near-term markets; returned "
        f"{len(rows)} trade-oriented markets from {len(rows)} distinct real fixtures. Non-fixture "
        "futures, awards, records, media props, totals, exact scores, and duplicate sub-events were excluded."
    )
    columns = ["Fixture Key", "Event ID", "Event", "Market", "Market ID", "Condition ID", "Outcomes", "CLOB", "Ends UTC", "Hours", "Liquidity", "Volume", "Event Slug", "URL"]
    try:
        from hagent.reports import ReportBuilder
        b = ReportBuilder("Polymarket Idiosyncratic Sports Fixtures — Next 24 Hours")
        b.source("routine", "scan_idiosyncratic_sports_24h").tags(["polymarket", "sports", "fixtures", "deduplicated"])
        b.kpi("Distinct fixtures", str(len(rows)))
        b.kpi("Raw near-term markets", str(raw_markets))
        b.markdown(summary)
        if rows:
            b.table(rows, columns)
        b.manual_order(); await b.save()
    except Exception as exc:
        logger.warning("report failed: %s", exc)
    return RoutineResult(text=summary, table_data=rows, table_columns=columns)
