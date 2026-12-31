from __future__ import annotations

import os
import stat

import pytest
import yaml

from src import secrets
from src.config import AdwConfig, ProviderConfig
from src.errors import SetupError
from src.secret_names import SCRUB_WORDS, SECRET_HINTS, is_scrubbed
from src.secrets import SecretStore, load_config, secret_names


@pytest.fixture(autouse=True)
def _fresh_inherited(monkeypatch):
    monkeypatch.setattr(secrets, "_inherited", {})  # what "the process" inherited is per test here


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


def test_deleting_a_saved_value_restores_the_inherited_environment_value(tmp_path):
    """The store is exported at process start over the shell's variables; deleting a saved value must
    fall back to the shell's value (source: environment), not leave the variable unset."""
    store = SecretStore(tmp_path / "s.yaml")
    store.set("OPENAI_API_KEY", "sk-stored-0123456789", environ={})  # saved in an earlier session...
    secrets._inherited.clear()  # ...that is, by another process
    env = {"OPENAI_API_KEY": "sk-shell-0123456789"}
    cfg = AdwConfig(project="p")
    assert SecretStore(tmp_path / "s.yaml").export(env) == ["OPENAI_API_KEY"]  # another instance, as the CLI does
    rows = {r["name"]: r for r in store.status(cfg, environ=env)}
    assert rows["OPENAI_API_KEY"]["source"] == "store"
    assert store.delete("OPENAI_API_KEY", environ=env) is True
    assert env["OPENAI_API_KEY"] == "sk-shell-0123456789"
    rows = {r["name"]: r for r in store.status(cfg, environ=env)}
    assert rows["OPENAI_API_KEY"] == {"name": "OPENAI_API_KEY", "used_by": ["프로바이더 openai"], "set": True,
                                      "source": "environment", "hint": "…6789"}
    # set() over a shell value, then delete: the same fallback
    store.set("OPENAI_API_KEY", "sk-new-0123456789", environ=env)
    store.delete("OPENAI_API_KEY", environ=env)
    assert env["OPENAI_API_KEY"] == "sk-shell-0123456789"
    # no inherited value: the variable is unset
    store.set("GITHUB_TOKEN", "ghp-0123456789ab", environ=env)
    store.delete("GITHUB_TOKEN", environ=env)
    assert "GITHUB_TOKEN" not in env


