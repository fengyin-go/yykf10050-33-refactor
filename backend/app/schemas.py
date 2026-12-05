"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    # 办理事务回执（风险办理台账记录）；旧客户端忽略即可。
    receipt: dict[str, Any] | None = None
    # 同一回执的同义字段，便于按“事务记录”命名习惯接入。
    transaction: dict[str, Any] | None = None
    receipt_id: str | None = None
    original_receipt_id: str | None = None
    replayed: bool = False
    conflict: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None
    # 幂等/交付边界：可由请求体或 Idempotency-Key 头提供。
    idempotency_key: str | None = None
    delivery_id: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None
    idempotency_key: str | None = None
    delivery_id: str | None = None
    values: dict[str, Any] | None = None


class SourceVersionPayload(BaseModel):
    text: str
    contract_no: str | None = None
    clause_no: str | None = None
    attachment_no: str | None = None
    approved_by: str | None = None
    reason: str | None = None
    linked_receipt_id: str | None = None
    idempotency_key: str | None = None


class ContinuePayload(BaseModel):
    text: str | None = None
    values: dict[str, Any] | None = None
    idempotency_key: str | None = None


class FaultArmPayload(BaseModel):
    step: str
    times: int = 1
