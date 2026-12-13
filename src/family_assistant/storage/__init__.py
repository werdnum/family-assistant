import asyncio
import logging
import os
import random
import traceback
from typing import Any

from alembic.config import Config as AlembicConfig
from sqlalchemy import (
    inspect,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from alembic import command as alembic_command

# Import base components using absolute package paths
from family_assistant.paths import PROJECT_ROOT
from family_assistant.storage.base import (
    create_engine_with_sqlite_optimizations,
    metadata,
)
from family_assistant.storage.calendar_provenance import calendar_event_provenance_table
from family_assistant.storage.chatgpt_plan import chatgpt_plan_credentials_table
from family_assistant.storage.claude_agent_sessions import (
    claude_agent_session_entries_table,
    claude_agent_session_turns_table,
)

# Import table definitions for direct use
from family_assistant.storage.confirmation_requests import confirmation_requests_table
from family_assistant.storage.conversation_shares import (
    conversation_message_shares_table,
    conversation_shares_table,
)
from family_assistant.storage.conversation_summaries import (
    conversation_summaries_table,
)
from family_assistant.storage.conversation_threads import (
    conversation_homes_table,
    conversation_read_markers_table,
    conversation_threads_table,
)
from family_assistant.storage.database import Database
from family_assistant.storage.delegation_runs import delegation_runs_table
from family_assistant.storage.email import received_emails_table
from family_assistant.storage.error_logs import error_logs_table
from family_assistant.storage.events import (
    EventActionType,
    EventSourceType,
    event_listeners_table,
    recent_events_table,
)
from family_assistant.storage.history_compaction import history_compaction_events_table
from family_assistant.storage.ios_push_token import ios_push_tokens_table
from family_assistant.storage.mcp_event_cursors import mcp_event_cursors_table
from family_assistant.storage.memory_change_log import memory_change_log_table
from family_assistant.storage.memory_review import (
    memory_contribution_state_table,
    memory_review_watermarks_table,
)
from family_assistant.storage.memory_store import memory_store_table
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.notes import notes_table
from family_assistant.storage.oauth_connections import (
    pending_oauth_flows_table,
    user_oauth_connections_table,
)
from family_assistant.storage.push_subscription import push_subscriptions_table
from family_assistant.storage.schedule_automations import schedule_automations_table
from family_assistant.storage.scripts import scripts_table
from family_assistant.storage.taint_audit import taint_audit_events_table
from family_assistant.storage.tasks import tasks_table
from family_assistant.storage.turn_feedback import turn_feedback_table
from family_assistant.storage.user_questions import user_questions_table
from family_assistant.storage.voice_sessions import voice_sessions_table

logger = logging.getLogger(__name__)

# --- Vector Storage Imports ---
try:
    # Use absolute package path
    from family_assistant.storage.vector import (
        Base as VectorBase,  # For ORM
    )
    from family_assistant.storage.vector import (
        Document,  # Protocol for document structure
    )

    VECTOR_STORAGE_ENABLED = True
except ImportError:
    # Define placeholder types if vector_storage is not available
    class Base:  # type: ignore
        pass

    VectorBase = Base  # type: ignore
    Document = Any  # type: ignore # Placeholder for the Document protocol if import fails
    logger.warning("storage/vector.py not found. Vector storage features disabled.")
    VECTOR_STORAGE_ENABLED = False


# --- Helper Functions for Database Initialization (Refactored) ---


async def _is_alembic_managed(engine: AsyncEngine) -> bool:
    """Checks if the database schema is managed by Alembic."""
    logger.info("Inspecting database for alembic_version table...")
    async with engine.connect() as conn:

        def inspector_sync(sync_conn: Connection) -> bool:
            """Checks for alembic_version table."""
            inspector = inspect(sync_conn)
            # Ensure inspector is valid before calling methods
            if inspector is None:
                logger.error("SQLAlchemy inspector could not be created.")
                raise RuntimeError("Failed to create SQLAlchemy inspector.")
            found_tables = inspector.get_table_names()
            logger.debug(f"Tables found by inspector: {found_tables}")
            return "alembic_version" in found_tables

        is_managed = await conn.run_sync(inspector_sync)  # No tuple return needed
        logger.info(f"Alembic version table found: {is_managed}")
        return is_managed


async def _log_current_revision(engine: AsyncEngine) -> None:
    """Logs the current Alembic revision stored in the database."""
    logger.info("Querying current revision from alembic_version table...")
    async with engine.connect() as conn_check:

        def sync_check_revision(sync_conn: Connection) -> str | None:
            inspector = inspect(sync_conn)
            if inspector is None:
                logger.error(
                    "SQLAlchemy inspector could not be created for revision check."
                )
                raise RuntimeError(
                    "Failed to create SQLAlchemy inspector for revision check."
                )
            if "alembic_version" not in inspector.get_table_names():
                logger.warning(
                    "Alembic version table not found when trying to query revision."
                )
                return None
            try:
                result = sync_conn.execute(
                    text("SELECT version_num FROM alembic_version")
                )
                return result.scalar_one_or_none()  # Fetch one scalar value or None
            except Exception as query_err:
                logger.exception(f"Error querying alembic_version table: {query_err!r}")
                return None

        current_revision = await conn_check.run_sync(sync_check_revision)
        logger.info(
            f"Current Alembic revision in DB: {current_revision or 'Could not determine / Not applicable'}"
        )


def _get_alembic_config(engine: AsyncEngine) -> AlembicConfig:
    """Loads the Alembic configuration."""
    alembic_ini_env_var = os.getenv("ALEMBIC_CONFIG")
    project_root = str(PROJECT_ROOT)
    default_alembic_ini_path = os.path.join(project_root, "alembic.ini")

    if alembic_ini_env_var:
        if os.path.exists(alembic_ini_env_var):
            alembic_ini_path = alembic_ini_env_var
            logger.info(
                f"Using Alembic config from environment variable: {alembic_ini_path}"
            )
        else:
            logger.error(
                f"ALEMBIC_CONFIG environment variable points to non-existent file: {alembic_ini_env_var}"
            )
            raise FileNotFoundError(
                f"Alembic config file specified in ALEMBIC_CONFIG not found: {alembic_ini_env_var}"
            )
    else:
        alembic_ini_path = default_alembic_ini_path
        logger.info(
            f"ALEMBIC_CONFIG env var not set. Using default path: {alembic_ini_path}"
        )
        if not os.path.exists(alembic_ini_path):
            logger.error(
                f"Default alembic config file not found at {alembic_ini_path}. Cannot proceed."
            )
            raise FileNotFoundError(
                f"Alembic config file not found: {alembic_ini_path}"
            )

    alembic_cfg = AlembicConfig(alembic_ini_path)
    # ConfigParser uses % for interpolation, so we need to escape them as %%
    # This is especially important when URLs contain encoded characters like %2A
    db_url = engine.url.render_as_string(hide_password=False)
    escaped_url = db_url.replace("%", "%%")
    alembic_cfg.set_main_option("sqlalchemy.url", escaped_url)
    logger.info(
        f"Alembic config loaded. Using script_location: {alembic_cfg.get_main_option('script_location')}"
    )
    return alembic_cfg


async def _run_alembic_command(
    engine: AsyncEngine, config: AlembicConfig, command_name: str, *args: str
) -> None:
    """Executes an Alembic command asynchronously with detailed logging."""
    command_func = getattr(alembic_command, command_name)
    args_repr = ", ".join(map(repr, args))
    logger.info(f"Preparing to run Alembic command: {command_name}({args_repr})")

    async with engine.begin() as conn:

        def sync_command_wrapper(sync_conn: Connection) -> None:
            """Wrapper to run alembic commands with an existing connection."""
            logger.info(f"[sync] Setting connection for Alembic: {sync_conn!r}")
            if sync_conn.dialect.name == "postgresql":
                # The outer transaction owns the commit for both this setting
                # and Alembic's work. SET LOCAL exempts migrations from the
                # application's query ceiling without leaking the exemption
                # when the connection returns to the pool.
                sync_conn.exec_driver_sql("SET LOCAL statement_timeout = 0")
            config.attributes["connection"] = sync_conn
            logger.info(f"[sync] Executing: {command_name}({args_repr})")
            try:
                command_func(config, *args)
                logger.info(f"[sync] Successfully executed: {command_name}")
            except Exception as e:
                logger.exception(f"[sync] Error during {command_name}: {e!r}")
                raise

        try:
            await conn.run_sync(sync_command_wrapper)
            logger.info(f"Alembic command {command_name} completed.")
        except Exception as e:
            logger.exception(f"Failed to run Alembic command {command_name}: {e!r}")
            raise


async def _create_initial_schema(engine: AsyncEngine) -> None:
    """Creates all tables defined in the SQLAlchemy metadata."""
    logger.info("Creating tables from SQLAlchemy metadata...")
    async with engine.begin() as conn:
        # For PostgreSQL, create pgvector extension before creating tables
        if engine.dialect.name == "postgresql":
            logger.info("Creating pgvector extension for PostgreSQL...")
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            logger.info("pgvector extension created or already exists.")

        await conn.run_sync(metadata.create_all)
    logger.info("Tables created.")


async def _initialize_vector_storage(engine: AsyncEngine) -> None:
    """Initializes vector database components if enabled."""
    if VECTOR_STORAGE_ENABLED:
        logger.info("Initializing vector DB components...")
        try:
            # Use Database which handles its own retry logic for execution
            vector_init_context = Database(engine=engine)
            await vector_init_context.vector.init_db()
            logger.info("Vector DB components initialized successfully.")
        except Exception as vec_e:
            logger.exception(
                f"Failed to initialize vector database components: {vec_e!r}"
            )
            # Decide if this failure should prevent startup. For now, re-raise.
            raise
    else:
        logger.info("Vector storage is disabled, skipping initialization.")


# --- Main Initialization Function ---


def _is_transient_db_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is worth retrying during initialization.

    Only connection-level failures are transient: the database may still be
    starting up or briefly unreachable, so backing off and retrying can succeed.
    Deterministic errors — bad DDL/DML (``ProgrammingError``), constraint or
    value-truncation failures (``IntegrityError``/``DataError``), or
    misconfiguration — will fail identically on every attempt, so they are
    treated as fatal and surfaced immediately rather than being masked by ~8
    minutes of pointless backoff (which previously turned a clear
    ``StringDataRightTruncation`` into a misleading downstream cascade).
    """
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True
    if isinstance(exc, DBAPIError):
        return bool(exc.connection_invalidated)
    # While PostgreSQL is still coming up, asyncpg can surface a bare connection
    # timeout or OS-level connection error that never gets wrapped in a
    # DBAPIError. These are connection-level and transient. (In Python 3.11+
    # ``asyncio.TimeoutError`` is an alias of the builtin ``TimeoutError``.)
    return isinstance(exc, (TimeoutError, ConnectionError))


async def _initialize_db_once(engine: AsyncEngine) -> None:
    alembic_cfg = _get_alembic_config(engine)
    has_version_table = await _is_alembic_managed(engine)
    if has_version_table:
        await _log_current_revision(engine)
        await _run_alembic_command(engine, alembic_cfg, "upgrade", "head")
        return

    logger.info("New DB: creating schema, stamping with Alembic head...")
    await _create_initial_schema(engine)
    await _run_alembic_command(engine, alembic_cfg, "ensure_version")
    await _run_alembic_command(engine, alembic_cfg, "stamp", "head")
    await _initialize_vector_storage(engine)


async def init_db(engine: AsyncEngine) -> None:
    """
    Initializes the database with robust retry logic.

    - Checks for Alembic management and runs upgrades if needed.
    - Otherwise, creates schema, stamps with Alembic head, and initializes vector storage.

    Only transient (connection-level) failures are retried; deterministic errors
    fail fast. See :func:`_is_transient_db_error`.
    """
    max_retries = 10
    base_delay = 2.0  # Increased base delay
    last_exception: Exception | None = None

    for attempt in range(max_retries):
        try:
            logger.info(
                f"Checking database state (attempt {attempt + 1}/{max_retries})..."
            )
            await _initialize_db_once(engine)
            logger.info("Database initialization successful.")
            return

        except Exception as e:
            last_exception = e
            if not _is_transient_db_error(e):
                logger.exception(
                    f"Non-transient error during database initialization; not "
                    f"retrying: {e!r}"
                )
                raise
            logger.warning(
                f"Transient DB error on attempt {attempt + 1}: {e!r}. Retrying..."
            )

        if attempt < max_retries - 1:
            delay = base_delay * (2**attempt) + random.uniform(0, base_delay * 0.5)
            logger.info(f"Retrying init_db in {delay:.2f} seconds...")
            await asyncio.sleep(delay)

    logger.critical(
        f"Database initialization failed after {max_retries} attempts. Last error: {last_exception!r}",
        exc_info=last_exception,
    )
    raise RuntimeError(
        f"Database initialization failed after multiple retries. Last error: {last_exception!r} with traceback "
        + "\n".join(traceback.format_exception(last_exception))
    )


# --- Exports ---
# Re-export functions and tables from specific modules to maintain the facade
# Define __all__ AFTER all functions/variables it references are defined.
__all__ = [
    "Database",
    # Enums
    "EventActionType",
    "EventSourceType",
    "calendar_event_provenance_table",
    "chatgpt_plan_credentials_table",
    "claude_agent_session_entries_table",
    "claude_agent_session_turns_table",
    "confirmation_requests_table",
    "conversation_homes_table",
    "conversation_message_shares_table",
    "conversation_read_markers_table",
    "conversation_shares_table",
    "conversation_summaries_table",
    "conversation_threads_table",
    "create_engine_with_sqlite_optimizations",
    "delegation_runs_table",
    "error_logs_table",
    "event_listeners_table",
    "history_compaction_events_table",
    "init_db",  # Now defined above
    "ios_push_tokens_table",
    "mcp_event_cursors_table",
    "memory_change_log_table",
    "memory_contribution_state_table",
    "memory_review_watermarks_table",
    "memory_store_table",
    "message_history_table",
    "metadata",
    # Tables - still exported for direct use
    "notes_table",
    "pending_oauth_flows_table",
    "push_subscriptions_table",
    "received_emails_table",
    "recent_events_table",
    "schedule_automations_table",
    "scripts_table",
    "taint_audit_events_table",
    "tasks_table",
    "turn_feedback_table",
    "user_oauth_connections_table",
    "user_questions_table",
    "voice_sessions_table",
    # Vector Storage Exports are added conditionally below
    # The names themselves will be defined (real or placeholder)
    # __all__ controls `from .storage import *` and documents the public API
]

# Extend __all__ conditionally for vector storage if it was enabled.
# Check if vector_storage specific names are available and if the feature is enabled.
if VECTOR_STORAGE_ENABLED:
    __all__.extend([
        "Document",  # Protocol for document structure
        "VectorBase",
    ])
# --- Email Storage (Moved to storage/email.py, re-exported here for compatibility) ---
