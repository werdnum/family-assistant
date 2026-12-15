"""Error log storage models."""

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Integer,
    String,
    Table,
    Text,
)
from sqlalchemy.sql import functions as func

from family_assistant.storage.base import metadata

# Define the error_logs table
error_logs_table = Table(
    "error_logs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "timestamp",
        DateTime(timezone=True),
        nullable=False,
        default=func.now(),
        index=True,
    ),
    Column("logger_name", String(255), nullable=False, index=True),
    Column("level", String(50), nullable=False, index=True),
    Column("message", Text, nullable=False),
    # Error details
    Column("exception_type", String(255)),
    Column("exception_message", Text),
    Column("traceback", Text),
    # Context
    Column("module", String(255), index=True),
    Column("function_name", String(255)),
    # Additional metadata
    Column("extra_data", JSON),
)
