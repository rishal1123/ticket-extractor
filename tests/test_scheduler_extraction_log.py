"""An error escaping an extractor's run() must still leave an extraction log,
or the portal's dashboard card keeps its last "OK" until it shows "Stale"."""

from config import Config, PortalConfig
from database import Database
from services import scheduler_service
from services.extraction_service import ExtractionService


class _Boom:
    def __init__(self, config, db, headless=True):
        pass

    def run(self):
        raise RuntimeError("driver died")


class _Fine:
    def __init__(self, config, db, headless=True):
        self.db, self.name = db, config.name

    def run(self):
        self.db.log_extraction(self.name, "success", tickets_found=1)
        return {"portal": self.name, "status": "success", "tickets_found": 1}


def test_escaping_error_is_logged_as_failed(isolated_db_path, monkeypatch):
    monkeypatch.setattr(Config, "get_all_portals", classmethod(lambda cls: [
        PortalConfig("ooredoo", "https://x", "u", "p"), PortalConfig("rol", "https://y", "u", "p")]))
    monkeypatch.setattr(ExtractionService, "PORTAL_EXTRACTORS", {"ooredoo": _Boom, "rol": _Fine})
    monkeypatch.setattr(scheduler_service.SchedulerService, "_has_db_credentials", lambda self: True)
    monkeypatch.setattr(scheduler_service.time, "sleep", lambda s: None)

    results = scheduler_service.SchedulerService().run_portal_extraction()

    assert [r["status"] for r in results] == ["failed", "success"]
    last = Database().get_last_extraction_per_portal()
    assert last["ooredoo"]["status"] == "failed"
    assert "RuntimeError: driver died" in last["ooredoo"]["error_message"]
    assert last["rol"]["status"] == "success"


def test_a_failing_job_cannot_stop_the_scheduler(isolated_db_path):
    """`schedule` lets a job's error escape run_pending(), which used to end the
    scheduler loop thread: every timer stopped and nothing noticed."""
    import schedule

    svc = scheduler_service.SchedulerService()
    calls = []

    def flaky():
        calls.append(1)
        raise RuntimeError("database is locked")

    sched = schedule.Scheduler()
    job = sched.every(1).minutes.do(svc._guarded(flaky))
    job.next_run = job.next_run.replace(year=2000)      # due now
    sched.run_pending()                                  # must not raise
    assert calls == [1]
    assert job.next_run.year != 2000                     # rescheduled normally, not retried every tick
    logs = Database().get_system_logs(source="scheduler", limit=5)["logs"]
    assert any("flaky failed: RuntimeError: database is locked" in l["message"] for l in logs)
