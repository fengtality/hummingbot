"""The §3.8 task substrate: durable records, two-door compat, restart sweep."""

import asyncio

import pytest
from hagent import jobs


@pytest.fixture(autouse=True)
def _isolated_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HAGENT_DATA_ROOT", str(tmp_path))
    jobs._runner = None
    jobs._KINDS.clear()
    yield
    jobs._runner = None
    jobs._KINDS.clear()


def test_submit_runs_and_persists_result():
    async def work(params):
        return {"doubled": params["n"] * 2}

    jobs.register_kind("double", work)

    async def scenario():
        runner = jobs.get_runner()
        ack = runner.submit("double", {"n": 21})
        assert ack["status"] == "working"
        await asyncio.sleep(0.05)
        return runner.status(ack["job_id"])

    record = asyncio.run(scenario())
    assert record["status"] == "completed"
    assert record["result"] == {"doubled": 42}
    # Durable: a fresh store (a later session, a restarted backend) reads it.
    assert jobs.JobStore().get(record["job_id"])["result"] == {"doubled": 42}


def test_failure_is_recorded_not_swallowed():
    async def boom(params):
        raise ValueError("bad window")

    jobs.register_kind("boom", boom)

    async def scenario():
        runner = jobs.get_runner()
        ack = runner.submit("boom", {})
        await asyncio.sleep(0.05)
        return runner.status(ack["job_id"])

    record = asyncio.run(scenario())
    assert record["status"] == "failed"
    assert "ValueError: bad window" in record["error"]


def test_unknown_kind_and_unknown_job_are_loud():
    async def scenario():
        runner = jobs.get_runner()
        with pytest.raises(ValueError, match="unknown job kind"):
            runner.submit("nope", {})
        with pytest.raises(jobs.UnknownJobError):
            runner.status("job-0-dead")

    asyncio.run(scenario())


def test_restart_sweep_marks_working_jobs_interrupted():
    store = jobs.JobStore()
    record = store.create("sweep-kind", {})
    swept = store.sweep()
    assert swept["interrupted"] == 1
    assert store.get(record["job_id"])["status"] == "interrupted"
    assert "re-submit" in store.get(record["job_id"])["error"]


def test_ttl_expiry_removes_records():
    store = jobs.JobStore()
    record = store.create("sweep-kind", {})
    on_disk = store.get(record["job_id"])
    on_disk["created_at"] -= jobs.DEFAULT_TTL_S + 10
    store._write(on_disk)
    assert store.sweep()["expired"] == 1
    with pytest.raises(jobs.UnknownJobError):
        store.get(record["job_id"])
