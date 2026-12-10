"""pytest 公共准备：把仓库根加入 sys.path，并在每个测试前后清空配置缓存。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import reset_settings_cache  # noqa: E402

_LOGGER_NAMES = ("agent", "agent.schema", "agent.orchestrator", "agent.cli", "uvicorn", "uvicorn.error")


def _reset_agent_logging() -> None:
    """隔离 configure_logging 的全局副作用，保证 caplog 能收到 agent.* 日志。"""
    for name in _LOGGER_NAMES:
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.propagate = True
        logger.setLevel(logging.NOTSET)


@pytest.fixture(autouse=True)
def _fresh_settings() -> None:
    reset_settings_cache()
    _reset_agent_logging()
    yield
    _reset_agent_logging()
    reset_settings_cache()