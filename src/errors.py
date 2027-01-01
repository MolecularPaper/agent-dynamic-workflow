"""Exceptions shared across layers (no dependencies of their own, so any package may import them)."""


class SetupError(RuntimeError):
    """A configuration or start-up problem the operator has to fix: reported as one line, never a traceback.
    ``problem`` names it (a code of ``src/problems.py``) when the application can offer a remedy for it."""

    def __init__(self, message: str, *, problem: str | None = None):
        super().__init__(message)
        self.problem = problem


class UpdateError(SetupError):
    """A newer build of the program could not be looked for, downloaded or started. The message is shown to the
    operator: it says why and what to do."""


class RunDeletionRefused(RuntimeError):
    """A run cannot be deleted as things stand. The message is shown to the operator: it says why and what to do
    before deleting again."""
