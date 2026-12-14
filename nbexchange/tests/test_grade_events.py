import json
import os
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from mock import patch
from nbgrader.utils import make_unique_key, notebook_hash
from tornado.httpclient import HTTPClientError

from nbexchange import grade_events
from nbexchange.database import scoped_session
from nbexchange.handlers.base import BaseHandler
from nbexchange.models.grade_events import GradeEvent
from nbexchange.tests.utils import (  # noqa: F401 "clear_database"
    async_requests,
    clear_database,
    get_feedback_dict,
    get_files_dict,
    timestamp_format,
    tz,
    user_kiz_instructor,
    user_kiz_student,
)

feedback_filename = os.path.join(os.path.dirname(__file__), "data", "assignment-0.6.html")
feedbacks = get_feedback_dict(feedback_filename)
released_files, notebooks, _ = get_files_dict()

ENABLED_ENV = {
    "GRADE_EVENT_ENDPOINT": "http://noteable-api:8000/internal/grade-events/",
    "GRADE_EVENT_SERVICE_TOKEN": "t",
}


def _events():
    with scoped_session() as session:
        return [(row.event_id, json.loads(row.payload)) for row in session.query(GradeEvent).order_by(GradeEvent.id)]


def _release_feedback(app):
    """Release, submit and return feedback for one notebook (a generator for gen_test)."""
    assignment_id, course_id, notebook = "assign_a", "course_2", "notebook"
    student = user_kiz_student
    timestamp = datetime.now(tz).strftime(timestamp_format)
    checksum = notebook_hash(
        feedback_filename, make_unique_key(course_id, assignment_id, notebook, student["name"], timestamp)
    )
    with patch.object(BaseHandler, "get_current_user", return_value=user_kiz_instructor):
        yield async_requests.post(
            app.url + f"/assignment?course_id={course_id}&assignment_id={assignment_id}",
            files=released_files,
            data={"notebooks": [notebook]},
        )
    with patch.object(BaseHandler, "get_current_user", return_value=user_kiz_student):
        yield async_requests.get(app.url + f"/assignment?course_id={course_id}&assignment_id={assignment_id}")
        yield async_requests.post(
            app.url + f"/submission?course_id={course_id}&assignment_id={assignment_id}&timestamp={timestamp}",
            files=released_files,
        )
    url = (
        f"/feedback?assignment_id={assignment_id}&course_id={course_id}&notebook={notebook}"
        f"&student={student['name']}&timestamp={timestamp}&checksum={checksum}"
    )
    with patch.object(BaseHandler, "get_current_user", return_value=user_kiz_instructor):
        response = yield async_requests.post(app.url + url, files=feedbacks)
    shutil.rmtree(app.base_storage_location, ignore_errors=True)
    return response


@pytest.mark.gen_test
def test_feedback_release_records_signal_when_enabled(app, clear_database):  # noqa: F811
    with patch.dict(os.environ, ENABLED_ENV):
        response = yield from _release_feedback(app)
    assert response.json()["success"] is True
    events = _events()
    assert len(events) == 1
    event_id, payload = events[0]
    assert payload["event_id"] == event_id
    assert payload["type"] == "feedback_released"
    assert payload["schema_version"] == 1
    assert payload["organisation_id"] == 1  # the default organisation for test users
    assert payload["course_code"] == "course_2"
    assert payload["assignment_code"] == "assign_a"
    assert payload["student_id"] == user_kiz_student["name"]
    assert payload["notebook"] == "notebook"
    assert datetime.fromisoformat(payload["occurred_at"]).tzinfo is not None


@pytest.mark.gen_test
def test_feedback_release_records_nothing_when_disabled(app, clear_database):  # noqa: F811
    with patch.dict(os.environ, {"GRADE_EVENT_ENDPOINT": "", "GRADE_EVENT_SERVICE_TOKEN": ""}):
        response = yield from _release_feedback(app)
    assert response.json()["success"] is True
    assert _events() == []


def _add_event(**fields):
    with scoped_session() as session:
        event = GradeEvent(event_id=fields.pop("event_id", "e1"), payload='{"x": 1}', **fields)
        session.add(event)
        session.flush()
        return event.id


