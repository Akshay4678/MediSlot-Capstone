"""Doctor portal (/doctor/*): profile + photo, consultation types, weekly availability,
blackout dates and the day / week schedule. Every action goes through the REST API."""

from datetime import date, datetime, timedelta

import requests
from flask import Blueprint, flash, redirect, render_template, request, url_for

from web import api_client
from web.api_client import ApiError
from web.portals.common import add_auth_routes, role_required


bp = Blueprint(
    "doctor",
    __name__,
    url_prefix="/doctor",
)

add_auth_routes(bp, "doctor")


DAYS = [
    (1, "Monday"),
    (2, "Tuesday"),
    (3, "Wednesday"),
    (4, "Thursday"),
    (5, "Friday"),
    (6, "Saturday"),
    (7, "Sunday"),
]


TIMEZONES = [
    "Asia/Kolkata",
    "Asia/Dubai",
    "Asia/Singapore",
    "Europe/London",
    "Europe/Berlin",
    "America/New_York",
    "America/Chicago",
    "America/Los_Angeles",
    "Australia/Sydney",
    "UTC",
]


PHOTO_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _profile_or_none():
    try:
        return api_client.call(
            "GET",
            "/doctors/me",
        )["profile"]

    except ApiError as exc:
        if exc.status == 404:
            return None

        raise


def _need_profile():
    flash(
        "Please complete your profile first.",
        "error",
    )

    return redirect(
        url_for("doctor.profile")
    )


@bp.errorhandler(ApiError)
def _api_error(exc):

    if (
        exc.status == 409
        and exc.code == "PROFILE_REQUIRED"
    ):
        return _need_profile()

    flash(
        exc.message,
        "error",
    )

    return redirect(
        url_for("doctor.home")
    )


# ------------------------------------------------------------------ home

@bp.route("/", endpoint="home")
@role_required("doctor")
def home():

    profile = _profile_or_none()

    if profile is None:
        return _need_profile()

    today = api_client.call(
        "GET",
        "/doctors/me/schedule",
    )

    return render_template(
        "doctor/home.html",
        profile=profile,
        today=today,
    )


# ---------------------------------------------------------------- profile

@bp.route(
    "/profile",
    methods=["GET", "POST"],
    endpoint="profile",
)
@role_required("doctor")
def profile():

    editing = False

    if request.method == "POST":

        # The page is read-only until the doctor clicks "Edit profile", which is the only
        # thing that sends this flag. A save without it changes nothing.
        if request.form.get("editing") != "1":
            flash(
                "Click Edit profile before changing your details.",
                "error",
            )

            return redirect(
                url_for("doctor.profile")
            )

        body = {
            k: request.form.get(k, "").strip()
            for k in (
                "first_name",
                "last_name",
                "licence_number",
                "hospital_id",
                "specialisation_id",
                "experience_years",
                "qualifications",
                "timezone",
            )
        }

        body = {
            k: v
            for k, v in body.items()
            if v != "" or k == "qualifications"
        }

        try:

            api_client.call(
                "PUT",
                "/doctors/me",
                body,
            )

            flash(
                "Profile saved.",
                "success",
            )

            return redirect(
                url_for("doctor.profile")
            )

        except ApiError as exc:
            flash(
                exc.message,
                "error",
            )

        # A rejected save stays in edit mode so the doctor can correct the values.
        current = body
        editing = True

    else:
        current = _profile_or_none() or {}

        # A doctor who has no profile yet has nothing to view, so the form starts editable.
        editing = not current.get("doctor_id")

    return render_template(
        "doctor/profile.html",
        p=current,
        editing=editing,
        hospitals=api_client.call(
            "GET",
            "/hospitals",
        )["items"],
        specialisations=api_client.call(
            "GET",
            "/specialisations",
        )["items"],
        timezones=TIMEZONES,
    )


# -------------------------------------------------------------- profile photo

