# insight-agent（B 服务）

录音纪要平台的「多材料问答 Agent」独立服务。当前唯一用途是**问材料（ask）**：
用户选 1..5 条材料（或不选、由系统自动检索）后自由提问，回答只依据结构化材料并逐条给出 `sources`。

> **边界**：B 不持有用户材料正文、不直连 A 的数据库、不持有模型 Key。完整约束见 [AGENT.md](AGENT.md)。

## 目录

```
app/
  __init__.py   版本号
  main.py       FastAPI 入口：/health、/version、sessions 路由、启动日志
  config.py     env-only 配置、ConfigError、调用 A 的 httpx 客户端
  log.py        一行一条 JSON 的结构化日志（token 脱敏兜底）
  a_client.py   A internal 最小客户端（tasks/result/siblings/chat）+ 业务错误保真
  schema.py     产物 schema：summary / notes / sources 白名单
  api/          P6-Agent 页 HTTP 层：sessions 三端点、服务间鉴权、{code,message} 错误体
  tools/        工具：material / answer / usage（MCP 复用同一层）
  retrieval/    P6-C1 BM25 内存索引 + A materials 客户端（不索引 transcript）
  knowledge/    P3b 知识库问答：BM25 + 本地向量混合候选 → LLM rerank → 只依据 top5 作答
  mcp_server.py 最小 stdio MCP：1 个只读工具，无写工具
  mcp.py        python -m app.mcp 入口薄壳
  cli.py        编排 CLI（app.cli；agent.cli 为薄别名）
  orchestrator/ 状态机、计划执行、上下文白名单、SQLite 3 表、幂等
                 + session_service.py（P6-Agent 页：受理/轮询/重试/后台执行/响应白名单）
agent/mcp.py    python -m agent.mcp 薄转发（与 agent.cli 同模式）
tests/          pytest（不依赖 Docker）
Dockerfile      python:3.12-slim，非 root，uvicorn :8090
docker-compose.yml  profiles: ["agent"]，默认不启动，端口只绑 127.0.0.1
requirements.txt    运行期依赖（版本钉住）
tests/requirements-test.txt  仅测试依赖
```

## 快速开始

前置：A 主栈已起（默认 compose 网络 `meeting-notes_default`），且 A 已部署 P5-C1/C2 的 internal 接口。

```powershell
Copy-Item .env.example .env
# 编辑 .env：填 AGENT_INTERNAL_TOKEN（与 A 的 .env 同值）

docker compose --profile agent up -d --build
curl.exe http://127.0.0.1:8090/health
# {"status":"ok","version":"0.1.0"}
curl.exe http://127.0.0.1:8090/version
# {"version":"0.1.0","commit":"dev"}

docker compose --profile agent down
```

`AGENT_INTERNAL_TOKEN` 缺失时服务**仍能启动**、`/health` 正常返回；只有真正调用 A 的 internal API 时，`create_internal_client()` 会抛 `ConfigError` 并在消息里指明缺哪个变量（不会打印任何 token 值）。

## 编排 CLI

```powershell
# 卡面命令：agent.cli 只是 app.cli 的薄转发（不复制编排逻辑）
python -m agent.cli run --goal ask --question "这两份材料的共同点是什么？" --materials 9,10
# 真实实现
python -m app.cli run --goal ask --question "上次复盘会的结论是什么？"
# 本地/CI 无 A 时：确定性 fake A（不依赖 A 的 C1/C2）
python -m app.cli run --goal ask --question "这两份材料的共同点是什么？" --materials 9 --fake-a
```

- `--goal` 仅 `ask`；`--question` 必填；`--materials` 可选（1..5 个 task id，不给则按问题自动检索）。
  成功打印 `succeeded` + 产物 JSON（`summary / notes / sources`），失败打印 `failed` + `error_code` 且 exit 1。
- SQLite 路径 `AGENT_DB_PATH`（默认 `./data/agent.db`），只有 3 张表：`session`（状态机/错误码/时间）、`step`（步号/工具/耗时/token）、`run_meta`（产物 JSON、调用计数等）；无 transcript/正文列。
- 幂等键 = 材料 id 列表 + 问题指纹（或自动检索键）+ `attempt`：第二次 run 返回同一 `session_id`，
  不新增 step、不新增 A chat 调用。
