"""Session engine — a headless V2 script that runs connectors + the executor
orchestrator with NO controllers, and executes executor commands submitted by
the ``hbot executor`` CLI through the file spool (``hummingbot.cli.spool``).

This is the engine an agentic harness (e.g. hagent) keeps resident per
account: one-off orders become ``order_executor`` spawns, bracket entries
become ``position_executor`` spawns, and every other executor type in the
catalog is reachable the same way. No strategy logic lives here — the full V2
stack (market data provider, orchestrator, teardown via ``on_stop``) is
initialized by ``StrategyV2Base`` even with zero controllers.

Config (``conf/scripts/*.yml``)::

    script_file_name: session_engine.py
    markets: "hyperliquid_perpetual.ETH-USD,BTC-USD:hyperliquid.PURR-USDC"

Spool ops (see ``hbot executor --help`` for the CLI surface):

- ``spawn``: ``{"op": "spawn", "config": {"type": "order_executor", ...}}`` —
  the config is validated as the discriminated ``AnyExecutorConfig`` union.
  ``amount_quote`` may be given instead of ``amount``; it is resolved to a
  base amount at the declared price (else the current mid).
- ``stop``: ``{"op": "stop", "executor_id": "...", "keep_position": false}``
- ``price``: ``{"op": "price", "connector": "...", "pair": "..."}`` — mid.
"""
import os
from decimal import Decimal
from typing import Any, Dict, List

from pydantic import BaseModel, Field

from hummingbot.cli import spool
from hummingbot.core.data_type.common import MarketDict, OrderType, PriceType, TradeType
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, ExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors_info import AnyExecutorConfig

PRUNE_EVERY_TICKS = 60


class _ConfigEnvelope(BaseModel):
    """Parses a raw dict into the right executor config class off its ``type``."""
    config: AnyExecutorConfig = Field(discriminator="type")


# Enum fields spelled by NAME in spool configs ("BUY", "MARKET", ...) — the
# int-valued enums (TradeType, OrderType) don't coerce from names on their own.
_ENUM_FIELDS = {"side": TradeType,
                "open_order_type": OrderType,
                "take_profit_order_type": OrderType,
                "stop_loss_order_type": OrderType,
                "time_limit_order_type": OrderType}


def _coerce_enum_names(raw: Any) -> Any:
    if isinstance(raw, dict):
        out = {}
        for key, value in raw.items():
            enum_cls = _ENUM_FIELDS.get(key)
            if enum_cls is not None and isinstance(value, str):
                try:
                    value = enum_cls[value.upper()]
                except KeyError:
                    raise ValueError(
                        f"{key}={value!r} is not one of {[m.name for m in enum_cls]}")
            else:
                value = _coerce_enum_names(value)
            out[key] = value
        return out
    if isinstance(raw, list):
        return [_coerce_enum_names(v) for v in raw]
    return raw


class SessionEngineConfig(StrategyV2ConfigBase):
    script_file_name: str = os.path.basename(__file__)
    markets: str = ""  # "exchange.tp1,tp2:exchange2.tp3"

    def update_markets(self, markets: MarketDict) -> MarketDict:
        for exchange, pairs in self.parse_markets_str(self.markets).items():
            markets[exchange] = markets.get(exchange, set()) | pairs
        return markets


class SessionEngine(StrategyV2Base):
    """Connectors + orchestrator, no strategy; commands arrive via the spool."""

    def __init__(self, connectors: Dict[str, Any], config: SessionEngineConfig):
        super().__init__(connectors, config)
        self.config = config
        self._ticks = 0

    # No controllers -> nothing to propose; overridden so the NotImplementedError
    # bases can never be reached by accident.
    def create_actions_proposal(self) -> List[ExecutorAction]:
        return []

    def stop_actions_proposal(self) -> List[ExecutorAction]:
        return []

    def on_tick(self):
        super().on_tick()
        self._ticks += 1
        if self._ticks % PRUNE_EVERY_TICKS == 0:
            spool.prune_stale()
        for request in spool.drain_requests():
            try:
                result = self._handle(request)
                response = {"ok": True, "result": result}
            except Exception as e:  # every failure must reach the CLI, typed as text
                response = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            spool.write_response(request["id"], response)

    # -- op handlers ----------------------------------------------------------

    def _handle(self, request: Dict[str, Any]) -> Dict[str, Any]:
        op = request.get("op")
        if op == "spawn":
            return self._spawn(request)
        if op == "stop":
            return self._stop(request)
        if op == "price":
            return self._price(request)
        raise ValueError(f"unknown op {op!r} (expected spawn | stop | price)")

    def _require_connector(self, name: str):
        connector = self.connectors.get(name)
        if connector is None:
            raise ValueError(
                f"connector {name!r} is not part of this session "
                f"(markets={self.config.markets!r}) — restart the session with it")
        return connector

    def _mid_price(self, connector_name: str, trading_pair: str) -> Decimal:
        self._require_connector(connector_name)
        return self.market_data_provider.get_price_by_type(
            connector_name, trading_pair, PriceType.MidPrice)

    def _spawn(self, request: Dict[str, Any]) -> Dict[str, Any]:
        raw = request.get("config")
        if not isinstance(raw, dict):
            raise ValueError("spawn needs a 'config' object (an executor config with a 'type')")
        raw = _coerce_enum_names(dict(raw))
        connector_name = raw.get("connector_name", "")
        trading_pair = raw.get("trading_pair", "")
        if connector_name:
            self._require_connector(connector_name)
        # amount_quote convenience: size in quote terms, resolved at the declared
        # price (limit/entry) else the current mid.
        amount_quote = raw.pop("amount_quote", None)
        if amount_quote is not None and not raw.get("amount"):
            sizing_price = raw.get("price") or raw.get("entry_price")
            price = (Decimal(str(sizing_price)) if sizing_price
                     else self._mid_price(connector_name, trading_pair))
            if price <= 0:
                raise ValueError(f"no positive price to size {amount_quote} quote against")
            raw["amount"] = Decimal(str(amount_quote)) / price
        config = _ConfigEnvelope(config=raw).config
        self.executor_orchestrator.execute_action(
            CreateExecutorAction(controller_id=config.controller_id or "main",
                                 executor_config=config))
        return {"executor_id": config.id, "type": config.type,
                "controller_id": config.controller_id or "main"}

    def _find_executor(self, executor_id: str):
        for controller_id, infos in self.executor_orchestrator.get_executors_report().items():
            for info in infos:
                if info.id == executor_id:
                    return controller_id, info
        return None, None

    def _stop(self, request: Dict[str, Any]) -> Dict[str, Any]:
        executor_id = request.get("executor_id") or ""
        controller_id, info = self._find_executor(executor_id)
        if info is None:
            raise ValueError(f"no executor {executor_id!r} in this engine")
        if not info.is_active:
            raise ValueError(f"executor {executor_id!r} is already closed ({info.close_type})")
        self.executor_orchestrator.execute_action(
            StopExecutorAction(controller_id=controller_id, executor_id=executor_id,
                               keep_position=bool(request.get("keep_position", False))))
        return {"executor_id": executor_id, "stopping": True,
                "keep_position": bool(request.get("keep_position", False))}

    def _price(self, request: Dict[str, Any]) -> Dict[str, Any]:
        connector = request.get("connector") or ""
        pair = request.get("pair") or ""
        mid = self._mid_price(connector, pair)
        return {"connector": connector, "pair": pair, "mid": str(mid)}
