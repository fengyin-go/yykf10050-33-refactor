"""模块服务基类：共享查询、登记、动作、统计骨架与统一事务/状态规则。

业务差异（字段、必填、状态顺序、动作表）仍留在各模块文件；
跨模块交付、幂等回执与恢复规则收拢在 :mod:`app.workflow`。

对外保留两套调用面：

- 旧的元组接口 :meth:`create_entry` / :meth:`run_action`
  （既有测试与脚本按 ``(entry, missing)`` / ``(entry, message)`` 解包）；
- 面向路由的结果对象接口 :meth:`create_outcome` / :meth:`action_outcome`，
  额外携带办理回执与重放标记，成功响应只报告已提交的结果。
"""
from __future__ import annotations

from typing import Any

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    # ----- 登记 -----

    def create_entry(
        self,
        values: dict[str, Any],
        idempotency_key: str | None = None,
        delivery_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        outcome = self.create_outcome(
            values, idempotency_key=idempotency_key, delivery_id=delivery_id
        )
        return outcome.entry, outcome.missing

    def create_outcome(
        self,
        values: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        delivery_id: str | None = None,
    ):
        """通用登记：一个事务写入本模块并留下登记回执。

        条款抽取等跨模块交付由子类覆盖本方法（见 ClauseService）。
        """
        from app.ledger import COMMITTED, ledger, new_receipt_id
        from app.workflow import WriteOutcome

        values = dict(values or {})

        # 显式幂等键：同键已有提交结果时原样返回，不重复登记。
        if idempotency_key:
            original = ledger.find_by_key(idempotency_key, statuses=(COMMITTED,))
            if original is not None and original.get("operation") == f"{self.ENTITY}登记":
                result = original.get("result") or {}
                entry = result.get("entry")
                if entry is not None and entry.get("id") is not None:
                    fresh = self.get_entry(int(entry["id"]))
                    entry = fresh or entry
                return WriteOutcome(
                    ok=True,
                    message=f"{self.ENTITY}已登记",
                    entry=entry,
                    receipt=original,
                    replayed=True,
                )

        with store.edit(self.MODULE):
            entry, missing = self._create_entry(values)
            if missing:
                return WriteOutcome(
                    ok=False,
                    message=f"缺少必填字段：{'、'.join(missing)}",
                    missing=missing,
                )
            self.stamp_entry(entry, values)
            receipt_id = new_receipt_id()
            entry["_origin_receipt_id"] = receipt_id
            kind = entry.get("_record_kind")
            receipt = ledger.record(
                receipt_id=receipt_id,
                operation=f"{self.ENTITY}登记",
                status=COMMITTED,
                scope=self.MODULE,
                record_kind=kind if isinstance(kind, str) else None,
                request_key=idempotency_key,
                delivery_id=delivery_id,
                target_module=self.MODULE,
                target_id=entry["id"],
                target_no=entry.get(self.LIST_FIELDS[0]) if self.LIST_FIELDS else None,
                result={"message": f"{self.ENTITY}已登记", "entry": entry},
                request=values,
            )
            return WriteOutcome(
                ok=True, message=f"{self.ENTITY}已登记", entry=entry, receipt=receipt
            )

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    def stamp_entry(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        """子类可在登记落库前加盖来源类别（如风险评估的独立人工登记）。"""

    # ----- 动作 -----

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        outcome = self.action_outcome(entry_id, action)
        return outcome.entry, outcome.message

    def action_outcome(
        self,
        entry_id: int,
        action: str,
        *,
        idempotency_key: str | None = None,
        payload: Any = None,
    ):
        from app.workflow import apply_action

        return apply_action(
            self,
            entry_id,
            action,
            idempotency_key=idempotency_key,
            payload=payload,
        )

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }

    def after_create(self, entry):
        pass

    def after_action(self, entry, action):
        pass
