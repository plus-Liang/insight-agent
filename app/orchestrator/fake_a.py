"""确定性 fake A 客户端：**仅用于本地/CI 自测**（``--fake-a``），生产路径默认走
``AInternalClient``。它让 CLI 与编排在 A 主栈未部署时也能跑通「问材料（ask）」全链路，
并在 result 里故意塞入一段“全文”来证明 B 从不把它送进上下文或落库。

不要在任何真实部署里传 ``--fake-a``。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.a_client import AClientError, ATimeoutError, ChatResult

# 故意放入假材料里的全文标记；测试断言它绝不出现在 SQLite / chat 请求 / 日志里。
FULL_TRANSCRIPT = (
    "FULL_TRANSCRIPT_MARKER_9f3a2b: 09:00 周会开始，张三说预算初稿周五前要给，"
    "李四补充客户反馈需要整理成清单。09:10 讨论上线时间，决定下周再评估。"
    "09:20 王五提出风险：供应商合同还没签。09:30 会议结束。"
)

_TODOS = [
    {"action": "提交预算初稿", "who": "张三", "when": "周五", "done": False},
    {"action": "整理客户反馈清单", "who": None, "when": None, "done": False},
]


def _answer_for(materials: list[dict[str, Any]]) -> dict[str, Any]:
    sources: list[dict[str, Any]] = []
    for material in materials:
        snippets = material.get("snippets") or []
        if snippets:
            sources.append(
                {
                    "task_id": material["task_id"],
                    "turn": snippets[0]["index"],
                    "quote": str(snippets[0].get("text") or "")[:20],
                }
            )
        else:
            sources.append({"task_id": material["task_id"], "turn": None, "quote": None})
    return {
        "summary": "两条材料的共同点是都在推进同一件事，差异在负责人与截止时间。",
        "notes": ["fake A ask scenario"],
        "sources": sources,
    }


class FakeAClient:
    """与 ``AInternalClient`` 同名方法的测试替身；不会发起任何网络请求。"""

    def __init__(self, scenario: str = "ok") -> None:
        self.scenario = scenario
        self.chat_calls = 0
        self.material_calls = 0
        self.recent_calls = 0
        self.chat_requests: list[dict[str, Any]] = []

    def close(self) -> None:
        return None

    def get_material(self, task_id: str, user_id: str) -> dict[str, Any]:
        self.material_calls += 1
        if self.scenario == "material_failed":
            raise AClientError("fake A material endpoint failed")
        if self.scenario == "material_timeout":
            raise ATimeoutError("fake A material endpoint timed out")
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
                "todos": list(_TODOS),
                "snippets": ["片段一：预算", "片段二：客户", "片段三：风险", "片段四：不该进入上下文"],
                # 下面是故意注入的“全文”，用来验证 B 的白名单裁剪
                "transcript": FULL_TRANSCRIPT,
                "raw_text": FULL_TRANSCRIPT,
            },
        }

    def get_recent(
        self, *, user_id: str, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        """D-381 自动检索用的材料清单（扁平结构，与 A materials 接口一致）。"""
        self.recent_calls += 1
        if offset:
            return []
        return [
            {
                "task_id": "9",
                "title": "周会",
                "scene": "meeting",
                "summary": "周会确认了预算与客户反馈两件事。",
                "keypoints": [{"title": "预算", "detail": "周五前出初稿"}],
                "todos": list(_TODOS),
                "snippets": [{"text": "片段一：预算"}],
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
        if self.scenario == "chat_timeout":
            raise ATimeoutError("fake A chat endpoint timed out")
        if self.scenario == "schema_invalid":
            return ChatResult(content="this is not json", model="fake-flash", usage={"total_tokens": 12})

        prompt = messages[-1]["content"] if messages else ""
        if "intent" in prompt and "task|chat|unclear" in prompt:
            return ChatResult(content='{"intent":"task"}', model="fake-flash", usage={"total_tokens": 8})
        if '"ids"' in prompt:
            match = re.search(r"\[(\d+)\]", prompt)
            ids = [match.group(1)] if match else []
            return ChatResult(
                content=json.dumps({"ids": ids}, ensure_ascii=False),
                model="fake-flash",
                usage={"total_tokens": 8},
            )

        try:
            context = json.loads(prompt)
        except (TypeError, ValueError):
            context = {}
        materials = context.get("materials") if isinstance(context, dict) else None
        content = json.dumps(
            _answer_for(materials if isinstance(materials, list) else []), ensure_ascii=False
        )
        return ChatResult(
            content=content,
            model="fake-flash",
            usage={"prompt_tokens": 200, "completion_tokens": 121, "total_tokens": 321},
        )