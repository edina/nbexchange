from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, Text, Unicode

from nbexchange.models import Base


def _now():
    return datetime.now(timezone.utc)


class GradeEvent(Base):
    """A durable "feedback released" signal waiting to be published to Noteable.

    The row is written in the same transaction as the feedback release, so a
    release can never be recorded without its signal. Noteable reads the grade
    from the course gradebook itself; the event only says *who* to look at.
    """

    __tablename__ = "grade_event"

    id = Column(Integer(), primary_key=True, autoincrement=True)
    event_id = Column(Unicode(36), nullable=False, unique=True)
    payload = Column(Text(), nullable=False)  # JSON document sent verbatim
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    attempts = Column(Integer(), nullable=False, default=0)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True, index=True)
    sent_at = Column(DateTime(timezone=True), nullable=True, index=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Unicode(255), nullable=True)

    def __repr__(self):
        return f"GradeEvent<{self.event_id} sent={self.sent_at is not None}>"
