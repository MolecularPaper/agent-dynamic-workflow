"""Target project set-up: what the desktop application creates in a project it opens."""

from __future__ import annotations

import json
from pathlib import Path

from src.config import CONFIG_PATH, MODELS_PATH
from src.domain.org import REGISTRY_PATH
from src.domain.seed import default_registry
from src.resources import EXAMPLE_CONFIG, packaged_text

# Files no Worker may change (the file tools refuse them and commit_all restores them): organization changes
# go through HR and the Director, and the configuration (command allow list, sandbox, checks) and the model
# catalog (prices, scores) are the operator's.
RUNTIME_OWNED_PATHS = (REGISTRY_PATH, CONFIG_PATH, MODELS_PATH)
GIT_DIR = ".git"  # what a folder holds when it is the root of a git working tree


def is_git_root(path: Path) -> bool:
    try:
        return (path / GIT_DIR).exists()
    except OSError:  # a folder this user may not enter: ``exists`` only answers False for "not found"
        return False


def init_project(root: Path) -> list[str]:
    """Create ``.adw/config.yaml`` (from the packaged example) and the default organization registry
    when they are missing. Returns the created paths relative to ``root``."""
    created: list[str] = []
    cfg_path = root / CONFIG_PATH
    if not cfg_path.exists():
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        example = packaged_text(EXAMPLE_CONFIG)
        # json.dumps yields a valid YAML double-quoted scalar: a folder named 2026, 1.0 or no stays a string
        name = json.dumps(root.name, ensure_ascii=False)
        cfg_path.write_text(example.replace("project: my-project", f"project: {name}", 1), encoding="utf-8")
        created.append(CONFIG_PATH)
    reg_path = root / REGISTRY_PATH
    if not reg_path.exists():
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text(default_registry().to_yaml(), encoding="utf-8")
        created.append(REGISTRY_PATH)
    return created
