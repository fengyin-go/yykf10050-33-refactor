"""风险办理事务台账：记录每个请求“最后实际处理了哪一类记录”。

台账是经办人与验收核对的唯一事实来源：

- 每次登记/交付/确认/换件/重试都留下一条回执（receipt）；
- ``request_key`` 支撑丢回执后的同请求重放（幂等）；
- ``delivery_id`` / ``parent_receipt_id`` 把同一次交付的
  首次失败、重试、冲突拦截与接续办理串成可回查的链；
- ``record_kind`` 明确区分 ``model_auto``（条款抽取交付的模型结论）
  与 ``manual``（独立人工登记），确认时只消费回执指向的具体记录，
  不会按同号别项串用结果。

业务事务内调用 :meth:`HandlingLedger.record` 时，回执与业务记录
共用同一个 SQLite 事务提交；失败/冲突回执通过独立短事务落库，
保证“写入失败后旧操作仍可核对”。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any, Iterable

from app.store import Store, store

# 办理结果状态
COMMITTED = "committed"        # 业务写入已提交
REPLAYED = "replayed"         # 幂等重放：返回原已提交结果
FAILED = "failed"              # 业务写入失败，事务已回滚
CONFLICT = "conflict"          # 原文已换件等冲突拦截，未写业务记录

# 记录类别
KIND_MODEL_AUTO = "model_auto"   # 条款抽取接口交付的模型结论
KIND_MANUAL = "manual"           # 独立人工登记
KIND_CLAUSE = "clause"           # 条款登记本身
KIND_ATTACHMENT = "attachment"   # 附件换件
KIND_LEGACY = "legacy"           # 重构前种子/既有记录


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_receipt_id() -> str:
    return f"HR-{uuid.uuid4().hex[:12].upper()}"


def new_delivery_id() -> str:
    return f"DLV-{uuid.uuid4().hex[:12].upper()}"


def new_version_id() -> str:
    return f"SV-{uuid.uuid4().hex[:12].upper()}"


def normalize_text(text: Any) -> str:
    """原文归一化：去首尾空白与内部连续空白，用于文本指纹与换件比对。"""
    return " ".join(str(text or "").split())


def text_hash(text: Any) -> str:
    import hashlib

    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def derive_request_key(scope: str, *parts: Any) -> str:
    """为未显式携带幂等键的请求派生确定性键（同请求体重放命中同一回执）。"""
    raw = "|".join(str(p if p is not None else "") for p in parts)
    return f"{scope}:{text_hash(raw)[:16]}"


COLUMNS = [
    "receipt_id", "request_key", "delivery_id", "parent_receipt_id",
    "scope", "operation", "record_kind", "target_module", "target_id",
    "target_no", "action", "from_status", "to_status", "status",
    "request_json", "result_json", "error", "source_version", "text_hash",
    "current_version", "created_at", "committed_at",
]


def serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    for json_field, out_field in (("request_json", "request"), ("result_json", "result")):
        raw = item.pop(json_field, None)
        try:
            item[out_field] = json.loads(raw) if raw else {}
        except (TypeError, json.JSONDecodeError):
            item[out_field] = {}
    return item


class HandlingLedger:
    def __init__(self, db: Store | None = None):
        self.db = db or store

    # ---------- 写入 ----------

    def record(
        self,
        *,
        operation: str,
        status: str,
        scope: str = "risk",
        record_kind: str | None = None,
        request_key: str | None = None,
        delivery_id: str | None = None,
        parent_receipt_id: str | None = None,
        target_module: str | None = None,
        target_id: int | None = None,
        target_no: str | None = None,
        action: str | None = None,
        from_status: str | None = None,
        to_status: str | None = None,
        request: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        source_version: str | None = None,
        text_hash_value: str | None = None,
        current_version: str | None = None,
        receipt_id: str | None = None,
    ) -> dict[str, Any]:
        """落一条回执。若当前处于业务事务中则随事务提交，否则独立提交。"""
        receipt = {
            "receipt_id": receipt_id or new_receipt_id(),
            "request_key": request_key,
            "delivery_id": delivery_id,
            "parent_receipt_id": parent_receipt_id,
            "scope": scope,
            "operation": operation,
            "record_kind": record_kind,
            "target_module": target_module,
            "target_id": target_id,
            "target_no": target_no,
            "action": action,
            "from_status": from_status,
            "to_status": to_status,
            "status": status,
            "request_json": json.dumps(request or {}, ensure_ascii=False),
            "result_json": json.dumps(result or {}, ensure_ascii=False),
            "error": error,
            "source_version": source_version,
            "text_hash": text_hash_value,
            "current_version": current_version,
            "created_at": now_text(),
            "committed_at": now_text() if status in (COMMITTED, REPLAYED) else None,
        }
        values = [receipt[c] for c in COLUMNS]
        placeholders = ",".join("?" for _ in COLUMNS)
        sql = f"INSERT INTO handling_records ({','.join(COLUMNS)}) VALUES ({placeholders})"

        tx = self.db.active.get()
        if tx is not None:
            cur = tx.db.execute(sql, values)
            receipt["seq"] = cur.lastrowid
            return serialize_row(receipt)

        with closing(self.db.connect()) as db:
            cur = db.execute(sql, values)
            db.commit()
            receipt["seq"] = cur.lastrowid
        return serialize_row(receipt)

    # ---------- 读取 ----------

    def get(self, receipt_id: str) -> dict[str, Any] | None:
        with closing(self.db.connect()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM handling_records WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
        return serialize_row(dict(row)) if row else None

    def find_by_key(
        self, request_key: str, *, statuses: Iterable[str] | None = None
    ) -> dict[str, Any] | None:
        if not request_key:
            return None
        sql = "SELECT * FROM handling_records WHERE request_key=?"
        params: list[Any] = [request_key]
        if statuses is not None:
            statuses = tuple(statuses)
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        sql += " ORDER BY seq DESC LIMIT 1"
        with closing(self.db.connect()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(sql, params).fetchone()
        return serialize_row(dict(row)) if row else None

    def latest_terminal_by_key(self, request_key: str) -> dict[str, Any] | None:
        return self.find_by_key(request_key, statuses=(FAILED, CONFLICT, COMMITTED))

    def list(
        self,
        *,
        module: str | None = None,
        target_id: int | None = None,
        target_no: str | None = None,
        request_key: str | None = None,
        delivery_id: str | None = None,
        record_kind: str | None = None,
        status: str | None = None,
        parent_receipt_id: str | None = None,
        operation: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if module:
            where.append("target_module=?")
            params.append(module)
        if target_id is not None:
            where.append("target_id=?")
            params.append(target_id)
        if target_no:
            where.append("target_no=?")
            params.append(target_no)
        if request_key:
            where.append("request_key=?")
            params.append(request_key)
        if delivery_id:
            where.append("delivery_id=?")
            params.append(delivery_id)
        if record_kind:
            where.append("record_kind=?")
            params.append(record_kind)
        if status:
            where.append("status=?")
            params.append(status)
        if parent_receipt_id:
            where.append("parent_receipt_id=?")
            params.append(parent_receipt_id)
        if operation:
            where.append("operation=?")
            params.append(operation)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with closing(self.db.connect()) as db:
            db.row_factory = sqlite3.Row
            total = db.execute(
                f"SELECT COUNT(*) AS c FROM handling_records{clause}", params
            ).fetchone()["c"]
            rows = db.execute(
                f"SELECT * FROM handling_records{clause} "
                "ORDER BY seq DESC LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
        return [serialize_row(dict(r)) for r in rows], total

    def chain_for_target(self, target_module: str, target_id: int) -> list[dict[str, Any]]:
        """某条业务记录的全部办理轨迹（登记/交付 → 确认/重放），按时间正序。"""
        rows, _ = self.list(module=target_module, target_id=target_id, page=1, size=200)
        return list(reversed(rows))


# 模块级单例，路由与领域工作流共用同一台账。
ledger = HandlingLedger(store)

# 语义别名：办理事务台账 / 回执台账指向同一实现。
TransactionLedger = HandlingLedger
ReceiptLedger = HandlingLedger
transaction_ledger = ledger
receipt_ledger = ledger
