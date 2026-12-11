# AGENT.md —— insight-agent（B 服务）边界与开发约定

> 本文件是 B 仓的常驻约束，优先级高于一般开发习惯。任务背景见工作区 `docs/项目/录音纪要平台/任务卡-P5.md` §0。

## 1. 四条不可越过的边界

1. **B 不持有用户正文**：不存 transcript / summary / 材料全文；SQLite 只放运行元数据（task_id、步数、状态、token 数、耗时）。日志里同样不出现正文。
2. **B 不持有模型 Key**：不读 `OPENAI_API_KEY` 之类，不直连模型厂商；所有 LLM 调用走 A 的 `/api/v1/internal/agent/chat`（A 选 key、记账、降级）。
3. **B 不直连 A 的数据库**：不配 JDBC/psql，不读 A 的表；只走 A 的 internal API（`X-Agent-Token` + 内网来源校验）。
4. **B 不默认启动、不对公网暴露**：compose 服务必须有 `profiles: ["agent"]`；端口只绑 `127.0.0.1:8090`；token 不进镜像、不进日志、不进异常消息。
5. **MCP 只读**：只暴露 `get_material` / `list_siblings` / `get_actions` 三个只读工具，**不得暴露写工具**、不监听端口、不写 SQLite；写回 A 的 todos 只在 C6，且必须人工确认。`app/deliver.py` 只投候选（`/internal/agent/candidates`），**不得调用** `/internal/agent/todos`、不得自动写待办。

## 2. 配置规则

- 只读 env：`A_BASE_URL`、`AGENT_INTERNAL_TOKEN`、`AGENT_DB_PATH`（默认 `./data/agent.db`）、
  `AGENT_RETRIEVAL_ENABLED`（P6-C2 检索开关，默认 `true`；`false` 时回退 `list_siblings`）。
- 缺 token 允许启动 `/health`；任何调用 A 的入口必须先经过 `create_internal_client()` / `require_internal_token()`，抛 `ConfigError`，消息只写变量名与修法。
- 不新增「悄悄读 `.env`」的路径；本地用 `.env` 仅由 compose/开发脚本注入环境。

## 3. 日志规则

- 一行一条 JSON，至少 `ts/level/msg`；用 `app.log.get_logger()`，不要直接 `print`。
- 禁止打印 token、Key、用户正文、完整请求头；`app/log.py` 的 formatter 会兜底把 token 值替换为 `***`。
- 启动日志只写 `token_configured: true/false`，不写 token 值。

## 4. 技术约束

- Python 3.12 + FastAPI + uvicorn；依赖版本钉在 `requirements.txt`。
- **禁止**引 LangChain / LangGraph（本轮自研编排，见 P5 卡）。
- P6-C2 允许纯 Python BM25 内存索引（只索引 summary/keypoints/snippets/todos，**不索引 transcript**）；
  不引入向量库/云检索。跨材料检索取同场景 top 5，失败/无结果时回退 `list_siblings`（只带未完成 todos + `source_task_id`）。
- 工具实现在 `app/tools/`（get_material/list_siblings/search_related/extract_actions/report_usage），
  编排与 MCP **必须复用同一层**，不得再内联 A 调用；`extract_actions` 的产物必须过 `app/schema.py`（零编造丢弃）。
- 工具失败语义：任一工具超时/异常 → 该步 `failed` + 会话 `failed`，`error_code` 只取 `TOOL_FAILED` / `TIMEOUT`；
  **不得静默**。`search_related` 检索失败可回退 `list_siblings`，但回退本身失败仍按上述语义终结会话。
- 运行时预算（P5-C7 放宽后固定）：A internal HTTP 默认 **60s**（连接 5s）；`extract_actions` chat `max_tokens` 默认/上限 **8192**；单步 **60s**、整会话 **120s**。任何一处放大不得突破整会话 120s（C7 harness 的 `--b-timeout` 默认 180s 是整会话子进程上限，不是单步预算）。
- 单文件 ≤300 行；写码方自测通过后由独立验收方验收（K-63：写码方不验收自己的码）。

## 5. 提交前检查

```powershell
python -m pytest -q
python -m py_compile app/*.py app/tools/*.py
python -m app.mcp --list                  # 必须只有 3 个只读工具、无写工具
python -m agent.mcp --list                # 薄转发命令同样可用
docker compose config --services          # 不应含 agent
rg -n "transcript|OPENAI_API_KEY|password" app/   # 只允许出现字段名/注释，不允许真实值
```
