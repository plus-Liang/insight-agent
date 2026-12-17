"""P1：全库材料清单的分页 + 短期缓存（键含客户端身份 + user_id）。"""

from __future__ import annotations

import pytest

from app.orchestrator import steps as steps_module
from app.orchestrator.steps import StepExecutionMixin


class _PagedClient:
    """按 offset 分页返回 items，记录每次 get_recent 调用。"""

    def __init__(self, total: int) -> None:
        self.items = [{"task_id": str(i), "title": f"材料{i}"} for i in range(total)]
        self.calls: list[dict] = []

    def get_recent(self, *, user_id: str, limit: int = 50, offset: int = 0) -> list[dict]:
        self.calls.append({"user_id": str(user_id), "limit": limit, "offset": offset})
        return self.items[offset:offset + limit]


class _Stub(StepExecutionMixin):
    def __init__(self) -> None:
        self.log = None


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE", {})
    monkeypatch.setattr(steps_module, "_MATERIALS_CACHE_TTL_S", 60.0)
    yield


def test_pages_until_short_page_and_respects_500_cap() -> None:
    stub = _Stub()
    client = _PagedClient(total=120)

    items = stub._fetch_all_materials(client, "7")

    assert [str(item["task_id"]) for item in items] == [str(i) for i in range(120)]
    assert [call["offset"] for call in client.calls] == [0, 50, 100]  # 第 3 页只有 20 条 → 停


def test_cap_stops_at_ten_pages() -> None:
    stub = _Stub()
    client = _PagedClient(total=2000)

    items = stub._fetch_all_materials(client, "7")

    assert len(items) == 500
    assert len(client.calls) == 10


def test_second_call_within_ttl_reuses_cache() -> None:
    stub = _Stub()
    client = _PagedClient(total=60)

    stub._fetch_all_materials(client, "7")
    calls_after_first = len(client.calls)
    stub._fetch_all_materials(client, "7")

    assert len(client.calls) == calls_after_first  # 没有新增分页请求


def test_cache_is_per_user() -> None:
    stub = _Stub()
    client = _PagedClient(total=10)

    stub._fetch_all_materials(client, "7")
    stub._fetch_all_materials(client, "8")

    assert [call["user_id"] for call in client.calls] == ["7", "8"]


def test_cache_is_per_client_instance() -> None:
    stub = _Stub()
    first, second = _PagedClient(total=5), _PagedClient(total=6)

    assert len(stub._fetch_all_materials(first, "7")) == 5
    assert len(stub._fetch_all_materials(second, "7")) == 6


def test_ttl_zero_disables_cache() -> None:
    steps_module._MATERIALS_CACHE_TTL_S = 0.0
    stub = _Stub()
    client = _PagedClient(total=5)

    stub._fetch_all_materials(client, "7")
    stub._fetch_all_materials(client, "7")

    assert len(client.calls) == 2


def test_returned_list_is_a_copy(monkeypatch) -> None:
    stub = _Stub()
    client = _PagedClient(total=3)

    first = stub._fetch_all_materials(client, "7")
    first.append({"task_id": "999"})
    second = stub._fetch_all_materials(client, "7")

    assert [str(item["task_id"]) for item in second] == ["0", "1", "2"]