@bp.route(
    "/profile/photo",
    methods=["POST"],
    endpoint="photo",
)
@role_required("doctor")
def photo():

    upload = request.files.get("photo")

    if not upload or not upload.filename:
        flash(
            "Choose an image to upload.",
            "error",
        )

        return redirect(
            url_for("doctor.profile")
        )

    content_type = (
        upload.mimetype or ""
    ).lower()

    if content_type not in PHOTO_TYPES:
        flash(
            "Photos must be JPEG, PNG or WebP.",
            "error",
        )

        return redirect(
            url_for("doctor.profile")
        )

    data = upload.read()

    grant = api_client.call(
        "POST",
        "/doctors/me/photo",
        {
            "content_type": content_type,
        },
    )

    if len(data) > grant["max_bytes"]:
        flash(
            f"The photo is too large "
            f"(maximum {grant['max_bytes'] // (1024 * 1024)} MB).",
            "error",
        )

        return redirect(
            url_for("doctor.profile")
        )

    try:
        result = requests.post(
            grant["upload"]["url"],
            data=grant["upload"]["fields"],
            files={
                "file": (
                    upload.filename,
                    data,
                    content_type,
                )
            },
            timeout=(3.05, 30),
        )

    except requests.RequestException:
        flash(
            "The photo could not be uploaded. Please try again.",
            "error",
        )

        return redirect(
            url_for("doctor.profile")
        )

    success = result.status_code in (
        200,
        201,
        204,
    )

    flash(
        "Photo uploaded."
        if success
        else "The photo upload was rejected.",
        "success"
        if success
        else "error",
    )

    return redirect(
        url_for("doctor.profile")
    )


# ------------------------------------------------------- consultation types

@bp.route(
    "/consultation-types",
    methods=["GET", "POST"],
    endpoint="types",
)
@role_required("doctor")
def types():

    if request.method == "POST":

        action = request.form.get("action")

        try:

            if action == "create":

                api_client.call(
                    "POST",
                    "/doctors/me/consultation-types",
                    {
                        "type_name": request.form.get(
                            "type_name",
                            "",
                        ),
                        "fee": request.form.get(
                            "fee",
                            "",
                        ),
                    },
                )

                flash(
                    "Consultation type added.",
                    "success",
                )

            elif action == "update":

                api_client.call(
                    "PUT",
                    f"/doctors/me/consultation-types/"
                    f"{request.form.get('id', '')}",
                    {
                        "fee": request.form.get(
                            "fee",
                            "",
                        ),
                    },
                )

                flash(
                    "Fee updated.",
                    "success",
                )

            elif action == "delete":

                api_client.call(
                    "DELETE",
                    f"/doctors/me/consultation-types/"
                    f"{request.form.get('id', '')}",
                )

                flash(
                    "Consultation type deleted.",
                    "success",
                )

        except ApiError as exc:
            flash(
                exc.message,
                "error",
            )

        return redirect(
            url_for("doctor.types")
        )

    data = api_client.call(
        "GET",
        "/doctors/me/consultation-types",
    )

    # Remove consultation types that this doctor already owns.
    # Comparison is case-insensitive.
    existing = {
        str(item["type_name"])
        .strip()
        .lower()
        for item in data["items"]
    }

    data["allowed_types"] = [
        item
        for item in data.get("allowed_types", [])
        if str(item["type_name"])
        .strip()
        .lower()
        not in existing
    ]

    return render_template(
        "doctor/types.html",
        **data,
    )


# -------------------------------------------------------------- availability
def _flash_skipped(skipped):
    """Tell the doctor which new slots were NOT created because they would overlap a slot that is already booked."""
    if not skipped:
        return
    shown = [f"{s['date']} {s['start_time']}-{s['end_time']} (overlaps the booked {s['overlaps_start']}-{s['overlaps_end']}"
             f"{' ' + s['overlaps_type'] if s.get('overlaps_type') else ''})" for s in skipped[:8]]
    more = f" and {len(skipped) - 8} more" if len(skipped) > 8 else ""
    flash(f"{len(skipped)} new slot(s) were not created because they overlap a booked slot, which stays as it is: "
          f"{'; '.join(shown)}{more}. Cancel the booked slot from the schedule if you want to free that time.", "info")



def _rows_from_form(form):

    rows = []

    for i in range(
        int(
            form.get(
                "row_count",
                "0",
            )
            or 0
        )
    ):

        rows.append(
            {
                "availability_id": form.get(
                    f"p{i}_id"
                )
                or None,

                "consultation_type_id": form.get(
                    f"p{i}_type",
                    "",
                ),

                "day_of_week": form.get(
                    f"p{i}_day",
                    "",
                ),

                "start_time": form.get(
                    f"p{i}_start",
                    "",
                ),

                "end_time": form.get(
                    f"p{i}_end",
                    "",
                ),

                "capacity": form.get(
                    f"p{i}_capacity",
                    "",
                )
                or "1",

                "remove": (
                    form.get(
                        f"p{i}_remove"
                    )
                    == "on"
                ),
            }
        )

    return rows


