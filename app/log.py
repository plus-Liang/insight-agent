"""一行一条 JSON 的结构化日志。

硬约束（P5-C3）：字段至少 ``ts/level/msg``；**不打印 token / 材料正文**。
token 脱敏在 formatter 层做兜底：即使某处误把 token 塞进消息或 extra，也会被替换成 ``***``。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, TextIO

LOGGER_ROOT = "agent"

# 字段名命中这些关键字时，值一律替换成 ***（不依赖值内容）
_SECRET_FIELD_HINTS = ("token", "secret", "password", "authorization", "api_key", "apikey")

# LogRecord 自带属性：不重复进 payload（ts/level/msg 单独构造）
_STD_ATTRS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys()
) | {"message", "asctime"}


def _secret_token() -> str:
    """当前环境的服务间 token（仅用于脱敏，绝不输出）。"""
    return os.environ.get("AGENT_INTERNAL_TOKEN", "").strip()


def _scrub_text(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "***")
    return text


def _scrub_value(key: str, value: Any, token: str) -> Any:
    if isinstance(value, str):
        if any(hint in key.lower() for hint in _SECRET_FIELD_HINTS):
            return "***"
        return _scrub_text(value, token)
    if isinstance(value, dict):
        return {k: _scrub_value(str(k), v, token) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_value(key, item, token) for item in value]
    return value


class JsonFormatter(logging.Formatter):
    """把 LogRecord 序列化成单行 JSON。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
            + "Z",
            "level": record.levelname,
            "msg": record.getMessage(),
            "logger": record.name,
        }
        for key, value in record.__dict__.items():
            if key in _STD_ATTRS or key.startswith("_"):
                continue
            payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)

        token = _secret_token()
        payload = {key: _scrub_value(key, value, token) for key, value in payload.items()}
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> logging.Logger:
    """配置 ``agent`` 与 uvicorn 的 logger：stdout、单行 JSON、不向 root 传播。"""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    for name in (LOGGER_ROOT, "uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.setLevel(level.upper())
        for old_handler in list(logger.handlers):
            logger.removeHandler(old_handler)
            old_handler.close()
        logger.addHandler(handler)
        logger.propagate = False
    return logging.getLogger(LOGGER_ROOT)


def get_logger(name: str = "") -> logging.Logger:
    """取 ``agent.<name>`` 子 logger。"""
    return logging.getLogger(f"{LOGGER_ROOT}.{name}" if name else LOGGER_ROOT)