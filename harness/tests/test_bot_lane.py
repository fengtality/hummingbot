"""Bot lane: run lifecycle, the one config surface, and performance-on-read.

All hbot interaction is faked at the :class:`hagent.bots.hbot.Hbot`
boundary — these tests pin the SUPERVISOR's contract against the run
register (``agents/{slug}/bot_runs.jsonl``): deploy opens exactly one run,
the live-only tune rule rolls it, stop closes it (and a failed stop keeps
it open), and metrics are computed on read from hbot trade rows.
"""

import time

import pytest
from hagent.bots import performance, runlog, supervisor
from hagent.bots.configs import artifact_hash
from hagent.bots.hbot import HbotError


@pytest.fixture(autouse=True)
def _isolated_agents_root(tmp_path, monkeypatch):
    import hagent.agents.agent as agent_mod

    monkeypatch.setattr(agent_mod, "_DATA_ROOT", tmp_path)
    yield


class FakeHbot:
    def __init__(self):
        self.fields = {"buy_spreads": [0.001], "cooldown_time": 15}
        self.updatable = {"buy_spreads"}
        self.rows: list[dict] = []
        self.running = True
        self.stopped = False
        self.stop_error: Exception | None = None
        self.trades_since: list[float | None] = []

    def deploy(self, config, sets=None, **kw):
        return {"name": "pmm_bot", "pid": 42, "status": "running"}

    def config_listing(self):
        return {"strategy": {"fields": dict(self.fields)}}

    def config(self, key, value=None):
        if value is None:
            return {"key": key, "value": self.fields.get(key)}
        if key not in self.fields:
            raise HbotError(["config"], 4, f"unknown key {key}")
        self.fields[key] = value
        live = key in self.updatable
        return {
            "key": key,
            "value": value,
            "scope": "controller:conf.yml",
            "applies": "live (~10s)" if live else "on next start",
        }

    def trades(self, since=None):
        self.trades_since.append(since)
        rows = self.rows
        if since is not None:
            rows = [r for r in rows if float(r["ts"]) >= since]
        return rows

    def status(self):
        return {"running": self.running}

    def stop(self, force=False, **kw):
        if self.stop_error is not None:
            raise self.stop_error
        self.stopped = True
        self.running = False
        return {"stopped": True}


def _fill(ts, side="buy", price=3000.0, amount=0.5, market="hyperliquid_perpetual",
          pair="ETH-USD", fee="0.3"):
    return {
        "ts": ts, "market": market, "pair": pair, "side": side,
        "order_type": "limit", "price": price, "amount": amount,
        "fee_in_quote": fee, "trade_id": f"t-{ts}-{side}",
    }


# ---------------------------------------------------------------------------
# Run lifecycle (the register is agents/{slug}/bot_runs.jsonl)
# ---------------------------------------------------------------------------


def test_deploy_opens_a_bot_run():
    fake = FakeHbot()
    out = supervisor.deploy_bot("agent-a", "conf.yml", {"spread": "0.002"}, hbot=fake)
    run = supervisor.current_bot_run("agent-a")
    assert run is not None
    assert run["type"] == "run_start"
    assert run["bot_name"] == "pmm_bot"
    assert run["mode"] == "live"
    assert run["artifact_hash"] == artifact_hash(fake.fields) == out["artifact_hash"]
    # The register is the agent's own folder, run metadata only.
    records = runlog.read("agent-a")
    assert [r["type"] for r in records] == ["run_start"]
    assert records[0]["meta"]["sets"] == {"spread": "0.002"}


def test_second_deploy_refused_while_run_open():
    fake = FakeHbot()
    supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    with pytest.raises(supervisor.BotLaneError, match="already has an open bot run"):
        supervisor.deploy_bot("agent-a", "conf2.yml", hbot=fake)


def test_update_bot_config_rolls_the_run_live_only():
    fake = FakeHbot()
    deployed = supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    old_hash = deployed["artifact_hash"]
    out = supervisor.update_bot_config("agent-a", "buy_spreads", "[0.002]", hbot=fake)
    # Rolled: stop{tuned} + start with a NEW artifact hash, no engine restart.
    assert out["previous_run_id"] == deployed["run_id"]
    assert out["artifact_hash"] != old_hash
    assert fake.stopped is False
    records = runlog.read("agent-a")
    stops = [r for r in records if r["type"] == "run_stop"]
    assert [s["reason"] for s in stops] == ["tuned"]
    assert stops[0]["detail"] == "buy_spreads=[0.002]"
    run = supervisor.current_bot_run("agent-a")
    assert run["run_id"] == out["run_id"]
    assert run["artifact_hash"] == out["artifact_hash"] == artifact_hash(fake.fields)
    assert run["meta"]["tuned_from"] == deployed["run_id"]


def test_rolled_run_id_grammar_is_base_at_ts():
    fake = FakeHbot()
    deployed = supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    first = supervisor.update_bot_config("agent-a", "buy_spreads", "[0.002]", hbot=fake)
    base, _, ts = first["run_id"].rpartition("@")
    assert base == deployed["run_id"]
    assert ts.isdigit()
    # A second tune replaces the @ts suffix — the base never accretes.
    second = supervisor.update_bot_config("agent-a", "buy_spreads", "[0.003]", hbot=fake)
    base2, _, ts2 = second["run_id"].rpartition("@")
    assert base2 == deployed["run_id"]
    assert ts2.isdigit()


