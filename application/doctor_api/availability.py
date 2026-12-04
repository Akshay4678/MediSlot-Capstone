"""Weekly availability patterns: GET/PUT /doctors/me/availability.

PUT replaces the whole weekly schedule. Items that carry an existing availability_id are
updated in place (their slots keep the same ids); others are new; patterns that are not
mentioned are removed. Slots in the rolling window are then rebuilt (application/doctor_api/reconcile.py): unbooked
times are regenerated; booked slots are kept exactly as they are and a new slot that would overlap one is skipped
and reported (`skipped_overlapping`). A change of availability never cancels an appointment.
"""

import logging

from application.common import rules
from application.common.api import ApiError, fmt_time, new_id, parse_hhmm, require_uuid
from application.doctor_api import reconcile

log = logging.getLogger()

MAX_PATTERNS = 50

DAY_NAMES = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
    7: "Sunday",
}


def _minutes(t):
    return t.hour * 60 + t.minute


def _fetch(cur, doctor_id):
    cur.execute(
        "SELECT ap.availability_id, ap.consultation_type_id, ct.type_name, ct.duration_minutes, "
        "       ap.day_of_week, ap.start_time, ap.end_time, ap.capacity, ap.is_active "
        "FROM availability_patterns ap "
        "JOIN consultation_types ct "
        "ON ct.consultation_type_id = ap.consultation_type_id "
        "WHERE ap.doctor_id = %s "
        "ORDER BY ap.day_of_week, ap.start_time",
        (doctor_id,),
    )

    return [
        {
            "availability_id": r["availability_id"],
            "consultation_type_id": r["consultation_type_id"],
            "type_name": r["type_name"],
            "duration_minutes": int(r["duration_minutes"]),
            "day_of_week": int(r["day_of_week"]),
            "day_name": DAY_NAMES[int(r["day_of_week"])],
            "start_time": fmt_time(r["start_time"]),
            "end_time": fmt_time(r["end_time"]),
            "capacity": int(r["capacity"]),
            "is_active": bool(r["is_active"]),
        }
        for r in cur.fetchall()
    ]


def get(ctx):
    doctor = ctx.doctor()

    with ctx.conn.cursor() as cur:
        patterns = _fetch(cur, doctor["doctor_id"])

    low, high = rules.health_camp_capacity_bounds()

    return 200, {
        "timezone": doctor["timezone"],
        "patterns": patterns,
        "health_camp_capacity": {"min": low, "max": high, "default": min(max(5, low), high)},
    }


def validate(items, types_by_id, existing_ids):
    """Validate and normalise the submitted patterns (pure function, unit-tested)."""

    if not isinstance(items, list):
        raise ApiError(
            400,
            "INVALID_FIELD",
            "patterns must be a list.",
        )

    if len(items) > MAX_PATTERNS:
        raise ApiError(
            400,
            "TOO_MANY_PATTERNS",
            f"At most {MAX_PATTERNS} patterns are allowed.",
        )

    clean = []
    seen_ids = set()

    for index, item in enumerate(items, start=1):
        label = f"patterns[{index}]"

        if not isinstance(item, dict):
            raise ApiError(
                400,
                "INVALID_FIELD",
                f"{label} must be an object.",
            )

        type_id = require_uuid(
            item.get("consultation_type_id"),
            f"{label}.consultation_type_id",
        )

        ctype = types_by_id.get(type_id)

        if not ctype:
            raise ApiError(
                400,
                "UNKNOWN_CONSULTATION_TYPE",
                f"{label}: consultation type not found among your types.",
            )

        try:
            day = int(item.get("day_of_week"))
        except (TypeError, ValueError):
            day = 0

        if not 1 <= day <= 7:
            raise ApiError(
                400,
                "INVALID_DAY",
                f"{label}.day_of_week must be 1 (Monday) to 7 (Sunday).",
            )

        start = parse_hhmm(
            item.get("start_time"),
            f"{label}.start_time",
        )

        end = parse_hhmm(
            item.get("end_time"),
            f"{label}.end_time",
        )

        if _minutes(end) <= _minutes(start):
            raise ApiError(
                400,
                "INVALID_TIME_RANGE",
                f"{label}: end_time must be after start_time.",
            )

        if _minutes(end) - _minutes(start) < int(ctype["duration_minutes"]):
            raise ApiError(
                400,
                "WINDOW_TOO_SHORT",
                f"{label}: the window is shorter than one "
                f"{ctype['type_name']} ({ctype['duration_minutes']} min).",
            )

        # ------------------------------------------------------------
        # CAPACITY (seats per generated slot)
        # ------------------------------------------------------------
        #
        # Normal consultations always represent one patient (capacity 1).
        # A Health Camp Session lets the doctor choose how many people each
        # slot holds, between the configured minimum and maximum (default 2-10,
        # SSM rules/health-camp-min-capacity and rules/health-camp-max-capacity).
        # If the doctor leaves it empty, 5 seats (kept inside the allowed range) are used.
        # ------------------------------------------------------------

        if rules.is_health_camp(ctype["type_name"]):
            low, high = rules.health_camp_capacity_bounds()
            raw_capacity = item.get("capacity")
            if raw_capacity in (None, ""):
                capacity = min(max(5, low), high)
            else:
                if isinstance(raw_capacity, bool):
                    raise ApiError(400, "INVALID_CAPACITY", f"{label}: capacity must be a whole number.")
                try:
                    capacity = int(str(raw_capacity).strip())
                except (TypeError, ValueError):
                    raise ApiError(
                        400, "INVALID_CAPACITY", f"{label}: capacity must be a whole number.",
                    ) from None
                if not low <= capacity <= high:
                    raise ApiError(
                        400,
                        "INVALID_CAPACITY",
                        f"{label}: a Health Camp Session must have between {low} and {high} seats per slot.",
                    )
        else:
            capacity = 1

        availability_id = item.get("availability_id")

        if availability_id is not None:
            availability_id = require_uuid(
                availability_id,
                f"{label}.availability_id",
            )

            if availability_id not in existing_ids:
                raise ApiError(
                    400,
                    "UNKNOWN_AVAILABILITY",
                    f"{label}: availability_id does not belong to you.",
                )

            if availability_id in seen_ids:
                raise ApiError(
                    400,
                    "DUPLICATE_AVAILABILITY",
                    f"{label}: availability_id used twice.",
                )

            seen_ids.add(availability_id)

        clean.append(
            {
                "availability_id": availability_id,
                "consultation_type_id": type_id,
                "day_of_week": day,
                "start_time": start,
                "end_time": end,
                "capacity": capacity,
                "is_active": bool(item.get("is_active", True)),
            }
        )

    # A doctor cannot be in two places: patterns on the same weekday
    # must not overlap.
    for day in range(1, 8):
        day_items = sorted(
            (
                p
                for p in clean
                if p["day_of_week"] == day and p["is_active"]
            ),
            key=lambda p: p["start_time"],
        )

        for first, second in zip(day_items, day_items[1:]):
            if _minutes(second["start_time"]) < _minutes(first["end_time"]):
                raise ApiError(
                    400,
                    "OVERLAPPING_PATTERNS",
                    f"{DAY_NAMES[day]}: "
                    f"{first['start_time']:%H:%M}-{first['end_time']:%H:%M} "
                    f"overlaps "
                    f"{second['start_time']:%H:%M}-{second['end_time']:%H:%M}.",
                )

    return clean


