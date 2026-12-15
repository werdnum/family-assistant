"""
Event listener validation data structures and utilities.
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ValidationError:
    """Represents a validation error for a specific field."""

    field: str
    value: Any
    error: str
    suggestion: str | None = None
    similar_values: list[str] | None = None


@dataclass
class ValidationResult:
    """Result of validating match conditions."""

    valid: bool
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def format_validation_errors(validation: ValidationResult) -> list[str]:
    """Format validation errors as human-readable messages."""
    messages = []

    if not validation.valid:
        messages.append("VALIDATION ISSUES FOUND:")
        for error in validation.errors:
            messages.append(f"- {error.field}: {error.error}")
            if error.suggestion:
                messages.append(f"  Suggestion: {error.suggestion}")
            if error.similar_values and len(error.similar_values) <= 5:
                messages.append(f"  Valid values: {error.similar_values}")

    if validation.warnings:
        messages.append("WARNINGS:")
        for warning in validation.warnings:
            messages.append(f"- {warning}")

    return messages