def test_non_live_field_is_refused():
    fake = FakeHbot()
    supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    with pytest.raises(supervisor.BotLaneError, match="not live"):
        supervisor.update_bot_config("agent-a", "cooldown_time", "30", hbot=fake)
    # No rollover happened.
    assert [r["type"] for r in runlog.read("agent-a")] == ["run_start"]


def test_tune_without_open_run_is_refused():
    fake = FakeHbot()
    with pytest.raises(supervisor.BotLaneError, match="no open bot run"):
        supervisor.update_bot_config("agent-a", "buy_spreads", "[0.002]", hbot=fake)


def test_stop_bot_closes_run_with_reason():
    fake = FakeHbot()
    supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    out = supervisor.stop_bot(
        "agent-a", reason="objective_breach", detail="drawdown", hbot=fake
    )
    assert fake.stopped is True
    assert out["reason"] == "objective_breach"
    assert supervisor.current_bot_run("agent-a") is None
    stops = [r for r in runlog.read("agent-a") if r["type"] == "run_stop"]
    assert stops[-1]["reason"] == "objective_breach"
    assert stops[-1]["detail"] == "drawdown"


def test_failed_stop_keeps_the_run_open():
    fake = FakeHbot()
    supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    fake.stop_error = HbotError(["stop"], 1, "engine wedged")
    with pytest.raises(supervisor.BotLaneError, match="run stays open"):
        supervisor.stop_bot("agent-a", hbot=fake)
    # The run is still open — the operator retries with force.
    assert supervisor.current_bot_run("agent-a") is not None
    fake.stop_error = None
    supervisor.stop_bot("agent-a", force=True, hbot=fake)
    assert supervisor.current_bot_run("agent-a") is None


# ---------------------------------------------------------------------------
# Performance on read (hummingbot's records are the trade record)
# ---------------------------------------------------------------------------


def test_metrics_from_trades_inventory_math():
    rows = [
        _fill(1.0, "buy", price=3000.0, amount=1.0),
        _fill(2.0, "sell", price=3100.0, amount=0.5),
    ]
    m = performance.metrics_from_trades(rows)
    # realized (3100-3000)*0.5 + unrealized (3100-3000)*0.5 - fees 0.6
    assert m["net_pnl_quote"] == pytest.approx(50.0 + 50.0 - 0.6)
    assert m["volume_quote"] == pytest.approx(3000.0 + 1550.0)
    assert m["fees_quote"] == pytest.approx(0.6)
    assert m["n_trades"] == 2


def test_metrics_from_trades_position_flip_reopens_at_flip_price():
    rows = [
        _fill(1.0, "buy", price=100.0, amount=1.0, fee=None),
        _fill(2.0, "sell", price=110.0, amount=2.0, fee=None),  # closes 1, opens -1 @110
        _fill(3.0, "buy", price=105.0, amount=1.0, fee=None),   # covers the short
    ]
    m = performance.metrics_from_trades(rows)
    # (110-100)*1 long close + (110-105)*1 short cover, flat at the end.
    assert m["net_pnl_quote"] == pytest.approx(15.0)
    assert m["fees_quote"] == 0.0


def test_metrics_from_trades_books_are_per_pair():
    rows = [
        _fill(1.0, "buy", price=100.0, amount=1.0, pair="ETH-USD", fee=None),
        _fill(2.0, "sell", price=50.0, amount=1.0, pair="SOL-USD", fee=None),
    ]
    m = performance.metrics_from_trades(rows)
    # Separate books: neither trade closes the other; both flat-marked at
    # their own last price → zero P&L, full volume.
    assert m["net_pnl_quote"] == pytest.approx(0.0)
    assert m["volume_quote"] == pytest.approx(150.0)


def test_run_performance_windows_by_run_ts_and_stop_ts():
    fake = FakeHbot()
    t0 = time.time()
    runlog.append("agent-a", {
        "ts": t0, "type": "run_start", "run_id": "bot-x-1",
        "artifact_hash": "h", "bot_name": "x", "mode": "live",
    })
    runlog.append("agent-a", {
        "ts": t0 + 10, "type": "run_stop", "run_id": "bot-x-1", "reason": "stopped",
    })
    fake.rows = [
        _fill(t0 - 5, "buy"),       # before the run — excluded by since
        _fill(t0 + 1, "buy"),
        _fill(t0 + 2, "sell", price=3100.0),
        _fill(t0 + 20, "buy"),      # after run_stop — excluded by stop_ts cap
    ]
    report = performance.run_performance("agent-a", "bot-x-1", hbot=fake)
    assert report["run"]["run_id"] == "bot-x-1"
    assert report["run"]["stop_ts"] == t0 + 10
    assert fake.trades_since == [t0]  # since = the run's start ts
    assert report["metrics"]["n_trades"] == 2
    # buy 0.5@3000 then sell 0.5@3100 inside the window: realized 50, flat.
    assert report["metrics"]["net_pnl_quote"] == pytest.approx(50.0 - 0.6)


def test_run_performance_defaults_to_the_open_run():
    fake = FakeHbot()
    supervisor.deploy_bot("agent-a", "conf.yml", hbot=fake)
    run = supervisor.current_bot_run("agent-a")
    fake.rows = [_fill(run["ts"] + 1, "buy")]
    report = performance.run_performance("agent-a", hbot=fake)
    assert report["run"]["run_id"] == run["run_id"]
    assert report["metrics"]["n_trades"] == 1


def test_run_performance_without_any_run_is_empty():
    report = performance.run_performance("agent-a", hbot=FakeHbot())
    assert report["run"] is None
    assert report["metrics"]["n_trades"] == 0
    assert report["metrics"]["net_pnl_quote"] == 0.0
