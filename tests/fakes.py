"""测试专用 fake A：两条同 scene 任务，用于验证 MCP 工具层字段白名单。

不放进生产 ``app/orchestrator/fake_a.py``：它不是 CLI 的 ``--fake-a`` 场景，只是
MCP 单测的确定性替身。todos 按 **A 的真实形状** ``owner/deadline`` 返回，
``get_material`` 故意塞入 transcript，用来证明工具层白名单会把它丢掉。
"""

from __future__ import annotations

import copy
from typing import Any

TRANSCRIPT = "CROSS_TRANSCRIPT_MARKER_77aa: 09:00 周会，李四说周一补发上周纪要，王五说预算已确认。"

_TASKS: dict[str, dict[str, Any]] = {
    "1": {
        "task": {
            "task_id": "1",
            "user_id": "2",
            "status": "DONE",
            "scene": "meeting",
            "scene_confidence": 0.91,
            "display_name": "第一次周会",
            "transcript": TRANSCRIPT,
        },
        "result": {
            "task_id": "1",
            "scene": "meeting",
            "summary": "第一次周会：确认纪要补发与预算两件事。",
            "keypoints": [{"title": "纪要", "detail": "李四补发"}],
            "todos": [
                {"action": "补发上周纪要", "owner": "李四", "deadline": "周一", "done": False},
                {"action": "确认预算", "owner": None, "deadline": None, "done": False},
                {"action": "已完成的历史事项", "owner": "王五", "deadline": None, "done": True},
            ],
            "snippets": ["片段一", "片段二"],
            "transcript": TRANSCRIPT,
            "raw_text": TRANSCRIPT,
        },
    },
    "2": {
        "task": {
            "task_id": "2",
            "user_id": "2",
            "status": "DONE",
            "scene": "meeting",
            "scene_confidence": 0.88,
            "display_name": "第二次周会",
            "transcript": TRANSCRIPT,
        },
        "result": {
            "task_id": "2",
            "scene": "meeting",
            "summary": "第二次周会：准备周报。",
            "keypoints": [{"title": "周报", "detail": "周五前"}],
            "todos": [
                {"action": "准备周报", "owner": "张三", "deadline": "周五", "done": False},
            ],
            "snippets": ["片段三"],
            "transcript": TRANSCRIPT,
            "raw_text": TRANSCRIPT,
        },
    },
}


class TwoTaskFakeA:
    """同 scene 两条任务；``get_material`` 返回带 transcript 的完整形状。"""

    def __init__(self) -> None:
        self.material_calls = 0

    def close(self) -> None:
        return None

    def get_material(self, task_id: str, user_id: str) -> dict[str, Any]:
        self.material_calls += 1
        task = _TASKS[str(task_id)]
        return copy.deepcopy(task)