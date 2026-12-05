"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。

路由层只做 HTTP 边界工作：取参、解析幂等键、把服务返回的
``WriteOutcome`` 回应给调用方。业务事务、状态流转与台账规则
全部在 ``app.services`` / ``app.workflow`` 内，路由不做业务判断。
"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.faults import faults
from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


def _idempotency_key(request: Request, payload_key: str | None) -> str | None:
    return payload_key or request.headers.get("Idempotency-Key") or request.headers.get("X-Idempotency-Key")


def _response_boundary() -> None:
    """回应边界埋点：模拟“保存已提交但回复中断”（验收故障闸门）。"""
    faults.fail("response_send", "response", "reply")


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("﻿")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload, request: Request) -> ActionResult:
    service = require_service(module)
    key = _idempotency_key(request, payload.idempotency_key)
    outcome = service.create_outcome(
        payload.values,
        idempotency_key=key,
        delivery_id=payload.delivery_id,
    )
    if outcome.missing:
        result = ActionResult(
            ok=False,
            message=f"缺少必填字段：{'、'.join(outcome.missing)}",
            receipt=outcome.receipt,
            transaction=outcome.receipt,
            receipt_id=outcome.receipt_id,
        )
    else:
        result = ActionResult(
            ok=outcome.ok,
            message=outcome.message,
            entry=outcome.entry,
            receipt=outcome.receipt,
            transaction=outcome.receipt,
            receipt_id=outcome.receipt_id,
            original_receipt_id=(outcome.receipt or {}).get("parent_receipt_id")
            if outcome.replayed else None,
            replayed=outcome.replayed,
            conflict=outcome.conflict,
        )
    _response_boundary()
    return result


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(
    module: str, entry_id: int, payload: ActionPayload, request: Request
) -> ActionResult:
    service = require_service(module)
    key = _idempotency_key(request, payload.idempotency_key)
    outcome = service.action_outcome(
        entry_id,
        payload.action.strip(),
        idempotency_key=key,
        payload=payload,
    )
    result = ActionResult(
        ok=outcome.ok,
        message=outcome.message,
        entry=outcome.entry,
        receipt=outcome.receipt,
        transaction=outcome.receipt,
        receipt_id=outcome.receipt_id,
        original_receipt_id=(
            (outcome.receipt or {}).get("receipt_id")
            if outcome.replayed else None
        ),
        replayed=outcome.replayed,
        conflict=outcome.conflict,
    )
    _response_boundary()
    return result
