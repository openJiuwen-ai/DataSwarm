# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""阶段1 共享契约单元测试：digest / finding_identity / capability / db_connector 纯函数。

digest、finding_identity、capability 的加载方式与 skill 一致：路径注入 skills 目录。
db_connector 只存在于引擎包里（skill 脚本也是从引擎包导入它），这里从同一个位置导入。
关键回归：NUL-001 跨表碰撞（检查器每表重置序号导致原始 ID 不唯一）。
"""

import os
import sys
import threading
from datetime import datetime
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS = _REPO_ROOT / "dataswarm" / "skills"
for _p in (_SKILLS / "_dw_common" / "scripts",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import capability as cap_mod  # noqa: E402
from dataswarm.knowledge.engine.access import db_connector as dc  # noqa: E402
from dataswarm.knowledge.engine.common import digest  # noqa: E402
from dataswarm.knowledge.engine.common import finding_identity as ident  # noqa: E402


# ---------------------------------------------------------------------------
# digest.canonical_json / sha256_hex
# ---------------------------------------------------------------------------

class TestDigest:
    def test_key_order_independence(self):
        assert digest.canonical_json({"a": 1, "b": {"y": [1, 2], "x": None}}) == \
               digest.canonical_json({"b": {"x": None, "y": [1, 2]}, "a": 1})

    def test_unicode_and_compact(self):
        s = digest.canonical_json({"k": "中文", "n": None})
        # 紧凑分隔符（无空白）+ ensure_ascii=False（中文原样输出）
        assert s == '{"k":"中文","n":null}'

    def test_float_is_repr_text(self):
        assert digest.canonical_json(0.1 + 0.2) == '"0.30000000000000004"'

    def test_tuple_normalized_as_array(self):
        assert digest.canonical_json((1, (2,))) == "[1,[2]]"

    def test_noncontract_type_rejected(self):
        with pytest.raises(TypeError):
            digest.canonical_json({"t": datetime.now()})

    def test_nan_inf_folded_not_crash(self):
        assert "<invalid-float:" in digest.canonical_json(float("nan"))

    def test_digest_short_length_and_stability(self):
        a = digest.digest_obj({"x": [1, 2]})
        b = digest.digest_obj({"x": [1, 2]})
        assert a == b and len(a) == 16


# ---------------------------------------------------------------------------
# db_identity 脱敏
# ---------------------------------------------------------------------------

class TestDbIdentity:
    def test_strips_credentials_and_query(self):
        got = ident.db_identity("doris://admin:secret@h1.example.com:9030/olist_1?charset=utf8")
        assert "secret" not in got and "admin@" not in got and "?" not in got
        assert got.startswith("doris@h1.example.com:9030/olist_1")

    def test_plain_doris_ref_no_creds(self):
        assert "doris@" in ident.db_identity("doris://some-host:9030/db")

    def test_sqlite_path_normalized(self):
        a = ident.db_identity(str(_REPO_ROOT / "a.db"))
        b = ident.db_identity(f"sqlite://{_REPO_ROOT / 'a.db'}")
        assert a == b

    def test_empty_returns_empty(self):
        assert ident.db_identity("") == ""


# ---------------------------------------------------------------------------
# finding_identity —— UID / fingerprint v1
# ---------------------------------------------------------------------------

def _mk(fid="NUL-001", table="dwd_orders", col="buyer_id", category="null",
        sev="high", ev=None, dim="data"):
    return {"id": fid, "category": category, "severity": sev,
            "object": {"table": table, "column": col}, "evidence": ev or {},
            "fix_hint": {"strategy": "fill_null"}}


class TestFindingIdentity:
    def test_cross_table_same_raw_id_unique_uid_regression(self):
        """NUL-001 在两张表重复出现：UID 必须不同（检查器每表重新计数的真实形态）。"""
        fs = [_mk(table="dwd_orders"), _mk(table="ods_orders")]
        out = ident.annotate_findings(fs, dimension="data", db_ref="doris://probe-host:9030/db")
        uids = {f["finding_uid"] for f in out}
        assert len(uids) == len(fs)
        assert out[0]["finding_uid"].startswith(
            "data:null:dwd_orders:buyer_id:NUL-001:")

    def test_source_id_preserved_and_versioned(self):
        out = ident.annotate_findings([_mk()], dimension="data",
                                      db_ref="doris://h:9030/db")
        f = out[0]
        assert f["source_finding_id"] == "NUL-001"
        assert f["identity_version"] == ident.IDENTITY_VERSION

    def test_fingerprint_excludes_severity_evidence(self):
        fs = [
            _mk(sev="high", ev={"null_rate": 0.9}),
            _mk(sev="low", ev={"null_rate": 0.1}),
        ]
        out = ident.annotate_findings(fs, dimension="data", db_ref="doris://h:9030/db")
        assert out[0]["finding_fingerprint"] == out[1]["finding_fingerprint"]

    def test_fingerprint_differs_across_databases(self):
        a = ident.annotate_findings([_mk()], dimension="data",
                                    db_ref="doris://host-a:9030/db")[0]
        b = ident.annotate_findings([_mk()], dimension="data",
                                    db_ref="doris://host-b:9030/db")[0]
        assert a["finding_fingerprint"] != b["finding_fingerprint"]

    def test_true_duplicate_rows_resolved_without_index_salt(self):
        # 完全相同 payload 的两条同 ID finding：靠内容摘要消解，不得静默共 UID
        payload = _mk(ev={"n": 1})
        out = ident.annotate_findings([payload, dict(payload)], dimension="data",
                                      db_ref="doris://h:9030/db")
        assert len({f["finding_uid"] for f in out}) == 2

    def test_different_category_yields_different_ids(self):
        fs = [_mk(category="null"), _mk(category="uniqueness")]
        out = ident.annotate_findings(fs, dimension="data", db_ref="doris://h:9030/db")
        assert out[0]["finding_uid"] != out[1]["finding_uid"]
        assert out[0]["finding_fingerprint"] != out[1]["finding_fingerprint"]

    def test_annotation_does_not_mutate_input(self):
        src = [_mk()]
        snap = dict(src[0])
        ident.annotate_findings(src, dimension="data", db_ref="doris://h:9030/db")
        assert src[0] == snap


# ---------------------------------------------------------------------------
# capability 三态
# ---------------------------------------------------------------------------

_DORIS_UNIQ_MOW = ("CREATE TABLE `dwd_orders` (\n `order_id` varchar(64) NOT NULL ) "
                   "ENGINE=OLAP\nUNIQUE KEY(`order_id`)\nDISTRIBUTED BY HASH(`order_id`) "
                   "BUCKETS 4\nPROPERTIES (\"enable_unique_key_merge_on_write\" = \"true\");")
_DORIS_UNIQ_NOMOW = _DORIS_UNIQ_MOW.replace(
    "\"enable_unique_key_merge_on_write\" = \"true\"",
    "\"enable_unique_key_merge_on_write\" = \"false\"")
_DORIS_DUP = ("CREATE TABLE `ods_orders` (...) ENGINE=OLAP\n"
              "DUPLICATE KEY(`order_id`)\nDISTRIBUTED BY HASH(`order_id`) BUCKETS 8")


def _probes(show_create="", version="", **extra):
    p = {"show_create": lambda: show_create, "version": lambda: version}
    p.update(extra)
    return p


class TestCapability:
    def test_doris_uniq_mow_allows_update_delete(self):
        c = cap_mod.compute_capability("doris://h:9030/db", "t",
                                       probes=_probes(_DORIS_UNIQ_MOW, "2.1.7"))
        assert c["ops"]["update"]["state"] == "supported"
        assert c["ops"]["delete_condition"]["state"] == "supported"

    def test_doris_uniq_without_mow_rejects_update(self):
        c = cap_mod.compute_capability("doris://h:9030/db", "t",
                                       probes=_probes(_DORIS_UNIQ_NOMOW, "2.1.7"))
        assert c["ops"]["update"]["state"] == "unsupported"
        assert "MoW" in c["ops"]["update"]["reason"]

    def test_doris_duplicate_rejects_dml(self):
        c = cap_mod.compute_capability("doris://h:9030/db", "t",
                                       probes=_probes(_DORIS_DUP, "2.1.7"))
        assert c["ops"]["update"]["state"] == "unsupported"
        assert c["ops"]["delete_condition"]["state"] == "unsupported"
        assert c["ops"]["insert_overwrite"]["state"] == "supported"

    def test_doris_version_unparseable_insert_overwrite_unknown(self):
        c = cap_mod.compute_capability("doris://h:9030/db", "t",
                                       probes=_probes(_DORIS_DUP, ""))
        assert c["ops"]["insert_overwrite"]["state"] == "unknown"

    def test_probe_failure_yields_unknown_not_unsupported(self):
        def boom():
            raise RuntimeError("net down")
        c = cap_mod.compute_capability("doris://h:9030/db", "t",
                                       probes={"show_create": boom,
                                               "version": boom})
        assert c["ops"]["update"]["state"] == "unknown"

    def test_mysql_innodb_supported_other_unknown(self):
        ok = cap_mod.compute_capability("mysql://h:3306/db", "t",
                                        probes={"engine": lambda: "InnoDB"})
        bad = cap_mod.compute_capability("mysql://h:3306/db", "t",
                                         probes={"engine": lambda: "MyISAM"})
        assert ok["ops"]["update"]["state"] == "supported"
        assert bad["ops"]["update"]["state"] == "unknown"

    def test_sqlite_defaults(self):
        c = cap_mod.compute_capability("sqlite:///x.db", "t", probes={})
        assert c["ops"]["update"]["state"] == "supported"
        assert c["ops"]["modify_type"]["state"] == "unsupported"

    def test_invalid_state_raises(self):
        with pytest.raises(ValueError):
            cap_mod.op("yes")


# ---------------------------------------------------------------------------
# db_connector 纯函数面（锁存在性 / 池参数解析）
# ---------------------------------------------------------------------------

class TestConnectorContract:
    def test_engine_lock_exists(self):
        lock = getattr(dc, "_ENGINE_LOCK", None)
        assert isinstance(lock, type(threading.Lock()))

    def test_pool_kwargs_default_then_env(self, monkeypatch):
        monkeypatch.delenv("JIUWENSWARM_DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("JIUWENSWARM_DB_MAX_OVERFLOW", raising=False)
        base = dc._pool_engine_kwargs()
        assert "pool_size" not in base
        monkeypatch.setenv("JIUWENSWARM_DB_POOL_SIZE", "2")
        monkeypatch.setenv("JIUWENSWARM_DB_MAX_OVERFLOW", "3")
        tuned = dc._pool_engine_kwargs()
        assert tuned["pool_size"] == 2 and tuned["max_overflow"] == 3

    def test_query_dict_limit_none_signature_accepts_none(self):
        # 仅验证签名契约（limit: int | None）；实际 DB 行为由 Doris 验证门禁覆盖
        import inspect
        sig = inspect.signature(dc.query_dict)
        assert sig.parameters["limit"].default is dc.DEFAULT_LIMIT
        assert str(sig.parameters["limit"].annotation) in ("int | None", "Optional[int]", "~T")

    def test_executemany_empty_rows_short_circuit(self, monkeypatch):
        # 空 rows 不触碰连接层
        r = dc.executemany("doris://unused:9030/db", "INSERT INTO t VALUES (%s)", [])
        assert r["submitted_rows"] == 0 and r["db"] == {"type": None}
