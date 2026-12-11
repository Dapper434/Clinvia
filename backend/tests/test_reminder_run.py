"""The scheduled reminder run (POST /api/reminders/run) against the migrated, seeded database.

This is the call the "Dose reminders" GitHub Actions workflow makes every 30 minutes.
"""
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from app import reminders
from app.extensions import db
from app.models import DoseLog, Patient, PushSubscription, TbEpisode

SECRET = "cron-test-secret"
CRON = {"X-Cron-Secret": SECRET}


@pytest.fixture()
def cron_ready(app, monkeypatch):
    monkeypatch.setitem(app.config, "REMINDER_CRON_SECRET", SECRET)
    monkeypatch.setitem(app.config, "VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setitem(app.config, "VAPID_PRIVATE_KEY", "test-private-key")
    return app


def test_run_needs_the_shared_secret(client, cron_ready):
    assert client.post("/api/reminders/run").status_code == 403
    assert client.post("/api/reminders/run", headers={"X-Cron-Secret": "wrong"}).status_code == 403


def test_run_succeeds_on_the_migrated_database(client, cron_ready, monkeypatch):
    monkeypatch.setattr(reminders, "webpush", lambda **_: None)
    r = client.post("/api/reminders/run", headers=CRON)
    assert r.status_code == 200, r.get_json()
    summary = r.get_json()
    assert summary["checked"] >= 1 and summary["errors"] == 0


def test_a_push_that_errors_does_not_stop_the_run(client, cron_ready, monkeypatch):
    """A bad subscription raising something other than WebPushException used to fail every run."""
    attempts = []

    def broken_webpush(**kwargs):
        attempts.append(kwargs["subscription_info"]["endpoint"])
        raise ValueError("could not decode the subscription keys")

    monkeypatch.setattr(reminders, "webpush", broken_webpush)

    with cron_ready.app_context():
        today = datetime.now(ZoneInfo(cron_ready.config["APP_TIMEZONE"])).date()
        logged_today = db.session.query(DoseLog.patient_id).filter(DoseLog.date == today)
        patient = (
            Patient.query.join(TbEpisode, TbEpisode.patient_id == Patient.id)
            .filter(TbEpisode.status == "active", Patient.user_id.isnot(None), Patient.id.not_in(logged_today))
            .first()
        )
        if patient is None:
            pytest.skip("the seed has no linked patient on active treatment without a dose logged today")
        saved = (patient.dose_time, patient.last_reminder_sent_on)
        patient.dose_time, patient.last_reminder_sent_on = time(0, 0), None
        sub = PushSubscription(user_id=patient.user_id, endpoint="https://push.example.test/reminder-run",
                               p256dh="not-a-key", auth="not-a-secret")
        db.session.add(sub)
        db.session.commit()
        patient_id, sub_id = patient.id, sub.id

    try:
        r = client.post("/api/reminders/run", headers=CRON)
        assert r.status_code == 200, r.get_json()
        summary = r.get_json()
        assert "https://push.example.test/reminder-run" in attempts
        assert summary["failed"] >= 1 and summary["errors"] == 0
    finally:
        with cron_ready.app_context():
            db.session.query(PushSubscription).filter_by(id=sub_id).delete()
            patient = db.session.get(Patient, patient_id)
            patient.dose_time, patient.last_reminder_sent_on = saved
            db.session.commit()


def test_a_crash_is_named_without_leaking_details(client, cron_ready, monkeypatch):
    def crash():
        raise KeyError("APP_TIMEZONE")

    monkeypatch.setattr("app.routes.reminders.send_due_reminders", crash)
    r = client.post("/api/reminders/run", headers=CRON)
    assert r.status_code == 500
    assert r.get_json() == {"error": "Reminder run failed", "kind": "KeyError"}
