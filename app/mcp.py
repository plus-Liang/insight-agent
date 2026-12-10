"""``python -m app.mcp`` 的入口薄壳；真实实现只在 ``app.mcp_server``。"""

from __future__ import annotations

from app.mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())