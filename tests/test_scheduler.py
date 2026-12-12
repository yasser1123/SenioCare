"""Scheduled reports (app/scheduler.py): Cairo time (E1) and data_processing consent (P6)."""

import asyncio

import pytest

from app import scheduler


def test_every_job_runs_on_cairo_time():
    pytest.importorskip("apscheduler")
    sched = scheduler.build_scheduler()          # built, not started: no event loop needed
    jobs = {job.id: job for job in sched.get_jobs()}
    assert set(jobs) == {"daily_reports", "weekly_reports", "monthly_reports"}
    assert str(sched.timezone) == "Africa/Cairo"
    for job in jobs.values():
        assert str(job.trigger.timezone) == "Africa/Cairo"
        assert "hour='23'" in str(job.trigger) and "minute='0'" in str(job.trigger)


def test_requirements_cap_apscheduler_below_4():
    from pathlib import Path

    reqs = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")
    line = next(ln for ln in reqs.splitlines() if ln.lower().startswith("apscheduler"))
    assert "<4" in line.replace(" ", "")


def test_users_who_withdrew_data_processing_get_no_scheduled_report(monkeypatch):
    import seniocare.tools.reports as reports

    generated = []

    async def fake_generate(user_id, report_type, **kw):
        generated.append(user_id)
        return {"report_id": f"r-{user_id}"}

    async def no_caregivers(user_id):
        return "x", []

    monkeypatch.setattr(scheduler, "_get_active_user_ids", lambda: ["elder_ok", "elder_withdrawn", "elder_new"])
    monkeypatch.setattr(scheduler, "_data_processing_allowed", lambda uid: uid != "elder_withdrawn")
    monkeypatch.setattr(scheduler, "_get_user_caregivers", no_caregivers)
    monkeypatch.setattr(reports, "generate_report", fake_generate)

    asyncio.run(scheduler._generate_scheduled_reports("daily"))
    assert generated == ["elder_ok", "elder_new"]