- 计划只有两条：选材料（`load_materials → answer_question → report_usage`）与不选材料
  （`retrieve_materials → load_materials → answer_question → report_usage`）；任一步失败仍按原语义
  让该步/会话 `failed`，`error_code` 为 `TOOL_FAILED` / `TIMEOUT`，不静默跳过。

## HTTP 编排接口（P6-Agent 页 / 契约）

> 契约：`docs/项目/录音纪要平台/方案-Agent页接真实数据.md`（A 文档仓）。**浏览器不直连本服务**：
> A 用登录态代理到这里；本服务只认服务间 `X-Agent-Token`（= `AGENT_INTERNAL_TOKEN`）+ `X-User-Id`，
> 不开放 CORS/docs/OpenAPI，端口只绑 `127.0.0.1:8090`。

| 方法 | 路径 | 语义 | 状态码 |
|---|---|---|---|
| POST | `/api/v1/sessions` | 受理一次问材料会话（body `{user_id, question, material_ids?/task_id?}`） | 新会话 **202**（`queued` 快照）；同键已终态 **200**；同键执行中 **202**（`reused:true`） |
| GET | `/api/v1/sessions/{session_id}` | 轮询/读取（按 `user_id` 隔离） | 200；不存在/他人 **404** `SESSION_NOT_FOUND` |
| POST | `/api/v1/sessions/{session_id}/retry` | 仅 `failed` 可重试（`attempt+1`，旧行保留） | 202；非 failed **409** `SESSION_NOT_RETRYABLE` |

- **异步**：HTTP 只等到"会话落库为 queued"；执行在后台单线程（`Orchestrator.execute_session`，
  单步 60s / 整会话 120s）。客户端按 3s 轮询 GET；任何异常都会把会话推到 `failed`，绝不停在 `running`。
- **幂等**：键 = 材料 id 列表 + 问题指纹（或自动检索键）+ `attempt`；POST 同键返回**最新 attempt**，不重复调模型；
  失败后用 retry 生成 `attempt+1` 的新行，旧行可查（审计）。
- **并发**：全局 1、同用户 1。不同键 + 已有 active 会话 → **429** `AGENT_BUSY`（`Retry-After: 5`）；
  同键重复请求不算 busy。
- **错误体**：一律 `{"code": "...", "message": "..."}`（中文固定文案；不回显上游正文/英文 reason）。
  请求层码：`INVALID_PARAM` / `UNSUPPORTED_GOAL` / `AGENT_TOKEN_REQUIRED` / `AGENT_FORBIDDEN` /
  `AGENT_INTERNAL_DISABLED` / `TASK_NOT_FOUND` / `TASK_NOT_DONE` / `SESSION_NOT_FOUND` /
  `SESSION_NOT_RETRYABLE` / `AGENT_QUOTA_EXCEEDED` / `AGENT_BUSY` / `MODEL_UNAVAILABLE` /
  `BYOK_UNAVAILABLE` / `AGENT_UNAVAILABLE`。
- **会话层错误码**（HTTP 200 + `status=failed`）：`STEP_LIMIT` / `TIMEOUT` / `TOOL_FAILED` /
  `SCHEMA_INVALID`，以及 P6 新增的三个**保真透传**码 `AGENT_QUOTA_EXCEEDED` / `MODEL_UNAVAILABLE` /
  `BYOK_UNAVAILABLE`（A 的 429/503 不再被吞成"读取材料失败"）。
- **响应白名单**：`session_id/status/goal/task_id/attempt/reused/artifact/source_task_ids/stats/
  error_code/created_at/started_at/finished_at`；`artifact` 只含 `summary/notes/sources`，
  每条 `sources[].task_id` 必须落在本次选中的材料里；不含 `reason`/`debug`/`transcript`/费用/模型名。
- **只读**：本接口与执行链**不调用** A 的 candidates/todos，也不写回 A 的任何数据。

```powershell
# 受理（PowerShell 5.1 会把内联 JSON 的引号吃掉，这里用文件传 body）
'{"user_id":1,"material_ids":[951,952],"question":"这两份材料的共同点？"}' | Set-Content body.json -Encoding ascii
curl.exe -s -X POST http://127.0.0.1:8090/api/v1/sessions `
  -H "X-Agent-Token: $env:AGENT_INTERNAL_TOKEN" -H "X-User-Id: 1" `
  -H "Content-Type: application/json" --data-binary "@body.json"
# {"session_id":"…32hex","status":"queued","attempt":1,"reused":false,…}

# 轮询
curl.exe -s http://127.0.0.1:8090/api/v1/sessions/<session_id> `
  -H "X-Agent-Token: $env:AGENT_INTERNAL_TOKEN" -H "X-User-Id: 1"
