"""The waitlist cap (5 per patient) is enforced by an atomic DynamoDB counter, not by the RDS lock or the GSI.

Each join is ONE transaction: "the counter is still at the version I read" + "counter gets this slot" +
"put the queue row". These tests use the in-memory table whose transactions are all-or-nothing and whose
expressions are really evaluated, so a wrong expression fails here.
"""

from datetime import timedelta

import pytest
from booking_support import NOW, make_deps, run_threads

from application.booking.errors import ContentionExceeded
from application.waitlist import store as wl

END = NOW + timedelta(days=3)
LIMIT = 5


def join(store, patient, slot, now=NOW, ends=END, limit=LIMIT):
    return store.join(slot, patient, f"entry-{slot}", now, ends, limit=limit)


def counter(store, patient):
    return store.queue.items[(f"COUNT#{patient}", wl.COUNTER_SORT)]


def slots_in_counter(store, patient):
    return sorted(k[len(wl.SLOT_PREFIX):] for k in counter(store, patient) if k.startswith(wl.SLOT_PREFIX))


@pytest.fixture
def store():
    return make_deps().waitlist


def test_a_patient_can_join_up_to_the_limit_and_no_further(store):
    assert [join(store, "p1", f"s{i}") for i in range(5)] == [True] * 5
    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "s5")
    assert slots_in_counter(store, "p1") == ["s0", "s1", "s2", "s3", "s4"]
    assert store.get_entry("s5", "p1") is None  # nothing was written for the refused join


def test_two_joins_at_the_same_moment_cannot_both_take_the_fifth_place(store):
    for i in range(4):
        join(store, "p1", f"s{i}")

    results = run_threads(8, lambda i: join(store, "p1", f"new-{i}"))

    assert sum(1 for r in results if r is True) == 1
    assert all(r is True or isinstance(r, wl.WaitlistFull) for r in results), results
    assert len(slots_in_counter(store, "p1")) == 5
    assert len(store.entries_for_patient("p1")) == 5


def test_many_concurrent_joins_never_exceed_the_limit(store):
    results = run_threads(12, lambda i: join(store, "p1", f"s{i}"))

    assert sum(1 for r in results if r is True) == LIMIT
    assert all(r is True or isinstance(r, (wl.WaitlistFull, ContentionExceeded)) for r in results), results
    assert len(slots_in_counter(store, "p1")) == LIMIT


def test_a_stale_patient_index_cannot_hide_waitlists(store, monkeypatch):
    """The eventually consistent patient-index may still show nothing right after a join: the cap must not care."""
    monkeypatch.setattr(store, "entries_for_patient", lambda *a, **k: [])
    for i in range(5):
        assert join(store, "p1", f"s{i}") is True
    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "s5")


def test_other_patients_are_not_limited_by_one_patients_waitlists(store):
    for i in range(5):
        join(store, "p1", f"s{i}")
    assert join(store, "p2", "s0") is True
    assert slots_in_counter(store, "p2") == ["s0"]


def test_joining_the_same_slot_twice_changes_nothing(store):
    assert join(store, "p1", "s0") is True
    before = dict(counter(store, "p1"))

    assert join(store, "p1", "s0") is False

    assert dict(counter(store, "p1")) == before  # the counter did not move: all-or-nothing
    assert len(store.entries_for_patient("p1")) == 1


def test_a_failed_queue_write_rolls_back_the_counter(store):
    """The counter write succeeds on its own but the queue row already exists: NOTHING may be written."""
    join(store, "p1", "s1")
    store.queue.put_item(Item={"slot_id": "s0", "patient_id": "p1", "entry_id": "x", "joined_at": "t", "status": "WAITING"})
    before = dict(counter(store, "p1"))

    assert join(store, "p1", "s0") is False

    assert dict(counter(store, "p1")) == before  # version and attributes are untouched
    assert slots_in_counter(store, "p1") == ["s1"]