@bp.route(
    "/availability",
    methods=["GET", "POST"],
    endpoint="availability",
)
@role_required("doctor")
def availability():

    types_data = api_client.call(
        "GET",
        "/doctors/me/consultation-types",
    )["items"]

    rows = None

    if request.method == "POST":

        rows = _rows_from_form(
            request.form
        )

        patterns = []

        for r in rows:

            if r["remove"]:
                continue

            if not (
                r["consultation_type_id"]
                and r["start_time"]
                and r["end_time"]
                and r["day_of_week"]
            ):
                continue

            item = {
                "consultation_type_id": r[
                    "consultation_type_id"
                ],
                "day_of_week": r[
                    "day_of_week"
                ],
                "start_time": r[
                    "start_time"
                ],
                "end_time": r[
                    "end_time"
                ],
                "capacity": r[
                    "capacity"
                ],
            }

            if r["availability_id"]:
                item["availability_id"] = (
                    r["availability_id"]
                )

            patterns.append(item)

        try:

            result = api_client.call(
                "PUT",
                "/doctors/me/availability",
                {
                    "patterns": patterns
                },
            )

            flash(
                f"Availability saved. "
                f"{result['slots']['created']} slot(s) created "
                f"in the next "
                f"{result['slots']['window_days']} days.",
                "success",
            )
            _flash_skipped(result["slots"].get("skipped_overlapping") or [])

            return redirect(
                url_for("doctor.availability")
            )

        except ApiError as exc:
            flash(
                exc.message,
                "error",
            )

    saved = api_client.call(
        "GET",
        "/doctors/me/availability",
    )

    if rows is None:
        rows = [
            dict(
                p,
                remove=False,
                day_of_week=str(
                    p["day_of_week"]
                ),
            )
            for p in saved["patterns"]
        ]

    rows = rows + [
        {
            "availability_id": None,
            "consultation_type_id": "",
            "day_of_week": "",
            "start_time": "",
            "end_time": "",
            "capacity": "1",
            "remove": False,
        }
        for _ in range(3)
    ]

    return render_template(
        "doctor/availability.html",
        rows=rows,
        types=types_data,
        days=DAYS,
        timezone=saved["timezone"],
        camp_cap=saved.get("health_camp_capacity")
        or {"min": 2, "max": 10, "default": 5},
    )


# ---------------------------------------------------------------- blackouts

def _booked_on(day):
    """Patients already booked on a date, for the blackout confirmation panel."""
    data = api_client.call(
        "GET",
        "/doctors/me/schedule",
        params={"date": day},
    )
    booked = []
    for slot in data.get("slots", []):
        for appt in slot.get("appointments", []):
            booked.append(
                {
                    "time": slot["start_time"],
                    "type_name": slot["type_name"],
                    "patient_name": appt["patient_name"],
                }
            )
    return booked


@bp.route(
    "/blackouts",
    methods=["GET", "POST"],
    endpoint="blackouts",
)
@role_required("doctor")
def blackouts():

    pending = None

    if request.method == "POST":

        try:

            if request.form.get("action") == "delete":

                api_client.call(
                    "DELETE",
                    f"/doctors/me/blackouts/"
                    f"{request.form.get('id', '')}",
                )

                flash(
                    "Blackout removed.",
                    "success",
                )

            else:

                payload = {
                    "blackout_date": request.form.get(
                        "blackout_date",
                        "",
                    ),
                    "reason": request.form.get(
                        "reason",
                        "",
                    ),
                }

                choice = request.form.get(
                    "existing_bookings",
                    "",
                )

                if choice in ("keep", "cancel"):
                    payload["existing_bookings"] = choice

                result = api_client.call(
                    "POST",
                    "/doctors/me/blackouts",
                    payload,
                )

                if choice == "cancel":
                    parts = [
                        f"Blackout added; {result.get('slots_removed', result['slots_blocked'])} slot(s) removed "
                        f"and {result.get('appointments_cancelled', 0)} appointment(s) cancelled/refunded."
                    ]
                else:
                    parts = [
                        f"Blackout added; "
                        f"{result['slots_blocked']} slot(s) blocked "
                        f"(no new bookings)."
                    ]

                if result.get("appointments_kept"):
                    parts.append(
                        f"{result['appointments_kept']} "
                        f"existing appointment(s) were kept."
                    )

                flash(
                    " ".join(parts),
                    "success",
                )

        except ApiError as exc:

            if exc.code == "BLACKOUT_HAS_BOOKINGS":

                # Ask the doctor to confirm; patients who are already booked keep their appointments.
                day = request.form.get("blackout_date", "")

                try:
                    appointments = _booked_on(day)
                except ApiError:
                    appointments = []

                pending = {
                    "blackout_date": day,
                    "reason": request.form.get("reason", ""),
                    "message": exc.message,
                    "appointments": appointments,
                }

            else:

                flash(
                    exc.message,
                    "error",
                )

        if pending is None:

            return redirect(
                url_for("doctor.blackouts")
            )

    return render_template(
        "doctor/blackouts.html",
        pending=pending,
        **api_client.call(
            "GET",
            "/doctors/me/blackouts",
        ),
    )


