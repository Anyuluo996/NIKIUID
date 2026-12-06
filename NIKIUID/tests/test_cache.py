"""TimedCache(TTL+LRU)基础行为。

原在 test_suit_parser.py 里; suit_parser 生产下线后迁到独立文件。
"""

import time

from gsuid_core.plugins.NIKIUID.NIKIUID.utils.cache import TimedCache


class TestTimedCache:
    """TTL 缓存基础行为"""

    def test_set_get(self):
        c = TimedCache(timeout=60, maxsize=10)
        c.set("k1", "v1")
        assert c.get("k1") == "v1"

    def test_get_missing(self):
        c = TimedCache(timeout=60, maxsize=10)
        assert c.get("nope") is None

    def test_ttl_expiry(self):
        """过期后 get 返回 None"""
        c = TimedCache(timeout=0, maxsize=10)  # 0 秒 = 立即过期
        c.set("k1", "v1")
        time.sleep(0.01)
        assert c.get("k1") is None

    def test_lru_eviction(self):
        """超过 maxsize 时淘汰最旧"""
        c = TimedCache(timeout=60, maxsize=2)
        c.set("a", 1)
        c.set("b", 2)
        c.set("c", 3)  # 淘汰 a
        assert c.get("a") is None
        assert c.get("b") == 2
        assert c.get("c") == 3

    def test_delete(self):
        c = TimedCache(timeout=60, maxsize=10)
        c.set("k", "v")
        c.delete("k")
        assert c.get("k") is None

    def test_items(self):
        c = TimedCache(timeout=60, maxsize=10)
        c.set("a", 1)
        c.set("b", 2)
        items = c.items()
        assert ("a", 1) in items
        assert ("b", 2) in items

    def test_clear(self):
        c = TimedCache(timeout=60, maxsize=10)
        c.set("a", 1)
        c.clear()
        assert c.get("a") is None
