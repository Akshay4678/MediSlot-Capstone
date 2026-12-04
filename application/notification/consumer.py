"""Notification consumer: EventBridge -> SQS -> this Lambda -> SNS (Milestone 6).

The eight notifications of the frozen rule set
    1 AppointmentBooked                         patient + doctor
    2 AppointmentRescheduled                    patient + doctor
    3 AppointmentCancelled (cancelled_by patient)  patient + doctor
    4 AppointmentCancelled (cancelled_by doctor)   patient
    5 WaitlistOfferIssued                       patient
    6 WaitlistOfferExpired                      patient
    7 ReminderDue 24H                           patient
    8 ReminderDue 2H                            patient

Flow per message: build the notices -> claim each one in the DynamoDB dispatch log (exactly once) -> publish
to the SNS topic of that recipient type -> mark SENT. A message that fails goes back to the queue (SQS visibility
timeout) and, after maxReceiveCount, to this consumer's own dead-letter queue. Only the failed messages of a
batch are retried (ReportBatchItemFailures). Real e-mail or SMS delivery is out of scope: SNS is the end point
and the audit queue subscribed to the topics lets the messages be inspected.
"""

import json
import logging
import os
from collections import namedtuple
from datetime import datetime, timedelta, timezone

from application.booking import events
from application.notification import dispatch_log as dl

log = logging.getLogger()
log.setLevel(logging.INFO)

PATIENT, DOCTOR = "PATIENT", "DOCTOR"
Notice = namedtuple("Notice", "dispatch_id recipient event subject text")


IST = timezone(timedelta(hours=5, minutes=30))
ARRIVE = "Please try to be there 30 minutes before your appointment time, or earlier."


def _ist_parts(value):
    """'2026-11-30T08:45:00Z' -> ('Mon, 30 Nov 2026', '02:15 PM IST') (always IST)."""
    if not value:
        return "", ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(IST)
        return local.strftime("%a, %d %b %Y"), local.strftime("%I:%M %p") + " IST"
    except ValueError:
        return str(value), ""


def _ist(value):
    day, clock = _ist_parts(value)
    return f"{day} at {clock}" if clock else day


def _when(detail):
    return _ist(detail.get("starts_at_utc"))


def _with(detail):
    """'with Dr. Raju (Quick Consult)'"""
    doctor = detail.get("doctor_name") or "your doctor"
    kind = detail.get("type_name")
    return f"with {doctor} ({kind})" if kind else f"with {doctor}"


def _patient(detail):
    return detail.get("patient_name") or "A patient"


RULE = "-" * 34


def _mail(greeting, headline, rows, note=None):
    """Plain-text layout (SNS e-mail is text only): greeting, one headline, a small details block, an optional note."""
    lines = [f"Hello {greeting}," if greeting else "Hello,", "", headline, "", RULE]
    width = max((len(k) for k, v in rows if v), default=0)
    lines += [f"  {k.ljust(width)} : {v}" for k, v in rows if v]
    lines.append(RULE)
    if note:
        lines += ["", note]
    lines += ["", "Thank you,", "MediSlot"]
    return "\n".join(lines)


def _details(detail, who="doctor", new_time=True):
    day, clock = _ist_parts(detail.get("starts_at_utc"))
    if who == "doctor":
        first = ("Doctor", detail.get("doctor_name") or "your doctor")
    else:
        first = ("Patient", _patient(detail))
    return [first, ("Visit type", detail.get("type_name")), ("Date", day), ("Time", clock)]


def _first_name(person):
    return (person or "").replace("Dr. ", "").split(" ")[0] or None


