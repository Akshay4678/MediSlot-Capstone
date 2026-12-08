# Log lines to search for

Every important decision writes ONE line that starts with an UPPER_CASE tag and then `key=value` pairs. In CloudWatch Logs
Insights, search the Lambda's log group for the tag, for example: `fields @timestamp, @message | filter @message like /BLACKOUT_/ | sort @timestamp desc`.

| Tag | Level | Written when | What to look at if something is wrong |
|---|---|---|---|
| `BOOKING_CONFIRMED` | info | a booking was saved | `seats_booked`, `conflict_retries` (many retries = a busy slot) |
| `BOOKING_REJECTED` | info | a rule refused a booking | `code=` says which rule (SLOT_FULL, TIME_CONFLICT, BOOKING_LIMIT_REACHED ...) |
| `BOOKING_CONTENTION` | warning | DynamoDB version conflicts used up all retries | the slot is very busy |
| `BOOKING_ROLLED_BACK` | warning | the RDS write failed AFTER the seat was reserved; the seat was given back | `reason=` is the exception type |
| `SLOT_CLOSED` | info | a slot was closed (doctor cancel or blackout) | counts of cancelled bookings, cancelled offers, released seats |
| `SEAT_COUNT_MISMATCH` | warning | after closing a slot, DynamoDB still shows booked seats | RDS and DynamoDB disagree for that `slot=`: investigate |
| `BLACKOUT_NEEDS_CHOICE` | info | blackout refused because bookings exist and the doctor has not chosen yet | normal |
| `BLACKOUT_CREATE` | info | a blackout was added (`choice=keep` or `none`) | `slots_blocked`, `appointments_kept` |
| `BLACKOUT_CANCEL_START/SLOT_CANCELLED/DONE` | info | "cancel all slots and add blackout" ran | per-slot and total counts |
| `BLACKOUT_CANCEL_FAILED` | error | the cancel-all transaction failed and was rolled back | stack trace follows; nothing was changed |
| `WAITLIST_JOINED` | info | a patient joined a waitlist | `waitlists_now` (limit 5, from the counter) |
| `WAITLIST_REJECTED` | info | the cap of 5 was reached | `code=WAITLIST_LIMIT_REACHED`, `limit` |
| `WAITLIST_CONTENTION` | warning | the patient's counter kept changing during a join (6 tries) | `patient`, `slot` |
| `SESSION_STARTED` / `SESSION_EVICTED` | info | a device signed in / the oldest device was dropped (more than `auth/max-active-sessions`) | `user`, `jti`, `active_devices` |
| `LOGOUT_THIS_DEVICE` / `LOGOUT_ALL_DEVICES` | info | one device or every device signed out | `user`, `jti` |
| `OFFER_ISSUED` / `OFFER_ACCEPTED` / `OFFER_EXPIRED` | info | the life of a hold offer | `offer=` links the three lines |
| `OFFER_ACCEPT_FAILED` | warning | accepting an offer failed; the seat is passed on | `reason=` |
| `SWEEP_EXPIRED_DONE`, `JOB_RESULT` | info | scheduled job runs | `result=` of each job |
| `RESCHEDULE_VALIDATED` -> `_TARGET_CLAIMED` -> `_MOVED` -> `_ORIGINAL_RELEASED` | info | the saga steps, in order | the LAST tag seen for an `appointment=` shows where it stopped |
| `RESCHEDULE_REJECTED` | info | a rule refused the reschedule | `code=` |
| `RESCHEDULE_COMPENSATED` | warning | the saga was rolled back | `moved_back`, `target_seat_released`, `original_seat_restored` |

Reading a reschedule that stopped halfway: find the appointment id, look at the last `RESCHEDULE_*` tag, then check for
`RESCHEDULE_COMPENSATED`. A `MOVED` line with no `ORIGINAL_RELEASED` and no `COMPENSATED` line means the step crashed
and Step Functions is (or was) running the compensation.
| `AVAILABILITY_REJECTED` | info | a doctor's weekly availability failed validation (for example overlapping times) | `code=` and `message=` say exactly which rule |
| `AVAILABILITY_SAVED` / `AVAILABILITY_SLOTS_REBUILT` | info | availability was saved and the unbooked slots rebuilt | if you see SAVED but no REBUILT, the failure is inside the slot rebuild |
| `NOTIFY_RECEIVED` | info | the consumer picked an event up from the notification queue | `notices=0` means that event type sends no e-mail |
| `NOTIFY_PUBLISHED` | info | SNS accepted the e-mail (it has a `sns_message_id`) | from here on only SNS delivery or the subscription filter can stop it |
| `NOTIFY_DUPLICATE` / `NOTIFY_BUSY` | info / warning | the same notice was already sent / is being sent | normal on retries |
| `NOTIFY_NO_RECIPIENT_ID` | warning | the event carried no patient_id/doctor_id, so no subscription can match it | the e-mail is silently dropped by SNS |
| `SUBSCRIBE_REQUESTED` / `SUBSCRIBE_FAILED` | info / error | a person's e-mail was subscribed to the topic | after "failed", look for "already exists with different attributes" |
| `unhandled_error` | error | any unexpected exception in a Lambda (the HTTP answer is a plain 500) | the stack trace follows in the same log entry |

To find a 500: open CloudWatch Logs for the doctor Lambda, run `fields @timestamp, @message | filter @message like /unhandled_error/ | sort @timestamp desc | limit 20`.

