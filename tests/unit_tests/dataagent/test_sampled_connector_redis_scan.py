# Copyright (c) 2026. All rights reserved.
"""RedisStore._scan_keys 类型过滤测试。

背景（2026-11-07 五源接入冒烟）：Redis 导入约定为每表
``HASH <ds>:<表>:<key>`` + 索引 ``SET <ds>:<表>:keys``。hash 声明
``hash:chinook:Invoice:*`` 的 glob 会连带命中同前缀的 ``:keys`` SET，
对它 HGETALL 直接 ``ResponseError: WRONGTYPE``，源接入即失败。

修复：``_scan_keys`` 支持 ``kind`` 过滤——优先 Redis 6+ 的
``SCAN ... TYPE``（服务端过滤），旧版本对 TYPE 报 syntax error 时
回退客户端逐 key TYPE（pipeline）过滤。
"""

import fnmatch

import pytest
import redis

import dataswarm.knowledge.engine.access.connectors.sampled_connector as sc

# 模拟一张表的 key 生态：600 个 hash + 1 个 :keys 索引 SET
KEYS = {f"t:row{i:03d}": "hash" for i in range(600)}
KEYS["t:keys"] = "set"


class _FakePipeline:
    """记录 type/hgetall 操作；execute 按记录序返回。"""

    def __init__(self, types: dict[str, str] | None = None, as_bytes: bool = True):
        self._types = types or {}
        self._as_bytes = as_bytes
        self._ops: list[tuple[str, str]] = []

    def type(self, key: str) -> None:
        self._ops.append(("type", key))

    def hgetall(self, key: str) -> None:
        self._ops.append(("hgetall", key))

    def execute(self) -> list:
        out = []
        for op, key in self._ops:
            if op == "type":
                value = self._types[key]
                out.append(value.encode() if self._as_bytes else value)
            else:  # hgetall：hash 返回行字段，其余类型在真实 redis 会 WRONGTYPE
                out.append({"row_id": key.rsplit("row", 1)[-1]} if self._types.get(key) == "hash" else {})
        return out


class _ModernClient:
    """Redis 6+：SCAN 支持 TYPE，服务端过滤。"""

    def __init__(self, types: dict[str, str]):
        self._types = types
        self.type_lookups: list[str] = []  # 客户端 TYPE 过滤的调用记录

    def scan_iter(self, match=None, count=None, _type=None):
        for key, ktype in self._types.items():
            if fnmatch.fnmatchcase(key, match) and (_type is None or ktype == _type):
                yield key

    def pipeline(self, transaction=False):
        pipe = _FakePipeline()
        orig_execute = pipe.execute

        def _record():
            self.type_lookups.extend(k for op, k in pipe._ops if op == "type")
            return orig_execute()

        pipe.execute = _record
        return pipe

    def hgetall(self, key: str) -> dict:  # pragma: no cover - sample 走 pipeline
        raise AssertionError("sample 应使用 pipeline")


class _LegacyClient:
    """旧 Redis：SCAN 带 TYPE 报 syntax error → 客户端逐 key TYPE 过滤。"""

    def __init__(self, types: dict[str, str], as_bytes: bool = True):
        self._types = types
        self._as_bytes = as_bytes

    def scan_iter(self, match=None, count=None, _type=None):
        if _type is not None:
            raise redis.ResponseError("ERR syntax error")
        for key in self._types:
            if fnmatch.fnmatchcase(key, match):
                yield key

    def pipeline(self, transaction=False):
        return _FakePipeline(self._types, self._as_bytes)

    def hgetall(self, key: str) -> dict:  # pragma: no cover - sample 走 pipeline
        raise AssertionError("sample 应使用 pipeline")


def _store(client) -> sc.RedisStore:
    store = sc.RedisStore({"host": "localhost", "datasets": "hash:t:*"})
    store._client = client
    return store


