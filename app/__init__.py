"""insight-agent —— B 服务：材料 → 行动编排（P5）。

边界（见仓库根 AGENT.md）：
- 不持有用户材料正文，只存运行元数据；
- 不直连 A 的数据库，只走 A 的 internal API；
- 不持有模型 Key，LLM 调用走 A 的内部代理。
"""

__version__ = "0.1.0"