def _row(pk):
    with scoped_session() as session:
        row = session.get(GradeEvent, pk)
        session.expunge(row)
        return row


@pytest.mark.gen_test
def test_publish_marks_sent_and_sends_auth_headers(app, clear_database):  # noqa: F811
    pk = _add_event()
    sent = []

    async def fake_send(event_id, payload):
        sent.append((event_id, payload, grade_events.service_token()))

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", fake_send):
        counts = yield grade_events.publish_pending()
    assert counts["sent"] == 1
    assert sent == [("e1", '{"x": 1}', "t")]
    row = _row(pk)
    assert row.sent_at is not None and row.attempts == 1 and row.last_error is None


@pytest.mark.gen_test
def test_publish_retries_transient_failures_with_backoff(app, clear_database):  # noqa: F811
    pk = _add_event()

    async def unavailable(event_id, payload):
        raise HTTPClientError(503)

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", unavailable):
        counts = yield grade_events.publish_pending()
        assert counts["retry"] == 1
        # Not due again yet, so a second run does nothing.
        counts = yield grade_events.publish_pending()
        assert counts["retry"] == 0
    row = _row(pk)
    assert row.sent_at is None and row.failed_at is None
    assert row.last_error == "HTTP 503"
    assert row.next_attempt_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)


@pytest.mark.gen_test
def test_publish_stops_on_permanent_rejection(app, clear_database):  # noqa: F811
    pk = _add_event()

    async def rejected(event_id, payload):
        raise HTTPClientError(400)

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", rejected):
        counts = yield grade_events.publish_pending()
    assert counts["failed"] == 1
    row = _row(pk)
    assert row.failed_at is not None and row.last_error == "HTTP 400"


@pytest.mark.gen_test
def test_publish_does_nothing_when_disabled(app, clear_database):  # noqa: F811
    pk = _add_event()
    with patch.dict(os.environ, {"GRADE_EVENT_ENDPOINT": "", "GRADE_EVENT_SERVICE_TOKEN": ""}):
        counts = yield grade_events.publish_pending()
    assert counts == {"sent": 0, "retry": 0, "failed": 0, "stale": 0, "pruned": 0}
    assert _row(pk).attempts == 0


@pytest.mark.gen_test
def test_publish_prunes_old_finished_events(app, clear_database):  # noqa: F811
    old = datetime.now(timezone.utc) - timedelta(days=60)
    _add_event(event_id="old", sent_at=old, created_at=old)
    keep = _add_event(event_id="pending")

    async def ok(event_id, payload):
        return None

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", ok):
        counts = yield grade_events.publish_pending()
    assert counts["pruned"] == 1
    assert _row(keep).sent_at is not None


@pytest.mark.gen_test
def test_publish_claims_each_row_only_when_it_is_sent(app, clear_database):  # noqa: F811
    pks = [_add_event(event_id=f"e{i}") for i in range(3)]
    unclaimed_while_sending_first = []

    async def send(event_id, payload):
        if event_id == "e0":
            unclaimed_while_sending_first.extend(_row(pk).attempts for pk in pks[1:])

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", send):
        counts = yield grade_events.publish_pending()
    assert counts["sent"] == 3
    assert unclaimed_while_sending_first == [0, 0]  # later rows were not claimed early


@pytest.mark.gen_test
def test_outcome_of_an_expired_claim_is_ignored(app, clear_database):  # noqa: F811
    pk = _add_event()

    async def slow_send_then_reclaimed(event_id, payload):
        # The claim expires mid-request and another replica claims the row and gives up on it.
        with scoped_session() as session:
            session.get(GradeEvent, pk).next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        other = grade_events._claim_next()
        assert other is not None and other[3] == 2
        assert grade_events._record_outcome(pk, other[3], error="HTTP 400", permanent=True)

    with patch.dict(os.environ, ENABLED_ENV), patch.object(grade_events, "_send", slow_send_then_reclaimed):
        counts = yield grade_events.publish_pending()
    assert counts == {"sent": 0, "retry": 0, "failed": 0, "stale": 1, "pruned": 0}  # discarded, not "sent"
    row = _row(pk)
    assert row.failed_at is not None and row.sent_at is None  # exactly one outcome
    assert row.attempts == 2