class TestScanKeysTypeFilter:
    def test_modern_server_filters_hash_only(self):
        """SCAN TYPE 可用：:keys SET 被服务端排除，无客户端 TYPE 调用。"""
        client = _ModernClient(KEYS)
        store = _store(client)
        keys, truncated = store._scan_keys("t:*", 10_000, kind="hash")
        assert not truncated
        assert len(keys) == 600
        assert "t:keys" not in keys
        assert client.type_lookups == []

    def test_legacy_server_falls_back_to_client_filter(self):
        """旧版本 SCAN TYPE 报 syntax error：回退后同样排除 SET。"""
        store = _store(_LegacyClient(KEYS))
        keys, truncated = store._scan_keys("t:*", 10_000, kind="hash")
        assert not truncated
        assert len(keys) == 600
        assert "t:keys" not in keys

    def test_legacy_fallback_handles_str_and_bytes_type(self):
        """decode_responses 两种配置下 TYPE 返回 str/bytes 都能匹配。"""
        for as_bytes in (True, False):
            store = _store(_LegacyClient(KEYS, as_bytes=as_bytes))
            keys, truncated = store._scan_keys("t:*", 10_000, kind="hash")
            assert len(keys) == 600
            assert "t:keys" not in keys

    def test_legacy_fallback_respects_cap(self):
        store = _store(_LegacyClient(KEYS))
        keys, truncated = store._scan_keys("t:*", 7, kind="hash")
        assert truncated
        assert len(keys) == 7
        assert "t:keys" not in keys

    def test_no_kind_keeps_all_keys(self):
        """不过滤时保持原语义：SET 也返回。"""
        store = _store(_ModernClient(KEYS))
        keys, truncated = store._scan_keys("t:*", 10_000)
        assert "t:keys" in keys

    def test_non_type_error_propagates(self):
        """连接类错误不属于 TYPE 不支持，必须原样抛出而非静默回退。"""

        class _BrokenClient(_ModernClient):
            def scan_iter(self, match=None, count=None, _type=None):
                raise redis.ConnectionError("connection refused")

        store = _store(_BrokenClient(KEYS))
        with pytest.raises(redis.ConnectionError):
            store._scan_keys("t:*", 10, kind="hash")


class TestSampleHashExcludesIndexSet:
    """回归：sample(hash) 全链路不再对索引 SET HGETALL（原 WRONGTYPE 现场）。"""

    def test_sample_modern(self):
        store = _store(_ModernClient(KEYS))
        rows = store.sample("hash:t:*", 10_000)
        assert len(rows) == 600
        assert all(r["_key"] != "t:keys" for r in rows)

    def test_sample_legacy_fallback(self):
        store = _store(_LegacyClient(KEYS))
        rows = store.sample("hash:t:*", 10_000)
        assert len(rows) == 600
        assert all(r["_key"] != "t:keys" for r in rows)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("hash_count,truncated", [(2, False), (3, True)])
def test_type_filtered_truncation_counts_hashes_not_index_sets(legacy, hash_count, truncated):
    types = {"t:keys": "set", **{f"t:row{i}": "hash" for i in range(hash_count)}, "t:more_keys": "set"}
    store = _store(_LegacyClient(types) if legacy else _ModernClient(types))
    store._max_keys = 2
    keys, was_truncated = store._scan_keys("t:*", 100, kind="hash")
    assert len(keys) == 2
    assert all(types[key] == "hash" for key in keys)
    assert was_truncated is truncated


def test_legacy_truncation_finds_next_hash_after_batches_of_index_sets():
    types = {"t:row1": "hash", **{f"t:keys{i}": "set" for i in range(1100)}, "t:row2": "hash"}
    store = _store(_LegacyClient(types))
    store._max_keys = 1
    assert store._scan_keys("t:*", 100, kind="hash") == (["t:row1"], True)
    del types["t:row2"]
    assert store._scan_keys("t:*", 100, kind="hash") == (["t:row1"], False)


def test_filtered_sample_keeps_truncation_state_separate_from_schema_sampling():
    types = {"t:keys": "set", **{f"t:row{i}": "hash" for i in range(3)}}
    store = _store(_LegacyClient(types))
    store._max_keys = 2
    assert len(store.scan("hash:t:*", None, None, 100)) == 2
    assert store.truncation_events == {"hash:t:*": 2}
    store.sample("hash:t:*", 1)
    assert store.truncation_events == {"hash:t:*": 2}
    del types["t:row2"]
    assert len(store.scan("hash:t:*", None, None, 100)) == 2
    assert store.truncation_events == {}


def test_nonpositive_scan_limit_does_not_read_any_key():
    class NoScan:
        def scan_iter(self, **kwargs):
            pytest.fail("nonpositive limits must not scan Redis")

    store = _store(NoScan())
    assert store._scan_keys("t:*", 0, kind="hash") == ([], False)
    assert store._scan_keys("t:*", -1) == ([], False)


class TestIsTypeUnsupported:
    @pytest.mark.parametrize(
        "message,expected",
        [
            ("ERR syntax error", True),
            ("ERR unknown command 'XTYPE'", True),
            ("WRONGTYPE Operation against a key holding the wrong kind of value", False),
            ("connection refused", False),
        ],
    )
    def test_messages(self, message, expected):
        assert sc.RedisStore._is_type_unsupported(Exception(message)) is expected
