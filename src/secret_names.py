"""Which environment variables hold credentials, judged by their names.

The secret store accepts a name only when it contains one of ``SECRET_HINTS``; every command ADW runs for an
agent gets an environment without the variables ``is_scrubbed`` names, so a stored value never reaches a Worker
command. (A program the operator has ADW run, the ``claude`` CLI, gets the whole environment, like the CLI the
provider itself starts: ``src.tools.shell.run_program``.)
"""

from __future__ import annotations

# Words a secret variable name must contain: the dashboard store accepts such names only.
SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
# Variables removed from the environment of Worker commands, the final checks and the docker CLI. The first words
# are the ones a stored secret must contain (so every stored value is removed); the others catch credentials
# commonly found in a developer's shell (GOOGLE_APPLICATION_CREDENTIALS, *_PASSWD, *_PRIVATE_*, SSH_AUTH_SOCK,
# *_AUTH*). With tools.sandbox.kind: none this is a courtesy filter only: a command runs as the same user and can
# read this process's environment from /proc (docs/design/07-security-cost.md).
SCRUB_WORDS = SECRET_HINTS + ("CREDENTIAL", "PASSWD", "PRIVATE", "AUTH")
_SCRUB_NAMES = frozenset({"KUBECONFIG", "DATABASE_URL"})


def is_scrubbed(name: str) -> bool:
    """Whether the variable ``name`` is kept out of the environment of commands and redacted in files."""
    upper = name.upper()
    return upper in _SCRUB_NAMES or any(word in upper for word in SCRUB_WORDS)
