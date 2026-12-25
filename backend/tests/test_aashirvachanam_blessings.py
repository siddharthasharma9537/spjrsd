import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:1")
os.environ.setdefault("DB_NAME", "test")
os.environ.setdefault("JWT_SECRET", "x" * 32)

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
from fastapi import HTTPException
from urllib3.exceptions import MaxRetryError, ProtocolError

from app import main

SECRET = "cron-secret"
IST = timezone(timedelta(hours=5, minutes=30))


def _matches(doc, q):
    return all(
        any(_matches(doc, sub) for sub in cond) if key == "$or" else doc.get(key) == cond
        for key, cond in q.items()
    )


class Collection:
    """The few Mongo operations the job uses. update_one yields before it acts, so
    overlapping runs interleave, and then acts in one step, as Mongo does."""

    def __init__(self, docs=()):
        self.docs = [dict(d) for d in docs]

    def find(self, q, proj=None):
        rows = [dict(d) for d in self.docs if _matches(d, q)]

        async def to_list(n):
            return rows[:n]

        return SimpleNamespace(to_list=to_list)

    async def find_one(self, q, proj=None):
        return next((dict(d) for d in self.docs if _matches(d, q)), None)

    async def update_one(self, q, update, upsert=False):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, q):
                d.update(update.get("$set", {}))
                return SimpleNamespace(modified_count=1, upserted_id=None)
        if upsert:
            self.docs.append({**q, **update.get("$set", {}), **update.get("$setOnInsert", {})})
            return SimpleNamespace(modified_count=0, upserted_id=q["_id"])
        return SimpleNamespace(modified_count=0, upserted_id=None)


def entry(name, month, day, created="2026-01-01T00:00:00+00:00", **extra):
    return {"name": name, "email": f"{name.lower()}@example.com", "occasion_type": "Birthday",
            "month": month, "day": day, "active_flag": True, "created_at": created, **extra}


