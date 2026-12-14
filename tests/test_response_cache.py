import time

from app.services.response_cache import TTLCache, missing


def test_entries_expire_and_the_oldest_go_first(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    cache = TTLCache(maxsize=2)
    assert missing(cache.get("a"))
    cache.set("a", None, ttl=60)  # a cached "not found" is a hit, not a miss
    assert cache.get("a") is None and not missing(cache.get("a"))
    now[0] += 61
    assert missing(cache.get("a"))

    cache.set("x", 1, ttl=60)
    cache.set("y", 2, ttl=60)
    cache.get("x")  # used: y is now the oldest
    cache.set("z", 3, ttl=60)
    assert cache.get("x") == 1 and missing(cache.get("y")) and cache.get("z") == 3


def test_ttl_zero_stores_nothing():
    cache = TTLCache()
    cache.set("a", 1, ttl=0)
    assert missing(cache.get("a"))
