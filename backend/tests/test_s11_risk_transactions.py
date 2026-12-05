"""S11 验收场景：风险评估登记/确认与条款分类交付的事务边界。

本文件把任务叙述的端到端场景固化为可重复执行的验收测试：

1. 条款登记传入含「赔偿」的原文，自动风险载荷各原字段与模型结论一致；
2. 独立手工登记 ``0.500`` 保持原文本格式；人工确认提交成功但回应中断，
   重放后状态仍为「已确认」，回执指明原动作；
3. 自动分类写入临界制造一次落库失败 → 法务用已批准新附件换件 →
   旧提交重试被冲突拦截，不能拿旧分数给新附件评估；
   可经台账接续新原文办理并回查旧操作；
4. 未改文本的另一条失败登记仍可接着办；丢回执的同一次交付重试
   不会登记第二份自动结论；
5. 同一合同条款重发后，模型结论（重试实际完成）与独立人工判断
   分别确认，两类请求结果各自可追溯，同号别项互不串用；
6. 并发确认与交付的事务原子性，以及既有元组接口/字段/状态行为不变。

每个测试都把全局 store 单例切换到独立临时库，不污染示例库。
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.faults import InjectedFault, faults
from app.ledger import ledger, text_hash
from app.model import classify
from app.main import app
from app.store import store
from app.services import SERVICES


COMPENSATION_TEXT = "乙方逾期交付的，应支付违约金并赔偿甲方因此遭受的全部损失。"
REPLACED_TEXT = "新批准附件：乙方违约时应支付违约金、赔偿全部损失，并承担单方终止的连带责任。"
UNCHANGED_TEXT = "双方应及时通知、送达并做好登记备案。"
FINAL_MODEL_TEXT = "赔偿条款：违约方应赔偿损失并支付违约金，不可撤销地承担连带责任。"

# 固定模型对各场景原文的结论（关键字计数规则见 app.model），用于精确比对。
EXPECTED_REPLACED_MODEL = classify(REPLACED_TEXT)
EXPECTED_UNCHANGED_MODEL = classify(UNCHANGED_TEXT)
EXPECTED_FINAL_MODEL = classify(FINAL_MODEL_TEXT)
assert EXPECTED_REPLACED_MODEL == {"category": "高", "confidence": 0.8}
assert EXPECTED_UNCHANGED_MODEL == {"category": "低", "confidence": 1.0}
assert EXPECTED_FINAL_MODEL == {"category": "高", "confidence": 1.0}


@pytest.fixture(autouse=True)
def isolated_workspace(tmp_path: Path):
    original_path = store.path
    db_path = tmp_path / "s11-workbench.sqlite3"
    store.use_path(db_path)
    faults.reset()
    yield tmp_path
    faults.reset()
    store.path = original_path


@pytest.fixture
def client() -> TestClient:
    # raise_server_exceptions 保持默认 True：回应边界故障会在测试侧抛出，
    # 以此真实模拟“保存成功后回复可能中断”。
    return TestClient(app)


def _clause_values(no: str, text: str, contract: str = "CONT-S11", **overrides) -> dict:
    values = {
        "条款编号": no,
        "条款内容": text,
        "条款分类": "赔偿条款",
        "关联合同": contract,
        "负责人": "法务甲",
        "附注": "",
    }
    values.update(overrides)
    return values


def _risk_rows() -> list[dict]:
    from app.services import service_for

    return service_for("risk_result").list_entries(page=1, size=500)[0]


def _post_clause(client: TestClient, no: str, text: str, *, contract="CONT-S11",
                 key: str | None = None, payload_extra: dict | None = None):
    body: dict = {"values": _clause_values(no, text, contract)}
    if key:
        body["idempotency_key"] = key
    if payload_extra:
        body.update(payload_extra)
    return client.post("/api/clause", json=body)


# ---------------------------------------------------------------------------
# 场景 1：条款交付的模型风险载荷字段与模型结论逐字段一致
# ---------------------------------------------------------------------------

def test_clause_delivery_payload_matches_every_model_field(client: TestClient):
    resp = _post_clause(client, "CLAU-PAYLOAD-1", COMPENSATION_TEXT, key="DLV-PAYLOAD-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["message"] == "条款已登记"

    receipt = body["receipt"]
    assert receipt["operation"] == "条款抽取交付"
    assert receipt["record_kind"] == "model_auto"
    assert receipt["status"] == "committed"

    model = receipt["result"]["model"]
    risk = receipt["result"]["risk_result"]
    clause = receipt["result"]["clause"]

    # 原字段逐一比较：与重构前 clause.after_create 的载荷构造完全一致。
    assert risk["评估编号"] == f"RS-{risk['id']}"
    assert risk["条款编号"] == "CLAU-PAYLOAD-1"
    assert risk["风险等级"] == model["category"] == "高"
    assert risk["置信度值"] == str(model["confidence"])
    assert risk["负责人"] == "法务甲"
    assert risk["附注"] == ""
    assert risk["status"] == "草稿"
    assert risk["pending"] is True
    assert risk["abnormal"] is (model["confidence"] < 0.5)
    # 溯源元数据标明这是条款交付的模型结论及其原文指纹。
    assert risk["_record_kind"] == "model_auto"
    assert risk["_text_hash"] == text_hash(COMPENSATION_TEXT)
    assert clause["id"] == risk["_clause_id"]

    # 载荷已随同一事务持久化（重构前跨模块 append 会丢失）。
    persisted = next(r for r in _risk_rows() if r["id"] == risk["id"])
    assert persisted["风险等级"] == "高"
    assert persisted["置信度值"] == risk["置信度值"]
    clause_rows = SERVICES["clause"].list_entries(page=1, size=500)[0]
    assert any(c["id"] == clause["id"] and c["条款内容"] == COMPENSATION_TEXT for c in clause_rows)


# ---------------------------------------------------------------------------
# 场景 2：独立人工登记 0.500 保持原文本格式；确认回应中断后重放
# ---------------------------------------------------------------------------

def test_manual_0500_preserved_and_interrupted_confirm_replay(client: TestClient):
    resp = client.post("/api/risk_result", json={"values": {
        "评估编号": "RS-MANUAL-0500",
        "条款编号": "CLAU-MANUAL-0500",
        "风险等级": "中",
        "置信度值": "0.500",
        "负责人": "法务乙",
        "附注": "独立人工判断，保持原文本",
    }})
    body = resp.json()
    assert body["ok"] is True
    manual = body["entry"]
    assert manual["置信度值"] == "0.500"  # 不被 float 归一为 0.5
    assert manual["风险等级"] == "中"
    assert manual["_record_kind"] == "manual"
    manual_id = manual["id"]
    register_receipt_id = body["receipt"]["receipt_id"]
    assert body["receipt"]["record_kind"] == "manual"

    # 第一次人工确认：服务已提交，但回应边界故障模拟“回复可能中断”。
    faults.arm("response_send", times=1)
    with pytest.raises(InjectedFault):
        client.post(f"/api/risk_result/{manual_id}/actions",
                    json={"action": "评估确认"})

    # 原记录确实已提交为已确认。
    current = client.get(f"/api/risk_result/{manual_id}").json()
    assert current["status"] == "已确认"
    assert current["pending"] is False

    trace = client.get(f"/api/risk_result/{manual_id}/trace").json()
    committed_confirm = next(
        r for r in trace["chain"]
        if r["operation"] == "评估确认" and r["status"] == "committed"
    )
    original_confirm_id = committed_confirm["receipt_id"]
    assert committed_confirm["record_kind"] == "manual"
    assert committed_confirm["action"] == "评估确认"
    assert committed_confirm["to_status"] == "已确认"
    assert committed_confirm["parent_receipt_id"] == register_receipt_id

    # 重放同一确认请求（无显式键，服务按 模块+记录+动作 派生幂等键）。
    replay = client.post(f"/api/risk_result/{manual_id}/actions",
                         json={"action": "评估确认"}).json()
    assert replay["ok"] is True
    assert replay["replayed"] is True
    assert replay["entry"]["status"] == "已确认"
    # 回执指明原动作：返回的就是首次提交的那条确认回执。
    assert replay["receipt"]["receipt_id"] == original_confirm_id
    assert replay["receipt"]["action"] == "评估确认"
    assert replay["receipt"]["operation"] == "评估确认"
    assert replay["receipt"]["status"] == "committed"
    assert replay["receipt_id"] == original_confirm_id

    # 读取原记录状态仍已确认；台账同时留有重放审计行。
    assert client.get(f"/api/risk_result/{manual_id}").json()["status"] == "已确认"
    chain = client.get(f"/api/risk_result/{manual_id}/trace").json()["chain"]
    statuses = [(r["operation"], r["status"]) for r in chain]
    assert ("风险评估登记", "committed") in statuses
    assert ("评估确认", "committed") in statuses
    assert ("评估确认", "replayed") in statuses


# ---------------------------------------------------------------------------
# 场景 3：落库失败 → 换件 → 旧重试冲突拦截 → 接续新原文办理 → 回查旧操作
# ---------------------------------------------------------------------------

def test_failure_replacement_conflict_continuation_and_unchanged_resume(client: TestClient):
    # --- 3.1 经故障控制接口在自动分类写入临界武装一次落库失败 ---
    arm = client.post("/api/testing/faults/arm",
                      json={"step": "risk_payload_write", "times": 1}).json()
    assert arm["ok"] is True

    old_text = "原件条款：赔偿范围以直接损失为限，附件为旧版。"
    first = _post_clause(client, "CLAU-OLD-1", old_text,
                         contract="CONT-REPLACE", key="DLV-OLD-KEY")
    first_body = first.json()
    assert first.status_code == 200
    assert first_body["ok"] is False
    assert "未提交" in first_body["message"]
    failed_receipt = first_body["receipt"]
    assert failed_receipt["status"] == "failed"
    assert failed_receipt["request_key"] == "DLV-OLD-KEY"
    failed_id = failed_receipt["receipt_id"]

    # 事务整体回滚：条款与自动风险都不得落库。
    assert SERVICES["clause"].get_entry  # service available
    clause_rows = SERVICES["clause"].list_entries(page=1, size=500)[0]
    assert not [c for c in clause_rows if c.get("条款编号") == "CLAU-OLD-1"]
    assert not [r for r in _risk_rows() if r.get("条款编号") == "CLAU-OLD-1"]

    # 旧操作可经台账核对。
    got = client.get(f"/api/handlings/{failed_id}").json()
    assert got["status"] == "failed"
    assert got["request"]["条款内容"] == old_text

    # --- 3.2 法务确认已批准的新附件，替换原件（条款级版本链） ---
    new_text = REPLACED_TEXT
    rep = client.post("/api/source-versions", json={
        "text": new_text,
        "contract_no": "CONT-REPLACE",
        "clause_no": "CLAU-OLD-1",
        "attachment_no": "ATT-NEW-2026",
        "approved_by": "法务总监",
        "reason": "新附件已经批准，替换原合同附件",
        "linked_receipt_id": failed_id,
    }).json()
    assert rep["ok"] is True
    version = rep["entry"]
    assert version["status"] == "approved"
    assert version["text_hash"] == text_hash(new_text)
    replace_receipt = rep["receipt"]
    assert replace_receipt["operation"] == "附件换件"
    assert replace_receipt["record_kind"] == "attachment"

    # --- 3.3 另一条文本未改的失败登记（不同合同/条款作用域） ---
    unchanged_text = UNCHANGED_TEXT
    faults.arm("risk_payload_write", times=1)
    d3 = _post_clause(client, "CLAU-KEEP-3", unchanged_text,
                      contract="CONT-OTHER", key="DLV-KEEP-KEY").json()
    assert d3["ok"] is False and d3["receipt"]["status"] == "failed"
    keep_failed_id = d3["receipt"]["receipt_id"]

    # --- 3.4 重试旧提交：必须冲突，不能用旧分数给新附件形成评估 ---
    retry_old = client.post(f"/api/handlings/{failed_id}/retry", json={}).json()
    assert retry_old["ok"] is False
    conflict = retry_old["conflict"]
    assert conflict["reason"] == "source_replaced"
    assert conflict["current_text_hash"] == text_hash(new_text)
    assert conflict["old_text_hash"] == text_hash(old_text)
    assert conflict["old_receipt_id"] == failed_id
    conflict_receipt_id = retry_old["receipt"]["receipt_id"]
    assert retry_old["receipt"]["status"] == "conflict"
    assert conflict["continuation"]["endpoint"].endswith(
        f"/api/handlings/{conflict_receipt_id}/continue")

    old_risks = [r for r in _risk_rows() if r.get("条款编号") == "CLAU-OLD-1"]
    assert old_risks == []  # 没有任何旧原文评估落库

    # 旧操作链可回查：failed → conflict 两条回执，同 request_key 可列。
    chain = client.get("/api/handlings?request_key=DLV-OLD-KEY").json()["items"]
    statuses = {r["status"] for r in chain}
    assert {"failed", "conflict"} <= statuses
    conflict_row = next(r for r in chain if r["status"] == "conflict")
    assert conflict_row["parent_receipt_id"] == failed_id

    # --- 3.5 基于最新原文发起可接续的新原文办理（回链旧冲突回执） ---
    cont = client.post(f"/api/handlings/{conflict_receipt_id}/continue",
                        json={"text": new_text}).json()
    assert cont["ok"] is True, cont["message"]
    cont_receipt = cont["receipt"]
    assert cont_receipt["status"] == "committed"
    assert cont_receipt["parent_receipt_id"] == conflict_receipt_id
    new_risk = cont_receipt["result"]["risk_result"]
    new_model = cont_receipt["result"]["model"]
    assert new_risk["_record_kind"] == "model_auto"
    assert new_risk["风险等级"] == new_model["category"] == EXPECTED_REPLACED_MODEL["category"]
    assert new_risk["置信度值"] == str(new_model["confidence"]) == str(EXPECTED_REPLACED_MODEL["confidence"]) == "0.8"
    assert new_risk["_text_hash"] == text_hash(new_text)
    assert new_risk["条款编号"] == "CLAU-OLD-1"
    cont_risk_id = new_risk["id"]

    # --- 3.6 未改文本的另一条失败登记接着办成功 ---
    keep_retry = client.post(f"/api/handlings/{keep_failed_id}/retry", json={}).json()
    assert keep_retry["ok"] is True, keep_retry["message"]
    assert keep_retry["receipt"]["status"] == "committed"
    keep_risk = keep_retry["receipt"]["result"]["risk_result"]
    assert keep_risk["_record_kind"] == "model_auto"
    assert keep_risk["风险等级"] == EXPECTED_UNCHANGED_MODEL["category"] == "低"
    assert keep_risk["置信度值"] == str(EXPECTED_UNCHANGED_MODEL["confidence"]) == "1.0"
    assert keep_risk["_text_hash"] == text_hash(unchanged_text)

    # --- 3.7 丢回执的同一次交付重试（用同一交付键）不登记第二份自动结论 ---
    replay_delivery = client.post("/api/clause", json={
        "values": _clause_values("CLAU-OLD-1", new_text, "CONT-REPLACE"),
        "idempotency_key": cont_receipt["request_key"],
    }).json()
    assert replay_delivery["ok"] is True
    assert replay_delivery["replayed"] is True
    assert replay_delivery["receipt"]["receipt_id"] == cont_receipt["receipt_id"]
    old1_auto = [r for r in _risk_rows()
                 if r.get("条款编号") == "CLAU-OLD-1" and r.get("_record_kind") == "model_auto"]
    assert len(old1_auto) == 1
    assert old1_auto[0]["id"] == cont_risk_id

    # 版本列表可核对换件链。
    versions = client.get("/api/source-versions?contract_no=CONT-REPLACE").json()["items"]
    assert len(versions) == 1 and versions[0]["version_id"] == version["version_id"]


# ---------------------------------------------------------------------------
# 场景 4：同一合同重发，模型结论（重试实际完成）与独立人工判断分别确认、
# 两类请求结果各自可追溯，同号别项不串用
# ---------------------------------------------------------------------------

def test_same_contract_resend_two_kinds_confirm_traceable(client: TestClient):
    # 模型通道：先失败一次，再从原失败操作重试，实际完成模型结论。
    faults.arm("risk_payload_write", times=1)
    failed = _post_clause(
        client, "CLAU-FINAL", FINAL_MODEL_TEXT,
        contract="CONT-FINAL", key="DLV-FINAL-MODEL").json()
    assert failed["ok"] is False
    failed_id = failed["receipt"]["receipt_id"]

    retried = client.post(f"/api/handlings/{failed_id}/retry", json={}).json()
    assert retried["ok"] is True, retried["message"]
    auto_receipt = retried["receipt"]
    auto_risk = auto_receipt["result"]["risk_result"]
    auto_id = auto_risk["id"]
    auto_no = auto_risk["评估编号"]
    assert auto_risk["_record_kind"] == "model_auto"
    assert auto_risk["风险等级"] == "高"
    assert auto_risk["置信度值"] == "1.0"

    # 独立人工通道：手工登记一条与模型结论同条款编号的 0.500 判断（同号别项）。
    manual = client.post("/api/risk_result", json={"values": {
        "评估编号": "RS-FINAL-MANUAL",
        "条款编号": "CLAU-FINAL",  # 与自动载荷共用条款编号
        "风险等级": "中",
        "置信度值": "0.500",
        "负责人": "法务丙",
        "附注": "独立人工判断",
    }}).json()
    manual_id = manual["entry"]["id"]
    manual_no = manual["entry"]["评估编号"]
    assert manual["entry"]["置信度值"] == "0.500"

    # 同条款编号下确有两条不同类别记录，确认必须按具体记录 id 分别办理。
    same_no = [r for r in _risk_rows() if r.get("条款编号") == "CLAU-FINAL"]
    assert {r["_record_kind"] for r in same_no} == {"model_auto", "manual"}
    assert len({r["id"] for r in same_no}) == 2

    # 分别确认模型结论与人工判断。
    confirm_auto = client.post(f"/api/risk_result/{auto_id}/actions",
                               json={"action": "评估确认"}).json()
    confirm_manual = client.post(f"/api/risk_result/{manual_id}/actions",
                                 json={"action": "评估确认"}).json()
    assert confirm_auto["ok"] and confirm_auto["entry"]["status"] == "已确认"
    assert confirm_manual["ok"] and confirm_manual["entry"]["status"] == "已确认"
    assert confirm_auto["entry"]["评估编号"] == auto_no
    assert confirm_manual["entry"]["评估编号"] == manual_no == "RS-FINAL-MANUAL"

    # 重放两个人工确认各自回到原回执。
    replay_auto = client.post(f"/api/risk_result/{auto_id}/actions",
                              json={"action": "评估确认"}).json()
    replay_manual = client.post(f"/api/risk_result/{manual_id}/actions",
                                json={"action": "评估确认"}).json()
    assert replay_auto["replayed"] and replay_auto["receipt"]["target_id"] == auto_id
    assert replay_manual["replayed"] and replay_manual["receipt"]["target_id"] == manual_id
    assert replay_auto["receipt"]["receipt_id"] != replay_manual["receipt"]["receipt_id"]

    # 两类办理链各自可追溯，类别与目标严格对应。
    auto_trace = client.get(f"/api/risk_result/{auto_id}/trace").json()
    manual_trace = client.get(f"/api/risk_result/{manual_id}/trace").json()
    auto_kinds = {r["record_kind"] for r in auto_trace["chain"]}
    manual_kinds = {r["record_kind"] for r in manual_trace["chain"]}
    assert auto_kinds == {"model_auto"}
    assert manual_kinds == {"manual"}
    auto_confirms = [r for r in auto_trace["chain"] if r["operation"] == "评估确认"
                     and r["status"] == "committed"]
    manual_confirms = [r for r in manual_trace["chain"] if r["operation"] == "评估确认"
                       and r["status"] == "committed"]
    assert len(auto_confirms) == 1 and auto_confirms[0]["target_no"] == auto_no
    assert len(manual_confirms) == 1 and manual_confirms[0]["target_no"] == "RS-FINAL-MANUAL"

    # 台账按类别/目标过滤结果正确。
    model_confirm_rows = client.get(
        "/api/handlings", params={"record_kind": "model_auto", "operation": "评估确认"}
    ).json()["items"]
    assert all(r["record_kind"] == "model_auto" and r["target_id"] == auto_id
               for r in model_confirm_rows)
    manual_target_rows = client.get(
        "/api/handlings", params={"target_module": "risk_result", "target_id": manual_id}
    ).json()["items"]
    assert {r["operation"] for r in manual_target_rows} >= {"风险评估登记", "评估确认"}

    # 两条记录最终状态互不影响。
    assert client.get(f"/api/risk_result/{auto_id}").json()["status"] == "已确认"
    assert client.get(f"/api/risk_result/{manual_id}").json()["status"] == "已确认"


# ---------------------------------------------------------------------------
# 场景 5：并发——法务确认已有人工等级的同时，条款抽取正写自动载荷
# ---------------------------------------------------------------------------

def test_concurrent_manual_confirm_and_model_delivery_atomic():
    manual = SERVICES["risk_result"].create_outcome({
        "评估编号": "RS-CONC-MANUAL", "条款编号": "CLAU-CONC-M",
        "风险等级": "高", "置信度值": "0.600", "负责人": "法务", "附注": "",
    })
    assert manual.ok
    manual_id = manual.entry["id"]

    barrier = threading.Barrier(7)
    errors: list[Exception] = []

    def confirm_worker():
        try:
            barrier.wait(timeout=10)
            for _ in range(5):
                out = SERVICES["risk_result"].action_outcome(manual_id, "评估确认")
                assert out.ok
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def delivery_worker(index: int):
        try:
            barrier.wait(timeout=10)
            text = f"并发条款 {index}：赔偿违约金并承担连带责任，含解除权。"
            out = SERVICES["clause"].create_outcome(_clause_values(
                f"CLAU-CONC-{index}", text, contract="CONT-CONC"))
            assert out.ok, out.message
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=confirm_worker)]
    threads += [threading.Thread(target=delivery_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == [], errors
    assert not any(t.is_alive() for t in threads)

    # 人工确认最终态；6 次交付各自产生且仅产生一份模型载荷。
    assert SERVICES["risk_result"].get_entry(manual_id)["status"] == "已确认"
    auto_rows = [r for r in _risk_rows() if r.get("_record_kind") == "model_auto"]
    assert len(auto_rows) == 6
    clause_rows = [c for c in SERVICES["clause"].list_entries(page=1, size=500)[0]
                   if str(c.get("条款编号", "")).startswith("CLAU-CONC-")]
    assert len(clause_rows) == 6
    deliveries, total = ledger.list(operation="条款抽取交付", status="committed", size=200)
    assert total == 6 and len(deliveries) == 6

    # SQLite 完整性与事务一致性。
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        orphan = db.execute(
            "SELECT COUNT(*) FROM modules WHERE name='risk_result'"
        ).fetchone()[0]
        assert orphan == 1


# ---------------------------------------------------------------------------
# 回归：既有元组接口、必填校验、非法动作、负向动作与种子数据行为不变
# ---------------------------------------------------------------------------

def test_legacy_interfaces_and_seed_behavior_unchanged():
    assert len(store.module_names()) >= 18

    contract = SERVICES["contract"]
    entry, missing = contract.create_entry(dict(zip(contract.LIST_FIELDS, contract.LIST_FIELDS)))
    assert entry is not None and missing == []
    assert entry["status"] == contract.STATUS_ORDER[0]
    assert entry["pending"] is True and entry["abnormal"] is False

    empty_entry, empty_missing = contract.create_entry({})
    assert empty_entry is None and len(empty_missing) > 0

    bad, msg = contract.run_action(99999, "不存在的动作")
    assert bad is None and "不存在" in msg or "不属于" in msg

    # 负向动作仍按原规则把 abnormal 置真、状态置为撤回。
    risk = SERVICES["risk_result"]
    seed_first = risk.list_entries(page=1, size=5)[0][0]
    result, _ = risk.run_action(seed_first["id"], "撤回记录")
    assert result is not None
    assert result["status"] == "已撤回"
    assert result["abnormal"] is True

    # 概览与列表分页结构不变。
    overview = store.overview()
    assert "cards" in overview and "modules" in overview
    page = contract.list_entries(page=1, size=2)
    assert isinstance(page, tuple) and page[1] >= 1


# ---------------------------------------------------------------------------
# 场景 2（合并版）：同一会话内 条款赔偿载荷 + 手工 0.500 + 确认中断重放
# ---------------------------------------------------------------------------

def test_combined_first_paragraph_sequence_in_one_session(client: TestClient):
    # 条款登记传入含赔偿的原文。
    clause = _post_clause(client, "CLAU-COMBINED", COMPENSATION_TEXT,
                          contract="CONT-COMBINED", key="DLV-COMBINED").json()
    assert clause["ok"]
    auto_risk = clause["receipt"]["result"]["risk_result"]
    assert auto_risk["风险等级"] == "高"
    assert auto_risk["置信度值"] == str(classify(COMPENSATION_TEXT)["confidence"]) == "1.0"

    # 另手工登记 0.500，保持原文本。
    manual = client.post("/api/risk_result", json={"values": {
        "评估编号": "RS-COMBINED-0500", "条款编号": "CLAU-COMBINED-M",
        "风险等级": "中", "置信度值": "0.500", "负责人": "法务丁", "附注": "原文保持",
    }}).json()
    assert manual["entry"]["置信度值"] == "0.500"
    mid = manual["entry"]["id"]

    # 人工确认提交成功但回应中断。
    faults.arm("response_send", times=1)
    with pytest.raises(InjectedFault):
        client.post(f"/api/risk_result/{mid}/actions", json={"action": "评估确认"})

    # 重放确认请求并读取原记录。
    replay = client.post(f"/api/risk_result/{mid}/actions",
                         json={"action": "评估确认"}).json()
    assert replay["ok"] and replay["replayed"]
    assert client.get(f"/api/risk_result/{mid}").json()["status"] == "已确认"
    assert replay["receipt"]["action"] == "评估确认"

    # 同一会话里自动载荷与人工判断各一条，互不影响。
    rows = _risk_rows()
    kinds = {r["_record_kind"]: r for r in rows if r.get("条款编号", "").startswith("CLAU-COMBINED")}
    assert "model_auto" in kinds and "manual" in kinds


# ---------------------------------------------------------------------------
# 保证：单个办理失败后的恢复不能撤销已经成功的独立评估确认
# ---------------------------------------------------------------------------

def test_committed_manual_confirmation_survives_later_delivery_failure_and_recovery(client: TestClient):
    manual = client.post("/api/risk_result", json={"values": {
        "评估编号": "RS-SURVIVE", "条款编号": "CLAU-SURVIVE",
        "风险等级": "高", "置信度值": "0.667", "负责人": "法务", "附注": "",
    }}).json()
    mid = manual["entry"]["id"]
    confirmed = client.post(f"/api/risk_result/{mid}/actions",
                            json={"action": "评估确认"}).json()
    assert confirmed["ok"] and confirmed["entry"]["status"] == "已确认"
    confirm_receipt_id = confirmed["receipt"]["receipt_id"]

    # 之后一次条款自动分类写入失败（事务回滚）。
    faults.arm("risk_payload_write", times=1)
    failed = _post_clause(client, "CLAU-LATER-FAIL", "赔偿违约金",
                          contract="CONT-SURVIVE", key="DLV-LATER-FAIL").json()
    assert failed["ok"] is False
    failed_id = failed["receipt"]["receipt_id"]

    # 已成功的独立评估确认必须原样保留。
    still = client.get(f"/api/risk_result/{mid}").json()
    assert still["status"] == "已确认"
    assert still["置信度值"] == "0.667"
    trace = client.get(f"/api/risk_result/{mid}/trace").json()
    committed_confirm = [r for r in trace["chain"]
                         if r["operation"] == "评估确认" and r["status"] == "committed"]
    assert len(committed_confirm) == 1
    assert committed_confirm[0]["receipt_id"] == confirm_receipt_id

    # 失败登记的恢复成功后，也不得改动既有确认。
    retried = client.post(f"/api/handlings/{failed_id}/retry", json={}).json()
    assert retried["ok"] is True, retried["message"]
    assert client.get(f"/api/risk_result/{mid}").json()["status"] == "已确认"
    # 恢复产生的新模型结论与既有人工确认是两条独立记录。
    later_auto = [r for r in _risk_rows() if r.get("条款编号") == "CLAU-LATER-FAIL"]
    assert len(later_auto) == 1 and later_auto[0]["_record_kind"] == "model_auto"


# ---------------------------------------------------------------------------
# 故障控制接口自身可用且可复位
# ---------------------------------------------------------------------------

def test_fault_control_endpoints(client: TestClient):
    state = client.get("/api/testing/faults").json()
    assert state["ok"] is True and state["armed"] == {}

    arm = client.post("/api/testing/faults/arm",
                      json={"step": "risk_payload_write", "times": 2}).json()
    assert arm["armed"]["risk_payload_write"] == 2
    state = client.get("/api/testing/faults").json()
    assert state["armed"]["risk_payload_write"] == 2

    reset = client.post("/api/testing/faults/reset").json()
    assert reset["ok"] is True and reset["armed"] == {}
