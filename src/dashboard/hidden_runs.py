"""The runs the operator hid from the run list: a display choice of this machine, kept apart from the runs.

Hiding changes nothing about a run: its messages, branches and agents go on as before. The ids are kept in
``$ADW_HOME/hidden-runs/<project folder>.json`` (a JSON array), named like the default directory of the file
ledger, so the choice outlasts the process and needs no message in the run. The file is read on every use: it is
small, and a second dashboard of the project on this machine (observe mode beside serve mode) sees a change at
its next poll.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path

from src.dashboard.context import DashboardContext
from src.paths import adw_home

log = logging.getLogger(__name__)
_DIRECTORY = "hidden-runs"  # directory of the ADW directory that holds one file per project
_SUFFIX = ".json"
_TEMPORARY_SUFFIX = ".tmp"  # the new content is written to a file of its own beside the list and moved over it
_ENCODING = "utf-8"


def hidden_runs_path(project_root: Path) -> Path:
    """The file that lists the hidden runs of the project in ``project_root``."""
    return adw_home() / _DIRECTORY / f"{project_root.name}{_SUFFIX}"


class HiddenRuns:
    """The hidden runs of the project the dashboard serves."""

    def __init__(self, context: DashboardContext):
        self._context = context

    def path(self) -> Path | None:
        """The file of the open project; None while no project is open."""
        root = self._context.project_root
        return hidden_runs_path(root) if root is not None else None

    def ids(self) -> set[str]:
        """The ids of the hidden runs; none while no project is open or when the file cannot be read."""
        path = self.path()
        if path is None:
            return set()
        try:
            listed = json.loads(path.read_text(encoding=_ENCODING))
        except FileNotFoundError:
            return set()
        except (OSError, ValueError) as exc:
            log.warning("hidden runs: %s is not readable (%s); no run is hidden", path, exc)
            return set()
        return {run for run in listed if isinstance(run, str)} if isinstance(listed, list) else set()

    def hide(self, run: str) -> None:
        self._write(self.ids() | {run})

    def unhide(self, run: str) -> None:
        """Show ``run`` in the list again; also called for a deleted run, whose id is no longer needed."""
        hidden = self.ids()
        if run in hidden:
            self._write(hidden - {run})

    def _write(self, runs: set[str]) -> None:
        path = self.path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        # A temporary file per write: a second dashboard of the project may save the list at the same moment, and
        # a name the two shared would let one move the other's half-written file into place.
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=_TEMPORARY_SUFFIX)
        try:
            with os.fdopen(descriptor, "w", encoding=_ENCODING) as file:  # closes the descriptor, also on failure
                file.write(json.dumps(sorted(runs), indent=1))
            os.replace(temporary, path)  # a reader never sees a half-written list
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
