"""Daily Aashirvachanam blessings: who is due an email, and a record of who got one.

The scheduler that starts the job can be hours late, skip a day or start it twice, so
the job can't rely on running exactly once on the right day:

- Every blessing is claimed in `blessing_sends` before it is emailed, so running the
  job again never emails the same person twice for the same occasion.
- Each run also looks back CATCH_UP_DAYS days and sends what was missed, worded as late.

`blessing_sends` holds no names or addresses: `_id` is a hash of the recipient and the
occasion. A blessing's status is one of
  sending  claimed; if it stays like this the outcome is unknown, so it is never retried
           (a missed email is better than a second one)
  sent     the email service accepted it
  failed   the email service refused it or was never reached; the next run tries again
"""
import hashlib
import logging
from calendar import isleap
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from starlette.exceptions import HTTPException
from urllib3.exceptions import MaxRetryError

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
CATCH_UP_DAYS = 3  # the longest run of failed days so far was three (25 to 27 Oct 2026)
_START_ID = "start"


def _month_days(day: date) -> list:
    """The (month, day) pairs celebrated on `day`: 29 February moves to the 28th
    in years that don't have one."""
    pairs = [(day.month, day.day)]
    if pairs == [(2, 28)] and not isleap(day.year):
        pairs.append((2, 29))
    return pairs


def _signed_up_after(entry: dict, day: date) -> bool:
    """Signing up a day after your birthday means next year, not a late blessing."""
    created = entry.get("created_at")
    if not created:
        return False
    return datetime.fromisoformat(created).astimezone(IST).date() > day


def _send_id(email: str, entry: dict, day: date) -> str:
    parts = [email.strip().lower(), entry["name"].strip().lower(), entry["occasion_type"], day.isoformat()]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


async def _first_day(db, today: date) -> date:
    """The day this record began. Earlier days are never caught up, because the
    blessings sent before the record existed aren't in it."""
    await db.blessing_sends.update_one(
        {"_id": _START_ID}, {"$setOnInsert": {"day": today.isoformat()}}, upsert=True
    )
    start = await db.blessing_sends.find_one({"_id": _START_ID})
    return date.fromisoformat(start["day"])


async def _due_on(db, day: date) -> list:
    """(email, addressee, entry) for each blessing due on `day`."""
    query = {"active_flag": True, "$or": [{"month": m, "day": d} for m, d in _month_days(day)]}
    due = [(e["email"], e["name"], e) for e in await db.aashirvachanam.find(query, {"_id": 0}).to_list(None)]
    # Family members have no account/email of their own - the blessing goes to
    # the devotee's own registered email, personalized with the member's name.
    for member in await db.family_members.find(query, {"_id": 0}).to_list(None):
        devotee = await db.devotees.find_one({"id": member["devotee_id"]}, {"_id": 0, "name": 1, "email": 1})
        if devotee:
            due.append((devotee.get("email"), devotee["name"], member))
    return [d for d in due if d[0] and not _signed_up_after(d[2], day)]


async def _claim(db, send_id: str, day: date) -> bool:
    """True for exactly one caller, however many runs overlap."""
    now = datetime.now(timezone.utc).isoformat()
    new = await db.blessing_sends.update_one(
        {"_id": send_id},
        {"$setOnInsert": {"status": "sending", "day": day.isoformat(), "claimed_at": now}},
        upsert=True,
    )
    if new.upserted_id is not None:
        return True
    retry = await db.blessing_sends.update_one(
        {"_id": send_id, "status": "failed"}, {"$set": {"status": "sending", "claimed_at": now}}
    )
    return retry.modified_count == 1


def _never_reached(error: Exception) -> bool:
    return isinstance(error, requests.ConnectionError) and bool(error.args) and isinstance(error.args[0], MaxRetryError)


async def send_due_blessings(db, today: date, compose, send_email) -> dict:
    """compose(addressee, entry, late) -> (subject, message);
    send_email(recipients, subject=, message=) raises if it wasn't accepted."""
    counts = {"sent": 0, "late": 0, "failed": 0, "unconfirmed": 0}
    first_day = await _first_day(db, today)
    for days_ago in range(CATCH_UP_DAYS + 1):
        day = today - timedelta(days=days_ago)
        if day < first_day:
            break
        for email, addressee, entry in await _due_on(db, day):
            send_id = _send_id(email, entry, day)
            if not await _claim(db, send_id, day):
                continue
            # One bad address must not stop everyone after it.
            handed_over = False
            try:
                subject, message = compose(addressee, entry, late=days_ago > 0)
                handed_over = True
                await send_email([{"email": email}], subject=subject, message=message)
                status = "sent"
            except Exception as error:
                # The type only: the text can repeat the devotee's address.
                refused = not handed_over or isinstance(error, HTTPException) or _never_reached(error)
                logger.error("Blessing %s for %s not confirmed: %s", send_id[:12], day, type(error).__name__)
                status = "failed" if refused else "sending"
            await db.blessing_sends.update_one({"_id": send_id}, {"$set": {"status": status}})
            counts[{"sent": "sent", "failed": "failed", "sending": "unconfirmed"}[status]] += 1
            if status == "sent" and days_ago > 0:
                counts["late"] += 1
    return counts