def plan(detail_type, detail):
    """The notices that one event produces (pure function, unit-tested)."""
    appt = detail.get("appointment_id")
    me = _first_name(detail.get("patient_name"))
    dr = detail.get("doctor_name")
    if detail_type == events.APPOINTMENT_BOOKED:
        mine = _mail(me, "Your appointment is confirmed.", _details(detail), f"Important: {ARRIVE}")
        theirs = _mail(dr, f"{_patient(detail)} has booked an appointment with you.", _details(detail, "patient"))
        return [Notice(f"{appt}#BOOKED#{PATIENT}", PATIENT, detail_type, "Appointment confirmed", mine),
                Notice(f"{appt}#BOOKED#{DOCTOR}", DOCTOR, detail_type, "New appointment booked", theirs)]
    if detail_type == events.APPOINTMENT_RESCHEDULED:
        n = detail.get("reschedule_count", 1)
        rows = _details(detail)
        rows[2] = ("New date", rows[2][1])
        rows[3] = ("New time", rows[3][1])
        mine = _mail(me, "Your appointment has been moved to a new time.", rows, f"Important: {ARRIVE}")
        rows2 = _details(detail, "patient")
        rows2[2], rows2[3] = ("New date", rows2[2][1]), ("New time", rows2[3][1])
        theirs = _mail(dr, f"{_patient(detail)} has moved their appointment with you.", rows2)
        return [Notice(f"{appt}#RESCHEDULED{n}#{PATIENT}", PATIENT, detail_type, "Appointment rescheduled", mine),
                Notice(f"{appt}#RESCHEDULED{n}#{DOCTOR}", DOCTOR, detail_type, "Appointment rescheduled", theirs)]
    if detail_type == events.APPOINTMENT_CANCELLED:
        refund = detail.get("refund") or {}
        note = f"Refund: {refund.get('amount')} ({refund.get('percentage')}% of the fee)." if refund else None
        if detail.get("cancelled_by") == "doctor":
            text = _mail(me, "Your appointment was cancelled by the doctor.", _details(detail), note)
            return [Notice(f"{appt}#CANCELLED#{PATIENT}", PATIENT, detail_type, "Appointment cancelled by the doctor", text)]
        mine = _mail(me, "Your appointment has been cancelled.", _details(detail), note)
        theirs = _mail(dr, f"{_patient(detail)} cancelled their appointment with you.", _details(detail, "patient"))
        return [Notice(f"{appt}#CANCELLED#{PATIENT}", PATIENT, detail_type, "Appointment cancelled", mine),
                Notice(f"{appt}#CANCELLED#{DOCTOR}", DOCTOR, detail_type, "Appointment cancelled", theirs)]
    if detail_type == events.WAITLIST_OFFER_ISSUED:
        offer = detail.get("offer_id")
        until_day, until = _ist_parts(detail.get("expires_at_utc"))
        rows = _details(detail) + [("Held until", f"{until}" if until else "")]
        text = _mail(me, "Good news - a seat has opened up and is being held for you.", rows,
                     f"Important: open MediSlot and accept it within {detail.get('hold_minutes', 15)} minutes, "
                     "or it will pass to the next patient.")
        return [Notice(f"{offer}#OFFER_ISSUED#{PATIENT}", PATIENT, detail_type, "A seat is held for you", text)]
    if detail_type == events.WAITLIST_OFFER_EXPIRED:
        offer = detail.get("offer_id")
        text = _mail(me, "The seat that was held for you has expired and passed to the next patient.",
                     [("Doctor", detail.get("doctor_name")), ("Visit type", detail.get("type_name"))],
                     "You can join the waitlist again or choose another slot in MediSlot.")
        return [Notice(f"{offer}#OFFER_EXPIRED#{PATIENT}", PATIENT, detail_type, "Your waitlist offer expired", text)]
    if detail_type == events.REMINDER_DUE:
        interval = str(detail.get("reminder_type") or "").upper()
        label = "24 hours" if interval == "24H" else "2 hours"
        text = _mail(me, f"Reminder: your appointment is in about {label}.", _details(detail), f"Important: {ARRIVE}")
        return [Notice(f"{appt}#REMINDER_{interval}#{PATIENT}", PATIENT, detail_type, f"Reminder: appointment in {label}", text)]
    return []


