"""验收演练用的故障控制接口。

正式业务路径不依赖它；验收脚本/测试可以在“自动分类写入临界”
武装一次落库故障，或在回应边界武装一次中断，演练完成后 reset。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.faults import faults
from app.schemas import FaultArmPayload

router = APIRouter(prefix="/api/testing", tags=["验收故障控制"])


@router.get("/faults")
def fault_state() -> dict:
    return {"ok": True, **faults.snapshot()}


@router.post("/faults/arm")
def arm_fault(payload: FaultArmPayload) -> dict:
    armed = faults.arm(payload.step, payload.times)
    return {"ok": True, "armed": armed, "step": payload.step, "times": payload.times}


@router.post("/faults/reset")
def reset_faults() -> dict:
    faults.reset()
    return {"ok": True, "armed": {}, "events": []}
