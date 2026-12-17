"""D-373：读了原文片段之后，用**说话人**给缺负责人的行动项补 ``who``。

背景：切片模式下模型经常把 ``who`` 留空（保守），但原文里这句话的说话人就是负责人。
本模块做**确定性**回填：只在"行动项与某一行原文高度重合，且该行说话人唯一"时补；
多个说话人都像、或重合度不够 → 保持 null（宁缺勿猜，与 P1b 口径一致）。

不读库、不联网；输入是已白名单化后的 action_items 与 steps 读回来的 slices。
"""

from __future__ import annotations

import re
from typing import Any

MIN_OVERLAP = 0.5

_HAN_RUN = re.compile(r"[\u4e00-\u9fa5]+")


def _bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for run in _HAN_RUN.findall(text or ""):
        for index in range(len(run) - 1):
            grams.add(run[index : index + 2])
    return grams


def _overlap(left: str, right: str) -> float:
    a, b = _bigrams(left), _bigrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def fill_who_from_slices(
    items: list[dict[str, Any]] | None, slices: list[dict[str, Any]] | None
) -> int:
    """给缺 who 的行动项按"最相近的原文行说话人"回填；返回补上的条数。

    规则：
    - 只处理 ``who`` 为空/空白的条目；
    - 与每一行原文算 2-gram 重合度，取最大者；最大 < ``MIN_OVERLAP`` 不补；
    - 最高分若被两行不同说话人并列（差 < 0.05）→ 不补（不猜）；
    - 补上时把 ``owner_status`` 记为 ``explicit``（原文说话人明确）。
    """
    if not items or not slices:
        return 0
    filled = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("who") or "").strip():
            continue
        what = str(item.get("what") or "")
        if not what.strip():
            continue
        scored: list[tuple[float, str]] = []
        for line in slices:
            if not isinstance(line, dict):
                continue
            speaker = line.get("speaker")
            text = line.get("text")
            if not isinstance(speaker, str) or not speaker.strip():
                continue
            if not isinstance(text, str) or not text.strip():
                continue
            scored.append((_overlap(what, text), speaker.strip()))
        if not scored:
            continue
        scored.sort(reverse=True)
        best, speaker = scored[0]
        if best < MIN_OVERLAP:
            continue
        rivals = {s for score, s in scored if score >= best - 0.05}
        if len(rivals) > 1:
            continue
        item["who"] = speaker
        item["owner_status"] = "explicit"
        filled += 1
    return filled
