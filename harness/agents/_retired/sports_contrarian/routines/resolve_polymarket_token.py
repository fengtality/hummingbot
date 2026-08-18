import json
import logging

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class Config(BaseModel):
    event_slug: str = Field(min_length=1)
    condition_id: str = Field(default="")
    market_id: str = Field(default="")


def _list(value):
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value) if value else []
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


async def run(config: Config, context: dict):
    from routines.base import RoutineResult

    rows = []
    text = ""
    try:
        async with httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "Hagent-Polymarket-Token-Resolver/1.0"}) as client:
            response = await client.get(
                "https://gamma-api.polymarket.com/events",
                params={"slug": config.event_slug, "limit": 10},
            )
            response.raise_for_status()
            events = response.json()
            for event in events if isinstance(events, list) else []:
                event_id = str(event.get("id") or "")
                for market in event.get("markets") or []:
                    cid = str(market.get("conditionId") or "")
                    mid = str(market.get("id") or "")
                    if config.condition_id and cid.lower() != config.condition_id.lower():
                        continue
                    if config.market_id and mid != config.market_id:
                        continue
                    outcomes = [str(x) for x in _list(market.get("outcomes"))]
                    tokens = [str(x) for x in _list(market.get("clobTokenIds"))]
                    if len(outcomes) != len(tokens) or not outcomes:
                        continue
                    for outcome, token in zip(outcomes, tokens):
                        rows.append({
                            "Event ID": event_id,
                            "Event Slug": config.event_slug,
                            "Market ID": mid,
                            "Condition ID": cid,
                            "Question": str(market.get("question") or ""),
                            "Outcome": outcome,
                            "Token ID": token,
                        })
            text = f"Resolved {len(rows)} outcome tokens for event {config.event_slug}."
            if not rows:
                text += " No exact market match found; do not place an order."
    except Exception as exc:
        logger.warning("Token resolution failed: %s", exc)
        text = f"Token resolution failed for {config.event_slug}: {exc}"

    columns = ["Event ID", "Event Slug", "Market ID", "Condition ID", "Question", "Outcome", "Token ID"]
    try:
        from hagent.reports import ReportBuilder
        builder = ReportBuilder("Polymarket Outcome Token Resolution")
        builder.source("routine", "resolve_polymarket_token").tags(["polymarket", "token-resolution"])
        builder.kpi("Outcome tokens", str(len(rows)))
        builder.markdown(text)
        if rows:
            builder.table(rows, columns)
        builder.manual_order()
        await builder.save()
    except Exception as exc:
        logger.warning("Report generation failed: %s", exc)

    return RoutineResult(text=text, table_data=rows, table_columns=columns)
