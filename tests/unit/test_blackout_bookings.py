"""Blackout date with patients already booked: keep, and no new bookings either way.

Runs the real SQL of application.doctor_api.blackouts / slot_materialiser.core against an in-memory
SQLite database (the statements used are portable apart from a few MySQL spellings translated below).
"""

import sqlite3
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from application.common.api import ApiError
from application.doctor_api import blackouts
from application.slot_materialiser import core

DOCTOR = "d1"
DAY = date.today() + timedelta(days=3)

SCHEMA = """
CREATE TABLE blackout_dates (blackout_id TEXT PRIMARY KEY, doctor_id TEXT, blackout_date TEXT, reason TEXT,
                             UNIQUE (doctor_id, blackout_date));
CREATE TABLE materialised_slots (slot_id TEXT PRIMARY KEY, doctor_id TEXT, consultation_type_id TEXT, "date" TEXT,
                                 start_time TEXT, start_utc TEXT, capacity INT, booked_count INT, status TEXT);
CREATE TABLE appointments (appointment_id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, slot_id TEXT,
                           consultation_type_id TEXT, status TEXT, notes TEXT, fee_amount REAL DEFAULT 300,
                           created_at TEXT DEFAULT CURRENT_TIMESTAMP, cancelled_at TEXT, cancellation_reason TEXT);
CREATE TABLE refund_ledger (refund_id TEXT PRIMARY KEY, appointment_id TEXT UNIQUE, refund_amount REAL,
                            refund_percentage REAL, fee_amount REAL, refund_tier TEXT, refund_status TEXT);
CREATE TABLE doctor_consultation_types (doctor_id TEXT, consultation_type_id TEXT, fee REAL);
"""


class Cursor:
    def __init__(self, conn):
        self._c = conn.cursor()
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @staticmethod
    def _sql(sql):
        sql = sql.replace("%s", "?").replace("`", '"').replace(" FOR UPDATE", "")
        return sql

    @staticmethod
    def _arg(v):
        if isinstance(v, datetime):
            return v.isoformat(sep=" ")
        if isinstance(v, date):
            return v.isoformat()
        if isinstance(v, Decimal):
            return float(v)
        return v

    def execute(self, sql, params=()):
        self._c.execute(self._sql(sql), [self._arg(v) for v in params])
        self.rowcount = self._c.rowcount

    def fetchone(self):
        row = self._c.fetchone()
        return dict(zip([d[0] for d in self._c.description], row)) if row else None

    def fetchall(self):
        cols = [d[0] for d in self._c.description]
        return [dict(zip(cols, r)) for r in self._c.fetchall()]


class Conn:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(SCHEMA)

    def cursor(self):
        return Cursor(self.db)

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def q(self, sql, *params):
        return self.db.execute(sql, params).fetchall()


def make_slot(conn, slot_id, capacity, booked, start_hour=10, day=DAY, status=None):
    start_utc = datetime(day.year, day.month, day.day, start_hour) if day > date.today() else \
        datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=start_hour)
    status = status or ("FULL" if booked >= capacity else "OPEN")
    conn.db.execute("INSERT INTO materialised_slots VALUES (?,?,?,?,?,?,?,?,?)",
                    (slot_id, DOCTOR, "t1", day.isoformat(), "10:00", start_utc.isoformat(sep=" "), capacity, booked, status))
    for n in range(booked):
        conn.db.execute(
            "INSERT INTO appointments (appointment_id, patient_id, doctor_id, slot_id, consultation_type_id, status) "
            "VALUES (?,?,?,?,?,?)",
            (f"{slot_id}-a{n}", f"p{n}", DOCTOR, slot_id, "t1", "CONFIRMED"))


@pytest.fixture
def conn():
    c = Conn()
    c.db.execute("INSERT INTO doctor_consultation_types VALUES (?,?,?)", (DOCTOR, "t1", 300.0))
    make_slot(c, "camp", capacity=5, booked=2, start_hour=9)      # partly booked Health Camp slot
    make_slot(c, "single", capacity=1, booked=1, start_hour=11)   # fully booked single-seat slot
    make_slot(c, "empty", capacity=1, booked=0, start_hour=12)    # nobody booked
    return c


def ctx_for(conn, **body):
    doctor = {"doctor_id": DOCTOR, "timezone": "UTC"}
    deps = body.pop("_deps", None)
    return SimpleNamespace(conn=conn, deps=deps, body=dict({"blackout_date": DAY.isoformat(), "reason": "Leave"}, **body),
                           doctor=lambda: doctor)


def statuses(conn):
    return dict(conn.q("SELECT slot_id, status FROM materialised_slots"))


def test_bookings_present_and_no_choice_is_refused_and_changes_nothing(conn):
    with pytest.raises(ApiError) as exc:
        blackouts.create(ctx_for(conn))

    assert exc.value.status == 409 and exc.value.code == "BLACKOUT_HAS_BOOKINGS"
    assert conn.q("SELECT COUNT(*) FROM blackout_dates")[0][0] == 0
    assert statuses(conn) == {"camp": "OPEN", "single": "FULL", "empty": "OPEN"}


