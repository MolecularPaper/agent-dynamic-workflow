"""Exceptions shared across layers (no dependencies of their own, so any package may import them)."""


class SetupError(RuntimeError):
    """A configuration or start-up problem the operator has to fix: reported as one line, never a traceback."""
