"""Tell Noteable when feedback is released, so it can pass the grade back to the LMS.

The design is deliberately thin:

* nbexchange records a small "feedback released" signal in the same database
  transaction as the release itself (an outbox row).
* A periodic publisher POSTs pending signals to Noteable with a shared bearer token.
* Noteable reads the grade from the course gradebook itself, so nbexchange never
  needs to know or verify grades, and replaying a signal is always harmless.

Publication is enabled only when both ``GRADE_EVENT_ENDPOINT`` and
``GRADE_EVENT_SERVICE_TOKEN`` are set. When disabled nothing is recorded.
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update
from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest

from nbexchange.database import scoped_session
from nbexchange.models.grade_events import GradeEvent

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
TRANSIENT_STATUSES = {408, 425, 429}
MAX_ATTEMPTS = 48  # about two days once the backoff reaches its one-hour cap
CLAIM_SECONDS = 120


def _now():
    return datetime.now(timezone.utc)


def endpoint():
    return os.environ.get("GRADE_EVENT_ENDPOINT", "").strip()


def service_token():
    return os.environ.get("GRADE_EVENT_SERVICE_TOKEN", "").strip()


def enabled():
    return bool(endpoint() and service_token())


def retention_days():
    return int(os.environ.get("GRADE_EVENT_RETENTION_DAYS", "30"))


def record_feedback_released(session, *, org_id, course_code, assignment_code, student_id, notebook):
    """Add a feedback-released signal to the caller's transaction. Returns the row, or None if disabled."""
    if not enabled():
        return None
    event_id = str(uuid.uuid4())
    payload = {
        "schema_version": SCHEMA_VERSION,
        "type": "feedback_released",
        "event_id": event_id,
        "occurred_at": _now().isoformat(),
        "organisation_id": int(org_id),
        "course_code": course_code,
        "assignment_code": assignment_code,
        "student_id": student_id,
        "notebook": notebook,
    }
    event = GradeEvent(event_id=event_id, payload=json.dumps(payload, sort_keys=True), created_at=_now())
    session.add(event)
    return event


def _backoff(attempts):
    return timedelta(seconds=min(3600, 30 * 2 ** max(0, attempts - 1)))


def _due(now):
    return (
        GradeEvent.sent_at.is_(None),
        GradeEvent.failed_at.is_(None),
        or_(GradeEvent.next_attempt_at.is_(None), GradeEvent.next_attempt_at <= now),
    )


def _claim_next():
    """Claim the next due row just before sending it. Returns (id, event_id, payload, attempts) or None.

    Claiming one row at a time keeps each claim far longer than the single request it covers.
    A row is claimed by exactly one conditional UPDATE, so replicas never send it concurrently.
    """
    now = _now()
    with scoped_session() as session:
        candidates = session.query(GradeEvent.id).filter(*_due(now)).order_by(GradeEvent.id).limit(5).all()
        for (pk,) in candidates:
            claimed = session.execute(
                update(GradeEvent)
                .where(GradeEvent.id == pk, *_due(now))
                .values(next_attempt_at=now + timedelta(seconds=CLAIM_SECONDS), attempts=GradeEvent.attempts + 1)
            )
            if claimed.rowcount == 1:
                row = session.get(GradeEvent, pk)
                return row.id, row.event_id, row.payload, row.attempts
    return None


def _record_outcome(pk, attempts, *, sent=False, error=None, permanent=False):
    """Record the result of the claim identified by (pk, attempts). A stale claim records nothing."""
    now = _now()
    if sent:
        values = {"sent_at": now, "next_attempt_at": None, "last_error": None}
    elif permanent or attempts >= MAX_ATTEMPTS:
        values = {"failed_at": now, "next_attempt_at": None, "last_error": (error or "")[:255]}
    else:
        values = {"next_attempt_at": now + _backoff(attempts), "last_error": (error or "")[:255]}
    with scoped_session() as session:
        result = session.execute(
            update(GradeEvent)
            .where(
                GradeEvent.id == pk,
                GradeEvent.attempts == attempts,
                GradeEvent.sent_at.is_(None),
                GradeEvent.failed_at.is_(None),
            )
            .values(**values)
        )
        return result.rowcount == 1


async def _send(event_id, payload):
    request = HTTPRequest(
        endpoint(),
        method="POST",
        body=payload,
        headers={
            "Authorization": f"Bearer {service_token()}",
            "Content-Type": "application/json",
            "Idempotency-Key": event_id,
        },
        follow_redirects=False,
        connect_timeout=5,
        request_timeout=10,
    )
    return await AsyncHTTPClient().fetch(request, raise_error=True)


async def publish_pending(batch_size=100):
    """Publish due signals once. Returns a dict of counts (for logs and tests)."""
    counts = {"sent": 0, "retry": 0, "failed": 0, "stale": 0, "pruned": 0}
    if not enabled():
        return counts
    for _ in range(batch_size):
        claimed = _claim_next()
        if claimed is None:
            break
        pk, event_id, payload, attempts = claimed
        try:
            await _send(event_id, payload)
        except HTTPClientError as exc:
            status = exc.code
            # 599 is Tornado's code for connection errors and timeouts.
            permanent = 400 <= status < 500 and status not in TRANSIENT_STATUSES
            outcome = "failed" if permanent or attempts >= MAX_ATTEMPTS else "retry"
            recorded = _record_outcome(pk, attempts, error=f"HTTP {status}", permanent=permanent)
        except Exception as exc:  # DNS failures, refused connections and similar
            outcome = "failed" if attempts >= MAX_ATTEMPTS else "retry"
            recorded = _record_outcome(pk, attempts, error=type(exc).__name__)
        else:
            outcome, recorded = "sent", _record_outcome(pk, attempts, sent=True)
        if not recorded:
            # Our claim expired and another publisher now owns the row; its outcome stands.
            logger.debug("Discarded the outcome of an expired claim for grade event %s", event_id)
            outcome = "stale"
        elif outcome == "failed":
            logger.error("Grade event %s will not be retried (%s attempts)", event_id, attempts)
        counts[outcome] += 1
    counts["pruned"] = prune()
    if counts["sent"] or counts["retry"] or counts["failed"]:
        logger.info("Grade event publication: %s", counts)
    return counts


def prune():
    cutoff = _now() - timedelta(days=retention_days())
    with scoped_session() as session:
        return (
            session.query(GradeEvent)
            .filter(or_(GradeEvent.sent_at < cutoff, GradeEvent.failed_at < cutoff))
            .delete(synchronize_session=False)
        )
