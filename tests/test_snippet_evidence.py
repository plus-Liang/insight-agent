"""P6 第2步（B 侧）：保留 A 结构化片段证据（speaker/line），不再压成纯字符串。

覆盖：A 形状 ``{text,speaker,line}`` 原样保留、纯字符串向后兼容、缺 speaker/line
退化字符串、超长裁剪与非法 line 丢弃、transcript/raw_text 不进上下文、最多 3 条。
全部用内存数据，不联网、不调真 LLM。
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.a_client import AInternalClient
from app.orchestrator.context import build_multi_context
from app.orchestrator.prompts import GOALS, build_messages, template_for
from app.tools.material import GetMaterialTool
from app.tools.normalize import structured_result

TOKEN = "snippet-evidence-unit-test-token-0123456789"
FULL_TRANSCRIPT = "FULL_TRANSCRIPT_MARKER_4c1d: 09:00 周会开始，张三说预算初稿周五前要给。"


def _snippets(value: object) -> list:
    return structured_result({"summary": "s", "snippets": value})["snippets"]


def _material(result: dict) -> dict:
    return {"task": {"task_id": "9", "scene": "meeting"}, "result": result}


# ---------------------------------------------------------------- normalize


def test_a_shape_keeps_text_speaker_and_line() -> None:
    assert _snippets([{"text": "客户提到延迟", "speaker": "张三", "line": 12}]) == [
        {"text": "客户提到延迟", "speaker": "张三", "line": 12}
    ]


def test_plain_string_snippets_stay_strings() -> None:
    assert _snippets(["片段一", "  片段二  "]) == ["片段一", "片段二"]


def test_text_only_dict_degrades_to_plain_string() -> None:
    # 旧 A 的 dict 片段只有 text（可能还带 start/end）：仍输出字符串，向后兼容。
    assert _snippets([{"text": "只有文本", "start": 0, "end": 4}]) == ["只有文本"]


def test_invalid_speaker_and_line_degrade_to_plain_string() -> None:
    assert _snippets([{"text": "t", "speaker": "   ", "line": 0}]) == ["t"]
    assert _snippets([{"text": "t", "line": -3}]) == ["t"]


@pytest.mark.parametrize(
    "line", [0, -1, 1.5, True, False, None, "L12", "3.5", [3], {"n": 3}]
)
def test_illegal_line_is_dropped_but_speaker_survives(line: object) -> None:
    assert _snippets([{"text": "t", "speaker": "李四", "line": line}]) == [
        {"text": "t", "speaker": "李四", "line": None}
    ]


@pytest.mark.parametrize(("raw_line", "expected"), [(7, 7), ("7", 7), (" 7 ", 7)])
def test_positive_integer_line_is_kept(raw_line: object, expected: int) -> None:
    assert _snippets([{"text": "t", "speaker": "王五", "line": raw_line}]) == [
        {"text": "t", "speaker": "王五", "line": expected}
    ]


def test_text_and_speaker_are_clipped() -> None:
    [snippet] = _snippets([{"text": "x" * 900, "speaker": "王" * 40, "line": 3}])
    assert len(snippet["text"]) == 500
    assert snippet["speaker"] == "王" * 32
    assert snippet["line"] == 3


def test_at_most_three_snippets_and_no_extra_keys() -> None:
    raw = [
        {"text": f"片段{index}", "speaker": "张三", "line": index, "transcript": FULL_TRANSCRIPT}
        for index in range(1, 5)
    ]
    snippets = _snippets(raw)
    assert [snippet["text"] for snippet in snippets] == ["片段1", "片段2", "片段3"]
    assert all(set(snippet) == {"text", "speaker", "line"} for snippet in snippets)
    dumped = json.dumps(snippets, ensure_ascii=False)
    assert "transcript" not in dumped
    assert "FULL_TRANSCRIPT_MARKER" not in dumped


def test_hits_fallback_keeps_evidence() -> None:
    result = structured_result({"hits": [{"text": "h", "speaker": "王五", "line": 5}]})
    assert result["snippets"] == [{"text": "h", "speaker": "王五", "line": 5}]


# ---------------------------------------------------------------- context


def test_context_passes_structured_snippets_through() -> None:
    material = _material(
        {
            "summary": "s",
            "snippets": [
                {"text": "客户提到延迟", "speaker": "张三", "line": 12},
                "纯字符串片段",
                {"text": "只有文本"},
            ],
        }
    )
    context = build_multi_context([material], "客户反馈怎么说的？")
    assert context["materials"][0]["snippets"] == [
        {"index": 1, "text": "客户提到延迟", "speaker": "张三", "line": 12},
        {"index": 2, "text": "纯字符串片段"},
        {"index": 3, "text": "只有文本"},
    ]


def test_context_drops_unknown_snippet_keys_and_caps_three() -> None:
    raw = [
        {
            "text": f"t{index}",
            "speaker": "张三",
            "line": index,
            "start": 0,
            "end": 3,
            "transcript": FULL_TRANSCRIPT,
        }
        for index in range(1, 5)
    ]
    context = build_multi_context([_material({"snippets": raw})], "q")
    snippets = context["materials"][0]["snippets"]
    # D-401：单材料上限 8 段（此处只有 4 段，全部保留）
    assert len(snippets) == 4
    assert all(set(snippet) == {"index", "text", "speaker", "line"} for snippet in snippets)
    dumped = json.dumps(context, ensure_ascii=False)
    assert FULL_TRANSCRIPT not in dumped
    assert "transcript" not in dumped
    assert "raw_text" not in dumped


def test_context_clips_text_and_speaker_again() -> None:
    material = _material(
        {"snippets": [{"text": "y" * 900, "speaker": "李" * 40, "line": 2}]}
    )
    context = build_multi_context([material], "q")
    [snippet] = context["materials"][0]["snippets"]
    assert len(snippet["text"]) == 500
    assert snippet["speaker"] == "李" * 32
    assert snippet["line"] == 2


def test_tool_normalized_material_keeps_evidence_and_never_leaks_transcript() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/result"):
            return httpx.Response(
                200,
                json={
                    "task_id": 9,
                    "scene": "meeting",
                    "summary": "预算与客户反馈",
                    "snippets": [
                        {
                            "text": "预算周五前给",
                            "speaker": "张三",
                            "line": 3,
                            "transcript": FULL_TRANSCRIPT,
                        }
                    ],
                    "transcript": FULL_TRANSCRIPT,
                    "raw_text": FULL_TRANSCRIPT,
                },
            )
        return httpx.Response(200, json={"task_id": 9, "status": "DONE", "scene": "meeting"})

    http = httpx.Client(
        base_url="http://a.internal", transport=httpx.MockTransport(handler)
    )
    client = AInternalClient(token=TOKEN, http_client=http)
    try:
        material = GetMaterialTool(client).run("9", "2")
    finally:
        client.close()

    expected = [{"text": "预算周五前给", "speaker": "张三", "line": 3}]
    assert material["result"]["snippets"] == expected
    context = build_multi_context([material], "预算怎么定的？")
    assert context["materials"][0]["snippets"] == [{"index": 1, **expected[0]}]
    assert FULL_TRANSCRIPT not in json.dumps(context, ensure_ascii=False)
    payload = json.loads(build_messages("ask", context)[1]["content"])
    assert payload["materials"][0]["snippets"] == [{"index": 1, **expected[0]}]


# ---------------------------------------------------------------- prompts


def test_prompt_marks_speaker_line_as_evidence_without_changing_contract() -> None:
    assert GOALS == ("ask",)
    template = template_for("ask")
    assert "evidence positions" in template
    assert "snippets[].speaker" in template
    assert "snippets[].line" in template
    assert "Never turn a line number" in template
    assert "Never invent a task id" in template
    # 输出契约：summary/notes/sources，没有行动项，也没有把片段结构暴露成输出字段
    assert '"summary": "the direct answer' in template
    assert '"sources": [' in template
    assert '"notes": [' in template
    assert "action_items" not in template
    assert '"snippets": [' not in template
    assert '"speaker":' not in template
