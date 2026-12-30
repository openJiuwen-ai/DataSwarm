# 存储适配（dataswarm/knowledge/engine/storage/）

对象存储等外部存储的端口与本地实现，供 Release 内容对象及后续存储适配复用（设计《04-存储与异步任务》§1）。端口契约见 [S18](../../../../docs/specs/S_18_ontology-release-model.md)。

## 模块构成

| 文件 | 职责 |
|---|---|
| `object_store.py` | `ObjectStore` 抽象端口（`put/get/exists`，可选 `delete/list_objects` 供制品与孤儿清理）、`ObjectStoreError`、个人版 `LocalObjectStore` 与进程级注入（`get/set/use_object_store`）。本地路径 `<root>/<digest[:2]>/<digest>.json`，`JIUWENSWARM_RELEASE_OBJECT_DIR` 覆盖，写入用临时文件 + 原子改名 |

## 约定

- 对象按内容寻址；`put` 幂等且原子，`get` 缺失/不可读统一抛 `ObjectStoreError`，调用方映射 `503 OBJECT_STORAGE_UNAVAILABLE`（可重试），不把存储故障当内容不存在或数据失效。
- Release 内容读写经 `release/objects.py` 的兼容函数进入当前 `ObjectStore`；企业共享存储适配器通过同一端口注入，不修改业务模块。端口契约测试见 `tests/unit_tests/knowledge_engine/v1/test_release_storage_adapters.py`；跨工作空间引用核对与孤儿清理由 `engine/tasks/service.py` 负责。

## 验证

`pytest tests/unit_tests/knowledge_engine/v1/test_release_storage_adapters.py -q`。