def put(ctx):
    doctor = ctx.doctor()

    if "patterns" not in ctx.body:
        raise ApiError(
            400,
            "MISSING_FIELD",
            "patterns is required (use an empty list to clear the schedule).",
        )

    doctor_id = doctor["doctor_id"]

    with ctx.conn.cursor() as cur:
        cur.execute(
            "SELECT ct.consultation_type_id, ct.type_name, ct.duration_minutes "
            "FROM doctor_consultation_types dct "
            "JOIN consultation_types ct "
            "ON ct.consultation_type_id = dct.consultation_type_id "
            "WHERE dct.doctor_id = %s",
            (doctor_id,),
        )

        types_by_id = {
            r["consultation_type_id"]: r
            for r in cur.fetchall()
        }

        cur.execute(
            "SELECT availability_id "
            "FROM availability_patterns "
            "WHERE doctor_id = %s",
            (doctor_id,),
        )

        existing_ids = {
            r["availability_id"]
            for r in cur.fetchall()
        }

        try:
            patterns = validate(
                ctx.body["patterns"],
                types_by_id,
                existing_ids,
            )
        except ApiError as exc:
            log.info("AVAILABILITY_REJECTED code=%s doctor=%s message=%s", exc.code, doctor_id, exc.message)
            raise

        keep = [
            p["availability_id"]
            for p in patterns
            if p["availability_id"]
        ]

        if keep:
            cur.execute(
                f"DELETE FROM availability_patterns "
                f"WHERE doctor_id = %s "
                f"AND availability_id NOT IN "
                f"({', '.join(['%s'] * len(keep))})",
                [doctor_id] + keep,
            )
        else:
            cur.execute(
                "DELETE FROM availability_patterns "
                "WHERE doctor_id = %s",
                (doctor_id,),
            )

        for p in patterns:
            if p["availability_id"]:
                cur.execute(
                    "UPDATE availability_patterns "
                    "SET consultation_type_id = %s, "
                    "day_of_week = %s, "
                    "start_time = %s, "
                    "end_time = %s, "
                    "capacity = %s, "
                    "is_active = %s "
                    "WHERE availability_id = %s "
                    "AND doctor_id = %s",
                    (
                        p["consultation_type_id"],
                        p["day_of_week"],
                        p["start_time"],
                        p["end_time"],
                        p["capacity"],
                        p["is_active"],
                        p["availability_id"],
                        doctor_id,
                    ),
                )
            else:
                cur.execute(
                    "INSERT INTO availability_patterns "
                    "(availability_id, doctor_id, consultation_type_id, "
                    "day_of_week, start_time, end_time, capacity, is_active) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        new_id(),
                        doctor_id,
                        p["consultation_type_id"],
                        p["day_of_week"],
                        p["start_time"],
                        p["end_time"],
                        p["capacity"],
                        p["is_active"],
                    ),
                )

    # Unbooked future slots are rebuilt around the booked ones, which are never touched.
    log.info("AVAILABILITY_SAVED doctor=%s patterns=%d (rebuilding the unbooked slots)", doctor_id, len(patterns))
    summary = reconcile.rebuild(ctx.conn, doctor_id, doctor["timezone"])
    log.info("AVAILABILITY_SLOTS_REBUILT doctor=%s created=%s removed_unbooked=%s kept_booked=%s skipped_overlapping=%d",
             doctor_id, summary["inserted"], summary["removed_unbooked"], summary["kept_booked"], len(summary["skipped_overlapping"]))

    with ctx.conn.cursor() as cur:
        saved = _fetch(cur, doctor_id)

    return 200, {
        "timezone": doctor["timezone"],
        "patterns": saved,
        "slots": {
            "created": summary["inserted"],
            "removed_unbooked": summary["removed_unbooked"],
            "window_days": summary["window_days"],
            "kept_booked": summary["kept_booked"],
            "skipped_overlapping": summary["skipped_overlapping"],
        },
    }