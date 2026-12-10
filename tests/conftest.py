"""pytest 公共准备：把仓库根加入 sys.path，并在每个测试前后清空配置缓存。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import reset_settings_cache  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_settings() -> None:
    reset_settings_cache()
    yield
    reset_settings_cache()