# ---------------------------------------------------------------- schedule

@bp.route(
    "/schedule",
    endpoint="schedule",
)
@role_required("doctor")
def schedule():

    view = (
        "week"
        if request.args.get("view") == "week"
        else "day"
    )

    try:
        chosen = date.fromisoformat(
            request.args.get("date", "")
        )
    except ValueError:
        chosen = None

    if view == "week":

        anchor = (
            chosen
            or datetime.utcnow().date()
        )

        start = anchor - timedelta(
            days=anchor.weekday()
        )

        data = api_client.call(
            "GET",
            "/doctors/me/schedule",
            params={
                "from": start.isoformat(),
                "to": (
                    start + timedelta(days=6)
                ).isoformat(),
            },
        )

        calendar_data = data

        step = timedelta(days=7)

    else:

        data = api_client.call(
            "GET",
            "/doctors/me/schedule",
            params=(
                {
                    "date": chosen.isoformat()
                }
                if chosen
                else None
            ),
        )

        anchor = date.fromisoformat(
            data["date"]
        )

        week_start = (
            anchor
            - timedelta(days=anchor.weekday())
        )

        # Fetch the whole week as well so the day view
        # still has a useful calendar at the top.
        calendar_data = api_client.call(
            "GET",
            "/doctors/me/schedule",
            params={
                "from": week_start.isoformat(),
                "to": (
                    week_start
                    + timedelta(days=6)
                ).isoformat(),
            },
        )

        step = timedelta(days=1)

    return render_template(
        "doctor/schedule.html",
        data=data,
        calendar_data=calendar_data,
        view=view,
        anchor=anchor.isoformat(),
        prev_date=(
            anchor - step
        ).isoformat(),
        next_date=(
            anchor + step
        ).isoformat(),
    )

# ---------------------------------------------------------------- Milestone 5: appointments and slot cancellation
@bp.route("/appointments", endpoint="appointments")
@role_required("doctor")
def appointments():
    try:
        offset = max(0, int(request.args.get("offset", "0")))
    except ValueError:
        offset = 0
    page_size = 15
    params = {"limit": page_size, "offset": offset}
    for name in ("from", "to", "status"):
        if request.args.get(name):
            params[name] = request.args[name].strip()
    data = api_client.call("GET", "/doctors/me/appointments", params=params)
    return render_template("doctor/appointments.html", data=data, offset=offset, page_size=page_size,
                           filters={k: request.args.get(k, "") for k in ("from", "to", "status")})


@bp.route("/slots/cancel", methods=["POST"], endpoint="cancel_slot")
@role_required("doctor")
def cancel_slot():
    body = {"slot_id": request.form.get("slot_id", "").strip()}
    reason = request.form.get("reason", "").strip()
    if reason:
        body["reason"] = reason
    back = request.form.get("date", "")
    try:
        data = api_client.call("POST", "/doctors/me/slots/cancel", body)
        flash(f"Slot cancelled. {data['cancelled_appointments']} appointment(s) refunded in full "
              f"(₹{data['refunds_total']:.2f}).", "success")
    except ApiError as exc:
        flash(exc.message, "error")
    return redirect(url_for("doctor.schedule", date=back) if back else url_for("doctor.schedule"))


@bp.route("/appointments/<appointment_id>/attendance", methods=["POST"], endpoint="attendance")
@role_required("doctor")
def attendance(appointment_id):
    """Record what happened: the patient was seen (complete) or did not come (no-show, fee kept, slot closed)."""
    outcome = request.form.get("outcome", "")
    if outcome not in ("no-show", "complete"):
        flash("Choose Attended or No-show.", "error")
    else:
        try:
            data = api_client.call("POST", f"/doctors/me/appointments/{appointment_id}/{outcome}")
            if outcome == "no-show":
                flash("Marked as a no-show. The fee is kept" + (" and the slot is closed." if data.get("slot_closed") else "."),
                      "success")
            else:
                flash("Marked as attended.", "success")
        except ApiError as exc:
            flash(exc.message, "error")
    back = request.form.get("date", "")
    if request.form.get("next") == "appointments":
        return redirect(url_for("doctor.appointments"))
    if request.form.get("next") == "home":
        return redirect(url_for("doctor.home"))
    return redirect(url_for("doctor.schedule", date=back) if back else url_for("doctor.schedule"))
