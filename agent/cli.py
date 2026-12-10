"""``python -m agent.cli`` 的薄转发（卡面命令兼容）。

真实实现只在 ``app.cli.main``；本文件不复制任何编排/参数/日志逻辑，避免双份维护。
"""

from __future__ import annotations

from app.cli import main

if __name__ == "__main__":
    raise SystemExit(main())