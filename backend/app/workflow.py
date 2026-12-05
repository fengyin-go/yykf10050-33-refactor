"""收拢后的共享业务写入与状态规则。

路由层只负责 HTTP 边界（取参、回应），所有事务、状态流转、
幂等与台账都在这里和 :mod:`app.services.base` 中统一处理：

- :func:`apply_action`：所有模块共用的动作办理（含确认幂等重放）；
- :func:`deliver_clause`：条款登记 → 本地模型分类 → 自动风险载荷，
  条款、风险载荷、交付回执在同一事务提交；
- :func:`retry_handling` / :func:`continue_handling`：
  失败办理的原请求重试，以及原文换件后的可接续新原文办理。

原则：成功响应只报告已提交的结果；回滚的写入绝不产出“成功”回执。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.faults import faults
from app.ledger import (
    COMMITTED,
    CONFLICT,
    FAILED,
    KIND_MANUAL,
    KIND_MODEL_AUTO,
    REPLAYED,
    HandlingLedger,
    derive_request_key,
    ledger,
    new_delivery_id,
    new_receipt_id,
    text_hash,
)
from app.model import classify
from app.sources import sources
from app.store import store


class AttachmentConflict(RuntimeError):
    """旧请求依据的原文已被新版本附件替换，不能继续写入评估。"""

    def __init__(self, message: str, detail: dict[str, Any]):
        super().__init__(message)
        self.detail = detail


@dataclass
class WriteOutcome:
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    missing: list[str] = field(default_factory=list)
    receipt: dict[str, Any] | None = None
    replayed: bool = False
    conflict: dict[str, Any] | None = None

    @property
    def receipt_id(self) -> str | None:
        return (self.receipt or {}).get("receipt_id")


def _kind_for_entry(module: str, entry: dict[str, Any] | None) -> str | None:
    if not entry:
        return None
    kind = entry.get("_record_kind")
    if kind:
        return str(kind)
    if module == "risk_result":
        # 重构前已存在的风险评估记录与独立人工登记同属人工判断通道。
        return KIND_MANUAL
    return None


def _action_key(module: str, entry_id: int, action: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    return derive_request_key("action", module, entry_id, action)


# ---------------------------------------------------------------------------
# 通用动作办理（确认 / 提交 / 撤回，全部模块共用同一状态与事务规则）
# ---------------------------------------------------------------------------

def apply_action(
    service: Any,
    entry_id: int,
    action: str,
    *,
    idempotency_key: str | None = None,
    payload: Any = None,
) -> WriteOutcome:
    action = (action or "").strip()
    explicit_key = idempotency_key
    if explicit_key is None and payload is not None:
        explicit_key = getattr(payload, "idempotency_key", None)
    key = _action_key(service.MODULE, entry_id, action, explicit_key)

    # 1) 丢回执重放：同一动作键已有提交回执 → 只返回原已提交结果。
    original = ledger.find_by_key(key, statuses=(COMMITTED,))
    if original is not None:
        current = service.get_entry(entry_id)
        if current is not None and str(current.get("status")) == original.get("to_status"):
            # 留一条重放审计，但回应的仍是原动作回执（指明原动作）。
            replay = ledger.record(
                operation=action or original.get("operation", ""),
                status=REPLAYED,
                scope=service.MODULE,
                record_kind=original.get("record_kind"),
                request_key=key,
                delivery_id=original.get("delivery_id"),
                parent_receipt_id=original["receipt_id"],
                target_module=service.MODULE,
                target_id=entry_id,
                target_no=current.get(service.LIST_FIELDS[0]) if service.LIST_FIELDS else None,
                action=action,
                from_status=original.get("to_status"),
                to_status=original.get("to_status"),
                request={"action": action, "entry_id": entry_id},
                result={"original_receipt_id": original["receipt_id"], "entry": current},
            )
            return WriteOutcome(
                ok=True,
                message=original.get("result", {}).get("message")
                or f"{service.ENTITY}已{action}",
                entry=current,
                receipt=original,
                replayed=True,
            )

    # 2) 正常办理：一个事务内完成状态流转 + 台账。
    with store.edit(service.MODULE):
        entry = store.find(service.MODULE, entry_id)
        if entry is None:
            return WriteOutcome(ok=False, message=f"{service.ENTITY} {entry_id} 不存在或已归档")
        target = service.ACTION_RULES.get(action)
        if target is None:
            return WriteOutcome(
                ok=False, message=f"动作「{action}」不属于{service.MODULE}可执行范围"
            )

        # 与基类一致的 ACTION_HOLD 核验规则（当前各模块均未配置，保留共享能力）。
        hold = service.ACTION_HOLD
        if hold and action == hold["action"]:
            field_name = hold["match_field"]
            if not entry.get(field_name):
                return WriteOutcome(ok=False, message=f"缺少{field_name}，无法核验")
            if any(
                row.get(field_name) == entry[field_name]
                and row["status"] == hold["source_status"]
                for row in store.rows(hold["source"])
            ):
                return WriteOutcome(ok=False, message=hold["message"])

        from_status = entry.get("status")
        entry["status"] = target
        entry["pending"] = target not in ("已确认", service.STATUS_ORDER[-1])
        entry["abnormal"] = action in service.NEGATIVE_ACTIONS
        service.after_action(entry, action)

        kind = _kind_for_entry(service.MODULE, entry)
        target_no = entry.get(service.LIST_FIELDS[0]) if service.LIST_FIELDS else None
        origin_receipt = entry.get("_origin_receipt_id")
        receipt_id = new_receipt_id()
        receipt = ledger.record(
            receipt_id=receipt_id,
            operation=action,
            status=COMMITTED,
            scope=service.MODULE,
            record_kind=kind,
            request_key=key,
            parent_receipt_id=origin_receipt,
            target_module=service.MODULE,
            target_id=entry_id,
            target_no=target_no,
            action=action,
            from_status=from_status,
            to_status=target,
            request={"action": action, "entry_id": entry_id,
                     "remark": getattr(payload, "remark", None) if payload else None},
            result={"message": f"{service.ENTITY}已{action}", "entry": entry},
        )
        return WriteOutcome(
            ok=True, message=f"{service.ENTITY}已{action}", entry=entry, receipt=receipt
        )


# ---------------------------------------------------------------------------
# 条款抽取交付：登记原文 + 模型风险载荷（同一事务）
# ---------------------------------------------------------------------------

def confirm_risk(
    entry_id: int,
    *,
    idempotency_key: str | None = None,
    payload: Any = None,
) -> WriteOutcome:
    """风险评估确认的共享入口：模型结论与独立人工登记走同一状态/幂等规则。"""
    from app.services import SERVICES

    return apply_action(
        SERVICES["risk_result"],
        entry_id,
        "评估确认",
        idempotency_key=idempotency_key,
        payload=payload,
    )

def _missing_fields(service: Any, values: dict[str, Any]) -> list[str]:
    return [
        field_name
        for field_name in service.REQUIRED_FIELDS
        if not str(values.get(field_name) or "").strip()
    ]


def _build_clause_entry(service: Any, values: dict[str, Any], rows: list[dict]) -> dict[str, Any]:
    entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
    entry.update({field_name: values.get(field_name) for field_name in service.LIST_FIELDS})
    entry["status"] = service.STATUS_ORDER[0]
    entry["pending"] = True
    entry["abnormal"] = False
    return entry


def _build_model_risk(
    service: Any, clause_entry: dict[str, Any], model: dict[str, Any], risk_rows: list[dict]
) -> dict[str, Any]:
    rid = max((int(r.get("id", 0)) for r in risk_rows), default=0) + 1
    confidence = model["confidence"]
    return {
        "id": rid,
        "评估编号": f"RS-{rid}",
        "条款编号": clause_entry.get("条款编号", ""),
        "风险等级": model["category"],
        "置信度值": str(confidence),
        "负责人": clause_entry.get("负责人", ""),
        "附注": "",
        "status": "草稿",
        "pending": True,
        "abnormal": confidence < 0.5,
        # 溯源元数据（不改变既有业务字段与等级格式）：
        "_record_kind": KIND_MODEL_AUTO,
        "_clause_id": clause_entry["id"],
        "_text_hash": text_hash(clause_entry.get("条款内容", "")),
        "_model_category": model["category"],
        "_model_confidence": str(confidence),
    }


def deliver_clause(
    service: Any,
    values: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    delivery_id: str | None = None,
    parent_receipt_id: str | None = None,
) -> WriteOutcome:
    values = dict(values or {})
    missing = _missing_fields(service, values)
    if missing:
        return WriteOutcome(
            ok=False,
            message=f"缺少必填字段：{'、'.join(missing)}",
            missing=missing,
        )

    text = str(values.get("条款内容", "") or "")
    digest = text_hash(text)
    contract_no = str(values.get("关联合同", "") or "")
    clause_no = str(values.get("条款编号", "") or "")

    key = idempotency_key or str(values.get("_idempotency_key") or values.get("delivery_key") or "")
    if not key:
        # 同一次交付的同一请求体重试 → 同一键；重发新原文 → 指纹不同 → 新交付。
        key = derive_request_key("clause-delivery", clause_no, contract_no, digest)
    d_id = delivery_id or str(values.get("_delivery_id") or "") or new_delivery_id()

    # 丢回执/同键重试且已有提交结论：原样返回，绝不登记第二份自动结论。
    committed = ledger.find_by_key(key, statuses=(COMMITTED,))
    if committed is not None and committed.get("operation") == "条款抽取交付":
        result = committed.get("result") or {}
        clause = result.get("clause")
        if clause is not None:
            fresh = service.get_entry(clause["id"]) if clause.get("id") else None
            clause = fresh or clause
        return WriteOutcome(
            ok=True,
            message="条款已登记",
            entry=clause,
            receipt=committed,
            replayed=True,
        )

    # 重试链：若同键存在失败/冲突回执，新回执挂到最近一次办理之后。
    prior = ledger.latest_terminal_by_key(key)
    chain_parent = parent_receipt_id or (prior["receipt_id"] if prior else None)

    try:
        receipt = _deliver_in_tx(
            service,
            values=values,
            text=text,
            digest=digest,
            contract_no=contract_no,
            clause_no=clause_no,
            key=key,
            delivery_id=d_id,
            chain_parent=chain_parent,
        )
    except AttachmentConflict as conflict:
        conflict_receipt_id = new_receipt_id()
        continuation = {
            "method": "POST",
            "endpoint": f"/api/handlings/{conflict_receipt_id}/continue",
            "hint": "基于最新合法原文发起新的条款办理；旧操作可经回执与台账回查",
        }
        conflict.detail["continuation"] = continuation
        receipt = ledger.record(
            receipt_id=conflict_receipt_id,
            operation="条款抽取交付",
            status=CONFLICT,
            scope="clause",
            record_kind=KIND_MODEL_AUTO,
            request_key=key,
            delivery_id=d_id,
            parent_receipt_id=chain_parent,
            target_module="clause",
            target_no=clause_no,
            request=values,
            result={
                "conflict": conflict.detail,
                "continuation": continuation,
            },
            error=str(conflict),
            text_hash_value=digest,
            current_version=conflict.detail.get("current_version_id"),
        )
        return WriteOutcome(
            ok=False,
            message=str(conflict),
            receipt=receipt,
            conflict=conflict.detail,
        )
    except Exception as exc:  # 落库失败：事务已回滚，台账独立记录失败供回查/续办
        receipt = ledger.record(
            operation="条款抽取交付",
            status=FAILED,
            scope="clause",
            record_kind=KIND_MODEL_AUTO,
            request_key=key,
            delivery_id=d_id,
            parent_receipt_id=chain_parent,
            target_module="clause",
            target_no=clause_no,
            request=values,
            result={"error_type": type(exc).__name__},
            error=f"{type(exc).__name__}: {exc}",
            text_hash_value=digest,
        )
        return WriteOutcome(
            ok=False,
            message=f"条款抽取写入失败，本次办理未提交：{exc}",
            receipt=receipt,
        )

    result = receipt.get("result") or {}
    return WriteOutcome(
        ok=True,
        message="条款已登记",
        entry=result.get("clause"),
        receipt=receipt,
    )


def _effective_current_version(contract_no: str, clause_no: str, db: Any) -> dict[str, Any] | None:
    """条款级版本优先；缺省时回退到合同级附件版本。"""
    current = sources.current(contract_no, clause_no, db=db)
    if current is not None:
        return current
    if clause_no:
        return sources.current(contract_no, "", db=db)
    return None


def _deliver_in_tx(
    service: Any,
    *,
    values: dict[str, Any],
    text: str,
    digest: str,
    contract_no: str,
    clause_no: str,
    key: str,
    delivery_id: str,
    chain_parent: str | None,
) -> dict[str, Any]:
    with store.edit(service.MODULE) as tx:
        clause_rows = store.rows(service.MODULE)
        clause_entry = _build_clause_entry(service, values, clause_rows)
        clause_rows.append(clause_entry)

        # 原文换件冲突核验：同键重试旧请求且当前已有不同指纹的批准版本 → 拦截。
        current = _effective_current_version(contract_no, clause_no, tx.db)
        if current is not None and current.get("text_hash") != digest:
            prior_terminal = ledger.latest_terminal_by_key(key)
            bound_old = values.get("source_version") or values.get("_source_version")
            superseded_match = sources.is_superseded_text(digest, contract_no, clause_no) \
                or sources.is_superseded_text(digest, contract_no, "")
            is_stale_retry = prior_terminal is not None and prior_terminal.get("text_hash") == digest
            if bound_old or superseded_match or is_stale_retry:
                old_receipt_id = (
                    prior_terminal["receipt_id"] if prior_terminal else chain_parent
                )
                raise AttachmentConflict(
                    "旧提交依据的原文已被已批准的新附件替换，"
                    "不能用旧原文的模型分数给新附件形成评估；请按最新原文发起接续办理",
                    {
                        "reason": "source_replaced",
                        "old_text_hash": digest,
                        "current_version_id": current.get("version_id"),
                        "current_text_hash": current.get("text_hash"),
                        "current_text": current.get("text", ""),
                        "old_receipt_id": old_receipt_id,
                        "request_key": key,
                        "delivery_id": delivery_id,
                        "scope": {"contract_no": contract_no, "clause_no": clause_no},
                    },
                )

        # 本地模型结论（字段格式与原 clause.after_create 完全一致）。
        model = classify(text) if text else {"category": "未知", "confidence": 0.0}

        # 自动分类写入临界：验收可在此武装一次落库故障。
        faults.fail("risk_payload_write", "risk_result_write", "classification_write")

        risk_rows = store.rows("risk_result")
        risk_entry = _build_model_risk(service, clause_entry, model, risk_rows)

        receipt_id = new_receipt_id()
        risk_entry["_origin_receipt_id"] = receipt_id
        risk_rows.append(risk_entry)

        receipt = ledger.record(
            receipt_id=receipt_id,
            operation="条款抽取交付",
            status=COMMITTED,
            scope="clause",
            record_kind=KIND_MODEL_AUTO,
            request_key=key,
            delivery_id=delivery_id,
            parent_receipt_id=chain_parent,
            target_module="risk_result",
            target_id=risk_entry["id"],
            target_no=risk_entry["评估编号"],
            result={
                "clause": clause_entry,
                "risk_result": risk_entry,
                "model": model,
                "message": "条款已登记，模型风险载荷已提交",
            },
            request=values,
            source_version=current.get("version_id") if current else None,
            current_version=current.get("version_id") if current else None,
            text_hash_value=digest,
        )
        return receipt


# ---------------------------------------------------------------------------
# 台账驱动的恢复 / 接续
# ---------------------------------------------------------------------------

def retry_handling(receipt_id: str, *, idempotency_key: str | None = None) -> WriteOutcome:
    """从原办理动作恢复：按回执快照原样重放同一请求。"""
    receipt = ledger.get(receipt_id)
    if receipt is None:
        return WriteOutcome(ok=False, message=f"办理记录 {receipt_id} 不存在")
    operation = receipt.get("operation") or ""

    if operation == "条款抽取交付":
        service = _clause_service()
        return deliver_clause(
            service,
            dict(receipt.get("request") or {}),
            idempotency_key=idempotency_key or receipt.get("request_key"),
            delivery_id=receipt.get("delivery_id"),
            parent_receipt_id=receipt["receipt_id"],
        )

    target_module = receipt.get("target_module")
    service = _service_for_module(target_module)
    if service is None:
        return WriteOutcome(ok=False, message=f"回执 {receipt_id} 指向的模块 {target_module} 不可办理")
    action = receipt.get("action") or operation
    target_id = receipt.get("target_id")
    if target_id is None:
        return WriteOutcome(ok=False, message=f"回执 {receipt_id} 缺少目标记录")
    return apply_action(
        service,
        int(target_id),
        action,
        idempotency_key=idempotency_key or receipt.get("request_key"),
    )


def continue_handling(
    receipt_id: str,
    *,
    text: str | None = None,
    values: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> WriteOutcome:
    """原文换件后的可接续新原文办理：基于最新原文新建一次交付并回链旧操作。"""
    old = ledger.get(receipt_id)
    if old is None:
        return WriteOutcome(ok=False, message=f"办理记录 {receipt_id} 不存在")
    old_values = dict(old.get("request") or {})
    contract_no = str(old_values.get("关联合同", "") or "")
    clause_no = str(old_values.get("条款编号", "") or "")

    new_values = dict(old_values)
    if values:
        new_values.update({k: v for k, v in values.items() if v is not None})
    if text is not None:
        new_values["条款内容"] = text
    elif not str(new_values.get("条款内容") or "").strip():
        current = _effective_current_version(contract_no, clause_no, None)
        if current is not None:
            new_values["条款内容"] = current.get("text", "")
    if not str(new_values.get("条款内容") or "").strip():
        return WriteOutcome(
            ok=False,
            message="接续办理需要最新原文：请在 body.text 提供新附件条款原文",
            receipt=old,
        )

    # 接续办理使用新的交付键与交付号，但台账父链指向旧回执，旧操作始终可回查。
    new_key = idempotency_key or derive_request_key(
        "clause-continue", receipt_id, new_values.get("条款编号", ""), text_hash(new_values["条款内容"])
    )
    outcome = deliver_clause(
        _clause_service(),
        new_values,
        idempotency_key=new_key,
        delivery_id=new_delivery_id(),
        parent_receipt_id=receipt_id,
    )
    if outcome.receipt is not None:
        outcome.receipt.setdefault("result", {})
        if isinstance(outcome.receipt.get("result"), dict):
            outcome.receipt["result"]["continued_from"] = receipt_id
    return outcome


def _clause_service() -> Any:
    from app.services import SERVICES

    return SERVICES["clause"]


def _service_for_module(module: str | None) -> Any:
    if not module:
        return None
    from app.services import SERVICES

    return SERVICES.get(module)


# 语义别名，便于不同调用习惯的验收脚本/测试直接引用。
handle_action = apply_action
register_clause_delivery = deliver_clause
resume_handling = retry_handling
continue_with_new_text = continue_handling
