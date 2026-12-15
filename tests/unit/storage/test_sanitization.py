"""Tests for database transaction replay-safety classification."""

import sqlite3

from sqlalchemy.exc import DBAPIError

from family_assistant.storage.database import (
    _is_retryable,  # noqa: PLC2701 - testing private function behavior
)


class TestIsRetryable:
    """Tests for _is_retryable, which decides whether atomic() replays a closure."""

    @staticmethod
    def _dbapi_error(orig: BaseException) -> DBAPIError:
        return DBAPIError("SELECT 1", {}, orig)

    def test_serialization_failure_is_retryable(self) -> None:
        """40001 rolled back cleanly, so replaying the closure is safe."""

        class MockPostgresError(Exception):
            pgcode = "40001"

        assert _is_retryable(self._dbapi_error(MockPostgresError("conflict"))) is True

    def test_deadlock_is_retryable(self) -> None:
        """40P01 rolled back cleanly, so replaying the closure is safe."""

        class MockPostgresError(Exception):
            pgcode = "40P01"

        assert _is_retryable(self._dbapi_error(MockPostgresError("deadlock"))) is True

    def test_aborted_transaction_is_not_retryable(self) -> None:
        """25P02 means a statement already failed inside this transaction."""

        class MockPostgresError(Exception):
            pgcode = "25P02"

        assert _is_retryable(self._dbapi_error(MockPostgresError("aborted"))) is False

    def test_encoding_error_is_not_retryable(self) -> None:
        """22021 is deterministic: the same bytes fail the same way."""

        class MockPostgresError(Exception):
            pgcode = "22021"

        assert _is_retryable(self._dbapi_error(MockPostgresError("bad bytes"))) is False

    def test_unrecognized_postgres_error_is_not_retryable(self) -> None:
        """An unlisted SQLSTATE is not assumed safe to replay."""

        class MockPostgresError(Exception):
            pgcode = "08006"  # connection_failure

        assert _is_retryable(self._dbapi_error(MockPostgresError("gone"))) is False

    def test_dropped_connection_is_not_retryable(self) -> None:
        """The outcome is unknown -- the commit may have reached the server.

        Replaying would write the closure's rows a second time rather than
        surfacing the uncertainty.
        """
        orig = OSError("connection was closed in the middle of operation")
        assert _is_retryable(self._dbapi_error(orig)) is False

    def test_sqlite_lock_contention_is_retryable(self) -> None:
        """SQLite reports the lock before the transaction does any work."""
        orig = sqlite3.OperationalError("database is locked")
        assert _is_retryable(self._dbapi_error(orig)) is True

    def test_other_sqlite_operational_errors_are_not_retryable(self) -> None:
        """Only lock contention is known to have left nothing behind."""
        orig = sqlite3.OperationalError("disk I/O error")
        assert _is_retryable(self._dbapi_error(orig)) is False
