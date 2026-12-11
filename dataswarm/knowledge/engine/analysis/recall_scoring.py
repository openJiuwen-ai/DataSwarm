# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""术语路 BM25F 评分：为召回候选提供字段化词法相关性分。

参数使用文献常用值：``k1=1.2``、``b=0.75``，字段权重默认全部为 1。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

from ..glossary.db import normalize_alias
from ..glossary.recall import tokenize


@dataclass(frozen=True)
class IdfSnapshot:
    """术语语料的平滑 IDF 快照。"""

    n: int
    df: dict[str, int]

    @classmethod
    def from_terms(cls, terms: Iterable[dict[str, Any]]) -> "IdfSnapshot":
        """按术语字段统计 df；同一术语内重复 token 只计一次。"""
        df: dict[str, int] = {}
        n = 0
        for term in terms:
            n += 1
            tokens = _term_tokens(term)
            for token in tokens:
                df[token] = df.get(token, 0) + 1
        return cls(n=n, df=df)

    def idf(self, token: str) -> float:
        """Lucene 风格平滑 IDF，避免高频 token 出现负分。"""
        if not self.n:
            return 0.0
        df = self.df.get(normalize_alias(token), 0)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))


@dataclass(frozen=True)
class Bm25fParams:
    """BM25F 参数；字段权重默认相等。"""

    k1: float = 1.2
    b: float = 0.75
    field_weights: dict[str, float] | None = None

    def weight(self, field: str) -> float:
        weights = self.field_weights or {}
        return float(weights.get(field, 1.0))


class Bm25fTermScorer:
    """对召回候选计算 query 与术语文档的 BM25F 相关性分。"""

    FIELDS = ("name", "synonyms", "qualified_name", "definition")

    def __init__(
        self,
        query: str,
        *,
        terms: Iterable[dict[str, Any]],
        params: Bm25fParams | None = None,
    ) -> None:
        self.params = params or Bm25fParams()
        self.query_tokens = [self._norm(token) for token in tokenize(query) if token]
        self.snapshot = IdfSnapshot.from_terms(terms)
        self.avg_field_len = self._avg_field_lens(terms)

    def score(self, term: dict[str, Any]) -> float:
        """返回 BM25F 分；无 query token 或无命中时为 0。"""
        if not self.query_tokens:
            return 0.0
        total = 0.0
        for field in self.FIELDS:
            weight = self.params.weight(field)
            if weight <= 0:
                continue
            tokens = self._field_tokens(term, field)
            if not tokens:
                continue
            tf = sum(1 for token in tokens if token in self.query_tokens)
            if not tf:
                continue
            field_len = len(tokens)
            avg_len = self.avg_field_len.get(field, 0.0)
            denominator = tf + self.params.k1 * (
                1 - self.params.b + self.params.b * (field_len / avg_len if avg_len else 0.0)
            )
            field_score = self.params.weight(field) * sum(
                self.snapshot.idf(token) for token in set(self.query_tokens) & set(tokens)
            ) * tf * (self.params.k1 + 1) / denominator
            total += field_score
        return round(total, 6)

    def _field_tokens(self, term: dict[str, Any], field: str) -> list[str]:
        if field == "name":
            return self._tokens(str(term.get("name") or ""))
        if field == "synonyms":
            synonyms = term.get("synonyms_list") or term.get("synonyms") or []
            if not isinstance(synonyms, (list, tuple)):
                return []
            return self._tokens(" ".join(str(value) for value in synonyms))
        if field == "qualified_name":
            return self._tokens(str(term.get("qualified_name") or ""))
        if field == "definition":
            return self._tokens(str(term.get("definition") or ""))
        return []

    def _tokens(self, text: str) -> list[str]:
        return [normalize_alias(token) for token in tokenize(text) if normalize_alias(token)]

    def _avg_field_lens(self, terms: Iterable[dict[str, Any]]) -> dict[str, float]:
        totals = {field: 0 for field in self.FIELDS}
        count = 0
        for term in terms:
            count += 1
            for field in self.FIELDS:
                totals[field] += len(self._field_tokens(term, field))
        return {
            field: (totals[field] / count if count else 0.0)
            for field in self.FIELDS
        }

    @staticmethod
    def _norm(token: str) -> str:
        from ..glossary.db import normalize_alias

        return normalize_alias(token)


def _term_tokens(term: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    fields = [
        str(term.get("name") or ""),
        str(term.get("qualified_name") or ""),
        str(term.get("definition") or ""),
    ]
    synonyms = term.get("synonyms_list") or term.get("synonyms") or []
    if isinstance(synonyms, (list, tuple)):
        fields += tuple(str(value) for value in synonyms)
    for text in fields:
        tokens.update(normalize_alias(token) for token in tokenize(text) if normalize_alias(token))
    return tokens
