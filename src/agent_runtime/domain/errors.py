"""Domain error values shared by Run states and budget enforcement."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RunError:
    """Confirmed failure of a Run, exposed through the API."""

    code: str
    message: str
