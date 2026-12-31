"""Model catalog: pricing, capabilities, the operator-maintained performance score and the scores by area."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from src.errors import SetupError
from src.explain import explain_read_failure
from src.i18n import t
from src.resources import MODEL_CATALOG, packaged_text

log = logging.getLogger(__name__)

GENERAL_DOMAIN = "general"  # a model of this domain serves a requirement of any domain
_CACHE_WRITE_FACTOR = 1.25  # price of a cache write relative to ``price_in`` when the catalog names none
_CACHE_READ_FACTOR = 0.1  # price of a cache read relative to ``price_in`` when the catalog names none
_PRICE_UNIT = 1_000_000  # prices are USD per this many tokens
_USD_DECIMALS = 6  # a cost is rounded to this many decimals
_MODELS_KEY = "models"  # top-level key of a catalog file
_MAX_SCORE = 100.0  # scores run from 0 to this
Area = Literal["coding", "writing", "creativity", "speed"]  # an area of work a model has a score in
# The area that rates a model for the work of a domain; the other domains have none.
_AREA_OF_DOMAIN: Mapping[str, Area] = {"code": "coding", "test": "coding", "docs": "writing"}
_RANKING_AREAS = frozenset(_AREA_OF_DOMAIN.values())  # a score of another area is shown and ranks nothing
_SHAPE = "errors.catalog.shape"  # what a catalog file must look like


class ModelInfo(BaseModel):
    id: str
    provider: str
    context: int = 128_000
    price_in: float = 0.0
    price_out: float = 0.0
    performance_score: float | None = None  # the overall score: it alone decides the tier a model may serve
    # by area of work; an area left out has no score
    scores: dict[Area, Annotated[float, Field(ge=0, le=_MAX_SCORE)]] = Field(default_factory=dict)
    supports_effort: bool = False
    server_fallbacks: bool = False
    tool_calling: bool = True
    vision: bool = False
    domains: list[str] = Field(default_factory=lambda: [GENERAL_DOMAIN])

    price_cache_write: float | None = None  # default: _CACHE_WRITE_FACTOR x price_in
    price_cache_read: float | None = None  # default: _CACHE_READ_FACTOR x price_in

    @field_validator("scores", mode="before")
    @classmethod
    def _without_empty_areas(cls, value: object) -> object:
        """``scores:`` with nothing below it and an area with no value both mean no score."""
        if value is None:
            return {}
        return {area: score for area, score in value.items() if score is not None} if isinstance(value, dict) else value

    @property
    def rated_by_area(self) -> bool:
        """Whether the model has a score in an area that rates the work of some domain."""
        return not _RANKING_AREAS.isdisjoint(self.scores)

    def area_score(self, domain: str) -> float | None:
        """The model's score in the area that rates work of ``domain``; None where it has none."""
        return self.scores.get(_AREA_OF_DOMAIN.get(domain))

    def score_for(self, domain: str) -> float:
        """The score that rates the model for work of ``domain``: that of the domain's area where the model has
        one, the overall score otherwise."""
        score = self.area_score(domain)
        return score if score is not None else self.performance_score or 0.0

    def cost(self, input_tokens: int, output_tokens: int, cache_write_tokens: int = 0,
             cache_read_tokens: int = 0) -> float:
        write = self.price_cache_write if self.price_cache_write is not None else self.price_in * _CACHE_WRITE_FACTOR
        read = self.price_cache_read if self.price_cache_read is not None else self.price_in * _CACHE_READ_FACTOR
        total = (input_tokens * self.price_in + output_tokens * self.price_out
                 + cache_write_tokens * write + cache_read_tokens * read)
        return round(total / _PRICE_UNIT, _USD_DECIMALS)


