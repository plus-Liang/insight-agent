"""B 服务配置：只读环境变量，不读 A 的数据库，不持有模型 Key。

约定（任务卡 P5-C3 / §0 边界）：
- 只认 ``Settings`` 里声明的环境变量（``A_BASE_URL`` / ``AGENT_INTERNAL_TOKEN`` /
  ``AGENT_DB_PATH`` / ``AGENT_RETRIEVAL_ENABLED`` / ``LOCAL_EMBED_MODEL_PATH``）；
- 缺 token **不阻止** ``/health`` 启动，但构造调用 A 的客户端时必须报明确配置错误；
- ``ConfigError`` 的消息只写变量名与修法，绝不带 token 值。
"""

from __future__ import annotations

from functools import lru_cache

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.a_client import DEFAULT_TIMEOUT_S

DEFAULT_A_BASE_URL = "http://app:8080"
DEFAULT_DB_PATH = "./data/agent.db"
#: P3b3 本地 embedding 模型目录（compose 把宿主只读挂到 /models；模型文件不进仓库/镜像）。
DEFAULT_LOCAL_EMBED_MODEL_PATH = "/models/bge-small-zh-v1.5"


class ConfigError(RuntimeError):
    """配置缺失或非法；消息里只有变量名与修法，不含敏感值。"""


class Settings(BaseSettings):
    """进程配置，全量来自环境变量（大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=None,  # 不读 .env 文件：容器里由 compose/部署侧注入环境变量
        case_sensitive=False,
        extra="ignore",
    )

    # A 服务的内网地址（compose 网络内用服务名，不写公网域名）
    a_base_url: str = DEFAULT_A_BASE_URL
    # 服务间 token；SecretStr 保证 repr/日志默认不暴露明文
    agent_internal_token: SecretStr = SecretStr("")
    # 只存运行元数据的 SQLite 路径（相对 WORKDIR /app 即 /app/data/agent.db）
    agent_db_path: str = DEFAULT_DB_PATH
    # P6-C2：跨材料 BM25 检索开关（默认开；关掉后回退到 list_siblings）
    agent_retrieval_enabled: bool = True
    # P3b3：本地 embedding 模型目录；目录缺失/加载失败时知识库自动回退纯 BM25（不阻塞启动）
    local_embed_model_path: str = DEFAULT_LOCAL_EMBED_MODEL_PATH


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程级单例；测试里改环境变量后调用 reset_settings_cache()。"""
    return Settings()


def reset_settings_cache() -> None:
    """清空配置缓存（测试/热重载用）。"""
    get_settings.cache_clear()


def require_internal_token(settings: Settings | None = None) -> str:
    """取服务间 token；缺失时抛 ConfigError（消息不含任何值）。"""
    current = settings or get_settings()
    token = current.agent_internal_token.get_secret_value().strip()
    if not token:
        raise ConfigError(
            "AGENT_INTERNAL_TOKEN is not configured: B calls A's internal API and must send "
            "the service token. Set AGENT_INTERNAL_TOKEN in .env (same value as A's) and "
            "restart the container."
        )
    return token


def require_a_base_url(settings: Settings | None = None) -> str:
    """取并校验 A 的内网地址；非法时抛 ConfigError。"""
    current = settings or get_settings()
    url = current.a_base_url.strip().rstrip("/")
    if not url:
        raise ConfigError(
            "A_BASE_URL is not configured: set it to A's internal address, "
            "for example http://app:8080."
        )
    if not url.startswith(("http://", "https://")):
        raise ConfigError(
            "A_BASE_URL is invalid: it must start with http:// or https:// and point to an "
            "internal address (never expose it publicly)."
        )
    return url


def create_internal_client(
    settings: Settings | None = None, timeout: float = DEFAULT_TIMEOUT_S
) -> httpx.Client:
    """构造调用 A internal API 的 httpx 客户端。

    token 只放在 ``X-Agent-Token`` 请求头里，不拼进 URL，也不进日志。
    缺 token / base_url 非法时在此处立刻报 ConfigError（启动 health 不受影响）。
    """
    current = settings or get_settings()
    return httpx.Client(
        base_url=require_a_base_url(current),
        headers={
            "X-Agent-Token": require_internal_token(current),
            "Accept": "application/json",
        },
        timeout=timeout,
    )