"""Doctor discovery for patients: search, public doctor profile and slot availability.

Search index choices (see docs/milestone-4.md for the full justification):
* name           -> prefix match on doctors.last_name (ix_doctors_name) and doctors.first_name (ix_doctors_first_name)
* hospital       -> prefix match on hospitals.hospital_name (ix_hospitals_name)
* city           -> prefix match on hospitals.city (ix_hospitals_city_active)
* specialisation -> substring match on specialisations.specialisation_name (tiny reference table, unique index)
* consultation_type -> exact type name; doctors who OFFER it (EXISTS on doctor_consultation_types, whose primary key
                       (doctor_id, consultation_type_id) makes the lookup a single index probe per doctor)
A prefix pattern ('abc%') can use a B-tree index; a leading wildcard ('%abc%') cannot.
"""

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from application.common import rules, slot_query
from application.common.api import ApiError, money, parse_date
from application.doctor_api import photo

MAX_LIMIT = 50

log = logging.getLogger()


def _show_photo(doctor):
    """Replace the stored S3 key of a doctor row by a short-lived pre-signed GET URL (None when there is no photo).

    The key itself is never sent to patients. A photo problem (bucket not configured, signing error) must never
    break search or the doctor page: the page then simply shows the initials instead of the picture.
    """
    key = doctor.pop("photo_url", None)
    try:
        doctor["photo_url"] = photo.view_url(key)
    except Exception:  # noqa: BLE001
        log.warning("DOCTOR_PHOTO_UNAVAILABLE doctor=%s (showing initials instead)", doctor.get("doctor_id"))
        doctor["photo_url"] = None
    return doctor


def _like_escape(term):
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _prefix(term):
    return _like_escape(term) + "%"


def _paging(q):
    try:
        limit = max(1, min(MAX_LIMIT, int(q.get("limit", 20))))
        offset = max(0, int(q.get("offset", 0)))
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_PAGINATION", "limit and offset must be integers.") from None
    return limit, offset


def search(conn, q):
    q = {k: (v or "").strip() if isinstance(v, str) else v for k, v in (q or {}).items()}
    limit, offset = _paging(q)
    conditions = ["d.is_active = TRUE", "h.is_active = TRUE", "u.is_active = TRUE"]
    values = []

    name = " ".join(str(q.get("name") or "").split())
    if name:
        parts = name.split(" ")
        if len(parts) == 1:
            conditions.append("(d.last_name LIKE %s OR d.first_name LIKE %s)")
            values += [_prefix(name), _prefix(name)]
        else:  # "Asha Rao" -> first name Asha AND last name Rao (either order)
            first, last = parts[0], " ".join(parts[1:])
            conditions.append("((d.first_name LIKE %s AND d.last_name LIKE %s) OR (d.last_name LIKE %s AND d.first_name LIKE %s))")
            values += [_prefix(first), _prefix(last), _prefix(first), _prefix(last)]
    hospital = q.get("hospital")
    if hospital:
        conditions.append("h.hospital_name LIKE %s")
        values.append(_prefix(hospital))
    city = q.get("city")
    if city:
        conditions.append("h.city LIKE %s")
        values.append(_prefix(city))
    specialisation = q.get("specialisation")
    if specialisation:
        conditions.append("s.specialisation_name LIKE %s")
        values.append("%" + _like_escape(specialisation) + "%")
    consultation_type = q.get("consultation_type")
    if consultation_type:
        conditions.append(
            "EXISTS (SELECT 1 FROM doctor_consultation_types dct JOIN consultation_types ct "
            "ON ct.consultation_type_id = dct.consultation_type_id "
            "WHERE dct.doctor_id = d.doctor_id AND ct.type_name = %s)")
        values.append(consultation_type)
    legacy = q.get("search")  # kept for the older single-box search: doctor name OR hospital
    if legacy:
        conditions.append("(d.last_name LIKE %s OR d.first_name LIKE %s OR h.hospital_name LIKE %s)")
        values += [_prefix(legacy)] * 3

    joins = ("FROM doctors d JOIN hospitals h ON h.hospital_id = d.hospital_id "
             "JOIN specialisations s ON s.specialisation_id = d.specialisation_id "
             "JOIN users u ON u.user_id = d.user_id WHERE " + " AND ".join(conditions))
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n " + joins, tuple(values))
        total_row = cur.fetchone()
        total = int(total_row["n"] if isinstance(total_row, dict) else total_row[0])
        cur.execute(
            "SELECT d.doctor_id, d.first_name, d.last_name, d.qualifications, d.experience_years, d.timezone, d.photo_url, "
            "h.hospital_id, h.hospital_name, h.city, s.specialisation_id, s.specialisation_name AS specialisation "
            + joins + " ORDER BY d.last_name, d.first_name, d.doctor_id LIMIT %s OFFSET %s",
            tuple(values + [limit, offset]))
        rows = [_show_photo(r) for r in cur.fetchall()]
        _attach_consultation_types(cur, rows)
    return 200, {"items": rows, "count": len(rows), "total": total, "limit": limit, "offset": offset,
                 "has_more": offset + len(rows) < total}