```

> 并发假设：进程内锁 + 单线程执行器，因此**必须单 worker 运行**（Dockerfile 的 uvicorn 未加 `--workers`）。

## 工具（只服务问材料）

| 工具 | 作用 | 边界 |
|---|---|---|
| `get_material(task_id, user_id)` | A internal tasks + result | 白名单重建 task/result，**无 transcript/raw_text** |
| `answer_question(materials, question)` | 走 A 内部 LLM 代理按材料作答 | 只喂 summary/keypoints/todos/≤3 段片段；产物 `summary/notes/sources`，来源只认选中材料 |
| `report_usage(...)` | 从 step/run_meta 汇总 token | 只读，不写 A、不写库 |

上下文口径：每条材料只带摘要/要点/待办/≤3 段片段（每段 ≤500 字），**绝不带全文**。
不选材料时按问题在最近 500 份材料上做纯 Python BM25 检索（候选最多 8 条，模型相关性闸最多取 3 条），
无命中时明确回「没有找到相关材料」，不用"最近几份"兜底。不建向量库/云检索，不索引 transcript。

```powershell
# 选材料提问（fake A；不选材料走自动检索，需要真实 A 的 materials 客户端）
python -m app.cli run --goal ask --question "这两份材料的共同点？" --materials 9,10 --fake-a
```

## MCP（stdio，只读）

```powershell
python -m app.mcp --list          # 1 个只读工具；不要求 token、不写库
python -m agent.mcp --list        # 卡面命令薄转发

# 最小 JSON-RPC：initialize / tools/list / tools/call；stdout 单行 JSON，日志走 stderr
python -m app.mcp
```

只暴露 `get_material`（`readOnlyHint: true`），**没有写工具**；不监听端口、不写 SQLite、不写回 A 的任何数据。

## 知识库问答（P3b / P3b3）

```powershell
# B 内网接口（只给 A 调，不暴露浏览器）：POST /api/v1/knowledge/ask
# 公开入口是 A 的 POST /api/v1/agent/knowledge/ask
```

链路：A 的最近 50 条 DONE 材料 → BM25 打分 + 本地 embedding cosine 各 0.5（BM25 先归一化到 0..1）
混合取 top 20 候选 →（候选 >5 时）LLM rerank top 5 → 只把这 5 条的 summary/keypoints/todos/snippets
交给模型作答 → `sources` 只含 `task_id/quote`，**不读 transcript、不返回全文**。

- **本地 embedding（P3b3）**：`bge-small-zh-v1.5`（ONNX；`last_hidden_state` 的 CLS + L2 归一化，
  `max_length=512`，批量推理），`onnxruntime` + `tokenizers` 在本机 CPU 上跑，不联网、不调 A、
  **不建向量库**、不持久化。
- **模型不在仓库/镜像里**：宿主需准备 `D:\new\models\bge-small-zh-v1.5\{model.onnx,tokenizer.json}`
  （约 95MB）；compose 用 `${LOCAL_EMBED_MODEL_DIR:-../models}:/models:ro` 只读挂载。目录缺失、
  加载失败或推理异常 → **自动回退纯 BM25**（`stats.embedding_used=false`），不阻塞启动、不报错。
- 进程内 LRU 缓存文本向量（≤512 条）：同一批候选材料第二次提问只需编码问题本身
  （本机实测 51 条文本冷启动 0.66s，候选全命中 0.003s）。
- 零 BM25 命中的候选要 `cosine ≥ 0.45` 才允许进入候选池：明显无关的问题仍直接回
  「知识库里没有找到直接依据」并**不调模型**，保住既有成本约定。0.45 取自本机实测
  （3 问题 × 12 材料：相关 0.482–0.622、无关 ≤0.430；更高会挡掉「发货慢→交付延迟」这种
  0.482 的合法命中）。它只是**成本闸门**，不是相关性分类器：判错最多多一次 LLM 调用，
  答案仍只依据材料、`sources` 仍只认入选材料。
- `stats` 增 `embedding_used`（向量是否参与本次排序）与 `embedding_cached`（本次命中向量缓存的
  文本条数）；同用户同问题仍走答案级幂等缓存（命中时不重复检索、不再跑向量推理）。

## 默认不启动

本仓所有服务都声明了 `profiles: ["agent"]`，因此：

```powershell
docker compose up -d            # 不会启动 agent（"no service selected"）
docker compose config --services            # 输出不含 agent
docker compose --profile agent config --services   # 输出含 agent
```

只有显式 `--profile agent` 才会创建/启动 B 容器，**不改变 A 主栈的默认行为**。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `A_BASE_URL` | `http://app:8080` | A 的内网地址（compose 网络内用服务名） |
| `AGENT_INTERNAL_TOKEN` | 空 | 服务间 token，与 A 的 `.env` 同值；**不入库、不进日志、不进镜像** |
| `AGENT_DB_PATH` | `./data/agent.db` | 只存运行元数据的 SQLite；compose 挂 `agentdata` 卷到 `/app/data` |
| `AGENT_RETRIEVAL_ENABLED` | `true` | 自动检索开关；`false` 时「不选材料」的提问拿不到候选材料 |
| `LOCAL_EMBED_MODEL_PATH` | `/models/bge-small-zh-v1.5` | P3b3 本地 embedding 模型目录；模型缺失/加载失败自动回退纯 BM25 |
| `LOCAL_EMBED_MODEL_DIR` | `../models` | 仅 compose：宿主模型父目录，只读挂到容器 `/models`（模型不进镜像） |
| `A_NETWORK` | `meeting-notes_default` | B 接入的 A compose 外部网络名（`external: true`） |
| `GIT_SHA` | `dev` | 构建镜像时注入，`/version` 返回的 commit |
| `AGENT_PORT` | 固定 `8090` | 仅容器内端口；宿主映射固定为 `127.0.0.1:8090`（不开放到公网） |

