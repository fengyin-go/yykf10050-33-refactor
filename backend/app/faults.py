"""故障注入闸门：验收场景在“自动分类落库临界”制造一次失败、
以及在“保存成功后回复中断”时使用。

闸门是进程内、线程安全的；既可以由测试直接 ``arm``，
也可以通过 ``WORKBENCH_FAULT`` 环境变量在启动时武装，
还可以经 ``/api/testing/faults`` 路由在黑盒演练时控制。

故障只影响被显式埋点的临界步骤，并且按次数消耗，
不会污染正常业务路径。
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field


class InjectedFault(RuntimeError):
    """验收用注入故障：语义上等同于一次真实的落库/回复失败。"""


@dataclass
class FaultEvent:
    step: str
    message: str


class FaultGate:
    def __init__(self, env_spec: str | None = None) -> None:
        self._lock = threading.Lock()
        # step -> 剩余触发次数
        self._armed: dict[str, int] = {}
        self.events: list[FaultEvent] = []
        spec = env_spec if env_spec is not None else os.environ.get("WORKBENCH_FAULT", "")
        for item in spec.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                step, raw_times = item.rsplit(":", 1)
                try:
                    times = max(1, int(raw_times))
                except ValueError:
                    times = 1
            else:
                step, times = item, 1
            self._armed[step.strip()] = times

    def arm(self, step: str, times: int = 1) -> dict[str, int]:
        """武装某个临界步骤，默认触发一次。"""
        with self._lock:
            self._armed[step] = max(1, int(times))
            return dict(self._armed)

    def reset(self) -> None:
        with self._lock:
            self._armed.clear()
            self.events.clear()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "armed": dict(self._armed),
                "events": [{"step": e.step, "message": e.message} for e in self.events[-20:]],
            }

    def _matches(self, armed_step: str, call_steps: tuple[str, ...]) -> bool:
        for call in call_steps:
            if armed_step == call:
                return True
            # 允许用粗粒度名字武装（如 risk / flush），命中具体临界步骤。
            if armed_step and (armed_step in call or call in armed_step):
                return True
        return False

    def fail(self, *steps: str, message: str | None = None) -> None:
        """在指定临界步骤调用；若该步骤被武装且还有次数，则抛出注入故障。"""
        with self._lock:
            for armed_step, remaining in list(self._armed.items()):
                if remaining <= 0:
                    continue
                if self._matches(armed_step, steps):
                    self._armed[armed_step] = remaining - 1
                    text = message or f"注入故障：临界步骤「{armed_step}」落库失败"
                    self.events.append(FaultEvent(step=steps[0] if steps else armed_step, message=text))
                    raise InjectedFault(text)


faults = FaultGate()