@pytest.fixture
def job(monkeypatch):
    db = SimpleNamespace(aashirvachanam=Collection(), family_members=Collection(), devotees=Collection(),
                         blessing_sends=Collection())
    clock, mails, errors = {}, [], {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"].astimezone(tz)

    async def send(recipients, subject, message):
        await asyncio.sleep(0)
        to = recipients[0]["email"]
        if to in errors:
            raise errors[to]
        mails.append((to, subject, message))

    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr(main, "CRON_SECRET", SECRET)
    monkeypatch.setattr(main, "send_email_via_msg91", send)

    def call(secret=SECRET):
        return main.cron_send_aashirvachanam_blessings(SimpleNamespace(headers={"X-Cron-Secret": secret}))

    def run(when, times=1):
        """Run the job at an IST time ("2026-12-15 11:00"); returns who was emailed."""
        clock["now"] = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        before = len(mails)

        async def overlap():
            return await asyncio.gather(*(call() for _ in range(times)))

        run.result = asyncio.run(overlap())[0]
        return [m[0] for m in mails[before:]]

    return SimpleNamespace(db=db, run=run, mails=mails, errors=errors, call=call)


def test_on_the_day_wording_is_unchanged(job):
    job.db.aashirvachanam.docs = [entry("Asha", 12, 15)]
    assert job.run("2026-12-15 06:00") == ["asha@example.com"]
    _, subject, message = job.mails[0]
    assert subject == "Aashirvachanam on your Birthday \U0001F64F"
    assert "on the joyous occasion of your birthday, Sri Parvathi" in message
    assert "late" not in message
    assert job.run.result == {"message": "Blessings sent", "sent": 1, "late": 0, "failed": 0, "unconfirmed": 0,
                              "date": "2026-12-15"}


def test_december_run_times_reach_everyone_once(job):
    """The real start times of 14 to 16 Dec 2026: nothing on the 15th, two runs on the 16th."""
    job.db.aashirvachanam.docs = [entry("Fourteen", 12, 14), entry("Fifteen", 12, 15), entry("Sixteen", 12, 16)]
    assert job.run("2026-12-14 20:11") == ["fourteen@example.com"]
    assert sorted(job.run("2026-12-16 01:14")) == ["fifteen@example.com", "sixteen@example.com"]
    assert job.run("2026-12-16 17:21") == []
    late = next(m for m in job.mails if m[0].startswith("fifteen"))
    assert late[1] == "Aashirvachanam for your Birthday (15 December) \U0001F64F"
    assert "This blessing reaches you a little late. For your birthday on 15 December, Sri Parvathi" in late[2]
    assert "joyous occasion" not in late[2]


def test_overlapping_runs_send_once(job):
    job.db.aashirvachanam.docs = [entry("Asha", 12, 15)]
    assert job.run("2026-12-15 06:00", times=5) == ["asha@example.com"]


def test_catches_up_three_days_and_no_more(job):
    job.run("2026-10-23 10:00")
    job.db.aashirvachanam.docs = [entry(f"D{d}", 10, d) for d in range(24, 29)]
    assert sorted(job.run("2026-10-28 11:30")) == [f"d{d}@example.com" for d in range(25, 29)]


def test_first_run_never_looks_back(job):
    """Blessings sent before the record existed aren't in it, so they can't be told from missed ones."""
    job.db.aashirvachanam.docs = [entry("Old", 12, 23), entry("Today", 12, 24)]
    assert job.run("2026-12-24 06:00") == ["today@example.com"]
    assert job.run("2026-12-25 06:00") == []


def test_catch_up_crosses_new_year_and_comes_back_next_year(job):
    job.run("2026-12-30 06:00")
    job.db.aashirvachanam.docs = [entry("Asha", 12, 31)]
    assert job.run("2027-01-01 06:00") == ["asha@example.com"]
    assert job.run("2027-12-31 06:00") == ["asha@example.com"]


def test_signing_up_after_the_day_waits_for_next_year(job):
    job.run("2026-12-20 06:00")
    # 19:00 UTC on the 22nd is already the 23rd in India.
    job.db.aashirvachanam.docs = [entry("After", 12, 22, created="2026-12-22T19:00:00+00:00"),
                                  entry("Before", 12, 22, created="2026-12-22T10:00:00+00:00")]
    assert job.run("2026-12-23 06:00") == ["before@example.com"]


def test_29_february_is_kept_every_year(job):
    job.db.aashirvachanam.docs = [entry("Leap", 2, 29), entry("Plain", 2, 28)]
    assert sorted(job.run("2027-02-28 06:00")) == ["leap@example.com", "plain@example.com"]
    assert job.run("2027-03-01 06:00") == []
    assert job.run("2028-02-28 06:00") == ["plain@example.com"]
    assert job.run("2028-02-29 06:00") == ["leap@example.com"]


def test_same_person_signed_up_twice_gets_one(job):
    job.db.aashirvachanam.docs = [entry("Asha", 12, 15), entry("Asha", 12, 15, email=" ASHA@example.com")]
    assert len(job.run("2026-12-15 06:00")) == 1


def test_family_blessing_goes_to_the_devotee(job):
    job.db.devotees.docs = [{"id": "d1", "name": "Ravi", "email": "ravi@example.com"}, {"id": "d2", "name": "NoMail"}]
    job.db.family_members.docs = [entry("Uma", 12, 15, devotee_id="d1", relation="Daughter"),
                                  entry("Hari", 12, 14, devotee_id="d1", relation="Son"),
                                  entry("X", 12, 15, devotee_id="d2", relation="Son"),
                                  entry("Y", 12, 15, devotee_id="gone", relation="Son")]
    job.db.blessing_sends.docs = [{"_id": "start", "day": "2026-12-01"}]
    assert job.run("2026-12-15 06:00") == ["ravi@example.com"] * 2
    on_day, late = job.mails
    assert on_day[1] == "Aashirvachanam on your Daughter's Birthday \U0001F64F"
    assert "Today is the birthday of your Daughter, <strong>Uma</strong>" in on_day[2]
    assert late[1] == "Aashirvachanam for your Son's Birthday (14 December) \U0001F64F"
    assert "14 December was the birthday of your Son, <strong>Hari</strong>" in late[2]
    assert "Today is" not in late[2]


@pytest.mark.parametrize("error", [
    HTTPException(status_code=502, detail="MSG91 Email error"),
    requests.ConnectionError(MaxRetryError(None, "/", "refused")),
])
def test_a_refused_email_doesnt_stop_the_others_and_is_retried(job, error):
    job.db.aashirvachanam.docs = [entry("Bad", 12, 15), entry("Good", 12, 15)]
    job.errors["bad@example.com"] = error
    with pytest.raises(HTTPException) as failure:
        job.run("2026-12-15 06:00")
    assert failure.value.status_code == 502
    assert failure.value.detail["failed"] == 1 and failure.value.detail["sent"] == 1
    assert [m[0] for m in job.mails] == ["good@example.com"]
    job.errors.clear()
    assert job.run("2026-12-15 06:01") == ["bad@example.com"]


@pytest.mark.parametrize("error", [requests.ReadTimeout(), requests.ConnectionError(ProtocolError("aborted"))])
def test_an_email_that_may_have_gone_is_not_sent_again(job, error):
    job.db.aashirvachanam.docs = [entry("Asha", 12, 15)]
    job.errors["asha@example.com"] = error
    with pytest.raises(HTTPException) as failure:
        job.run("2026-12-15 06:00")
    assert failure.value.detail["unconfirmed"] == 1
    job.errors.clear()
    assert job.run("2026-12-15 12:00") == []


def test_the_record_holds_no_personal_details(job):
    job.db.aashirvachanam.docs = [entry("Asha", 12, 15)]
    job.run("2026-12-15 06:00")
    assert "asha" not in repr(job.db.blessing_sends.docs).lower()


def test_needs_the_secret(job):
    for secret in ("wrong", None):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(job.call(secret))
        assert refused.value.status_code == 401
