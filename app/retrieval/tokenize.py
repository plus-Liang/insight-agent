"""检索用 tokenize：中文按 char bigram，ASCII 按小写单词。

设计约束（P6-C1）：
- 纯标准库，不引第三方分词器，也不依赖 SQLite FTS5；
- 单字中文保留为 unigram（否则单字查询永远无法命中）；
- 空白、标点、符号只作分隔符，不生成 token。
"""

from __future__ import annotations

import re

# 连续 ASCII 字母/数字算一个词；连续 CJK（含扩展 A/兼容区）算一个中文片段。
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def tokenize(text: str | None) -> list[str]:
    """把文本切成检索 token；``None``/非字符串返回空列表。"""
    if not isinstance(text, str) or not text:
        return []
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        chunk = match.group(0)
        if chunk[0].isascii():
            tokens.append(chunk.lower())
            continue
        if len(chunk) == 1:
            tokens.append(chunk)
            continue
        tokens.extend(chunk[index : index + 2] for index in range(len(chunk) - 1))
    return tokens