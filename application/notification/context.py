"""Who/what/when details added to event payloads so the e-mails read like a person wrote them.

Both helpers are best effort: a failed lookup returns {} and the notification falls back to a plainer text.
"""
import logging

log = logging.getLogger()


def appointment_context(conn, appointment_id):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.first_name AS df, d.last_name AS dl, p.first_name AS pf, p.last_name AS pl, "
                "ct.type_name AS tn, a.starts_at_utc AS su "
                "FROM appointments a JOIN doctors d ON d.doctor_id = a.doctor_id "
                "JOIN patients p ON p.patient_id = a.patient_id "
                "JOIN consultation_types ct ON ct.consultation_type_id = a.consultation_type_id "
                "WHERE a.appointment_id = %s", (appointment_id,))
            r = cur.fetchone()
        conn.rollback()
        if not r:
            return {}
        return {"doctor_name": f"Dr. {r['df']} {r['dl']}".strip(), "patient_name": f"{r['pf']} {r['pl']}".strip(),
                "type_name": r["tn"], "_starts": r["su"]}
    except Exception:  # noqa: BLE001
        log.exception("could not load notification context for %s", appointment_id)
        return {}


def slot_context(conn, slot_id):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.first_name AS df, d.last_name AS dl, ct.type_name AS tn "
                "FROM materialised_slots s JOIN doctors d ON d.doctor_id = s.doctor_id "
                "JOIN consultation_types ct ON ct.consultation_type_id = s.consultation_type_id "
                "WHERE s.slot_id = %s", (slot_id,))
            r = cur.fetchone()
        conn.rollback()
        if not r:
            return {}
        return {"doctor_name": f"Dr. {r['df']} {r['dl']}".strip(), "type_name": r["tn"]}
    except Exception:  # noqa: BLE001
        log.exception("could not load notification context for slot %s", slot_id)
        return {}


def enrich(detail, ctx):
    """Merge the context into an event detail without overwriting anything already there."""
    out = dict(detail)
    for k, v in ctx.items():
        if k == "_starts":
            if v is not None and not out.get("starts_at_utc"):
                out["starts_at_utc"] = v.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(v, "strftime") else str(v)
        elif v:
            out.setdefault(k, v)
    return out
