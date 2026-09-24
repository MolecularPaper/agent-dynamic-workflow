"""Model catalog: pricing, capabilities and the operator-maintained performance score."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class ModelInfo(BaseModel):
    id: str
    provider: str
    context: int = 128_000
    price_in: float = 0.0
    price_out: float = 0.0
    performance_score: float | None = None
    supports_effort: bool = False
    server_fallbacks: bool = False
    tool_calling: bool = True
    vision: bool = False
    domains: list[str] = Field(default_factory=lambda: ["general"])

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return round((input_tokens * self.price_in + output_tokens * self.price_out) / 1_000_000, 6)


class ModelCatalog:
    def __init__(self, models: list[ModelInfo]):
        self._models = {m.id: m for m in models}

    @classmethod
    def load(cls, extra_path: Path | None = None) -> ModelCatalog:
        text = resources.files("adw.resources").joinpath("models.yaml").read_text(encoding="utf-8")
        models = [ModelInfo.model_validate(m) for m in (yaml.safe_load(text) or {}).get("models", [])]
        catalog = cls(models)
        if extra_path and extra_path.exists():
            extra = yaml.safe_load(extra_path.read_text(encoding="utf-8")) or {}
            for m in extra.get("models", []):
                catalog.add(ModelInfo.model_validate(m))
        return catalog

    def add(self, info: ModelInfo) -> None:
        self._models[info.id] = info

    def get(self, model_id: str) -> ModelInfo:
        try:
            return self._models[model_id]
        except KeyError as exc:
            raise KeyError(f"model {model_id} is not in the catalog") from exc

    def has(self, model_id: str) -> bool:
        return model_id in self._models

    def all(self) -> list[ModelInfo]:
        return list(self._models.values())

    def score(self, model_id: str) -> float:
        return self.get(model_id).performance_score or 0.0

    def to_yaml(self) -> str:
        return yaml.safe_dump({"models": [m.model_dump() for m in self.all()]}, sort_keys=False)