def _attach_consultation_types(cur, rows):
    """Add consultation_types [{type_name, duration_minutes, fee}] to each doctor on the page (one query)."""
    if not rows:
        return
    ids = [r["doctor_id"] for r in rows]
    cur.execute(
        "SELECT dct.doctor_id, ct.type_name, ct.duration_minutes, dct.fee "
        "FROM doctor_consultation_types dct JOIN consultation_types ct "
        "ON ct.consultation_type_id = dct.consultation_type_id "
        f"WHERE dct.doctor_id IN ({', '.join(['%s'] * len(ids))}) ORDER BY ct.duration_minutes, ct.type_name", ids)
    by_doctor = {}
    for t in cur.fetchall():
        by_doctor.setdefault(t["doctor_id"], []).append(
            {"type_name": t["type_name"], "duration_minutes": int(t["duration_minutes"]), "fee": money(t["fee"])})
    for r in rows:
        r["consultation_types"] = by_doctor.get(r["doctor_id"], [])


def doctor_profile(conn, doctor_id):
    if not doctor_id:
        raise ApiError(400, "MISSING_PARAMETERS", "doctor_id is required.")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT d.doctor_id, d.first_name, d.last_name, d.qualifications, d.experience_years, d.timezone, d.photo_url, "
            "h.hospital_id, h.hospital_name, h.city, s.specialisation_id, s.specialisation_name AS specialisation "
            "FROM doctors d JOIN hospitals h ON h.hospital_id = d.hospital_id "
            "JOIN specialisations s ON s.specialisation_id = d.specialisation_id "
            "JOIN users u ON u.user_id = d.user_id "
            "WHERE d.doctor_id = %s AND d.is_active = TRUE AND u.is_active = TRUE", (doctor_id,))
        doctor = cur.fetchone()
        if not doctor:
            raise ApiError(404, "DOCTOR_NOT_FOUND", "Doctor was not found.")
        _show_photo(doctor)
        cur.execute(
            "SELECT ct.consultation_type_id, ct.type_name, ct.duration_minutes, dct.fee "
            "FROM doctor_consultation_types dct JOIN consultation_types ct "
            "ON ct.consultation_type_id = dct.consultation_type_id "
            "WHERE dct.doctor_id = %s ORDER BY ct.duration_minutes, ct.type_name", (doctor_id,))
        types = [{"consultation_type_id": r["consultation_type_id"], "type_name": r["type_name"],
                  "duration_minutes": int(r["duration_minutes"]), "fee": money(r["fee"])} for r in cur.fetchall()]
    return 200, {"doctor": doctor, "consultation_types": types}


def _range(q):
    q = q or {}
    single = (q.get("date") or "").strip()
    if single:
        start = end = parse_date(single, "date")
    else:
        start = parse_date((q.get("from") or "").strip(), "from")
        end = parse_date((q.get("to") or q.get("from") or "").strip(), "to")
    if end < start:
        raise ApiError(400, "INVALID_RANGE", "to must not be before from.")
    return start, end, bool(single)


def _doctor_today(now_utc, tz_name):
    try:
        return now_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz_name)).date()
    except Exception:  # noqa: BLE001 - an unknown timezone falls back to UTC
        return now_utc.date()


def slots(conn, doctor_id, q, now_utc=None):
    """Open slots with free seats for one date (?date=) or a date range (?from=&to=).

    Slots that are FULL are returned separately as full_slots / full_days: a patient cannot book them but may join
    their waitlist (Milestone 6).

    Any date from today up to the booking window is accepted (the window comes from SSM
    rules/booking-window-days, 30 days by default). A date beyond the window is a 400 that
    names the last date that can be viewed. The rows come from application.common.slot_query
    (shared with the doctor's schedule); this function only keeps the ones a patient can still book.
    """
    if not doctor_id:
        raise ApiError(400, "MISSING_PARAMETERS", "doctor_id is required.")
    start, end, single = _range(q)
    now_utc = (now_utc or datetime.now(timezone.utc)).replace(tzinfo=None)
    with conn.cursor() as cur:
        cur.execute("SELECT timezone FROM doctors WHERE doctor_id = %s AND is_active = TRUE", (doctor_id,))
        doctor = cur.fetchone()
        if not doctor:
            raise ApiError(404, "DOCTOR_NOT_FOUND", "Doctor was not found.")

    window = rules.booking_window_days()
    today = _doctor_today(now_utc, doctor["timezone"])
    # The materialiser creates slots for today and the next window-1 days (window dates in total).
    last_day = today + timedelta(days=window - 1)
    if end > last_day:
        raise ApiError(400, "OUTSIDE_BOOKING_WINDOW",
                       f"Slots can only be viewed up to {last_day.isoformat()} (the next {window} days, including today). "
                       "Please choose an earlier date.")

    first = max(start, today)  # days that already passed have nothing left to book
    items, full, type_names = [], [], []
    if first <= end:
        rows = slot_query.fetch_slots(conn, doctor_id, first, end, after_utc=now_utc)
        items = [s for s in rows if slot_query.is_bookable(s)]
        full = [s for s in rows if s["status"] == "FULL" and s["available_seats"] == 0]  # waitlist can be joined
        type_names = sorted({s["type_name"] for s in items + full if s.get("type_name")})
        wanted = (q.get("consultation_type") or "").strip().lower()
        if wanted:  # optional filter: only this kind of consultation
            items = [s for s in items if str(s.get("type_name", "")).lower() == wanted]
            full = [s for s in full if str(s.get("type_name", "")).lower() == wanted]
    body = {"doctor_id": doctor_id, "timezone": doctor["timezone"], "from": start.isoformat(), "to": end.isoformat(),
            "booking_window_ends": last_day.isoformat(),
            "slots": items, "days": slot_query.group_by_day(items, first, end) if first <= end else [],
            "full_slots": full, "full_days": slot_query.group_by_day(full, first, end) if first <= end else [],
            "consultation_types": type_names}
    if single:
        body["date"] = start.isoformat()
    return 200, body
