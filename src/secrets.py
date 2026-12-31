"""Secrets (API keys, bot tokens) entered in the dashboard.

Every part of ADW keeps reading secrets from environment variables (``ProviderConfig.api_key_env``,
``DiscordConfig.token_env``, ``GITHUB_TOKEN``, ``GITLAB_TOKEN``); this module is another way to fill
those variables. Values saved in the dashboard go to one file outside every repository,
``$ADW_HOME/secrets.yaml`` (default ``~/.adw/secrets.yaml``), created readable by its owner only, and
are exported into ``os.environ`` at startup and on every change. They are never written into
``.adw/config.yaml`` (which is committed) and never returned by the API: the dashboard sees only
whether a variable is set, where it comes from and its last characters.

Limits: the file is plain text protected by file permissions alone (no OS keychain); on Windows the
permission bits are not enforced, so the file relies on the profile directory's ACL. The secret words also
keep a stored value out of Worker commands and docker (``tools/shell.py::scrubbed_env``); git runs with the
full environment, since credential helpers may read a token from it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
import time
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import yaml

from src.config import (
    GITHUB_TOKEN_ENV,
    GITLAB_TOKEN_ENV,
    MESSENGER_DISCORD,
    UPDATE_TOKEN_ENV,
    AdwConfig,
)
from src.errors import SetupError
from src.explain import explain_read_failure
from src.i18n import t
from src.llm.base import CLI_LOGIN_KINDS
from src.paths import adw_home
from src.secret_names import SECRET_HINTS, is_scrubbed

__all__ = ["SecretStore", "hint_of", "load_config", "redact", "secret_names"]

log = logging.getLogger(__name__)
_REDACT_MIN_CHARS = 8  # shorter values of secret-named variables are not replaced (too many false matches)

_SECRET_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# A name must look like a secret (src.secret_names.SECRET_HINTS): these are the words tools/shell.py::
# scrubbed_env strips from the environment of Worker commands and docker, so a value stored here never reaches
# them. It also keeps the configuration (which the dashboard can edit) from naming PATH, LD_PRELOAD, PYTHONPATH, ...
_MAX_VALUE_CHARS = 4096
_HINT_MIN_CHARS = 12  # shorter values get no hint: the tail would be most of the value


# What the process environment held before the store first replaced a variable (process-wide: every
# SecretStore instance shares it). delete() restores it, so
# removing a saved value falls back to the shell's value instead of leaving the variable unset.
_inherited: dict[str, str | None] = {}


def _remember(env: MutableMapping[str, str], name: str) -> None:
    _inherited.setdefault(name, env.get(name))


def redact(text: str, environ: MutableMapping[str, str] | None = None) -> str:
    """``text`` with the value of every secret-named environment variable (the names ``tools/shell.py``
    strips from Worker commands) replaced by ``[redacted]``: for files that keep provider errors or tool
    output (the trace, the log file), where a URL or a message can carry a key."""
    env = os.environ if environ is None else environ
    values = sorted({v for k, v in env.items() if v and len(v) >= _REDACT_MIN_CHARS and is_scrubbed(k)},
                    key=len, reverse=True)
    for value in values:
        if value in text:
            text = text.replace(value, "[redacted]")
    return text


# What reads a secret, as the secrets screen names it in the tooltip of the variable
_USED_BY_PROVIDER = "secrets.used_by.provider"
_USED_BY_DISCORD = "secrets.used_by.discord"
_USED_BY_GITHUB = "secrets.used_by.github"
_USED_BY_GITLAB = "secrets.used_by.gitlab"
_USED_BY_UPDATE = "secrets.used_by.update"


def secret_names(cfg: AdwConfig) -> dict[str, list[str]]:
    """Environment variable name -> what reads it, in the operator's words. Only these names can be set
    through the dashboard: the process environment holds more than secrets (PATH, LD_PRELOAD, ...)."""
    uses: dict[str, list[str]] = {}
    for name, provider in cfg.models.providers.items():
        if provider.api_key_env and provider.kind not in CLI_LOGIN_KINDS:
            uses.setdefault(provider.api_key_env, []).append(t(_USED_BY_PROVIDER, name=name))
    if cfg.messenger.type == MESSENGER_DISCORD:
        uses.setdefault(cfg.messenger.discord.token_env, []).append(t(_USED_BY_DISCORD))
    # Names the store would refuse anyway (a provider whose api_key_env is PATH) are not offered.
    uses = {n: u for n, u in uses.items() if _SECRET_NAME.fullmatch(n) and any(h in n for h in SECRET_HINTS)}
    if cfg.git.create_pr:
        if cfg.git.hosting in ("auto", "github"):
            uses.setdefault(GITHUB_TOKEN_ENV, []).append(t(_USED_BY_GITHUB))
        if cfg.git.hosting in ("auto", "gitlab"):
            uses.setdefault(GITLAB_TOKEN_ENV, []).append(t(_USED_BY_GITLAB))
    # The update of the program reads the builds with its own token, or with the GitHub token when that is set.
    uses.setdefault(UPDATE_TOKEN_ENV, []).append(t(_USED_BY_UPDATE))
    if GITHUB_TOKEN_ENV in uses:
        uses[GITHUB_TOKEN_ENV].append(t(_USED_BY_UPDATE))
    return uses


def hint_of(value: str) -> str | None:
    return f"…{value[-4:]}" if len(value) >= _HINT_MIN_CHARS else None


class SecretStore:
    def __init__(self, path: Path | None = None):
        self.path = path or adw_home() / "secrets.yaml"

    # ------------------------------------------------------------------ file
    def load(self) -> dict[str, str]:
        """The saved values that can be exported: see ``read`` for what is left out and why."""
        return self.read()[0]

    def problems(self) -> list[str]:
        """Entries of the file that are kept but not exported (``read``), one message each, for the page."""
        return self.read()[2]

    def read(self) -> tuple[dict[str, str], dict[str, Any], list[str]]:
        """``(values, kept, problems)`` from the file. A file that cannot be read is a ``SetupError`` (one line
        in the application panel, 400 from the dashboard) with the path to repair, not a traceback.

        - Entries whose *name* the store would refuse (``check_name``) are dropped with a warning and are not
          written back: ``export`` puts every value into the environment, and only names this module accepts
          are removed from Worker commands again (a hand-edited PATH or LD_PRELOAD must never reach them).
        - Entries whose *value* is not a string (YAML read ``0123`` as 83 and ``yes`` as True: the exported
          text would be wrong) are not exported either, but they are the operator's data: they stay in
          ``kept`` so the next write preserves them verbatim, and ``problems`` names them for the page."""
        if not self.path.exists():
            return {}, {}, []
        try:
            text = self.path.read_text(encoding="utf-8")
            data = yaml.safe_load(text) or {}
            # The same text with every scalar as its source string: what the operator typed, for entries
            # safe_load turned into something else (``0123`` -> 83, ``12:34`` -> 754).
            raw = yaml.load(text, Loader=yaml.BaseLoader) or {}  # noqa: S506 - BaseLoader builds no objects
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:  # a hand-edited file saved as cp949, too
            # the reason without the parser's excerpt of the file: the excerpt is a line of secrets
            raise SetupError(t("errors.secrets.unreadable", path=self.path, reason=explain_read_failure(exc))) from exc
        if not isinstance(data, dict):
            raise SetupError(t("errors.secrets.not_a_mapping", path=self.path))
        values: dict[str, str] = {}
        kept: dict[str, Any] = {}
        problems: list[str] = []
        for key, value in data.items():
            if value is None or str(value) == "":
                continue
            try:
                self.check_name(str(key))
            except ValueError:
                log.warning("%s: ignoring %r (not a name the store accepts); the entry is dropped when the file is "
                            "next written", self.path, key)
                continue
            if not isinstance(value, str):
                problem = t("errors.secrets.unquoted_value", name=key, kind=type(value).__name__, path=self.path)
                log.warning("%s: the value of %s must be quoted (YAML read it as %s); it is kept in the file but not "
                            "exported", self.path, key, type(value).__name__)
                source = raw.get(key) if isinstance(raw, dict) else None
                kept[str(key)] = source if isinstance(source, str) else value  # the typed text when it is a scalar
                problems.append(problem)
                continue
            values[str(key)] = value
        return values, kept, problems

    def _write(self, values: dict[str, str], kept: dict[str, Any] | None = None) -> None:
        """Write ``values`` plus the entries ``read`` kept (a value the operator saved here wins).

        A kept scalar is written as the text it was read from (``KEY: 0123``, unquoted, so it stays the
        reported problem and no digit is lost); a kept list or mapping is dumped as YAML read it."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        extra = {k: v for k, v in (kept or {}).items() if k not in values}
        text = yaml.safe_dump(dict(sorted(values.items())), sort_keys=False, allow_unicode=True) if values else ""
        for key, source in sorted(extra.items()):
            text += (f"{key}: {source}\n" if isinstance(source, str)
                     else yaml.safe_dump({key: source}, sort_keys=False, allow_unicode=True))
        text = text or "{}\n"
        # Written owner-only from the first byte (a chmod after writing would leave a window), then
        # moved into place so a crash cannot leave a half-written file.
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".secrets-", suffix=".tmp")
        try:
            if hasattr(os, "fchmod"):  # Unix only: on Windows the file relies on the profile directory's ACL
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:  # closes fd, also when the write fails
                fd = -1
                fh.write(text)
            os.replace(tmp, self.path)
        except BaseException:
            if fd != -1:
                os.close(fd)  # otherwise the descriptor leaks and Windows cannot unlink the open file
            with contextlib.suppress(OSError):  # the temp file may not exist yet (mkstemp itself failed)
                os.unlink(tmp)
            raise
        # A pre-existing file keeps its mode through os.replace; chmod can fail on filesystems without POSIX
        # modes (some network or Windows mounts) and the store is still usable then.
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)

    def discard_broken(self) -> str | None:
        """Move a file that cannot be read aside (``secrets.yaml.broken-<time>``) so the store is empty and
        usable again; the page offers this when the file is unreadable. Returns the new name, or None when
        the file was readable (nothing is moved then) or absent."""
        try:
            self.load()
            return None
        except SetupError:
            pass
        aside = self.path.with_name(f"{self.path.name}.broken-{int(time.time())}")
        os.replace(self.path, aside)
        return str(aside)

    # ------------------------------------------------------------------ changes
    @staticmethod
    def check_name(name: str) -> str:
        """``name`` when the store accepts it as the name of a secret (ValueError otherwise). The message does not
        repeat ``name``: what is refused here is often a key or token typed where its name belongs."""
        if not _SECRET_NAME.fullmatch(name or ""):
            raise ValueError(t("errors.secrets.name_format"))
        if not any(h in name for h in SECRET_HINTS):
            raise ValueError(t("errors.secrets.name_hint", hints=", ".join(SECRET_HINTS)))
        return name

    def set(self, name: str, value: str, environ: dict[str, str] | None = None) -> None:
        """Store ``name`` and export it into ``environ`` (``os.environ`` by default)."""
        self.check_name(name)
        value = value.strip()
        if not value:
            raise ValueError(t("errors.secrets.empty_value"))
        if len(value) > _MAX_VALUE_CHARS or any(ch < " " for ch in value):
            raise ValueError(t("errors.secrets.bad_value", limit=_MAX_VALUE_CHARS))
        values, kept, _ = self.read()
        values[name] = value
        kept.pop(name, None)  # saving a proper value replaces an unquoted one of the same name
        self._write(values, kept)
        env = os.environ if environ is None else environ
        _remember(env, name)
        env[name] = value

    def delete(self, name: str, environ: dict[str, str] | None = None) -> bool:
        """Forget ``name``. When the store was its source in ``environ``, the variable goes back to the value
        the process inherited (the shell's), or is unset when there was none. Returns whether the store held it."""
        self.check_name(name)
        values, kept, _ = self.read()
        stored = values.pop(name, None)
        if stored is None:
            if kept.pop(name, None) is None:
                return False
            self._write(values, kept)  # an unquoted entry can at least be deleted from the page
            return True
        self._write(values, kept)
        env = os.environ if environ is None else environ
        if env.get(name) == stored:
            original = _inherited.pop(name, None)
            if original is not None:
                env[name] = original
            else:
                del env[name]
        return True

    def export(self, environ: dict[str, str] | None = None) -> list[str]:
        """Put every stored value into ``environ`` (over a variable of the same name: what the operator
        saved in the dashboard is what the dashboard shows as in effect). Returns the exported names."""
        env = os.environ if environ is None else environ
        values = self.load()
        for name, value in values.items():
            _remember(env, name)
            env[name] = value
        return sorted(values)

    # ------------------------------------------------------------------ status
    def status(self, cfg: AdwConfig, environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """One row per variable the configuration refers to, without values: ``set``, ``source``
        (``store`` | ``environment`` | ``None``) and a four-character ``hint`` for long values."""
        env = os.environ if environ is None else environ
        stored = self.load()
        rows = []
        for name, used_by in sorted(secret_names(cfg).items()):
            value = env.get(name)
            source = None
            if value:
                source = "store" if stored.get(name) == value else "environment"
            rows.append({"name": name, "used_by": used_by, "set": bool(value), "source": source,
                         "hint": hint_of(value) if value else None})
        return rows


def load_config(project_root: Path, store: SecretStore) -> AdwConfig:
    """The project configuration for a process that starts: the values ``store`` holds are put into the
    environment first, since every key and token the configuration names is read from there."""
    store.export()
    return AdwConfig.load(project_root)
