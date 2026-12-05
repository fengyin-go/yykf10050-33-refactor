"""条款抽取领域服务。

字段、必填校验、状态顺序与合法动作保持原有配置不变；
登记时的“原文 → 本地模型分类 → 自动风险载荷”跨模块写入
收拢到 :mod:`app.workflow.deliver_clause` 的同一事务边界内，
并携带交付幂等键、原文指纹与办理回执。
"""
from __future__ import annotations

from typing import Any

from app.ledger import KIND_ATTACHMENT, ledger
from app.services.base import BaseModuleService
from app.sources import sources
from app.workflow import WriteOutcome, deliver_clause


class ClauseService(BaseModuleService):
    MODULE = "clause"
    ENTITY = "条款"
    OPERATION_TERM = "条款确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["条款编号", "条款内容", "条款分类", "关联合同", "负责人", "附注"]
    REQUIRED_FIELDS = ["条款编号", "条款内容", "条款分类"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"条款确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_outcome(
        self,
        values: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        delivery_id: str | None = None,
    ) -> WriteOutcome:
        # 条款登记的业务写入与模型风险载荷交付共用明确事务/幂等规则。
        return deliver_clause(
            self,
            values,
            idempotency_key=idempotency_key,
            delivery_id=delivery_id,
        )

    def deliver(
        self,
        values: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        delivery_id: str | None = None,
    ) -> WriteOutcome:
        """条款抽取交付的语义化入口（登记原文并交付模型风险载荷）。"""
        return self.create_outcome(
            values, idempotency_key=idempotency_key, delivery_id=delivery_id
        )

    def replace_attachment(
        self,
        *,
        new_text: str,
        contract_no: str | None = None,
        clause_no: str | None = None,
        attachment_no: str | None = None,
        approved_by: str | None = None,
        reason: str | None = None,
        linked_receipt_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """法务用已批准的新附件替换原件：追加新版本并留换件台账。

        作用域默认取条款记录自身的关联合同/条款编号；也可显式指定。
        历史交付请求的依据不被改写，旧请求重试由冲突规则拦截。
        """
        if not str(new_text or "").strip():
            raise ValueError("新附件原文不能为空")
        if contract_no is None or clause_no is None:
            # 尽量从最近的条款记录推断作用域（由调用方传入时优先）。
            rows = self.list_entries(page=1, size=200)[0]
            target = None
            if clause_no:
                target = next((r for r in rows if r.get("条款编号") == clause_no), None)
            if target is None and contract_no:
                target = next((r for r in rows if r.get("关联合同") == contract_no), None)
            if target is not None:
                contract_no = contract_no or str(target.get("关联合同", "") or "")
                clause_no = clause_no or str(target.get("条款编号", "") or "")
        version, receipt = sources.register_version(
            text=new_text,
            contract_no=contract_no or "",
            clause_no=clause_no or "",
            attachment_no=attachment_no,
            approved_by=approved_by,
            reason=reason or "法务确认替换已批准的新附件",
            replaced_delivery_id=linked_receipt_id,
            idempotency_key=idempotency_key,
        )
        # 换件回执类别固定为附件换件，便于台账按类核对。
        receipt["record_kind"] = KIND_ATTACHMENT
        return version, receipt
