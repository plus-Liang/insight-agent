"""``python -m agent.mcp`` 的薄转发（与 ``agent.cli`` 同模式）。

真实实现只在 ``app.mcp_server.main``；本文件不复制协议/工具/配置逻辑。
"""

from __future__ import annotations

from app.mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())