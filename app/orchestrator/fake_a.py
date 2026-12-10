"""确定性 fake A 客户端：**仅用于本地/CI 自测**（``--fake-a``），生产路径默认走
``AInternalClient``。它让 CLI 与编排在 A 主栈未部署 C1/C2 时也能跑通全链路，
并在 result 里故意塞入一段“全文”来证明 B 从不把它送进上下文或落库。

不要在任何真实部署里传 ``--fake-a``。
"""

from __future__ import annotations

import json
from typing import Any

from app.a_client import AClientError, ChatResult

# 故意放入假材料里的全文标记；测试断言它绝不出现在 SQLite / chat 请求 / 日志里。
FULL_TRANSCRIPT = (
    "FULL_TRANSCRIPT_MARKER_9f3a2b: 09:00 周会开始，张三说预算初稿周五前要给，"
    "李四补充客户反馈需要整理成清单。09:10 讨论上线时间，决定下周再评估。"
    "09:20 王五提出风险：供应商合同还没签。09:30 会议结束。"
)

_FABRICATED_ACTION = "UNSOURCED_FABRICATED_ACTION: 联系投资人追加融资"


def _artifact(scenario: str) -> dict[str, Any]:
    action_items = [
        {
            "id": "a1",
            "who": "张三",
            "what": "周五前提交预算初稿",
            "when": "周五",
            "source_turn": 3,
            "source_task_id": None,
            "confidence": 0.92,
            "extra_field": "should be dropped",
        },
        {
            "id": "a2",
            "who": None,
            "what": "整理客户反馈清单",
            "when": None,
            "source_turn": None,
            "source_task_id": "7",
            "confidence": 0.71,
        },
    ]
    if scenario == "no_source":
        action_items.append(
            {
                "id": "bad",
                "who": None,
                "what": _FABRICATED_ACTION,
                "when": None,
                "source_turn": None,
                "source_task_id": None,
                "confidence": 0.5,
            }
        )
    return {
        "summary": "本周周会梳理出预算与客户反馈两条行动项。",
        "action_items": action_items,
        "notes": ["仅依据结构化摘要与待办"],
        "model_comment": "root extra field should be dropped",
    }


class FakeAClient:
    """与 ``AInternalClient`` 同名方法的测试替身；不会发起任何网络请求。"""

    def __init__(self, scenario: str = "ok") -> None:
        self.scenario = scenario
        self.chat_calls = 0
        self.material_calls = 0
        self.sibling_calls = 0
        self.chat_requests: list[dict[str, Any]] = []

    def close(self) -> None:
        return None

    def get_material(self, task_id: str, user_id: str) -> dict[str, Any]:
        self.material_calls += 1
        if self.scenario == "material_failed":
            raise AClientError("fake A material endpoint failed")
        status = "RUNNING" if self.scenario == "task_not_done" else "DONE"
        return {
            "task": {
                "task_id": task_id,
                "id": task_id,
                "user_id": user_id,
                "status": status,
                "scene": "meeting",
                "scene_confidence": 0.93,
                "display_name": "周会",
            },
            "result": {
                "task_id": task_id,
                "scene": "meeting",
                "summary": "周会确认了预算与客户反馈两件事。",
                "keypoints": [
                    {"title": "预算", "detail": "周五前出初稿"},
                    {"title": "客户反馈", "detail": "整理清单"},
                ],
                "todos": [
                    {"action": "提交预算初稿", "who": "张三", "when": "周五", "done": False},
                    {"action": "整理客户反馈清单", "who": None, "when": None, "done": False},
                ],
                "snippets": ["片段一：预算", "片段二：客户", "片段三：风险", "片段四：不该进入上下文"],
                # 下面是故意注入的“全文”，用来验证 B 的白名单裁剪
                "transcript": FULL_TRANSCRIPT,
                "raw_text": FULL_TRANSCRIPT,
            },
        }

    def list_siblings(self, task_id: str, user_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        self.sibling_calls += 1
        if self.scenario == "siblings_failed":
            raise AClientError("fake A siblings endpoint failed")
        siblings = [
            {
                "task_id": "7",
                "scene": "meeting",
                "summary": "上次周会：预算模板待补，客户反馈未整理。",
                "todos": [
                    {"action": "补发上次纪要", "who": None, "when": None, "done": False},
                    {"action": "已完成的历史事项", "who": None, "when": None, "done": True},
                ],
            },
            {
                "task_id": "6",
                "scene": "meeting",
                "summary": "再上一次周会摘要。",
                "todos": [],
            },
        ]
        return siblings[:limit]

    def chat(
        self,
        *,
        user_id: str,
        task_id: str,
        messages: list[dict[str, str]],
        max_tokens: int = 4096,
        temperature: float = 0.2,
    ) -> ChatResult:
        self.chat_calls += 1
        self.chat_requests.append(
            {
                "user_id": user_id,
                "task_id": task_id,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        if self.scenario == "tool_failed":
            raise AClientError("fake A chat endpoint failed")
        if self.scenario == "schema_invalid":
            return ChatResult(content="this is not json", model="fake-flash", usage={"total_tokens": 12})
        content = json.dumps(_artifact(self.scenario), ensure_ascii=False)
        return ChatResult(
            content=content,
            model="fake-flash",
            usage={"prompt_tokens": 200, "completion_tokens": 121, "total_tokens": 321},
        )