def test_keep_closes_every_slot_but_leaves_the_appointments_confirmed(conn):
    status, body = blackouts.create(ctx_for(conn, existing_bookings="keep"))

    assert status == 201
    assert body["appointments_kept"] == 3
    # The partly booked camp slot is closed too, so no new patient can book it.
    assert statuses(conn) == {"camp": "BLOCKED", "single": "BLOCKED", "empty": "BLOCKED"}
    assert conn.q("SELECT COUNT(*) FROM appointments WHERE status = 'CONFIRMED'")[0][0] == 3
    assert conn.q("SELECT booked_count FROM materialised_slots WHERE slot_id = 'camp'")[0][0] == 2


def test_day_without_bookings_needs_no_choice(conn):
    conn.db.execute("DELETE FROM appointments")
    conn.db.execute("UPDATE materialised_slots SET booked_count = 0, status = 'OPEN'")

    status, body = blackouts.create(ctx_for(conn))

    assert status == 201 and body["slots_blocked"] == 3 and body["slots_with_bookings"] == 0


def test_invalid_choice_is_rejected(conn):
    with pytest.raises(ApiError) as exc:
        blackouts.create(ctx_for(conn, existing_bookings="delete"))

    assert exc.value.status == 400


def test_other_days_and_other_doctors_are_untouched(conn):
    make_slot(conn, "next-day", capacity=1, booked=1, day=DAY + timedelta(days=1))
    conn.db.execute("UPDATE materialised_slots SET doctor_id = 'other' WHERE slot_id = 'single'")
    conn.db.execute("UPDATE appointments SET doctor_id = 'other' WHERE slot_id = 'single'")

    blackouts.create(ctx_for(conn, existing_bookings="keep"))

    assert statuses(conn)["next-day"] == "FULL" and statuses(conn)["single"] == "FULL"


def test_block_date_returns_slots_closed_and_how_many_had_bookings(conn):
    assert core.block_date(conn, DOCTOR, DAY) == (3, 2)


class _NoopWaitlist:
    def close_slot(self, slot_id):
        return 0


class _NoopSlots:
    def release(self, slot_id, count=1):
        return None


class _NoopMetrics:
    def put(self, *args, **kwargs):
        return None


class _NoopEvents:
    def publish(self, *args, **kwargs):
        return None


def test_cancel_all_slots_adds_blackout_cancels_appointments_clears_slots(conn):
    deps = SimpleNamespace(waitlist=_NoopWaitlist(), slots=_NoopSlots(), metrics=_NoopMetrics(), events=_NoopEvents())

    status, body = blackouts.create(ctx_for(conn, existing_bookings="cancel", _deps=deps))

    assert status == 201
    assert body["appointments_cancelled"] == 3
    assert body["slots_removed"] == 3
    assert conn.q("SELECT COUNT(*) FROM blackout_dates")[0][0] == 1
    assert conn.q("SELECT COUNT(*) FROM materialised_slots")[0][0] == 0
    assert conn.q("SELECT COUNT(*) FROM appointments WHERE status = 'CANCELLED_BY_DOCTOR'")[0][0] == 3


def test_cancel_choice_on_a_day_without_bookings_removes_the_slots_and_adds_the_blackout(conn):
    conn.db.execute("DELETE FROM appointments")
    conn.db.execute("UPDATE materialised_slots SET booked_count = 0, status = 'OPEN'")
    deps = SimpleNamespace(waitlist=_NoopWaitlist(), slots=_NoopSlots(), metrics=_NoopMetrics(), events=_NoopEvents())

    status, body = blackouts.create(ctx_for(conn, existing_bookings="cancel", _deps=deps))

    assert status == 201
    assert body["appointments_cancelled"] == 0 and body["slots_removed"] == 3
    assert conn.q("SELECT COUNT(*) FROM materialised_slots")[0][0] == 0
    assert conn.q("SELECT COUNT(*) FROM blackout_dates")[0][0] == 1


def test_cancel_choice_leaves_other_days_and_other_doctors_alone(conn):
    make_slot(conn, "next-day", capacity=1, booked=1, day=DAY + timedelta(days=1))
    conn.db.execute("UPDATE materialised_slots SET doctor_id = 'other' WHERE slot_id = 'single'")
    conn.db.execute("UPDATE appointments SET doctor_id = 'other' WHERE slot_id = 'single'")
    deps = SimpleNamespace(waitlist=_NoopWaitlist(), slots=_NoopSlots(), metrics=_NoopMetrics(), events=_NoopEvents())

    blackouts.create(ctx_for(conn, existing_bookings="cancel", _deps=deps))

    assert set(statuses(conn)) == {"next-day", "single"}
    assert conn.q("SELECT COUNT(*) FROM appointments WHERE status = 'CONFIRMED'")[0][0] == 2

