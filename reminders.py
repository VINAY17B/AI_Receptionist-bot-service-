"""SMS confirmations and reminders. Polls appointments; the unique key on
appointment_reminders means each message is sent at most once."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import db
import sms

log = logging.getLogger("reminders")

POLL_SECONDS = 30
SEND_FROM_HOUR, SEND_UNTIL_HOUR = 8, 21  # TODO: confirm quiet hours with the first clinics
# Patient SMS need patients.consent_at (recorded by staff in the dashboard). Doctor alerts do not.
# TODO: confirm the consent wording and record-keeping with legal advice before launch
# TODO: decide whether the doctor should also get a new-booking alert or a daily digest

# A failed send gets one retry after RETRY_AFTER, never for these errors (a possible double send, or a bad number)
RETRY_AFTER = timedelta(minutes=5)
MAX_ATTEMPTS = 2
NO_RETRY = ("stuck pending", "invalid phone number")

_dry_logged: set = set()


def _in_hours(now: datetime, tz: ZoneInfo) -> bool:
    return SEND_FROM_HOUR <= now.astimezone(tz).hour < SEND_UNTIL_HOUR


def _patient_message(a: dict, kind: str, starts: datetime, tz: ZoneInfo) -> tuple[str | None, str]:
    clinic = a.get("clinics") or {}
    to = sms.to_e164((a.get("patients") or {}).get("phone") or "")
    body = sms.build_text(
        kind, clinic.get("name") or "the clinic", (a.get("doctors") or {}).get("name") or "your doctor",
        sms.when_text(starts, tz), clinic.get("phone"))
    return to, body


def _doctor_message(a: dict, starts: datetime, tz: ZoneInfo) -> tuple[str | None, str]:
    """To the doctor's alert number, or the clinic's if the doctor has none."""
    doc, clinic = a.get("doctors") or {}, a.get("clinics") or {}
    to = sms.to_e164(doc.get("notify_phone") or clinic.get("notify_phone") or "")
    body = sms.build_doctor_text(
        (a.get("patients") or {}).get("full_name") or "A patient",
        doc.get("name") or "the doctor", sms.when_text(starts, tz), a.get("procedure"))
    return to, body


async def _send(rid: str, to: str, body: str) -> None:
    ok, ref = await sms.send_sms(to, body)
    await asyncio.to_thread(
        db.finish_reminder, rid, "sent" if ok else "failed", ref if ok else None, None if ok else ref)


async def _maybe_retry(a: dict, row: dict, kind: str, starts: datetime, tz: ZoneInfo, now: datetime) -> None:
    if row.get("status") != "failed" or (row.get("attempts") or 1) >= MAX_ATTEMPTS:
        return
    if (row.get("error") or "").startswith(NO_RETRY):
        return
    if datetime.fromisoformat(row["created_at"]) > now - RETRY_AFTER:
        return
    if starts - now <= timedelta(minutes=15) or not _in_hours(now, tz):
        return
    if kind.startswith("doctor_"):
        to, body = _doctor_message(a, starts, tz)
    else:
        if not (a.get("patients") or {}).get("consent_at"):
            return
        to, body = _patient_message(a, kind, starts, tz)
    if not to or sms.DRY_RUN:
        return
    if not await asyncio.to_thread(db.retry_reminder, row["id"]):
        return  # another worker took it
    log.info("retrying %s for appointment %s", kind, a["id"])
    await _send(row["id"], to, body)


async def _process(a: dict, kind: str, starts: datetime, tz: ZoneInfo, skip: bool) -> None:
    key = (a["id"], kind, starts)
    if not skip and not (a.get("patients") or {}).get("consent_at"):
        return  # no SMS consent recorded yet; nothing claimed, so it still sends once staff record consent
    if sms.DRY_RUN:  # write nothing, so going live later still sends these
        if key not in _dry_logged:
            _dry_logged.add(key)
            log.info("[dry-run] would %s %s for appointment %s", "skip" if skip else "send", kind, a["id"])
        return
    rid = await asyncio.to_thread(
        db.claim_reminder, a["clinic_id"], a["id"], kind, a["starts_at"], "skipped" if skip else "pending")
    if skip or not rid:  # skipped row written, or another worker already claimed it
        return
    to, body = _patient_message(a, kind, starts, tz)
    if not to:
        await asyncio.to_thread(db.finish_reminder, rid, "failed", None, "invalid phone number")
        return
    await _send(rid, to, body)


async def _process_doctor(a: dict, kind: str, starts: datetime, tz: ZoneInfo) -> None:
    to, body = _doctor_message(a, starts, tz)
    if not to:
        return  # nothing claimed, so adding a number later still sends
    dkind = f"doctor_{kind}"
    if sms.DRY_RUN:
        key = (a["id"], dkind, starts)
        if key not in _dry_logged:
            _dry_logged.add(key)
            log.info("[dry-run] would send %s for appointment %s to %s", dkind, a["id"], to)
        return
    rid = await asyncio.to_thread(db.claim_reminder, a["clinic_id"], a["id"], dkind, a["starts_at"])
    if not rid:
        return
    await _send(rid, to, body)


async def tick() -> None:
    now = datetime.now(timezone.utc)
    await asyncio.to_thread(db.expire_stale_reminders)
    appts = await asyncio.to_thread(db.upcoming_for_sms)
    seen = {
        (r["appointment_id"], r["kind"], datetime.fromisoformat(r["for_starts_at"])): r
        for r in await asyncio.to_thread(db.reminder_rows)
    }
    access: dict[str, bool] = {}
    for a in appts:
        cid = a["clinic_id"]
        if cid not in access:  # one check per clinic per tick
            access[cid] = await asyncio.to_thread(db.clinic_has_access, cid)
        if not access[cid]:
            continue  # trial ended or subscription lapsed: no SMS (nothing claimed, so they resume on renewal)
        starts = datetime.fromisoformat(a["starts_at"])
        tz = ZoneInfo((a.get("clinics") or {}).get("timezone") or "Asia/Kolkata")
        lead = starts - now
        conf = seen.get((a["id"], "confirmation", starts))
        confirmed_at = datetime.fromisoformat(conf["created_at"]) if conf else now
        for kind, window in (("confirmation", None), ("reminder_24h", timedelta(hours=24)),
                             ("reminder_2h", timedelta(hours=2))):
            row = seen.get((a["id"], kind, starts))
            if row:
                await _maybe_retry(a, row, kind, starts, tz, now)
                continue
            skip = False
            if window:
                if lead > window:
                    continue
                # booked inside the window, or almost started: the confirmation is enough
                skip = lead <= timedelta(minutes=15) or confirmed_at > starts - window
                if not skip and not _in_hours(now, tz):
                    continue  # wait for morning
            await _process(a, kind, starts, tz, skip)

        # Doctor alerts: sent in the same windows, but never as two messages close together
        for kind, window, floor in (("reminder_24h", timedelta(hours=24), timedelta(hours=2)),
                                    ("reminder_2h", timedelta(hours=2), timedelta(minutes=15))):
            row = seen.get((a["id"], f"doctor_{kind}", starts))
            if not row and (not (floor < lead <= window) or not _in_hours(now, tz)):
                continue
            if not row and kind == "reminder_2h":
                early = seen.get((a["id"], "doctor_reminder_24h", starts))
                if early and datetime.fromisoformat(early["created_at"]) > starts - timedelta(hours=6):
                    continue  # late booking: the 24h alert went out recently, so skip this one
            try:
                if row:
                    await _maybe_retry(a, row, f"doctor_{kind}", starts, tz, now)
                else:
                    await _process_doctor(a, kind, starts, tz)
            except Exception:  # a doctor-SMS problem must never block patient reminders
                log.exception("doctor reminder failed for %s", a["id"])


async def run() -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("reminder tick failed")
        await asyncio.sleep(POLL_SECONDS)