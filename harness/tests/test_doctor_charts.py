"""The chart dependency nobody installs and everybody hits at render time.

kaleido is a hard dependency and two shipped routines (``ta_chart``,
``pool_report``) call ``fig.write_image``, but kaleido never fetches the
browser it drives — so a headless box with no Chrome fails deep inside a
routine run, long after install. ``make setup-chrome`` provisions it and this
row is what says so out loud beforehand.

The dashboard row is the mirror image: unsupported surface, never a warning.
"""

from __future__ import annotations

from hagent.cli.commands import doctor as doctor_mod


def test_charts_row_is_ok_when_kaleido_can_find_a_browser(monkeypatch):
    monkeypatch.setattr(
        "hagent.charts.find_chrome", lambda: "/usr/bin/chromium", raising=True
    )
    row = doctor_mod._charts_row()
    assert row["status"] == "ok"
    assert "/usr/bin/chromium" in row["detail"]


def test_charts_row_warns_with_the_remedy_when_no_browser_exists(monkeypatch):
    monkeypatch.setattr("hagent.charts.find_chrome", lambda: None, raising=True)
    row = doctor_mod._charts_row()
    assert row["status"] == "warn"
    assert "kaleido_get_chrome" in row["detail"]


def test_unbuilt_dashboard_is_skipped_not_warned(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor_mod, "REPO_ROOT", tmp_path)
    assert doctor_mod._frontend_row()["status"] == "skip"

    dist = tmp_path / "frontend" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>")
    assert doctor_mod._frontend_row()["status"] == "ok"
