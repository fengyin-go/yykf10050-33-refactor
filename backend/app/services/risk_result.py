"""风险评估领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

两条进入风险评估的通道在这里汇合，且都可执行同一个「评估确认」：

1. 条款抽取接口交付的模型结论（行内 ``_record_kind == "model_auto"``，
   由 :mod:`app.workflow` 在条款交付事务中写入）；
2. 本模块的独立人工登记（``_record_kind == "manual"``）。

确认动作只按请求给出的具体记录 id 办理，台账按类别分别留痕，
不会消费同号别项（同条款编号/评估编号但不同来源）的结果。
"""
from __future__ import annotations

from typing import Any

from app.ledger import KIND_MANUAL
from app.services.base import BaseModuleService


class RiskResultService(BaseModuleService):
    MODULE = "risk_result"
    ENTITY = "风险评估"
    OPERATION_TERM = "评估确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["评估编号", "条款编号", "风险等级", "置信度值", "负责人", "附注"]
    REQUIRED_FIELDS = ["评估编号", "条款编号", "风险等级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"评估确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def stamp_entry(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        # 独立人工登记通道：置信度值等字段原样保存（如 "0.500" 不做数值归一）。
        entry["_record_kind"] = KIND_MANUAL
        entry["_source_channel"] = "manual_registration"

    def confirm(self, entry_id: int, idempotency_key: str | None = None):
        """风险评估确认的语义化入口（等价于动作「评估确认」，含幂等重放）。"""
        return self.action_outcome(
            entry_id, "评估确认", idempotency_key=idempotency_key
        )