class ModelCatalog:
    def __init__(self, models: list[ModelInfo]):
        self._models = {m.id: m for m in models}

    @classmethod
    def load(cls, extra_path: Path | None = None) -> ModelCatalog:
        text = packaged_text(MODEL_CATALOG)
        models = [ModelInfo.model_validate(m) for m in (yaml.safe_load(text) or {}).get(_MODELS_KEY, [])]
        catalog = cls(models)
        if extra_path and extra_path.exists():  # operator-edited (see ``add_discovered_models``)
            try:
                extra = yaml.safe_load(extra_path.read_text(encoding="utf-8")) or {}
                if not isinstance(extra, dict) or not isinstance(extra.get(_MODELS_KEY) or [], list):
                    raise SetupError(t(_SHAPE, path=extra_path, key=_MODELS_KEY))
                for m in extra.get(_MODELS_KEY) or []:
                    if not isinstance(m, dict):
                        raise SetupError(t(_SHAPE, path=extra_path, key=_MODELS_KEY))
                    existing = catalog._models.get(str(m.get("id", "")))
                    info = ModelInfo.model_validate(m if existing is None else _refined(existing, m))
                    if existing is None and info.price_in == 0 and info.price_out == 0 and info.performance_score is not None:
                        log.warning("%s: model %s has a performance_score but no prices: its turns will cost $0 "
                                    "in the ledger and the budget check", extra_path, info.id)
                    if (existing is not None and not existing.tool_calling and info.tool_calling
                            and "tool_calling" not in m and info.provider == existing.provider
                            and info.performance_score is not None):  # see ``_refined``
                        log.warning("%s: model %s stays in the routing as its entry names a provider and a "
                                    "performance_score, but the packaged catalog says provider %s cannot call tools "
                                    "with it: add tool_calling: false to the entry to keep the router from it",
                                    extra_path, info.id, info.provider)
                    catalog.add(info)
            except (yaml.YAMLError, ValidationError, AttributeError, TypeError) as exc:
                raise SetupError(f"{extra_path}: {explain_read_failure(exc)}") from exc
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


def _refined(packaged: ModelInfo, entry: dict[str, Any]) -> dict[str, Any]:
    """The operator's ``entry`` laid over the packaged model of its id: an entry (e.g. only a price) refines the
    packaged one, so the fields it leaves out keep their prices, context window, capabilities and scores. Two
    packaged values do not carry over:
    - ``scores`` to an entry with a ``performance_score``: the operator's score ranks the model for every
      domain, as it did before the catalog had scores by area.
    - ``tool_calling`` to an entry of another provider, as it tells what the API of the packaged provider can
      do, and to an entry that names its provider and a ``performance_score``. That is a model the operator
      registered before the packaged catalog listed its id: it needed both, and leaving the flag out gave it
      the default, true. An entry without a provider can only refine a packaged model, and inherits the flag.
    The areas an entry names replace the packaged ones one by one."""
    base = packaged.model_dump()
    scored = "performance_score" in entry  # the operator rated the model themselves
    provider = entry.get("provider")
    if provider is not None and (scored or provider != packaged.provider):
        del base["tool_calling"]
    if scored:
        del base["scores"]
    merged = {**base, **entry}
    if isinstance(entry.get("scores"), dict) and "scores" in base:
        merged["scores"] = {**base["scores"], **entry["scores"]}
    return merged


def add_discovered_models(path: Path, discovered: Mapping[str, Iterable[str]],
                          serving: Collection[str]) -> list[dict[str, str]]:
    """Add the model ids ``discovered`` (by provider name) that the catalog cannot route to yet to the operator's
    catalog file ``path``. ``serving`` names the providers of the runtime.
    - An id neither the packaged catalog nor the file lists is added without a ``performance_score``: the router
      passes such a model over until the operator scores it.
    - An id the packaged catalog lists for a provider that is not serving, and the file does not list, is added
      for the provider that listed it and nothing else: the entry keeps the packaged prices and scores (see
      ``_refined``), so a login provider runs the models packaged for the API provider of the same vendor.
    Returns the added ``{"id", "provider"}`` entries. With none the file is left as it is; a file that is written
    is dumped from its parsed content, so its comments are not kept."""
    catalog = ModelCatalog.load(path)  # raises SetupError for a file the catalog cannot load
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    data = data if isinstance(data, dict) else {}  # an empty file
    entries = data.get(_MODELS_KEY) or []  # ``or []``: the operator may have emptied the list or dropped the key
    taken = {str(m.get("id", "")) for m in entries}  # an id of the file is the operator's: never written again
    added: list[dict[str, Any]] = []
    for provider, ids in discovered.items():
        for model_id in ids:
            if model_id in taken:
                continue
            entry: dict[str, Any] = {"id": model_id, "provider": provider}
            if not catalog.has(model_id):
                entry["performance_score"] = None
            elif catalog.get(model_id).provider in {provider, *serving}:
                continue  # the packaged entry is routed to as it is
            taken.add(model_id)
            added.append(entry)
    if not added:
        return []
    data[_MODELS_KEY] = [*entries, *added]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    tmp.replace(path)
    return [{"id": entry["id"], "provider": entry["provider"]} for entry in added]
