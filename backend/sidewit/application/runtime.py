"""One store and generation history per process, shared by all transports."""

import threading
from collections.abc import Callable
from functools import update_wrapper
from pathlib import Path

from sidewit.config import get_settings
from sidewit.generation.history import GenerationHistory
from sidewit.generation.providers import build_provider
from sidewit.generation.providers.base import LLMProvider
from sidewit.store import Store


class _ProcessSingleton[T]:
    """Lazily built once per process. lru_cache is not enough: FastAPI runs these sync
    dependencies in a thread pool, so concurrent first requests could each build an
    instance, and records kept in all but the cached one would be lost."""

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._value: T | None = None
        update_wrapper(self, factory)

    def __call__(self) -> T:
        value = self._value
        if value is None:
            with self._lock:
                if self._value is None:
                    self._value = self._factory()
                value = self._value
        return value

    def cache_clear(self) -> None:
        with self._lock:
            self._value = None


@_ProcessSingleton
def get_store() -> Store:
    return Store(Path(get_settings().data_dir))


@_ProcessSingleton
def get_history() -> GenerationHistory:
    return GenerationHistory(get_settings().generation_history)


def get_llm_provider() -> LLMProvider | None:
    return build_provider(get_settings())
