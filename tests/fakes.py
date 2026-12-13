"""测试专用 fake A：两条同 scene 任务，用于验证跨材料带入。

不放进生产 ``app/orchestrator/fake_a.py``：它不是 CLI 的 ``--fake-a`` 场景，只是
C5 单测/集成测试的确定性替身。todos 按 **A 的真实形状** ``owner/deadline`` 返回
（P5-C7 真实 smoke 暴露），用来钉住 B 的 ``who/when`` 兼容映射。
``get_material`` 故意塞入 transcript，用来证明工具层白名单会把它丢掉。
"""

from __future__ import annotations

import copy
import json
from typing import Any

from app.a_client import ChatResult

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
            "summary": "第二次周会：准备周报，并接续上次未完成的补发上周纪要。",
            "keypoints": [{"title": "周报", "detail": "周五前"}],
            "todos": [
                {"action": "准备周报", "owner": "张三", "deadline": "周五", "done": False},
                {"action": "已完成的第二次事项", "owner": None, "deadline": None, "done": True},
            ],
            "snippets": ["片段三"],
            "transcript": TRANSCRIPT,
            "raw_text": TRANSCRIPT,
        },
    },
}


def first_task_material() -> dict[str, Any]:
    """把 ``_TASKS["1"]`` 压成 A materials 接口的扁平形状（todos 仍是 owner/deadline）。"""
    result = _TASKS["1"]["result"]
    return {
        "task_id": 1,
        "scene": "meeting",
        "summary": result["summary"],
        "keypoints": copy.deepcopy(result["keypoints"]),
        "snippets": [{"text": text} for text in result["snippets"]],
        "todos": copy.deepcopy(result["todos"]),
    }


def second_task_material() -> dict[str, Any]:
    """当前 task=2 自身的材料；用于检索时验证「排除当前 task」。"""
    result = _TASKS["2"]["result"]
    return {
        "task_id": 2,
        "scene": "meeting",
        "summary": result["summary"],
        "keypoints": copy.deepcopy(result["keypoints"]),
        "snippets": [{"text": text} for text in result["snippets"]],
        "todos": copy.deepcopy(result["todos"]),
    }


class FakeMaterialsClient:
    """``MaterialsClient`` 的 duck type：返回固定材料或抛错，并记录每次调用。"""

    def __init__(self, items: list[dict[str, Any]] | None = None, *, error: Exception | None = None):
        self.items = list(items or [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def get_materials(self, scene: str, *, user_id: str | int, limit: int = 10) -> list[dict[str, Any]]:
        self.calls.append({"scene": scene, "user_id": str(user_id), "limit": limit})
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.items[:limit])


class TwoTaskFakeA:
    """同 scene 两条任务；第二次 chat 会把第一次的未完成 todo 带入产物。"""

    def __init__(self) -> None:
        self.chat_calls = 0
        self.material_calls = 0
        self.sibling_calls = 0
        self.chat_requests: list[dict[str, Any]] = []

    def close(self) -> None:
        return None

    def get_material(self, task_id: str, user_id: str) -> dict[str, Any]:
        self.material_calls += 1
        task = _TASKS[str(task_id)]
        return copy.deepcopy(task)

    def list_siblings(self, task_id: str, user_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        self.sibling_calls += 1
        if str(task_id) != "2":
            return []
        sibling = copy.deepcopy(_TASKS["1"])
        return [
            {
                "task_id": "1",
                "scene": sibling["task"]["scene"],
                "summary": sibling["result"]["summary"],
                "todos": sibling["result"]["todos"],
                "transcript": sibling["result"]["transcript"],
            }
        ][:limit]

    def chat(
        self,
        *,
        user_id: str,
        task_id: str,
        messages: list[dict[str, str]],
        max_tokens: int = 8192,
        temperature: float = 0.2,
    ) -> ChatResult:
        self.chat_calls += 1
        self.chat_requests.append({"user_id": user_id, "task_id": task_id, "messages": messages})
        context = json.loads(messages[-1]["content"])
        items: list[dict[str, Any]] = []
        for index, todo in enumerate(context["material"]["todos"], start=1):
            if todo.get("done") is True:
                continue
            items.append(
                {
                    "id": f"own-{index}",
                    "who": todo.get("who"),
                    "what": todo.get("action"),
                    "when": todo.get("when"),
                    "source_turn": 1,
                    "source_task_id": None,
                    "confidence": 0.9,
                }
            )
        for related in context["related"]:
            for index, todo in enumerate(related["todos"], start=1):
                items.append(
                    {
                        "id": f"rel-{related['task_id']}-{index}",
                        "who": todo.get("who"),
                        "what": todo.get("action"),
                        "when": todo.get("when"),
                        "source_turn": None,
                        "source_task_id": related["task_id"],
                        "confidence": 0.85,
                    }
                )
        artifact = {
            "summary": context["material"]["summary"],
            "action_items": items,
            "notes": ["fake two-task A"],
        }
        return ChatResult(
            content=json.dumps(artifact, ensure_ascii=False),
            model="fake-flash",
            usage={"total_tokens": 80},
        )