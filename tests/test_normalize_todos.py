"""P6-C3 冒烟修复：todos 的说话人前缀 → who（不动 A）。

A 的 todos 有时是 ``action="王五：直播预告文案周五之前肯定给..."`` 且 ``owner=null``。
B 在归一化时**保守**补 who 并只剥离前缀；已有 who/owner 不覆盖，非人名前缀不误伤。
全部用内存数据，不联网、不调真 LLM。
"""

from __future__ import annotations

import httpx
import pytest

from app.a_client import AInternalClient
from app.tools.material import GetMaterialTool
from app.tools.normalize import pending_todos, structured_result

TOKEN = "normalize-unit-test-token-0123456789"
TASK_947_ACTION = "王五：直播预告文案周五之前肯定给客户，文案要先过法务"
TASK_947_BODY = "直播预告文案周五之前肯定给客户，文案要先过法务"


def _todo_result(todos: list[dict]) -> list[dict]:
    return structured_result({"summary": "s", "todos": todos})["todos"]


def test_task_947_shape_extracts_who_and_strips_prefix() -> None:
    result = _todo_result(
        [{"action": TASK_947_ACTION, "owner": None, "deadline": None, "done": False}]
    )
    assert result == [{"action": TASK_947_BODY, "who": "王五", "when": None, "done": False}]


def test_pending_todos_carries_cleaned_who_and_keeps_source_task_id() -> None:
    todos = [
        {"action": TASK_947_ACTION, "owner": None, "deadline": None, "done": False},
        {"action": "王五：已完成的历史事项", "owner": None, "done": True},
    ]
    assert pending_todos(todos, "947") == [
        {
            "action": TASK_947_BODY,
            "who": "王五",
            "when": None,
            "done": False,
            "source_task_id": "947",
        }
    ]


def test_prefix_wins_when_todo_has_no_owner_key_at_all() -> None:
    result = _todo_result([{"action": "王五：确认直播排期", "done": False}])
    assert result == [{"action": "确认直播排期", "who": "王五", "done": False}]


def test_existing_who_or_owner_is_never_overridden() -> None:
    result = _todo_result(
        [
            {"action": "王五：给直播预告文案", "owner": "李四", "deadline": "周五", "done": False},
            {"action": "王五：给直播预告文案", "who": "赵六", "when": "周一", "done": False},
        ]
    )
    assert result == [
        {"action": "王五：给直播预告文案", "who": "李四", "when": "周五", "done": False},
        {"action": "王五：给直播预告文案", "who": "赵六", "when": "周一", "done": False},
    ]


def test_blank_who_is_treated_as_missing() -> None:
    result = _todo_result([{"action": "王五：确认直播排期", "who": "   ", "done": False}])
    assert result == [{"action": "确认直播排期", "who": "王五", "done": False}]


def test_plain_action_is_untouched() -> None:
    result = _todo_result([{"action": "补发上周纪要", "owner": None, "deadline": None, "done": False}])
    assert result == [{"action": "补发上周纪要", "who": None, "when": None, "done": False}]


def test_half_width_colon_and_surrounding_spaces_are_supported() -> None:
    result = _todo_result([{"action": "  王五:  确认直播排期 ", "owner": None, "done": False}])
    assert result == [{"action": "确认直播排期", "who": "王五", "done": False}]


@pytest.mark.parametrize(
    "action",
    [
        "注意：周五之前给直播预告文案",  # 常用非人名前缀
        "备注：直播预告文案周五交",
        "下一步：确认直播排期",
        "TODO：直播预告文案",
        "Note: send the draft",
        "1：直播预告文案",  # 数字前缀
        "王：直播预告文案",  # 单字前缀
        "：直播预告文案",  # 空前缀
        "（王五）：直播预告文案",  # 标点前缀
        "王五：",  # 冒号后无正文
        "王五：   ",
        "直播预告文案：周五之前给",  # 冒号前超过 4 字，不是前缀
    ],
)
def test_non_name_or_empty_prefix_is_not_split(action: str) -> None:
    result = _todo_result([{"action": action, "owner": None, "done": False}])
    assert result[0]["action"] == action
    assert result[0]["who"] is None


def test_multi_sentence_action_stays_a_single_item() -> None:
    result = _todo_result([{"action": "王五：先定文案。周五之前给客户。", "owner": None, "done": False}])
    assert result == [{"action": "先定文案。周五之前给客户。", "who": "王五", "done": False}]


def test_get_material_tool_applies_prefix_cleanup_end_to_end() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "task_id": 947,
                    "scene": "meeting",
                    "summary": "直播排期",
                    "todos": [
                        {"action": TASK_947_ACTION, "owner": None, "deadline": None, "done": False}
                    ],
                },
            )
        return httpx.Response(
            200, json={"task_id": 947, "status": "DONE", "scene": "meeting"}
        )

    http = httpx.Client(base_url="http://a.internal", transport=httpx.MockTransport(handler))
    client = AInternalClient(token=TOKEN, http_client=http)
    try:
        material = GetMaterialTool(client).run("947", "2")
    finally:
        client.close()

    todo = material["result"]["todos"][0]
    assert (todo["who"], todo["action"]) == ("王五", TASK_947_BODY)