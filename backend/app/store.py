"""Durable module records; one write transaction owns every module touched.

事务边界（重构后）：

- :meth:`Store.edit` 开启一个 ``BEGIN IMMEDIATE`` 事务并返回 :class:`Tx`。
  业务过程中通过 :meth:`Store.rows` 读取的每个模块快照都缓存在同一个
  事务里；提交时**所有被触碰的模块**在同一条 SQLite 事务中一次性写回，
  因此“条款登记 + 自动风险载荷 + 办理回执”要么全部提交，要么全部回滚。
- 嵌套调用 :meth:`edit` 会加入外层事务（深度计数），内层不负责提交，
  保证一个业务办理动作的所有写入共用明确的事务边界。
- 办理事务记录（handling_records）与原文版本（source_versions）
  与模块 JSON 共库；业务事务内写入的回执随业务一起提交，
  失败/冲突回执由台账在独立事务中落库，供事后回查。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from dataclasses import dataclass, field

from app.seed import SEED_ROWS


HANDLING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS handling_records (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL UNIQUE,
    request_key TEXT,
    delivery_id TEXT,
    parent_receipt_id TEXT,
    scope TEXT NOT NULL,
    operation TEXT NOT NULL,
    record_kind TEXT,
    target_module TEXT,
    target_id INTEGER,
    target_no TEXT,
    action TEXT,
    from_status TEXT,
    to_status TEXT,
    status TEXT NOT NULL,
    request_json TEXT,
    result_json TEXT,
    error TEXT,
    source_version TEXT,
    text_hash TEXT,
    current_version TEXT,
    created_at TEXT NOT NULL,
    committed_at TEXT
)
"""

HANDLING_INDEXES_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_handling_key ON handling_records(request_key)",
    "CREATE INDEX IF NOT EXISTS idx_handling_delivery ON handling_records(delivery_id)",
    "CREATE INDEX IF NOT EXISTS idx_handling_target "
    "ON handling_records(target_module, target_id)",
    "CREATE INDEX IF NOT EXISTS idx_handling_parent ON handling_records(parent_receipt_id)",
    "CREATE INDEX IF NOT EXISTS idx_handling_kind ON handling_records(record_kind)",
]

SOURCE_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS source_versions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL UNIQUE,
    contract_no TEXT,
    clause_no TEXT,
    attachment_no TEXT,
    text_hash TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    approved_by TEXT,
    reason TEXT,
    replaced_version_id TEXT,
    replaced_delivery_id TEXT,
    created_at TEXT NOT NULL
)
"""

SOURCE_VERSION_INDEXES_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_source_scope "
    "ON source_versions(contract_no, clause_no, status)",
    "CREATE INDEX IF NOT EXISTS idx_source_hash ON source_versions(text_hash)",
]


@dataclass
class Tx:
    """一次写事务的句柄：持有唯一连接与各模块的事务内快照。"""

    db: sqlite3.Connection
    primary: str
    records: dict[str, list[dict]] = field(default_factory=dict)
    depth: int = 1


class Store:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path or os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.active: ContextVar[Tx | None] = ContextVar("workbench_transaction", default=None)
        self.initialize()

    def initialize(self) -> None:
        """建表并写入示例种子（幂等）。测试可在 :meth:`use_path` 后重新调用。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules "
                "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.execute(HANDLING_TABLE_SQL)
            db.execute(SOURCE_VERSION_TABLE_SQL)
            for sql in HANDLING_INDEXES_SQL + SOURCE_VERSION_INDEXES_SQL:
                db.execute(sql)
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def use_path(self, path: str | os.PathLike[str]) -> Path:
        """测试隔离：把仓库切换到另一个 SQLite 文件并完成初始化。"""
        self.path = Path(path)
        self.initialize()
        return self.path

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module: str):
        """开启（或加入）一个显式写事务；提交时原子写回所有触碰的模块。"""
        joined = self.active.get()
        if joined is not None:
            # 嵌套办理动作加入外层事务：同一提交边界，不重复提交/回滚。
            joined.depth += 1
            try:
                yield joined
            finally:
                joined.depth -= 1
            return

        db = self.connect()
        tx = Tx(db=db, primary=module)
        token = self.active.set(tx)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield tx
            # 所有在本事务中物化过的模块快照统一落库：跨模块写入原子提交。
            for name, records in tx.records.items():
                from app.faults import faults

                faults.fail(f"flush:{name}", f"module_write:{name}")
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), name),
                )
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            self.active.reset(token)
            db.close()

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module: str) -> list[dict]:
        active = self.active.get()
        if active is not None:
            if module not in active.records:
                active.records[module] = self.read(active.db, module)
            return active.records[module]
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module: str, entry_id: int) -> dict | None:
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
