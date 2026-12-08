# Latest fixes

## Waitlist counter now uses one `waitlists` Map
* The per-patient counter item is `{slot_id: "COUNT#<patient>", patient_id: "#counter", version, waitlists: {<slot_id>: <slot end epoch>}}`
  instead of one `w#<slot_id>` attribute per waitlist. Same atomic `TransactWriteItems`, same cap, easier to read and to extend.
* Old counters are converted automatically by the next join or leave. To convert them all at once run the jobs Lambda with
  `{"job": "migrate_waitlist_counters"}` (it returns `{"converted": n}`; running it twice is safe). The table definition does not
  change (no key or index change), so no table has to be deleted.

## Several devices can be signed in at the same time
* `TOKEN_ACTIVELIST` now has one row per device (partition key `user_id`, sort key `jti`). Login adds a row, so the website and the
  phone both stay signed in; the authorizer looks up the token's own row. The refresh token remembers its device (`jti`):
  refreshing replaces only that device's access token. At most `auth/max-active-sessions` (SSM, default 5) devices per user.
* Logout signs out THIS device; send `{"all_devices": true}` to sign out everywhere.
* The key schema changed, so CloudFormation replaces the (generated-name) table on the next deploy: everybody signs in once.

## Waitlist cap is now atomic (no race, no stale-index count)
* A per-patient counter item in the waitlist table is updated together with the queue row in ONE `TransactWriteItems`
  (version check + counter write + conditional put), so two joins for different slots can never both take the fifth place and
  the eventually consistent `patient-index` is no longer used to decide. Leave / accept / expiry / closed slot delete the row and
  the counter attribute in one transaction. The counter stores each waitlist's slot end time, so finished waitlists that
  DynamoDB's TTL removes silently stop counting and are cleaned at the next join. Waitlists created before this change are
  counted from the queue on the first join. No new table and no IAM change.

## Sign-in showed "Your session form expired" even with valid details
* The CSRF check only ran when a server session already existed, but the login and register forms carried no token.
  Once a browser had any session, every later login was rejected. The CSRF token now lives in the signed browser cookie,
  is part of every form (login and register included) and is checked on every POST.
* gunicorn ran 2 workers, each with its own in-memory sessions, so a login on one worker was unknown to the other.
  It now runs 1 worker with 8 threads (`web.yaml`).
* Opening a login page while already signed in now goes straight to that portal; a new login replaces the old session.

## No manual security-group changes any more (`web.yaml`)
* Port 80 is open to everyone; port 22 is open only to the EC2 Instance Connect range (`InstanceConnectCidr`, default
  ap-south-1; empty value closes it). Session Manager works with no inbound rule at all.
* The instance bootstrap no longer fails on Amazon Linux (plain `pip install` clashed with OS-owned packages and left the
  service uninstalled). Dependencies are installed into `/opt/medislot/lib`.
* The stack now waits for `/healthz` before succeeding (CreationPolicy + cfn-signal), and the pipeline fetches both login
  pages. A broken boot fails the deployment with a reason instead of leaving a dead site.

## Repository mix-ups corrected
* `requirements-dev.txt` was empty (which is why `flake8: command not found`), `README.md` contained requirements text and
  `.gitignore` was empty. Correct versions are included.
* Old unused files came back in your checkout (see `docs/runbooks/README.md` for the `git rm` list). `doctor.yaml` is back to
  generated names.

## Milestones 6 and 7 (latest)
* Availability change never cancels bookings: booked slots are kept as they are, new slots that would overlap them are skipped and reported to the doctor; doctor no-show / completed on the schedule.
* Milestone 6: reschedule saga (Step Functions), waitlist + hold offers, notifications pipeline, reminders, no-show sweeper, new API routes and portal pages.
* Milestone 7: `observability.yaml` (dashboard, 17 alarms, budget), cost-allocation tags on every stack, 7-day RDS backups, DynamoDB PITR, `scripts/detect_drift.sh`, `scripts/dr_drill.sh`, docs (architecture, API, runbook, test report, DR drill, cost review), infrastructure audit tests.
* `remove-leftovers.sh` updated: keeps application/reschedule and application/waitlist, removes old dirs and stub templates.
* Run `./remove-leftovers.sh` after unzipping, commit, push.
* Waitlist rows carry a TTL (expire_time = slot end); patients are not offered Book/waitlist for slots they booked; consultation type filter moved from the landing page to the slots page.
* Slots page consultation filter lists all four types, including Health Camp Session.
* Doctor dashboard shows today's patients with Attended / No-show (closes the slot); edge-case tests (tests/unit/test_edge_cases.py).
* Attended / No-show buttons are always visible for CONFIRMED appointments (locked until the start time); every patient and doctor is subscribed (SNS e-mail + filter policy on recipient_id) with the e-mail they registered with; SNS VPC endpoint added.
* Attendance: Attended / No-show are active only while the slot is running (start to end). Unmarked = attended: shown as COMPLETED the moment the slot ends (lazy), stored by a 1-minute sweeper (jobs/attendance.py).
* X-Ray removed (mentor's instruction): no tracing code, IAM, endpoint or stack settings remain. Ended slots on the doctor schedule show 'Slot over' / COMPLETED / NOT BOOKED instead of OPEN; the attendance hint is a hover tooltip.
* Patients are subscribed to e-mail notifications at registration (the profile form only updates the row created then); auth Lambda gets the topic ARN and sns:Subscribe.

## Blackout cancel-all, same-time booking, HoldOffers cleanup (latest)
* Blackout: new "Cancel all slots and add blackout" button (`existing_bookings = "cancel"`): every future slot of that day is cancelled and refunded in full, its waitlist and hold offers are cleared, DynamoDB seats are released and the slot rows are removed. The cancel-all runs in one transaction and rolls back on any failure.
* A patient can book (and reschedule to) times that overlap an appointment with a DIFFERENT doctor, for example for a parent. Overlap with the same doctor and booking the same slot twice are still refused.
* HoldOffersTable keeps only LIVE offers; ended offers are deleted (no purge column, no TTL).
* New log tags for every important decision: see docs/log-guide.md.

## Doctor photo for patients and small UI polish
* Patients now see the doctor's uploaded photo (initials when there is none) on the doctor cards and the doctor page. The API sends a
  short-lived pre-signed URL, never the S3 key; a photo problem never breaks search (log tag `DOCTOR_PHOTO_UNAVAILABLE`).
* patient.yaml has a new parameter `PhotoBucketName` and read-only `s3:GetObject` on `doctors/*`; deploy.yml passes it.
* style.css: sticky gradient header, softer buttons and focus rings, card hover, nicer profile header. No layout changes.
* docs/runbook.md: "Fresh start" steps.


## Fix: 500 on the availability page when a save is refused
* After a refused save (for example OVERLAPPING_PATTERNS) the page is shown again from the submitted form, where the seats value is text.
  The template compared that text with a number (`"1" > 1`) and crashed. The template now converts it, and keeps the rows the doctor typed.
