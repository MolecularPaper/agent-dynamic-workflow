"""Model catalog: pricing, capabilities and the operator-maintained performance score."""

from __future__ import annotations

import logging
from importlib import resources
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

from adw.errors import SetupError

log = logging.getLogger(__name__)

GENERAL_DOMAIN = "general"  # a model of this domain serves a requirement of any domain
CACHE_WRITE_FACTOR = 1.25  # price of a cache write relative to ``price_in`` when the catalog names none
CACHE_READ_FACTOR = 0.1  # price of a cache read relative to ``price_in`` when the catalog names none
_PRICE_UNIT = 1_000_000  # prices are USD per this many tokens
_USD_DECIMALS = 6  # a cost is rounded to this many decimals
_MODELS_KEY = "models"  # top-level key of a catalog file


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
    domains: list[str] = Field(default_factory=lambda: [GENERAL_DOMAIN])

    price_cache_write: float | None = None  # default: CACHE_WRITE_FACTOR x price_in
    price_cache_read: float | None = None  # default: CACHE_READ_FACTOR x price_in

    def cost(self, input_tokens: int, output_tokens: int, cache_write_tokens: int = 0,
             cache_read_tokens: int = 0) -> float:
        write = self.price_cache_write if self.price_cache_write is not None else self.price_in * CACHE_WRITE_FACTOR
        read = self.price_cache_read if self.price_cache_read is not None else self.price_in * CACHE_READ_FACTOR
        total = (input_tokens * self.price_in + output_tokens * self.price_out
                 + cache_write_tokens * write + cache_read_tokens * read)
        return round(total / _PRICE_UNIT, _USD_DECIMALS)


class ModelCatalog:
    def __init__(self, models: list[ModelInfo]):
        self._models = {m.id: m for m in models}

    @classmethod
    def load(cls, extra_path: Path | None = None) -> ModelCatalog:
        text = resources.files("adw.resources").joinpath("models.yaml").read_text(encoding="utf-8")
        models = [ModelInfo.model_validate(m) for m in (yaml.safe_load(text) or {}).get(_MODELS_KEY, [])]
        catalog = cls(models)
        if extra_path and extra_path.exists():  # operator-edited (see `adw models sync`)
            try:
                extra = yaml.safe_load(extra_path.read_text(encoding="utf-8")) or {}
                for m in extra.get(_MODELS_KEY) or []:
                    if not isinstance(m, dict):
                        raise TypeError(f"models entries must be mappings, not {type(m).__name__}")
                    existing = catalog._models.get(str(m.get("id", "")))
                    if existing is not None:
                        # an operator's entry (e.g. only a performance_score) refines the packaged one: the fields
                        # left out keep their prices, context window and capabilities
                        m = {**existing.model_dump(), **m}
                    info = ModelInfo.model_validate(m)
                    if existing is None and info.price_in == 0 and info.price_out == 0 and info.performance_score is not None:
                        log.warning("%s: model %s has a performance_score but no prices: its turns will cost $0 "
                                    "in the ledger and the budget check", extra_path, info.id)
                    catalog.add(info)
            except (yaml.YAMLError, ValidationError, AttributeError, TypeError) as exc:
                raise SetupError(f"{extra_path}: {exc}") from exc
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
        return yaml.safe_dump({_MODELS_KEY: [m.model_dump() for m in self.all()]}, sort_keys=False)
