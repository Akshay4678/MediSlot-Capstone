"""Blackout (leave) dates: POST/GET /doctors/me/blackouts, DELETE /doctors/me/blackouts/{id}."""

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pymysql

from application.common.api import ApiError, as_date, clean_text, new_id, parse_date, require_uuid
from application.slot_materialiser import core as slots

log = logging.getLogger()


def _today(doctor):
    return datetime.now(timezone.utc).astimezone(ZoneInfo(doctor["timezone"])).date()


def _row(r):
    return {"blackout_id": r["blackout_id"], "blackout_date": as_date(r["blackout_date"]).isoformat(),
            "reason": r["reason"] or ""}


def list_(ctx):
    doctor = ctx.doctor()
    with ctx.conn.cursor() as cur:
        cur.execute(
            "SELECT blackout_id, blackout_date, reason FROM blackout_dates "
            "WHERE doctor_id = %s AND blackout_date >= %s ORDER BY blackout_date",
            (doctor["doctor_id"], _today(doctor)))
        return 200, {"items": [_row(r) for r in cur.fetchall()]}


BOOKING_CHOICES = ("keep", "cancel")


def _booked_appointments(conn, doctor_id, day, now_utc):
    """Active (CONFIRMED) appointments that have not started yet on a doctor-local date."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT a.appointment_id, a.slot_id, a.consultation_type_id, s.start_time, dct.fee "
            "FROM appointments a "
            "JOIN materialised_slots s ON s.slot_id = a.slot_id "
            "JOIN doctor_consultation_types dct ON dct.doctor_id = a.doctor_id "
            "     AND dct.consultation_type_id = a.consultation_type_id "
            "WHERE a.doctor_id = %s AND s.`date` = %s AND a.status = 'CONFIRMED' AND s.start_utc > %s "
            "ORDER BY s.start_utc",
            (doctor_id, day, now_utc))
        return cur.fetchall()


def create(ctx):
    doctor = ctx.doctor()
    day = parse_date(ctx.body.get("blackout_date"), "blackout_date")
    if day < _today(doctor):
        raise ApiError(400, "DATE_IN_PAST", "blackout_date cannot be in the past.")
    reason = clean_text(ctx.body.get("reason"), "reason", 255)

    # What should happen to patients who already booked that day? The doctor must decide.
    choice = ctx.body.get("existing_bookings")
    choice = str(choice).strip().lower() if choice not in (None, "") else ""
    if choice and choice not in BOOKING_CHOICES:
        raise ApiError(400, "INVALID_FIELD", "existing_bookings must be 'keep' or 'cancel'.")

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    booked = _booked_appointments(ctx.conn, doctor["doctor_id"], day, now_utc)
    if booked and not choice:
        log.info("BLACKOUT_NEEDS_CHOICE doctor=%s date=%s booked=%d", doctor["doctor_id"], day, len(booked))
        raise ApiError(
            409, "BLACKOUT_HAS_BOOKINGS",
            f"{len(booked)} appointment(s) are already booked on {day.isoformat()}. "
            "Confirm that they are kept (existing appointments stay, no new bookings are accepted) to block the day.")

    blackout_id = new_id()
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("INSERT INTO blackout_dates (blackout_id, doctor_id, blackout_date, reason) VALUES (%s, %s, %s, %s)",
                        (blackout_id, doctor["doctor_id"], day, reason))
    except pymysql.err.IntegrityError as exc:
        if exc.args and exc.args[0] == 1062:
            raise ApiError(409, "BLACKOUT_EXISTS", "That date is already blacked out.") from None
        raise

    if choice == "cancel":
        # Cancel every future slot on the blackout date, refund confirmed patients,
        # clear that slot's waitlist/hold, release DynamoDB seats, and remove the
        # materialised slot rows. The blackout row is kept so the materialiser
        # will never recreate them while the date is blacked out.
        from application.booking import service as booking
        from application.booking.deps import default_deps

        deps = getattr(ctx, "deps", None) or default_deps()
        log.info("BLACKOUT_CREATE choice=cancel doctor=%s date=%s booked_before=%d", doctor["doctor_id"], day, len(booked))
        summary = booking.cancel_slots_for_blackout(
            ctx.conn, deps, doctor["doctor_id"], day, reason or "Cancelled by doctor for blackout",
            datetime.now(timezone.utc).replace(tzinfo=None),
        )
        return 201, {
            "blackout": {"blackout_id": blackout_id, "blackout_date": day.isoformat(), "reason": reason or ""},
            "slots_blocked": summary["slots_cancelled"],
            "slots_with_bookings": summary["slots_with_bookings"],
            "appointments_kept": 0,
            "appointments_cancelled": summary["appointments_cancelled"],
            "slots_removed": summary["slots_removed"],
        }

    blocked, with_bookings = slots.block_date(ctx.conn, doctor["doctor_id"], day)
    log.info("BLACKOUT_CREATE choice=%s doctor=%s date=%s slots_blocked=%d slots_with_bookings=%d appointments_kept=%d",
             choice or "none", doctor["doctor_id"], day, blocked, with_bookings, len(booked))
    return 201, {"blackout": {"blackout_id": blackout_id, "blackout_date": day.isoformat(), "reason": reason or ""},
                 "slots_blocked": blocked, "slots_with_bookings": with_bookings,
                 "appointments_kept": len(booked)}


def delete(ctx):
    doctor = ctx.doctor()
    blackout_id = require_uuid(ctx.params.get("id"), "id")
    with ctx.conn.cursor() as cur:
        cur.execute("SELECT blackout_date FROM blackout_dates WHERE blackout_id = %s AND doctor_id = %s",
                    (blackout_id, doctor["doctor_id"]))
        row = cur.fetchone()
        if not row:
            raise ApiError(404, "BLACKOUT_NOT_FOUND", "Blackout date not found.")
        cur.execute("DELETE FROM blackout_dates WHERE blackout_id = %s", (blackout_id,))
    summary = slots.unblock_date(ctx.conn, doctor["doctor_id"], doctor["timezone"], as_date(row["blackout_date"]))
    return 200, {"message": "Blackout removed.", "slots_reopened": summary["reopened"], "slots_created": summary["inserted"]}