class Dispatcher:
    def __init__(self, log_, sns, topics, metrics):
        self.dispatch_log, self.sns, self.topics, self.metrics = log_, sns, topics, metrics

    def deliver(self, notice, detail):
        """Returns "sent" or "duplicate". Raises when the message must be retried."""
        state = self.dispatch_log.claim(notice.dispatch_id, event=notice.event, recipient=notice.recipient)
        if state == dl.DUPLICATE:
            log.info("NOTIFY_DUPLICATE dispatch=%s event=%s recipient=%s (already sent earlier, not sending again)",
                     notice.dispatch_id, notice.event, notice.recipient)
            return "duplicate"
        if state == dl.BUSY:
            log.warning("NOTIFY_BUSY dispatch=%s (another worker is sending it, will retry)", notice.dispatch_id)
            raise RuntimeError(f"{notice.dispatch_id} is being sent by another worker")
        attributes = {"event": {"DataType": "String", "StringValue": notice.event},
                      "recipient": {"DataType": "String", "StringValue": notice.recipient},
                      "dispatch_id": {"DataType": "String", "StringValue": notice.dispatch_id}}
        # The e-mail subscription of each person filters on recipient_id (see subscriptions.py): only that person gets it.
        recipient_id = detail.get("patient_id" if notice.recipient == PATIENT else "doctor_id")
        if recipient_id:
            attributes["recipient_id"] = {"DataType": "String", "StringValue": str(recipient_id)}
        else:
            log.warning("NOTIFY_NO_RECIPIENT_ID dispatch=%s event=%s recipient=%s: the event has no patient_id/doctor_id, so every "
                        "e-mail subscription filter will drop this message", notice.dispatch_id, notice.event, notice.recipient)
        response = self.sns.publish(TopicArn=self.topics[notice.recipient], Subject=notice.subject[:100],
                                    Message=notice.text, MessageAttributes=attributes)
        self.dispatch_log.mark_sent(notice.dispatch_id)
        log.info("NOTIFY_PUBLISHED dispatch=%s event=%s recipient=%s recipient_id=%s sns_message_id=%s "
                 "(SNS accepted it; if no e-mail arrives check the subscription's filter policy equals recipient_id)",
                 notice.dispatch_id, notice.event, notice.recipient, recipient_id, (response or {}).get("MessageId"))
        self.metrics.put("NotificationsDispatched", 1, {"Event": notice.event, "Recipient": notice.recipient})
        return "sent"

    def handle_envelope(self, envelope):
        detail = envelope.get("detail") or {}
        notices = plan(envelope.get("detail-type"), detail)
        log.info("NOTIFY_RECEIVED event=%s appointment=%s notices=%d", envelope.get("detail-type"), detail.get("appointment_id"), len(notices))
        results = [self.deliver(n, detail) for n in notices]
        return results


_cached = None


def default_dispatcher():
    global _cached
    if _cached is None:
        import boto3
        from application.booking.metrics import Metrics
        from application.booking.deps import _utcnow
        ddb = boto3.resource("dynamodb")
        _cached = Dispatcher(
            dl.DispatchLog(ddb.Table(os.environ["DISPATCH_LOG_TABLE_NAME"]), _utcnow), boto3.client("sns"),
            {PATIENT: os.environ["PATIENT_TOPIC_ARN"], DOCTOR: os.environ["DOCTOR_TOPIC_ARN"]},
            Metrics(boto3.client("cloudwatch"), environment=os.environ.get("ENVIRONMENT_NAME", "dev")))
    return _cached


def lambda_handler(event, context, dispatcher=None):
    dispatcher = dispatcher or default_dispatcher()
    failures = []
    for record in event.get("Records", []):
        try:
            dispatcher.handle_envelope(json.loads(record["body"]))
        except Exception:  # noqa: BLE001 - the message returns to the queue, then to the DLQ
            log.exception("notification failed for message %s", record.get("messageId"))
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
