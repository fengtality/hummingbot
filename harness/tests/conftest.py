"""Shared test fixtures."""

import pytest

TEST_SOL_ACCOUNT = "7fEsqLYz3Zr7SNoBn9GnCTHU5V2Ta8DFXECfWQEmYVWk"
TEST_HL_ACCOUNT = "0x" + "a" * 40
TEST_PM_ACCOUNT = "0x" + "b" * 40


@pytest.fixture(autouse=True)
def _isolate_account_store(tmp_path_factory, monkeypatch):
    """Every test gets a structured multi-venue account store.

    Production executor creation now requires an exact persisted AccountRef;
    tests that exercise only adapters use these credential-free identities
    with injected connector overrides.
    """
    import json

    from hagent import vault as wallets

    path = tmp_path_factory.mktemp("accounts") / "venues.json"
    path.write_text(
        json.dumps(
            {
                "solana": {
                    "default_account": TEST_SOL_ACCOUNT,
                    "accounts": {TEST_SOL_ACCOUNT: {"name": "test-solana"}},
                },
                "hyperliquid": {
                    "default_account": TEST_HL_ACCOUNT,
                    "accounts": {TEST_HL_ACCOUNT: {"name": "test-hl"}},
                },
                "polymarket": {
                    "default_account": TEST_PM_ACCOUNT,
                    "accounts": {TEST_PM_ACCOUNT: {"name": "test-pm"}},
                },
            }
        )
    )
    monkeypatch.setattr(wallets, "_VENUES_PATH", path)


@pytest.fixture(autouse=True)
def _isolate_notifications_outbox(tmp_path_factory, monkeypatch):
    """Redirect the notifications outbox to a tmp file for every test.

    Executors emit trade notifications via hagent.notifications.notify(),
    which appends to store/notifications.jsonl. Without this, running the
    executor tests would pollute the real outbox. Tests that assert on the
    outbox (test_notifications_outbox) monkeypatch OUTBOX_PATH themselves and
    override this.
    """
    import hagent.notifications as notifications

    path = tmp_path_factory.mktemp("outbox") / "notifications.jsonl"
    monkeypatch.setattr(notifications, "OUTBOX_PATH", path)


@pytest.fixture(autouse=True)
def _isolate_run_store(tmp_path_factory, monkeypatch):
    """Give every test a fresh RunStore rooted in a tmp dir.

    Engines open run streams via get_run_store();
    without this, a test that constructs one would write into the real
    agents/ tree — and the singleton would pin whatever root the first
    test happened to resolve. Tests that need a specific root call
    set_run_store(RunStore(root=...)) themselves.
    """
    from hagent.agents import runstore

    runstore.set_run_store(runstore.RunStore(root=tmp_path_factory.mktemp("runstore")))
    yield
    runstore.set_run_store(None)


@pytest.fixture(autouse=True)
def _isolate_data_root(tmp_path_factory, monkeypatch):
    """Point HAGENT_DATA_ROOT at a tmp dir for every test.

    Without this, any test that writes run records would land in the real
    data/agents tree. Also isolates the experiment store, which resolves its
    root through the same variable.
    """
    monkeypatch.setenv("HAGENT_DATA_ROOT", str(tmp_path_factory.mktemp("dataroot")))
    yield


@pytest.fixture(autouse=True)
def _never_read_the_operators_dotenv(monkeypatch):
    """The CLI reads the repo's ``.env`` at startup; a test run must not.

    Whatever credentials the operator happens to have configured would
    otherwise decide what a test sees — ``accounts import-env`` found real
    accounts to onboard, and the leaked variables then followed the process
    into unrelated tests. A suite whose result depends on an untracked file is
    not a suite.
    """
    import sys

    import hagent.cli.main  # noqa: F401  (registers the module)

    # By module, not by attribute: ``hagent.cli`` re-exports a ``main``
    # FUNCTION, so ``hagent.cli.main`` as an attribute is that function.
    monkeypatch.setattr(
        sys.modules["hagent.cli.main"], "load_dotenv", lambda *a, **k: False
    )
