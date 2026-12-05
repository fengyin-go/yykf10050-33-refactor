"""风险办理事务台账与原文版本接口：供经办人核对、回查与恢复。

这些是重构后新增的业务边界（不改变既有资源路由的字段与操作）：

- ``GET  /api/handlings``                 办理事务记录查询（按类别/目标/键/交付链）
- ``GET  /api/handlings/{receipt_id}``    单条回执
- ``POST /api/handlings/{receipt_id}/retry``     从原办理动作原样恢复
- ``POST /api/handlings/{receipt_id}/continue``  换件后基于最新原文接续办理
- ``GET  /api/risk_result/{entry_id}/trace``     某条风险评估的完整办理链
- ``GET/POST /api/source-versions``       合同附件原文版本（换件）
- ``POST /api/clause/{entry_id}/replace-attachment``  针对条款记录换件

``/api/transactions`` 与 ``/api/receipts`` 是同一台账的同义路径，
便于不同验收脚本按“办理事务/回执”的命名习惯接入。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel

from app.ledger import ledger
from app.schemas import ContinuePayload, SourceVersionPayload
from app.services import service_for
from app.sources import sources
from app.workflow import continue_handling, retry_handling

router = APIRouter(prefix="/api", tags=["办理事务"])


class RetryPayload(BaseModel):
    idempotency_key: str | None = None


def _handling_list(
    module: str | None,
    target_id: int | None,
    target_no: str | None,
    request_key: str | None,
    delivery_id: str | None,
    record_kind: str | None,
    status: str | None,
    parent_receipt_id: str | None,
    operation: str | None,
    page: int,
    size: int,
) -> dict[str, Any]:
    items, total = ledger.list(
        module=module,
        target_id=target_id,
        target_no=target_no,
        request_key=request_key,
        delivery_id=delivery_id,
        record_kind=record_kind,
        status=status,
        parent_receipt_id=parent_receipt_id,
        operation=operation,
        page=page,
        size=size,
    )
    return {"items": items, "total": total, "page": page, "size": size}


@router.get("/handlings")
@router.get("/transactions")
@router.get("/receipts")
@router.get("/risk-transactions")
def list_handlings(
    module: str | None = Query(default=None),
    target_id: int | None = Query(default=None),
    target_no: str | None = Query(default=None),
    request_key: str | None = Query(default=None),
    delivery_id: str | None = Query(default=None),
    record_kind: str | None = Query(default=None),
    status: str | None = Query(default=None),
    parent_receipt_id: str | None = Query(default=None),
    operation: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    return _handling_list(
        module, target_id, target_no, request_key, delivery_id, record_kind,
        status, parent_receipt_id, operation, page, size,
    )


@router.get("/handlings/{receipt_id}")
@router.get("/transactions/{receipt_id}")
@router.get("/receipts/{receipt_id}")
def get_handling(receipt_id: str) -> dict[str, Any]:
    receipt = ledger.get(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"办理回执 {receipt_id} 不存在")
    return receipt


def _retry_response(receipt_id: str, payload: RetryPayload | None) -> dict[str, Any]:
    outcome = retry_handling(
        receipt_id, idempotency_key=(payload.idempotency_key if payload else None)
    )
    return {
        "ok": outcome.ok,
        "message": outcome.message,
        "entry": outcome.entry,
        "receipt": outcome.receipt,
        "transaction": outcome.receipt,
        "receipt_id": outcome.receipt_id,
        "replayed": outcome.replayed,
        "conflict": outcome.conflict,
    }


@router.post("/handlings/{receipt_id}/retry")
@router.post("/transactions/{receipt_id}/retry")
@router.post("/receipts/{receipt_id}/retry")
def retry_handling_record(
    receipt_id: str, payload: RetryPayload | None = Body(default=None)
) -> dict[str, Any]:
    return _retry_response(receipt_id, payload)


def _continue_response(receipt_id: str, payload: ContinuePayload | None) -> dict[str, Any]:
    payload = payload or ContinuePayload()
    outcome = continue_handling(
        receipt_id,
        text=payload.text,
        values=payload.values,
        idempotency_key=payload.idempotency_key,
    )
    return {
        "ok": outcome.ok,
        "message": outcome.message,
        "entry": outcome.entry,
        "receipt": outcome.receipt,
        "transaction": outcome.receipt,
        "receipt_id": outcome.receipt_id,
        "replayed": outcome.replayed,
        "conflict": outcome.conflict,
    }


@router.post("/handlings/{receipt_id}/continue")
@router.post("/transactions/{receipt_id}/continue")
@router.post("/receipts/{receipt_id}/continue")
def continue_handling_record(
    receipt_id: str, payload: ContinuePayload | None = Body(default=None)
) -> dict[str, Any]:
    return _continue_response(receipt_id, payload)


@router.get("/risk_result/{entry_id}/trace")
def risk_trace(entry_id: int) -> dict[str, Any]:
    service = service_for("risk_result")
    entry = service.get_entry(entry_id) if service else None
    if entry is None:
        raise HTTPException(status_code=404, detail=f"风险评估 {entry_id} 不存在或已归档")
    chain = ledger.chain_for_target("risk_result", entry_id)
    origin_id = entry.get("_origin_receipt_id")
    origin = ledger.get(origin_id) if origin_id else None
    return {
        "entry": entry,
        "record_kind": entry.get("_record_kind") or "manual",
        "origin_receipt": origin,
        "chain": chain,
    }


@router.get("/source-versions")
def list_source_versions(
    contract_no: str | None = Query(default=None),
    clause_no: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    items, total = sources.list_versions(
        contract_no=contract_no, clause_no=clause_no, page=page, size=size
    )
    return {"items": items, "total": total, "page": page, "size": size}


@router.post("/source-versions")
def register_source_version(payload: SourceVersionPayload) -> dict[str, Any]:
    version, receipt = sources.register_version(
        text=payload.text,
        contract_no=payload.contract_no or "",
        clause_no=payload.clause_no or "",
        attachment_no=payload.attachment_no,
        approved_by=payload.approved_by,
        reason=payload.reason,
        replaced_delivery_id=payload.linked_receipt_id,
        idempotency_key=payload.idempotency_key,
    )
    return {"ok": True, "message": "新附件原文版本已登记并替换当前原件",
            "entry": version, "receipt": receipt, "transaction": receipt,
            "receipt_id": receipt["receipt_id"]}


@router.post("/clause/{entry_id}/replace-attachment")
def replace_clause_attachment(entry_id: int, payload: SourceVersionPayload) -> dict[str, Any]:
    service = service_for("clause")
    clause = service.get_entry(entry_id) if service else None
    if clause is None:
        raise HTTPException(status_code=404, detail=f"条款 {entry_id} 不存在或已归档")
    version, receipt = service.replace_attachment(
        new_text=payload.text,
        contract_no=payload.contract_no or str(clause.get("关联合同", "") or ""),
        clause_no=payload.clause_no or str(clause.get("条款编号", "") or ""),
        attachment_no=payload.attachment_no,
        approved_by=payload.approved_by,
        reason=payload.reason,
        linked_receipt_id=payload.linked_receipt_id,
        idempotency_key=payload.idempotency_key,
    )
    return {"ok": True, "message": "条款附件已按批准的新原文换件",
            "entry": version, "receipt": receipt, "transaction": receipt,
            "receipt_id": receipt["receipt_id"]}
