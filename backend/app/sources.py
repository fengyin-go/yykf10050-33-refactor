"""合同附件原文版本：换件只追加新版本，不改写历史请求的依据。

版本作用域为 ``(合同编号, 条款编号)``：合同附件整体换件时条款编号
留空，作用于整份合同；针对某一条款原文的换件则带上条款编号。
冲突判定依据文本指纹与版本链：旧请求的原文若等于已被替换的旧版本，
重试时一律拦截，不能拿旧分数给新附件做评估。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from app.ledger import (
    CONFLICT,
    COMMITTED,
    KIND_ATTACHMENT,
    ledger,
    new_delivery_id,
    new_version_id,
    now_text,
    text_hash,
)
from app.store import Store, store

APPROVED = "approved"
SUPERSEDED = "superseded"


class SourceVersionService:
    def __init__(self, db: Store | None = None):
        self.db = db or store

    def register_version(
        self,
        *,
        text: str,
        contract_no: str = "",
        clause_no: str = "",
        attachment_no: str | None = None,
        approved_by: str | None = None,
        reason: str | None = None,
        replaces_version_id: str | None = None,
        replaced_delivery_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """登记一份已批准的新原文附件，并把同作用域旧当前版本置为 superseded。

        返回 ``(version, receipt)``；与换件台账回执在同一事务提交。
        """
        digest = text_hash(text)
        version_id = new_version_id()
        request = {
            "contract_no": contract_no,
            "clause_no": clause_no,
            "attachment_no": attachment_no,
            "approved_by": approved_by,
            "reason": reason,
            "text": text,
            "text_hash": digest,
            "replaces_version_id": replaces_version_id,
            "replaced_delivery_id": replaced_delivery_id,
        }
        key = idempotency_key or f"source-replace:{contract_no}|{clause_no}|{digest[:16]}"

        # 同指纹的已批准版本重复提交 → 幂等返回既有版本与回执。
        existing = self.find_approved_by_hash(digest, contract_no, clause_no)
        if existing is not None:
            receipt = ledger.find_by_key(key, statuses=(COMMITTED,))
            if receipt is None:
                receipt = ledger.record(
                    operation="附件换件",
                    status=COMMITTED,
                    scope="source",
                    record_kind=KIND_ATTACHMENT,
                    request_key=key,
                    target_module="source_versions",
                    target_id=existing["seq"],
                    target_no=existing["version_id"],
                    result={"version": existing, "replayed": True},
                    request=request,
                    source_version=existing["version_id"],
                    text_hash_value=digest,
                )
            return existing, receipt

        with self.db.edit("source_versions") as tx:
            old_current = self.current(contract_no, clause_no, db=tx.db)
            replaced_id = replaces_version_id or (old_current["version_id"] if old_current else None)
            if old_current is not None:
                tx.db.execute(
                    "UPDATE source_versions SET status=? WHERE version_id=?",
                    (SUPERSEDED, old_current["version_id"]),
                )
            cur = tx.db.execute(
                """
                INSERT INTO source_versions
                  (version_id, contract_no, clause_no, attachment_no, text_hash, text,
                   status, approved_by, reason, replaced_version_id, replaced_delivery_id,
                   created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    version_id, contract_no or None, clause_no or None, attachment_no,
                    digest, str(text or ""), APPROVED, approved_by, reason,
                    replaced_id, replaced_delivery_id, now_text(),
                ),
            )
            version = {
                "seq": cur.lastrowid,
                "version_id": version_id,
                "contract_no": contract_no or "",
                "clause_no": clause_no or "",
                "attachment_no": attachment_no or "",
                "text_hash": digest,
                "text": str(text or ""),
                "status": APPROVED,
                "approved_by": approved_by or "",
                "reason": reason or "",
                "replaced_version_id": replaced_id or "",
                "replaced_delivery_id": replaced_delivery_id or "",
                "created_at": now_text(),
            }
            receipt = ledger.record(
                operation="附件换件",
                status=COMMITTED,
                scope="source",
                record_kind=KIND_ATTACHMENT,
                request_key=key,
                delivery_id=replaced_delivery_id or new_delivery_id(),
                parent_receipt_id=replaced_delivery_id if replaced_delivery_id else None,
                target_module="source_versions",
                target_id=version["seq"],
                target_no=version_id,
                result={"version": version, "replaced_version_id": replaced_id},
                request=request,
                source_version=version_id,
                current_version=version_id,
                text_hash_value=digest,
            )
        return version, receipt

    def current(
        self,
        contract_no: str = "",
        clause_no: str = "",
        db: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = (
            "SELECT * FROM source_versions WHERE status=? "
            "AND COALESCE(contract_no,'')=? AND COALESCE(clause_no,'')=? "
            "ORDER BY seq DESC LIMIT 1"
        )
        params: list[Any] = [APPROVED, contract_no or "", clause_no or ""]
        if db is not None:
            db.row_factory = sqlite3.Row
            row = db.execute(sql, params).fetchone()
            return dict(row) if row else None
        with closing(self.db.connect()) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def find_by_hash(
        self, digest: str, contract_no: str = "", clause_no: str = ""
    ) -> dict[str, Any] | None:
        with closing(self.db.connect()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM source_versions WHERE text_hash=? "
                "AND COALESCE(contract_no,'')=? AND COALESCE(clause_no,'')=? "
                "ORDER BY seq DESC LIMIT 1",
                (digest, contract_no or "", clause_no or ""),
            ).fetchone()
        return dict(row) if row else None

    def find_approved_by_hash(
        self, digest: str, contract_no: str = "", clause_no: str = ""
    ) -> dict[str, Any] | None:
        found = self.find_by_hash(digest, contract_no, clause_no)
        return found if found and found.get("status") == APPROVED else None

    def is_superseded_text(self, digest: str, contract_no: str = "", clause_no: str = "") -> bool:
        found = self.find_by_hash(digest, contract_no, clause_no)
        return bool(found and found.get("status") == SUPERSEDED)

    def list_versions(
        self, contract_no: str | None = None, clause_no: str | None = None,
        page: int = 1, size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if contract_no is not None:
            where.append("COALESCE(contract_no,'')=?")
            params.append(contract_no)
        if clause_no is not None:
            where.append("COALESCE(clause_no,'')=?")
            params.append(clause_no)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with closing(self.db.connect()) as db:
            db.row_factory = sqlite3.Row
            total = db.execute(f"SELECT COUNT(*) AS c FROM source_versions{clause}", params).fetchone()["c"]
            rows = db.execute(
                f"SELECT * FROM source_versions{clause} ORDER BY seq DESC LIMIT ? OFFSET ?",
                [*params, size, (page - 1) * size],
            ).fetchall()
        return [dict(r) for r in rows], int(total)


sources = SourceVersionService(store)
