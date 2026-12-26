"""System clock and UUID generator adapters for application ports."""

from datetime import UTC, datetime
from uuid import uuid4


class SystemClock:
    """Clock adapter returning the current UTC time."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""
        return datetime.now(UTC)


class UuidIdGenerator:
    """IdGenerator adapter backed by uuid4."""

    def new_id(self) -> str:
        """Return a new random UUID string."""
        return str(uuid4())
