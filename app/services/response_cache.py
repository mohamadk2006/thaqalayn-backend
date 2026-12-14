"""A small in-process cache of finished API answers, for the catalogue endpoints that are
read far more often than they change (the catalogue list and work details were half the
server's work in the load test of 2026-12-14). Each worker process has its own; an entry
lives `ttl` seconds, so a change in the library shows within that time."""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

_MISSING = object()


class TTLCache:
    def __init__(self, maxsize: int = 5000) -> None:
        self.maxsize = maxsize
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any) -> Any:
        hit = self._data.get(key)
        if hit is None:
            return _MISSING
        expires, value = hit
        if time.monotonic() >= expires:
            del self._data[key]
            return _MISSING
        self._data.move_to_end(key)
        return value

    def set(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


def missing(value: Any) -> bool:
    return value is _MISSING
