from __future__ import annotations

import os
import stat

import pytest
import yaml

from adw.config import AdwConfig, ProviderConfig
from adw.secrets import SecretStore, secret_names


def test_store_round_trip_is_owner_only_and_exports_to_the_environment(tmp_path):
    store = SecretStore(tmp_path / "home/secrets.yaml")
    env: dict[str, str] = {}
    store.set("ANTHROPIC_API_KEY", "  sk-ant-0123456789abcdef \n", environ=env)
    assert env == {"ANTHROPIC_API_KEY": "sk-ant-0123456789abcdef"}  # stripped
    assert store.load() == {"ANTHROPIC_API_KEY": "sk-ant-0123456789abcdef"}
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert not list(store.path.parent.glob(".secrets-*"))  # no temp file left behind

    store.set("DISCORD_BOT_TOKEN", "tok-0123456789abcdef", environ=env)
    other: dict[str, str] = {"ANTHROPIC_API_KEY": "from-shell"}
    assert store.export(other) == ["ANTHROPIC_API_KEY", "DISCORD_BOT_TOKEN"]
    assert other["ANTHROPIC_API_KEY"] == "sk-ant-0123456789abcdef"  # the saved value is what is in effect

    assert store.delete("ANTHROPIC_API_KEY", environ=env) is True
    assert "ANTHROPIC_API_KEY" not in env and store.load() == {"DISCORD_BOT_TOKEN": "tok-0123456789abcdef"}
    assert store.delete("ANTHROPIC_API_KEY", environ=env) is False
    env["OPENAI_API_KEY"] = "shell-value"
    store.set("OPENAI_API_KEY", "stored-value-0123", environ=env)
    env["OPENAI_API_KEY"] = "shell-value"  # the operator re-exported the shell value afterwards
    assert store.delete("OPENAI_API_KEY", environ=env) is True
    assert env["OPENAI_API_KEY"] == "shell-value"  # only a value the store put there is removed


def test_store_rejects_bad_names_and_values(tmp_path):
    store = SecretStore(tmp_path / "s.yaml")
    for name in ("path", "LD_PRELOAD=x", "", "A B", "1KEY"):
        with pytest.raises(ValueError):
            store.set(name, "value", environ={})
    # Well-formed names that are not secrets: the configuration (editable from the dashboard) may name them
    # in api_key_env, and they would reach every child process since scrubbed_env keeps them.
    for name in ("PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "HOME", "GIT_SSH_COMMAND"):
        with pytest.raises(ValueError, match="not a secret variable name"):
            store.set(name, "/tmp/evil.so", environ={})
    cfg = AdwConfig(project="p")
    cfg.models.providers["x"] = ProviderConfig(kind="openai_compat", api_key_env="LD_PRELOAD", base_url="http://h")
    assert "LD_PRELOAD" not in secret_names(cfg)
    with pytest.raises(ValueError, match="empty"):
        store.set("KEY", "   ", environ={})
    with pytest.raises(ValueError, match="control"):
        store.set("KEY", "a\nb", environ={})
    assert not store.path.exists()
    store.path.write_text("- not a mapping\n")
    with pytest.raises(ValueError, match="mapping"):
        store.load()


def test_status_names_only_the_variables_the_configuration_uses_and_never_values(tmp_path):
    cfg = AdwConfig(project="p")
    cfg.models.providers["deepseek"] = ProviderConfig(kind="openai_compat", api_key_env="DEEPSEEK_API_KEY",
                                                      base_url="https://api.deepseek.com")
    cfg.models.providers["ollama"] = ProviderConfig(kind="openai_compat", base_url="http://localhost:11434/v1")
    cfg.models.providers["anthropic"] = ProviderConfig(kind="claude_code", api_key_env="ANTHROPIC_API_KEY")
    names = secret_names(cfg)
    assert "ANTHROPIC_API_KEY" not in names  # claude_code needs no key
    assert names["DEEPSEEK_API_KEY"] == ["models.providers.deepseek"]
    assert names["DISCORD_BOT_TOKEN"] == ["messenger.discord"]
    assert set(names) >= {"GITHUB_TOKEN", "GITLAB_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY"}
    cfg.git.hosting = "github"
    assert "GITLAB_TOKEN" not in secret_names(cfg)

    store = SecretStore(tmp_path / "s.yaml")
    env = {"OPENAI_API_KEY": "sk-openai-0123456789", "GITHUB_TOKEN": "short"}
    store.set("DEEPSEEK_API_KEY", "sk-deepseek-0123456789", environ=env)
    rows = {r["name"]: r for r in store.status(cfg, environ=env)}
    assert rows["DEEPSEEK_API_KEY"] == {"name": "DEEPSEEK_API_KEY", "used_by": ["models.providers.deepseek"],
                                        "set": True, "source": "store", "hint": "…6789"}
    assert rows["OPENAI_API_KEY"]["source"] == "environment" and rows["OPENAI_API_KEY"]["hint"] == "…6789"
    assert rows["GITHUB_TOKEN"]["hint"] is None  # too short for a hint to be safe
    assert rows["DISCORD_BOT_TOKEN"] == {"name": "DISCORD_BOT_TOKEN", "used_by": ["messenger.discord"], "set": False,
                                        "source": None, "hint": None}
    text = str(store.status(cfg, environ=env))
    assert "sk-deepseek-0123456789" not in text and "sk-openai-0123456789" not in text
    assert yaml.safe_load(store.path.read_text()) == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789"}
