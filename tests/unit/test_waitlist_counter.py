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
    return sorted(counter(store, patient)[wl.WAITLISTS_ATTR])


def put_old_layout_counter(store, patient, slots, version=7):
    """A counter written by the previous version of the code: one w#<slot_id> attribute per waitlist."""
    store.queue.items[(f"COUNT#{patient}", wl.COUNTER_SORT)] = {
        "slot_id": f"COUNT#{patient}", "patient_id": wl.COUNTER_SORT, "version": version,
        **{wl.SLOT_PREFIX + slot: wl.epoch(END) for slot in slots}}
    for slot in slots:
        store.queue.put_item(Item={"slot_id": slot, "patient_id": patient, "entry_id": "e", "status": wl.WAITING,
                                   "joined_at": "2026-12-01", "expire_time": wl.epoch(END)})


@pytest.fixture
def store():
    return make_deps().waitlist


def test_the_counter_item_has_one_waitlists_map(store):
    join(store, "P101", "S101", ends=NOW + timedelta(hours=1))
    join(store, "P101", "S102", ends=NOW + timedelta(hours=2))

    assert store.queue.items[("COUNT#P101", "#counter")] == {
        "slot_id": "COUNT#P101", "patient_id": "#counter", "version": 2,
        "waitlists": {"S101": wl.epoch(NOW + timedelta(hours=1)), "S102": wl.epoch(NOW + timedelta(hours=2))}}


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


# ----------------------------------------------------------------------------- the old layout (w#<slot> attributes)
def test_an_old_layout_counter_is_still_counted_and_converted_by_the_next_join(store):
    put_old_layout_counter(store, "p1", ["a", "b", "c", "d"])

    assert join(store, "p1", "e") is True  # the fifth place

    item = counter(store, "p1")
    assert sorted(item[wl.WAITLISTS_ATTR]) == ["a", "b", "c", "d", "e"]
    assert not any(name.startswith(wl.SLOT_PREFIX) for name in item), "the w#... attributes were removed"
    assert item["version"] == 8
    with pytest.raises(wl.WaitlistFull):
        join(store, "p1", "f")


def test_an_old_layout_counter_is_converted_by_a_leave_that_does_not_lose_the_others(store):
    put_old_layout_counter(store, "p1", ["a", "b", "c"])

    store.remove("b", "p1")  # an old-layout counter still works for a leave ...
    assert [k for k in counter(store, "p1") if k.startswith(wl.SLOT_PREFIX)] == ["w#a", "w#c"]

    assert join(store, "p1", "d") is True  # ... and the next join converts it
    assert sorted(counter(store, "p1")[wl.WAITLISTS_ATTR]) == ["a", "c", "d"]


def test_migrate_counters_converts_every_old_counter_once(store):
    put_old_layout_counter(store, "p1", ["a", "b"])
    put_old_layout_counter(store, "p2", ["c"])
    join(store, "p3", "x")  # already in the new layout
    store.queue.put_item(Item={"slot_id": "a", "patient_id": "p9", "entry_id": "e", "status": wl.WAITING})  # a normal row

    assert store.migrate_counters(NOW) == 2
    assert store.migrate_counters(NOW) == 0  # running it again changes nothing

    assert counter(store, "p1")[wl.WAITLISTS_ATTR] == {"a": wl.epoch(END), "b": wl.epoch(END)}
    assert counter(store, "p2")[wl.WAITLISTS_ATTR] == {"c": wl.epoch(END)}
    assert sorted(counter(store, "p3")[wl.WAITLISTS_ATTR]) == ["x"]
    assert not [k for k in counter(store, "p1") if k.startswith(wl.SLOT_PREFIX)]
    assert store.waitlist_count("p1", NOW) == 2


def test_migrate_counters_drops_waitlists_whose_slot_has_ended(store):
    put_old_layout_counter(store, "p1", ["a"])
    store.queue.items[("COUNT#p1", wl.COUNTER_SORT)]["w#gone"] = wl.epoch(NOW - timedelta(hours=1))

    store.migrate_counters(NOW)

    assert sorted(counter(store, "p1")[wl.WAITLISTS_ATTR]) == ["a"]
