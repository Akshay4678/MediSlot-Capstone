"""DynamoDB storage for the waitlist (Milestone 6).

Two tables (created in infrastructure/cloudformation/booking-tables.yaml)

WaitlistTable   one item per waiting patient per slot
    partition key  slot_id
    sort key       patient_id            -> a patient can be in a slot's queue ONCE: the conditional
                                            put_item (attribute_not_exists) is the atomic duplicate check
    joined_at      ISO time with microseconds
    expire_time    DynamoDB TTL attribute: epoch seconds of the slot's END. When the slot is over nobody needs the
                   patient's waitlist row any more, so DynamoDB deletes it (TTL deletion can lag by up to a couple of
                   days, so reads also ignore rows whose expire_time has passed)
    status         WAITING | OFFERED     (a patient who left, accepted or lost an offer has no item)
    GSI order-index    slot_id + joined_at   -> the queue, ordered by join time (first in, first offered)
    GSI patient-index  patient_id + slot_id  -> "my waitlists" (display only: it is eventually consistent, so
                                                it is NOT used to enforce the at-most-5 rule)

    One COUNTER item per patient lives in the same table (slot_id = "COUNT#<patient_id>", patient_id = "#counter"):
        {"slot_id": "COUNT#P101", "patient_id": "#counter", "version": 3,
         "waitlists": {"S101": 1796787900, "S102": 1796791500, "S103": 1796795100}}
        version      N       bumped by every write (optimistic lock for joins)
        waitlists    M       one entry per waitlist the patient is in: slot_id -> epoch second the slot ends
    The cap of 5 is enforced by ONE TransactWriteItems: "counter is still at the version I read" + "write the
    counter with this slot added" + "put the queue row (conditionally)" succeed or fail TOGETHER, so two
    concurrent joins can never both take the fifth place and a lagging GSI can never hide a waitlist. Leaving,
    accepting an offer, an expired offer and closing a slot remove the queue row and the map entry in one
    transaction. The value is an END TIME, not a plain number, because DynamoDB's TTL deletes finished
    queue rows silently (no code runs): a waitlist whose slot has ended simply stops counting and the next
    join removes it from the counter ("coordinated expiry cleanup").

    Older counters kept one attribute "w#<slot_id>" per waitlist. They are still read, and the next join or
    leave rewrites them as the `waitlists` map (migrate_counters() does all of them at once).
"""

import calendar
import random
import time

from application.booking.errors import ContentionExceeded, is_conditional_failure

WAITING, OFFERED = "WAITING", "OFFERED"
# HoldOffersTable stores only live offers. Terminal outcomes are removed after the
# appointment/seat hand-off is complete; appointments are the durable record for accepts.
LIVE = "LIVE"


COUNTER_SORT = "#counter"            # the patient_id attribute of a counter item (no real patient has this id)
WAITLISTS_ATTR = "waitlists"         # counter attribute: a Map of slot_id -> slot end (epoch seconds)
SLOT_PREFIX = "w#"                   # retained for legacy counters: one attribute w#<slot_id> per waitlist
NEVER = 4102444800                   # 2100-01-01: "does not expire" for a row written without an end time


class WaitlistFull(Exception):
    """The patient is already on the maximum number of waitlists."""

    def __init__(self, limit):
        super().__init__(f"already on {limit} waitlists")
        self.limit = limit


def _counter_key(patient_id):
    return {"slot_id": f"COUNT#{patient_id}", "patient_id": COUNTER_SORT}


def _transaction_reasons(exc):
    """Per-item reasons of a cancelled transaction (e.g. ["ConditionalCheckFailed", "None"]), else None."""
    response = getattr(exc, "response", None) or {}
    if (response.get("Error") or {}).get("Code") != "TransactionCanceledException":
        return None
    return [r.get("Code") for r in response.get("CancellationReasons", [])]


def epoch(naive_utc):
    return calendar.timegm(naive_utc.timetuple())


def iso(naive_utc):
    return naive_utc.isoformat(timespec="microseconds")


def _clean(item):
    """Numbers come back from boto3 as Decimal; offers and entries are used as plain ints and strings."""
    out = dict(item)
    if "expire_time" in out:
        out["expire_time"] = int(out["expire_time"])
    if "expires_at" in out:
        out["expires_at"] = int(out["expires_at"])
    return out


def _alive(items, now):
    """Drop rows whose TTL has passed but that DynamoDB has not physically deleted yet."""
    if now is None:
        return items
    cutoff = epoch(now)
    return [i for i in items if int(i.get("expire_time", cutoff + 1)) > cutoff]


