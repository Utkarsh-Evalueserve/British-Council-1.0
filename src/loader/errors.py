"""Exceptions raised by the workbook loader."""
from __future__ import annotations


class WorkbookValidationError(Exception):
    """Raised when the workbook fails validation. Carries every problem found."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__(
            f"Workbook validation failed with {len(self.errors)} error(s):\n"
            + "\n".join(f"  - {e}" for e in self.errors)
        )
