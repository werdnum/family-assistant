"""Tests for Alembic migrations using pytest-alembic.

The pytest-alembic built-in tests (``test_upgrade``, ``test_up_down_consistency``,
``test_model_definitions_match_ddl``, ``test_single_head_revision``) are
parametrized over both SQLite and PostgreSQL via the ``alembic_engine`` fixture
(defined in ``tests/conftest.py``).

Running them against real PostgreSQL is what makes these tests a general
validator rather than a smoke test: SQLite silently ignores constraints that
PostgreSQL enforces (``VARCHAR`` lengths, ``NOT NULL``/``CHECK``/``FK``
semantics, type affinity, server defaults). For example, ``test_upgrade`` on
PostgreSQL inserts every revision id into ``alembic_version.version_num``
(``VARCHAR(32)`` by default); a revision id longer than 32 characters fails the
upgrade with ``StringDataRightTruncation`` naming the offender, with no
hardcoded length check needed.
"""

from pathlib import Path

import pytest
from alembic.config import Config

# Import pytest-alembic built-in tests
from pytest_alembic import MigrationContext
from pytest_alembic.tests import (
    test_model_definitions_match_ddl,
    test_single_head_revision,
    test_up_down_consistency,
    test_upgrade,
)
from sqlalchemy import Engine, text

from family_assistant.storage.events import EventSourceType

# Re-export the tests to ensure they're available
__all__ = [
    "test_model_definitions_match_ddl",
    "test_single_head_revision",
    "test_up_down_consistency",
    "test_upgrade",
]


@pytest.fixture
def alembic_config() -> Config:
    """
    Override this fixture to provide the alembic config object.
    """

    # Use relative path to alembic.ini
    config_path = Path(__file__).parent.parent / "alembic.ini"
    return Config(str(config_path))


def test_event_source_enum_has_every_source(
    alembic_runner: MigrationContext, alembic_engine: Engine
) -> None:
    """The migrated PostgreSQL ``eventsourcetype`` enum names every Python source.

    Metadata-created test databases always match the Python enum, so a source
    added without extending the deployed enum would only fail in production.
    """
    if alembic_engine.dialect.name != "postgresql":
        pytest.skip("only PostgreSQL stores eventsourcetype as a native enum")
    alembic_runner.migrate_up_to("heads")
    with alembic_engine.connect() as connection:
        labels = set(
            connection.execute(
                text("SELECT unnest(enum_range(NULL::eventsourcetype))::text")
            ).scalars()
        )
    assert labels == {member.name for member in EventSourceType}
