import asyncio
from datetime import datetime, timezone

from sqlalchemy.dialects import postgresql

from services.identification.lifecycle import (
    recover_expired_processing_results,
)


class ExecuteResult:
    rowcount = 1


class RecordingSession:
    def __init__(self):
        self.statements = []
        self.commits = 0

    async def execute(self, statement):
        self.statements.append(statement)
        return ExecuteResult()

    async def commit(self):
        self.commits += 1


class SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def _factory(session):
    return lambda: SessionContext(session)


def _sql(statement):
    return str(statement.compile(dialect=postgresql.dialect()))


def test_startup_recovery_marks_expired_processing_rows_retryable():
    session = RecordingSession()
    now = datetime(2026, 9, 6, tzinfo=timezone.utc)

    recovered = asyncio.run(
        recover_expired_processing_results(_factory(session), now=now)
    )

    sql = _sql(session.statements[0])
    params = session.statements[0].compile(dialect=postgresql.dialect()).params
    assert recovered == 1
    assert "classification_results.lease_expires_at" in sql
    assert "classification_results.lease_expires_at IS NULL" in sql
    assert "FAILED" in params.values()
    assert session.commits == 1