注意：compose 给 `agent` 服务设了 `restart: unless-stopped`，`docker compose --profile agent down` 即可清场；named volume 用 `-v` 一并删除。

## 本地开发与测试

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r tests/requirements-test.txt
python -m pytest -q
python -m py_compile app/*.py app/tools/*.py
python -m app.mcp --list
```

测试不依赖 Docker：health/version、配置缺 token 的明确错误、日志 JSON 与 token 脱敏、httpx 客户端 base_url/token 头、compose/Dockerfile 静态断言、编排状态机/幂等/SQLite 三表/CLI 正反例/`agent.cli` 别名、工具单测（fake A / httpx MockTransport）、问材料产物契约（summary/notes/sources）、工具超时 → 会话 failed、MCP `--list` 1 个只读工具、`tools/call` 只读与无 DB 残留。sessions 三端点的鉴权/校验/幂等/轮询/隔离、重试与 `attempt` 迁移、并发 429、runner 崩溃兜底、预检错误码保真，以及"请求链不写回 candidates/todos"的静态守卫、P3b 知识库（BM25/rerank/缓存/错误码）与 P3b3 本地 embedding（融合排序、模型缺失回退、向量 LRU 缓存、真实模型语义，共 345 条）。

## 构建镜像

```powershell
docker build -t insight-agent:test .
# 国内网络默认走清华源；海外可加 --build-arg PIP_INDEX_URL=https://pypi.org/simple
```

镜像内不含 `.env`、测试与文档；进程以 uid 10001 非 root 运行；健康检查内置在 Dockerfile（slim 无 curl，用 python 探活）。

## 常见问题

- **`network meeting-notes_default not found`**：先起 A 主栈，或在 `.env` 里把 `A_NETWORK` 改成实际网络名。
- **`/version` 的 commit 是 `dev`**：本地构建未注入 `GIT_SHA`，属预期；发布侧用 `--build-arg GIT_SHA=<sha>`。
- **调用 A 报 401/403/404**：确认 A 已部署 P5-C1/C2（本卡不验证 A 侧 internal 集成），并确认 token 与 A 一致。
- **端口被占**：本服务只绑 `127.0.0.1:8090`；如需改宿主端口，改 compose 的 ports 左侧（不要改成 `0.0.0.0`）。

## 不在本卡范围

待办评测已退役（`eval/p6` 整目录删除）；行动项/待办抽取与写回已按用户要求整体退役。
不在本卡范围：独立向量库/全文索引（P3b3 的本地 embedding 只在进程内参与排序，不建库、不持久化）。B **不直连模型、不读 A 数据库**：编排与 MCP 的 LLM 调用全部经 A 的 internal 代理；MCP 不暴露任何写工具。