def test_leaving_frees_a_place_and_is_safe_to_repeat(store):
    for i in range(5):
        join(store, "p1", f"s{i}")

    store.remove("s2", "p1")
    store.remove("s2", "p1")  # a second call (retry) is harmless

    assert store.get_entry("s2", "p1") is None
    assert slots_in_counter(store, "p1") == ["s0", "s1", "s3", "s4"]
    assert join(store, "p1", "s9") is True
    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "s10")


def test_leaving_without_a_counter_just_deletes_the_row_and_creates_nothing(store):
    store.queue.put_item(Item={"slot_id": "s0", "patient_id": "p1", "entry_id": "e", "status": wl.WAITING, "joined_at": "t"})

    store.remove("s0", "p1")
    store.remove("never-joined", "p1")  # no row and no counter: still fine

    assert store.get_entry("s0", "p1") is None
    assert ("COUNT#p1", wl.COUNTER_SORT) not in store.queue.items
    assert join(store, "p1", "s1") is True
    assert slots_in_counter(store, "p1") == ["s1"]


def test_a_waitlist_whose_slot_has_ended_stops_counting_and_is_cleaned_from_the_counter(store):
    """DynamoDB TTL removes finished queue rows silently, so the counter keeps its own end times."""
    for i in range(5):
        join(store, "p1", f"s{i}", ends=NOW + timedelta(hours=1 + i))
    later = NOW + timedelta(hours=3, minutes=30)  # s0, s1 and s2 are over by now

    assert join(store, "p1", "new", now=later, ends=later + timedelta(days=1)) is True

    assert slots_in_counter(store, "p1") == ["new", "s3", "s4"]  # the three finished ones were removed in the same write
    assert store.waitlist_count("p1", later) == 3


def test_rows_deleted_by_ttl_do_not_leave_the_patient_stuck(store):
    for i in range(5):
        join(store, "p1", f"s{i}", ends=NOW + timedelta(hours=1))
    for i in range(5):  # what DynamoDB's TTL does: the rows vanish, no code runs, the counter is not told
        store.queue.items.pop((f"s{i}", "p1"))
    later = NOW + timedelta(hours=2)

    assert join(store, "p1", "fresh", now=later, ends=later + timedelta(days=1)) is True
    assert slots_in_counter(store, "p1") == ["fresh"]


def test_waitlists_that_existed_before_the_counter_are_counted(store):
    """Rows created by the older code have no counter: the first join starts the counter from them."""
    for i in range(5):
        store.queue.put_item(Item={"slot_id": f"old{i}", "patient_id": "p1", "entry_id": "e", "status": wl.WAITING,
                                   "joined_at": f"2026-11-0{i + 1}", "expire_time": wl.epoch(END)})

    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "extra")

    # Leaving one of the old waitlists must not create an empty counter that hides the other four.
    store.remove("old0", "p1")
    assert store.get_entry("old0", "p1") is None
    assert join(store, "p1", "extra") is True
    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "another")
    assert slots_in_counter(store, "p1") == ["extra", "old1", "old2", "old3", "old4"]


def test_a_join_that_keeps_losing_to_other_changes_gives_up_cleanly(store, monkeypatch):
    """If the counter changes between every read and write, the join raises ContentionExceeded instead of looping."""
    join(store, "p1", "s0")
    real = store._counter_write

    def always_stale(patient_id, version, *args):
        return real(patient_id, version - 1, *args)  # the version we claim to have read is never the real one

    monkeypatch.setattr(store, "_counter_write", always_stale)
    monkeypatch.setattr("application.waitlist.store.time.sleep", lambda s: None)

    with pytest.raises(ContentionExceeded):
        join(store, "p1", "s1")
    assert store.get_entry("s1", "p1") is None
    assert slots_in_counter(store, "p1") == ["s0"]


def test_closing_a_slot_removes_every_waiting_patient_from_their_counters(store):
    join(store, "p1", "s0")
    join(store, "p2", "s0")
    join(store, "p1", "s1")

    store.close_slot("s0")

    assert slots_in_counter(store, "p1") == ["s1"]
    assert slots_in_counter(store, "p2") == []