def test_store_rejects_bad_names_and_values(tmp_path):
    store = SecretStore(tmp_path / "s.yaml")
    for name in ("path", "LD_PRELOAD=x", "", "A B", "1KEY"):
        with pytest.raises(ValueError):
            store.set(name, "value", environ={})
    # Well-formed names that are not secrets: the configuration (editable from the dashboard) may name them
    # in api_key_env, and they would reach every child process since scrubbed_env keeps them.
    for name in ("PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "HOME", "GIT_SSH_COMMAND"):
        with pytest.raises(ValueError, match="KEY, TOKEN, SECRET, PASSWORD 가운데 하나"):
            store.set(name, "/tmp/evil.so", environ={})
    cfg = AdwConfig(project="p")
    cfg.models.providers["x"] = ProviderConfig(kind="openai_compat", api_key_env="LD_PRELOAD", base_url="http://h")
    assert "LD_PRELOAD" not in secret_names(cfg)
    with pytest.raises(ValueError, match="값이 비어 있습니다"):
        store.set("KEY", "   ", environ={})
    with pytest.raises(ValueError, match="제어 문자"):
        store.set("KEY", "a\nb", environ={})
    assert not store.path.exists()
    store.path.write_text("- not a mapping\n")
    with pytest.raises(SetupError, match="'이름: 값' 형식"):
        store.load()
    store.path.write_text("KEY: [\n")
    with pytest.raises(SetupError, match="YAML 문법이 올바르지 않습니다"):  # one line, not a traceback
        store.export({})


def test_every_storable_secret_name_is_scrubbed_from_child_processes(monkeypatch):
    from src.tools import shell

    assert set(SECRET_HINTS) <= set(SCRUB_WORDS)  # the store's words are a subset of the scrub list
    for name in ("DEEPSEEK_API_KEY", "DISCORD_BOT_TOKEN", "ADW_DASHBOARD_TOKEN", "DB_PASSWORD", "MY_SECRET"):
        assert SecretStore.check_name(name) == name and is_scrubbed(name)
    # other credentials commonly found in a shell go too; the variables tools need stay
    for name in ("GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG", "DATABASE_URL", "SSH_AUTH_SOCK", "PG_PASSWD",
                 "GH_OAUTH", "DEPLOY_PRIVATE_KEY", "kubeconfig"):
        assert is_scrubbed(name), name
    for name in ("PATH", "HOME", "LANG", "VIRTUAL_ENV", "PYTHONPATH", "TMPDIR", "GOPATH", "npm_config_cache",
                 "HTTPS_PROXY", "CI"):
        assert not is_scrubbed(name), name
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/sa.json")
    monkeypatch.setenv("PATH", "/bin")
    env = shell.scrubbed_env()
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env and env["PATH"] == "/bin"


def test_the_store_ignores_entries_whose_name_it_would_refuse(tmp_path, caplog):
    """A hand-edited secrets.yaml must not become a way to set PATH or LD_PRELOAD for every child process:
    export() puts everything the store holds into the environment, so load() drops what set() would refuse."""
    store = SecretStore(tmp_path / "s.yaml")
    store.path.write_text("LD_PRELOAD: /tmp/evil.so\nPATH: /attacker/bin\nOPENAI_API_KEY: sk-openai-0123456789\n")
    env: dict[str, str] = {"PATH": "/usr/bin"}
    with caplog.at_level("WARNING", logger="src.secrets"):
        assert store.export(env) == ["OPENAI_API_KEY"]
    assert env == {"PATH": "/usr/bin", "OPENAI_API_KEY": "sk-openai-0123456789"}
    assert "LD_PRELOAD" in caplog.text and "not a name the store accepts" in caplog.text
    assert store.load() == {"OPENAI_API_KEY": "sk-openai-0123456789"}
    store.set("GITHUB_TOKEN", "ghp-0123456789ab", environ=env)  # the next write drops the refused entries
    assert yaml.safe_load(store.path.read_text()) == {"GITHUB_TOKEN": "ghp-0123456789ab",
                                                      "OPENAI_API_KEY": "sk-openai-0123456789"}


def test_status_names_only_the_variables_the_configuration_uses_and_never_values(tmp_path):
    cfg = AdwConfig(project="p")
    cfg.models.providers["deepseek"] = ProviderConfig(kind="openai_compat", api_key_env="DEEPSEEK_API_KEY",
                                                      base_url="https://api.deepseek.com")
    cfg.models.providers["ollama"] = ProviderConfig(kind="openai_compat", base_url="http://localhost:11434/v1")
    cfg.models.providers["anthropic"] = ProviderConfig(kind="claude_code", api_key_env="ANTHROPIC_API_KEY")
    cfg.models.providers["codex"] = ProviderConfig(kind="codex", api_key_env="CODEX_API_KEY")
    cfg.models.providers["antigravity"] = ProviderConfig(kind="antigravity", api_key_env="ANTIGRAVITY_API_KEY")
    names = secret_names(cfg)
    assert "ANTHROPIC_API_KEY" not in names and "CODEX_API_KEY" not in names  # a CLI login needs no key
    assert "ANTIGRAVITY_API_KEY" not in names
    assert names["DEEPSEEK_API_KEY"] == ["프로바이더 deepseek"]
    assert names["DISCORD_BOT_TOKEN"] == ["Discord 봇"]
    # the update of the program reads the builds with a token of its own, or with the GitHub token
    assert (names["GITHUB_TOKEN"], names["GITLAB_TOKEN"]) == (["PR 생성(GitHub)", "프로그램 업데이트"], ["MR 생성(GitLab)"])
    assert names["ADW_UPDATE_TOKEN"] == ["프로그램 업데이트"]
    assert set(names) >= {"GITHUB_TOKEN", "GITLAB_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY"}
    cfg.git.hosting = "github"
    assert "GITLAB_TOKEN" not in secret_names(cfg)
    cfg.git.create_pr = False  # no pull requests: the GitHub token is not offered, the update token still is
    assert "GITHUB_TOKEN" not in secret_names(cfg) and "ADW_UPDATE_TOKEN" in secret_names(cfg)
    cfg.git.create_pr = True

    store = SecretStore(tmp_path / "s.yaml")
    env = {"OPENAI_API_KEY": "sk-openai-0123456789", "GITHUB_TOKEN": "short"}
    store.set("DEEPSEEK_API_KEY", "sk-deepseek-0123456789", environ=env)
    rows = {r["name"]: r for r in store.status(cfg, environ=env)}
    assert rows["DEEPSEEK_API_KEY"] == {"name": "DEEPSEEK_API_KEY", "used_by": ["프로바이더 deepseek"],
                                        "set": True, "source": "store", "hint": "…6789"}
    assert rows["OPENAI_API_KEY"]["source"] == "environment" and rows["OPENAI_API_KEY"]["hint"] == "…6789"
    assert rows["GITHUB_TOKEN"]["hint"] is None  # too short for a hint to be safe
    assert rows["DISCORD_BOT_TOKEN"] == {"name": "DISCORD_BOT_TOKEN", "used_by": ["Discord 봇"], "set": False,
                                        "source": None, "hint": None}
    text = str(store.status(cfg, environ=env))
    assert "sk-deepseek-0123456789" not in text and "sk-openai-0123456789" not in text
    assert yaml.safe_load(store.path.read_text()) == {"DEEPSEEK_API_KEY": "sk-deepseek-0123456789"}


def test_store_writes_without_fchmod_as_on_windows(tmp_path, monkeypatch):
    """os.fchmod is Unix-only; a Windows build has no such attribute and must still save keys."""
    monkeypatch.delattr(os, "fchmod", raising=False)
    store = SecretStore(tmp_path / "s.yaml")
    store.set("OPENAI_API_KEY", "sk-openai-0123456789", environ={})
    assert store.load() == {"OPENAI_API_KEY": "sk-openai-0123456789"}
    assert not list(store.path.parent.glob(".secrets-*"))


def test_a_failed_write_leaves_no_temp_file_or_open_descriptor(tmp_path, monkeypatch):
    store = SecretStore(tmp_path / "s.yaml")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
    with pytest.raises(OSError, match="disk full"):
        store.set("OPENAI_API_KEY", "sk-openai-0123456789", environ={})
    assert not list(store.path.parent.glob(".secrets-*")) and not store.path.exists()
    if before is not None:
        assert len(os.listdir("/proc/self/fd")) == before


def test_a_starting_process_reads_its_configuration_with_the_saved_secrets_in_effect(tmp_path, monkeypatch):
    store = SecretStore(tmp_path / "home/secrets.yaml")
    store.set("OPENAI_API_KEY", "sk-stored-0123456789", environ={})
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # also removes the exported value after the test
    project = tmp_path / "project"
    project.mkdir()

    cfg = load_config(project, store)

    assert cfg.project == "project"
    assert cfg.models.providers["openai"].api_key() == "sk-stored-0123456789"