def query_all(table, **kwargs):
    """Every item of a query: a result page is not necessarily the whole answer, so follow LastEvaluatedKey."""
    items, start = [], None
    while True:
        if start:
            kwargs["ExclusiveStartKey"] = start
        page = table.query(**kwargs)
        items += [_clean(i) for i in page.get("Items", [])]
        start = page.get("LastEvaluatedKey")
        if not start:
            return items


class WaitlistStore:
    def __init__(self, queue_table, offers_table):
        self.queue, self.offers = queue_table, offers_table

    # ------------------------------------------------------------------ the queue
    def join(self, slot_id, patient_id, entry_id, now, expire_time=None, limit=None, attempts=6):
        """Add the patient to the end of the queue. Returns False if they are already in it.
        expire_time: naive UTC end of the slot; it becomes the row's TTL attribute.
        limit: the most waitlists one patient may be on; raises WaitlistFull when the patient is at it.

        The counter item and the queue row are written in ONE transaction (see the module docstring); if another
        join or leave changed the counter in the meantime the transaction is cancelled, nothing is written and
        the whole decision is taken again from a fresh read (at most `attempts` times)."""
        until = epoch(expire_time) if expire_time is not None else NEVER
        item = {"slot_id": slot_id, "patient_id": patient_id, "entry_id": entry_id,
                "joined_at": iso(now), "status": WAITING}
        if expire_time is not None:
            item["expire_time"] = until
        cutoff = epoch(now)
        for attempt in range(1, attempts + 1):
            counter = self._counter(patient_id)
            if counter is None:
                # First use, or waitlists that were created before the counter existed: start from the queue itself.
                live = {e["slot_id"]: int(e.get("expire_time", NEVER)) for e in self.entries_for_patient(patient_id, now)}
                expired, version, legacy = [], None, []
            else:
                waiting, legacy = self._waitlists(counter)
                live = {slot: end for slot, end in waiting.items() if end > cutoff}
                expired = [slot for slot in waiting if slot not in live and slot != slot_id]
                version = int(counter.get("version", 0))
            if slot_id in live and self.get_entry(slot_id, patient_id):
                return False
            live.pop(slot_id, None)  # a counter entry without a queue row (deleted by hand) is simply overwritten
            if limit is not None and len(live) >= int(limit):
                raise WaitlistFull(limit)
            try:
                self._transact([self._counter_write(patient_id, version, live, expired, legacy, slot_id, until),
                                {"Put": {"TableName": self.queue.name, "Item": item,
                                         "ConditionExpression": "attribute_not_exists(#sid)",
                                         "ExpressionAttributeNames": {"#sid": "slot_id"}}}])
                return True
            except Exception as exc:  # noqa: BLE001
                reasons = _transaction_reasons(exc)
                if reasons is None:
                    raise
                if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
                    return False  # the queue row exists: already waiting for this slot
                if attempt == attempts:
                    break
                time.sleep(random.random() * 0.025 * attempt)  # lost to another join/leave of this patient: read again
        raise ContentionExceeded(attempts)

    # ---- the per-patient counter
    def _counter(self, patient_id):
        item = self.queue.get_item(Key=_counter_key(patient_id), ConsistentRead=True).get("Item")
        return dict(item) if item else None

    @staticmethod
    def _waitlists(counter):
        """({slot_id: slot end}, legacy attribute names) of a counter item.

        Current layout: the `waitlists` map (no legacy names). Old layout: one `w#<slot_id>` attribute per waitlist;
        their names are returned so that the write which migrates the counter can remove them."""
        if WAITLISTS_ATTR in counter:
            return {slot: int(end) for slot, end in counter[WAITLISTS_ATTR].items()}, []
        old = {name: int(end) for name, end in counter.items() if name.startswith(SLOT_PREFIX)}
        return {name[len(SLOT_PREFIX):]: end for name, end in old.items()}, list(old)

    def _counter_write(self, patient_id, version, live, expired, legacy, slot_id, until):
        """The counter half of a join: create the counter, or bump its version and add this slot.

        Three shapes: no counter yet (put it), a counter with the `waitlists` map (set one map entry and drop the
        finished ones), or an old-layout counter (write the whole map and remove the w#... attributes)."""
        if version is None:
            return {"Put": {"TableName": self.queue.name,
                            "Item": {**_counter_key(patient_id), "version": 1, WAITLISTS_ATTR: {**live, slot_id: until}},
                            "ConditionExpression": "attribute_not_exists(#sid)",
                            "ExpressionAttributeNames": {"#sid": "slot_id"}}}
        names, values = {"#v": "version", "#wl": WAITLISTS_ATTR}, {":one": 1, ":ver": version}
        if legacy:
            names.update({f"#l{i}": name for i, name in enumerate(legacy)})
            values[":map"] = {**live, slot_id: until}
            expression = "SET #v = #v + :one, #wl = :map REMOVE " + ", ".join(f"#l{i}" for i in range(len(legacy)))
        else:
            names["#s"] = slot_id
            values[":until"] = until
            expression = "SET #v = #v + :one, #wl.#s = :until"
            if expired:  # finished waitlists leave the counter in the same write
                names.update({f"#x{i}": slot for i, slot in enumerate(expired)})
                expression += " REMOVE " + ", ".join(f"#wl.#x{i}" for i in range(len(expired)))
        return {"Update": {"TableName": self.queue.name, "Key": _counter_key(patient_id), "UpdateExpression": expression,
                           "ConditionExpression": "#v = :ver", "ExpressionAttributeNames": names,
                           "ExpressionAttributeValues": values}}

    def _transact(self, operations):
        return self.queue.meta.client.transact_write_items(TransactItems=operations)

    def waitlist_count(self, patient_id, now):
        """How many waitlists the patient is on right now (strongly consistent, from the counter)."""
        counter = self._counter(patient_id)
        cutoff = epoch(now)
        return sum(1 for end in self._waitlists(counter)[0].values() if end > cutoff) if counter else 0

    def migrate_counters(self, now):
        """One-off: rewrite every old-layout counter (w#<slot_id> attributes) as the `waitlists` map.

        Safe to run twice and while the app is in use (each rewrite is conditional on the version that was read).
        Returns how many counters were converted."""
        cutoff, converted, kwargs = epoch(now), 0, {}
        while True:
            page = self.queue.scan(**kwargs)
            for item in page.get("Items", []):
                if (item.get("patient_id") != COUNTER_SORT or WAITLISTS_ATTR in item
                        or not str(item.get("slot_id", "")).startswith("COUNT#")):
                    continue
                waiting, legacy = self._waitlists(item)
                names = {"#v": "version", "#wl": WAITLISTS_ATTR, **{f"#l{i}": n for i, n in enumerate(legacy)}}
                try:
                    self.queue.update_item(
                        Key={"slot_id": item["slot_id"], "patient_id": COUNTER_SORT},
                        UpdateExpression="SET #v = #v + :one, #wl = :map" + (" REMOVE " + ", ".join(f"#l{i}" for i in range(len(legacy))) if legacy else ""),
                        ConditionExpression="#v = :ver AND attribute_not_exists(#wl)",
                        ExpressionAttributeNames=names,
                        ExpressionAttributeValues={":one": 1, ":ver": int(item.get("version", 0)),
                                                   ":map": {slot: end for slot, end in waiting.items() if end > cutoff}})
                    converted += 1
                except Exception as exc:  # noqa: BLE001
                    if not is_conditional_failure(exc):
                        raise  # a conditional failure means somebody changed or converted it first: nothing to do
            kwargs["ExclusiveStartKey"] = page.get("LastEvaluatedKey")
            if not kwargs["ExclusiveStartKey"]:
                return converted

    def get_entry(self, slot_id, patient_id):
        item = self.queue.get_item(Key={"slot_id": slot_id, "patient_id": patient_id}, ConsistentRead=True).get("Item")
        return dict(item) if item else None

    def entries_for_patient(self, patient_id, now=None):
        items = query_all(
            self.queue, IndexName="patient-index", KeyConditionExpression="#p = :p",
            ExpressionAttributeNames={"#p": "patient_id"}, ExpressionAttributeValues={":p": patient_id})
        return _alive(items, now)

    def entries_for_slot(self, slot_id, now=None):
        """The whole queue of a slot in join order (waiting and offered)."""
        items = query_all(
            self.queue, IndexName="order-index", KeyConditionExpression="#s = :s",
            ExpressionAttributeNames={"#s": "slot_id"}, ExpressionAttributeValues={":s": slot_id})
        return _alive(items, now)

    def waiting(self, slot_id):
        return [e for e in self.entries_for_slot(slot_id) if e.get("status") == WAITING]

    def _set_entry_status(self, slot_id, patient_id, expected, new):
        try:
            self.queue.update_item(
                Key={"slot_id": slot_id, "patient_id": patient_id},
                UpdateExpression="SET #st = :new", ConditionExpression="#st = :old",
                ExpressionAttributeNames={"#st": "status"}, ExpressionAttributeValues={":new": new, ":old": expected})
            return True
        except Exception as exc:  # noqa: BLE001
            if is_conditional_failure(exc):
                return False
            raise

    def claim(self, slot_id, patient_id):
        """WAITING -> OFFERED. Only one caller can win; the loser gets False and tries the next patient."""
        return self._set_entry_status(slot_id, patient_id, WAITING, OFFERED)

    def unclaim(self, slot_id, patient_id):
        return self._set_entry_status(slot_id, patient_id, OFFERED, WAITING)

    def remove(self, slot_id, patient_id, attempts=5):
        """Delete the queue row and take the slot out of the patient's counter in ONE transaction.

        Safe to call twice (deleting a missing row and removing a missing counter attribute are no-ops).
        The version is bumped, so a join that read the counter before this leave has to read it again.
        A patient who has no counter yet (rows from before the counter existed) just loses the queue row: the
        next join builds the counter from the rows that are left."""
        delete = {"Delete": {"TableName": self.queue.name, "Key": {"slot_id": slot_id, "patient_id": patient_id}}}
        for attempt in range(1, attempts + 1):
            counter = self._counter(patient_id)
            old_layout = counter is not None and WAITLISTS_ATTR not in counter
            names = {"#v": "version", "#w": SLOT_PREFIX + slot_id} if old_layout else \
                {"#v": "version", "#wl": WAITLISTS_ATTR, "#s": slot_id}
            update = {"Update": {"TableName": self.queue.name, "Key": _counter_key(patient_id),
                                 "UpdateExpression": "SET #v = #v + :one REMOVE " + ("#w" if old_layout else "#wl.#s"),
                                 "ConditionExpression": "attribute_exists(#v)",
                                 "ExpressionAttributeNames": names, "ExpressionAttributeValues": {":one": 1}}}
            try:
                self._transact([delete, update])
                return
            except Exception as exc:  # noqa: BLE001
                reasons = _transaction_reasons(exc)
                code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
                # Retry when another join/leave got in first, or when the counter was converted to the map between
                # our read and our write (the path we used no longer exists: ValidationException).
                if reasons is None and code not in ("TransactionConflictException", "ValidationException"):
                    raise
                if reasons and len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed" and counter is None:
                    self.queue.delete_item(Key={"slot_id": slot_id, "patient_id": patient_id})
                    return
                if attempt == attempts:
                    raise
                time.sleep(random.random() * 0.025 * attempt)

    # ------------------------------------------------------------------ offers
    def create_offer(self, offer_id, slot_id, patient_id, now, expires_at):
        item = {"offer_id": offer_id, "slot_id": slot_id, "patient_id": patient_id, "status": LIVE,
                "created_at": iso(now), "expires_at": epoch(expires_at), "expires_at_utc": iso(expires_at)}
        self.offers.put_item(Item=item, ConditionExpression="attribute_not_exists(#o)",
                             ExpressionAttributeNames={"#o": "offer_id"})
        return item

    def get_offer(self, offer_id):
        item = self.offers.get_item(Key={"offer_id": offer_id}, ConsistentRead=True).get("Item")
        return _clean(item) if item else None

    def delete_offer(self, offer_id, not_after=None, not_before=None):
        """Delete a LIVE offer conditionally.

        not_after: accept/delete only while expires_at > this epoch.
        not_before: expiry/delete only once expires_at <= this epoch.
        """
        condition = "#st = :live"
        names = {"#st": "status"}
        values = {":live": LIVE}
        if not_after is not None:
            condition += " AND #e > :t"
            names["#e"], values[":t"] = "expires_at", int(not_after)
        if not_before is not None:
            condition += " AND #e <= :t"
            names["#e"], values[":t"] = "expires_at", int(not_before)
        try:
            self.offers.delete_item(
                Key={"offer_id": offer_id},
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            if is_conditional_failure(exc):
                return False
            raise

    def _query_offers(self, index, key_name, key_value, extra=None):
        names, values = {"#k": key_name}, {":k": key_value}
        kwargs = {"IndexName": index, "KeyConditionExpression": "#k = :k"}
        if extra:
            kwargs["KeyConditionExpression"] += " AND " + extra[0]
            names.update(extra[1])
            values.update(extra[2])
        kwargs["ExpressionAttributeNames"], kwargs["ExpressionAttributeValues"] = names, values
        return query_all(self.offers, **kwargs)

    def live_offers_for_slot(self, slot_id):
        return [o for o in self._query_offers("slot-index", "slot_id", slot_id) if o.get("status") == LIVE]

    def live_offer_for(self, slot_id, patient_id):
        for offer in self.live_offers_for_slot(slot_id):
            if offer["patient_id"] == patient_id:
                return offer
        return None

    def due_offers(self, now):
        """LIVE offers whose hold has run out (expires_at <= now), oldest first."""
        return self._query_offers("status-index", "status", LIVE, ("#e <= :now", {"#e": "expires_at"}, {":now": epoch(now)}))

    # ------------------------------------------------------------------ closing a slot
    def close_slot(self, slot_id, now=None):
        """The doctor cancelled the slot: delete every live offer and empty the queue.
        Returns how many seats were held.
        """
        held = 0
        for offer in self.live_offers_for_slot(slot_id):
            if self.delete_offer(offer["offer_id"]):
                held += 1
        for entry in self.entries_for_slot(slot_id):
            self.remove(slot_id, entry["patient_id"])
        return held
