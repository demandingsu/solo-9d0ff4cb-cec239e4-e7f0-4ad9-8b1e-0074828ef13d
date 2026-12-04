# 校园辩论赛抽题服务

校园辩论赛排好场次后逐场揭晓辩题的后端服务。技术栈：**FastAPI + SQLite**，
Docker Compose 一键启动，自带 Swagger 演示页 `/docs`。

## 业务规则与实现对应

| 规则 | 实现 |
| --- | --- |
| 最多 12 场、每场两队；最多 12 题；各队有禁题 | Pydantic 入参上限校验（`app/schemas.py`），禁题存 `team_forbidden` 表 |
| 每题本轮只用一次，两队禁题都不能抽 | 场次允许集合 = 全部辩题位掩码 `& ~(A队禁题 | B队禁题)`，已抽题从剩余场次剔除（`app/service.py`） |
| 任选待抽场次，只揭晓该场题目 | `POST /rounds/{id}/draw`，只返回该场结果；其他场次状态不变 |
| **剩余各套可行完整分题等概率参与抽签** | 二部图完美匹配位掩码 DP 计数 + 按边际权重抽样（见下节） |
| 再次抽已揭晓场次返回原题 | 幂等分支：直接回显原题与原权重，`reused=true` |
| 建轮时须能分齐所有场次 | 建轮即跑一次完备匹配计数，为 0 返回 422 |
| 补报禁题使已抽题违规 → 退回 | 检查该队参与的已揭晓场次是否抽到该题，命中返回 409，数据不变 |
| 补报禁题使剩余场次无法分齐 → 退回 | 模拟加入禁题后对剩余图计数，完备匹配为 0 返回 409，原禁题集合照用 |
| 抽题与补报并发按入账先后生效 | 进程内可重入写锁串行所有写事务 + SQLite `BEGIN IMMEDIATE`；`event_log` 表留存入账流水 |
| 可查已揭晓结果和待抽场次 | `GET /rounds/{id}/results`、`GET /rounds/{id}/pending` |

### 等概率抽签算法（核心）

把“场次 → 辩题”看成二部图，一套完整分题就是一个**完美匹配**。

1. `count_matchings`（`app/matching.py`）：位掩码 DP，
   `dp[mask]` 表示处理前 `popcount(mask)` 个场次、已占用辩题集合为 `mask` 的方案数，
   精确统计完备匹配总数。n ≤ 12 时状态最多 4096，微秒级。
2. 抽某场时，对每个候选辩题 t 计算权重
   `w(t) = 把该场固定给 t 后剩余图的完备匹配数`，按权重做离散抽样。
3. 数学保证：若所有完美匹配等概率，则该场抽到 t 的条件概率恰为
   `w(t) / Σw`；逐场条件抽样的联合分布在全部可行完整分题上均匀。
4. 抽题响应里直接回传 `candidate_weights`，可现场核验禁题权重为 0、
   不同候选权重不同时按比例命中。

## 目录结构

```
app/
  main.py        FastAPI 路由与异常映射
  schemas.py     请求/响应模型与 12 场/12 题上限校验
  service.py     建轮、抽题、补报退回、查询业务逻辑
  matching.py    完备匹配计数与等概率加权抽样（纯函数，无 IO）
  db.py          SQLite 连接、写锁、建表
tests/           19 个测试（算法对拍暴力枚举、统计均匀性、API、并发）
scripts/demo.py  端到端演示脚本
Dockerfile / docker-compose.yml
```

## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 演示
```

SQLite 数据文件放在命名卷 `debate-data`（容器内 `/data/debate.db`），
重启不丢数据。

### 本地直接运行

```bash
pip install -r requirements.txt
export DEBATE_DB_PATH=./data/debate.db
uvicorn app.main:app --reload
# 演示脚本（另开终端）
python scripts/demo.py
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/rounds` | 建轮（无法分齐返回 422） |
| GET | `/rounds` / `/rounds/{id}` | 轮次列表 / 详情（含每场状态） |
| POST | `/rounds/{id}/draw` | 揭晓指定场次；已揭晓则返回原题 |
| POST | `/rounds/{id}/forbidden` | 补报禁题；违规或无法分齐返回 409 退回 |
| GET | `/rounds/{id}/results` | 已揭晓结果 |
| GET | `/rounds/{id}/pending` | 待抽场次 |
| GET | `/events`、`/rounds/{id}/events` | 入账流水（审计并发顺序） |
| GET | `/health` | 健康检查 |

请求体下标均为 0 起：`team_idx` 是建轮时 `teams` 列表下标，
`topic_idx` 是 `topics` 列表下标，`match_idx` 是 `matches` 列表下标。
`draw` 支持可选 `seed` 字段，仅用于测试复现。

## 自测

```bash
pip install -r requirements.txt pytest httpx
pytest -v
```

### 实测结果（本仓库交付前实跑）

- **单元/接口测试：19/19 通过**（Python 3.11 + FastAPI 0.165.1 + SQLite）。
- **候选权重不同的等概率检验**：
  - DP 计数与暴力枚举在 5×40 组随机二部图上完全一致；
  - 手算用例 `M0={0,1,2}, M1={0,1}` 共 4 套完备匹配，
    M0 边际权重 `[1,1,2]`，4 万次抽样落在 4 个标准差内；
  - 连续抽完所有场次 6 万次，4 套完整分题的频次在统计误差内相等。
- **抽题与补报冲突（真实 HTTP 并发）**：
  - 补报先入账 → 该题在随后抽题中权重为 0、不可能被抽中；
  - 抽题先入账且抽中该题 → 补报 409 退回（实测覆盖
    “已抽题违规”和“剩余无法分齐”两种退回原因），原规则照用；
  - 多线程补报全部串行入账，无 5xx，之后场次仍能完整分齐。
- **运行时手测**：`scripts/demo.py` 全流程通过；`/docs` 与 `/openapi.json` 返回 200。

## 设计说明与未完成项

- 并发串行化基于**单进程内写锁**，与 Compose 单副本部署匹配；
  若将来水平扩容到多进程/多机，需换成数据库级写锁或事务重试（已留
  `busy_timeout` 与 WAL 基础），当前未做多实例协调。
- 鉴权/用户体系未实现：领队补报、抽题均为开放接口，内网信任场景使用。
- 未做分页与轮次删除/修改接口；数据量上限 12 场/12 题，无需分页。
- 沙箱环境无 Docker 守护进程，镜像未在本机实际 build；Dockerfile 采用
  官方 `python:3.11-slim` 标准写法，应用本身已在同等 Python 版本下实测通过。
