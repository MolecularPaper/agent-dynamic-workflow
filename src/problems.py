"""Codes of the problems ADW can name: failures whose cause is outside ADW and that the operator resolves.

The code that detects a problem tags it with one of these (``SetupError.problem``, ``diagnose``);
``src/diagnosis.py`` words each code and lists its remedies. No dependencies, so any package may import it.
"""

from __future__ import annotations

from typing import Final

# A model call that fails the same way until the operator acts.
CLAUDE_CODE_OUTDATED: Final = "claude_code_outdated"  # the installed Claude Code is too old for the model
CLAUDE_CODE_BELOW_POLICY: Final = "claude_code_below_policy"  # ... or for the organization's minimum version
CLAUDE_CODE_MISSING: Final = "claude_code_missing"  # no `claude` program on this machine
CLAUDE_CODE_LOGIN: Final = "claude_code_login"  # not logged in, or the login expired or was revoked
MODEL_UNAVAILABLE: Final = "model_unavailable"  # the account cannot use the selected model
PROVIDER_REJECTED: Final = "provider_rejected"  # the provider refused the API key or the account (no credit)
# A model call that may succeed on a later attempt without the operator.
PROVIDER_BUSY: Final = "provider_busy"  # overload, rate limit, network

# The runtime cannot start.
DISCORD_TOKEN_MISSING: Final = "discord_token_missing"
DISCORD_TOKEN_REJECTED: Final = "discord_token_rejected"
DISCORD_INTENT_DISABLED: Final = "discord_intent_disabled"  # the Message Content intent is off
DISCORD_GUILD_UNREACHABLE: Final = "discord_guild_unreachable"  # no id, an unknown id, or the bot is not a member
MANAGEMENT_MODEL_INVALID: Final = "management_model_invalid"
CLAUDE_UNAVAILABLE: Final = "claude_unavailable"  # no usable provider for the Management agents
CLI_PATH_INVALID: Final = "cli_path_invalid"  # the `cli_path` of a provider names no program that can be started
DOCKER_MISSING: Final = "docker_missing"
GIT_MISSING: Final = "git_missing"  # not installed, or older than ADW needs

# A run cannot start.
REPO_WITHOUT_COMMIT: Final = "repo_without_commit"
