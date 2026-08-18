from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hagent.experiments import ExperimentStore
from hagent.web.routes import lifecycle


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(lifecycle.router, prefix="/api/v1")
    return TestClient(app)


def test_lifecycle_dashboard_exposes_lineage(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("HAGENT_DATA_ROOT", str(root))
    experiments = ExperimentStore(root)
    experiments.append(
        "alpha",
        "candidate_verified",
        experiment_id="EXP1",
        candidate_spec_hash="abc",
        diagnosis="within_expected_distribution",
        promotion_eligible=True,
        actor="improve",
    )
    # An event type outside the lineage vocabulary stays off the dashboard.
    experiments.append("alpha", "stray_event", experiment_id="EXP1", actor="user")

    with _client() as client:
        lineage = client.get("/api/v1/lifecycle/agents/alpha")

    assert lineage.status_code == 200
    assert [e["type"] for e in lineage.json()["events"]] == ["candidate_verified"]
