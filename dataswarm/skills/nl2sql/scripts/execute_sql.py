# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import argparse
import csv
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _db_client import (query, emit, classify_error, failure, add_selection_args, apply_selection_args)  # noqa: E402


HEAD_ROWS = 10  # export.head 携带的行数（不含表头）


def execute_sql(sql: str) -> dict:
    try:
        result = query(sql, limit=100000)
        columns = [{"name": c, "type": "", "comment": ""} for c in result["columns"]]
        rows = result["rows"]

        with tempfile.NamedTemporaryFile(
            mode="w", prefix="query_result_", suffix=".csv", delete=False, newline="", encoding="utf-8"
        ) as f:
            csv_path = f.name
            writer = csv.writer(f)
            writer.writerow([c["name"] for c in columns])
            for row in rows:
                writer.writerow(row)

        head = [[str(v) if v is not None else "" for v in row] for row in rows[:HEAD_ROWS]]
        return {
            "ok": True,
            **{key: value for key, value in result.items() if key not in {"rows", "columns", "db"}},
            "sql": sql,
            "row_count": len(rows),
            "truncated": bool(result.get("truncated")),
            "columns": columns,
            "export": {"file": csv_path, "head": head},
        }
    except Exception as exc:
        kind, why, retry = classify_error(exc)
        # 阶段归因（方言收敛批次 2-G7）：本脚本错误发生在真执行
        return failure(kind, why, stage="SQL_EXECUTION", retry=retry)


def main():
    parser = argparse.ArgumentParser(description="SQL execution + CSV export")
    parser.add_argument("--sql", required=True)
    add_selection_args(parser)
    args = parser.parse_args()
    apply_selection_args(args)
    result = execute_sql(args.sql)
    if not result.get("ok"):
        print(json.dumps(result, ensure_ascii=True, default=str), file=sys.stderr)
        sys.exit(1)
    emit(result)


if __name__ == "__main__":
    main()
