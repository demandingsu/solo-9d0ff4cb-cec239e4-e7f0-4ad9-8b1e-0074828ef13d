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
| 抽题与补报并发按入账先后生效 | **每轮一把进程内锁**串行同轮写操作；跨轮不阻塞。落库用短写事务（`BEGIN IMMEDIATE`）复核最新状态，`event_log` 留存入账流水 |
| 多轮同时办赛 | 按 `round_id` 分锁：一轮算权重/做补报模拟时不持写事务，其他轮照常抽题、补报并入账（见“并发模型”） |
| 写入失败不改旧数据 | 结果/禁题/流水在同一短事务提交；中途异常整体回滚，原结果与禁题照旧、本次不记流水 |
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

### 并发模型（多轮并办 + 轮内按入账先后）

单进程部署，但不再用一把全局写锁把整个业务计算串起来：

1. **按轮分锁**：`db.round_lock(round_id)` 为每轮维护一把可重入锁。
   同一轮的抽题/补报在同一把锁内**串行**，谁先抢到锁谁先入账；不同轮
   持有不同的锁，互不阻塞。
2. **锁内先算、后写**：在轮锁内读取快照，做纯计算（完备匹配计数、候选
   权重、补报可行性模拟），**不持有 SQLite 写事务**。所以甲轮在算权重
   时，乙轮可以照常抽题、补报并入账。
3. **短写事务 + 入账时复核**：最后进入 `db.transaction()`（进程内短写锁
   + `BEGIN IMMEDIATE`），重新读取已揭晓结果与当前禁题；若与之前的快照
   不同，**以入账时点为准重算权重并重抽**，再与“更新结果/禁题 + 记流水”
   原子提交。异常则整体回滚：原有结果与禁题照旧，本次不记流水。
4. **流水即顺序**：`event_log` 只记录真正入账的写操作；同场重抽是幂等
   回显，**不新增流水**；补报被退回也不新增流水。

### 多轮并办的边界

- 建轮（`create_round`）只在最后落库时取短写锁，不阻塞其他轮的读写。
- 查询走独立只读连接（WAL 快照），不会等待正在落库的写事务。
- 轮锁表按 `round_id` 懒创建、进程内长期保留；轮次数目有限（赛务台
  同时办的轮次量级），不回收。

## 目录结构

```
app/
  main.py        FastAPI 路由与异常映射
  schemas.py     请求/响应模型与 12 场/12 题上限校验
  service.py     建轮、抽题、补报退回、查询业务逻辑
  matching.py    完备匹配计数与等概率加权抽样（纯函数，无 IO）
  db.py          SQLite 连接、按轮锁、短写事务、建表
tests/           25 个测试（算法对拍暴力枚举、统计均匀性、API、并发、多轮并办、写失败回滚）
scripts/demo.py  端到端演示脚本（单轮 + 两轮并办）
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

测试覆盖：DP 计数对拍暴力枚举、权重抽样统计、API 规则、同轮并发
（抽题撞补报、多补报）、两轮并办、写失败回滚、重抽幂等与流水。

## 并发模型细节与验证方式

- `tests/test_api.py::test_one_round_drawing_does_not_block_another_round`
  用 monkeypatch 把甲轮卡在 `weighted_draw` 内，乙轮在这段时间完成
  `draw + forbid`；若仍用全局写锁，乙轮会超时失败。
- `tests/test_api.py::test_same_round_draw_rechecks_at_final_write`
  临时去掉轮锁，专门验证“读快照 → 落库”之间的复核：补报先入账后，
  抽题落库必须按最新禁题重算而不是写入过期的抽题结果。
- `tests/test_api.py::test_write_failure_keeps_previous_results_and_forbidden`
  在写事务内抛异常，确认结果、禁题、流水三者都回滚。

### 实测结果（本仓库交付前实跑）

- **单元/接口测试：25/25 通过**（Python 3.11 + FastAPI 0.165.1 + SQLite）。
- **候选权重不同的等概率检验**：
  - DP 计数与暴力枚举在 5×40 组随机二部图上完全一致；
  - 手算用例 `M0={0,1,2}, M1={0,1}` 共 4 套完备匹配，
    M0 边际权重 `[1,1,2]`，4 万次抽样落在 4 个标准差内；
  - 连续抽完所有场次 6 万次，4 套完整分题的频次在统计误差内相等。
- **多轮并办（真实 HTTP 并发）**：
  - 4 轮各 4 场、16 个线程同时抽题：全部 200，每轮 4 题互不重复，
    每轮流水恰好 `round_created + 4×draw`；
  - 用 monkeypatch 让甲轮“卡”在权重计算里，乙轮仍能完成一次抽题和
    一次补报入账（证明计算阶段不持写事务、不阻塞其他轮）。
- **同轮抽题撞补报（真实 HTTP 并发，50 轮）：**
  - 补报先入账 → 随后抽题的该题权重为 0，50 次均未抽中；
  - 抽题先入账且抽中该题 → 补报 409 退回；未抽中则补报正常入账；
  - 流水顺序与生效顺序一致，0 次不变量违例，无 5xx。
- **写失败回滚**：模拟落库中途异常，返回 500 后原题仍在、未揭晓场次
  仍待抽、禁题集合不变、流水未增加；恢复后可继续抽题与补报。
- **补报退回两种原因**（已抽题违规 / 剩余无法分齐）：均 409，
  退回后禁题与流水不变，剩余场次仍能抽齐。
- **同场重抽**：连续多次返回原题与原权重（`reused=true`），流水只记首次。
- **运行时手测**：`scripts/demo.py`（单轮 + 两轮并办）全流程通过；
  `/docs` 与 `/openapi.json` 返回 200。

## 设计说明与未完成项

- 并发串行化基于**单进程内按轮锁 + 短写事务**，与 Compose 单副本部署、
  uvicorn 单 worker 匹配；不能加 `--workers`。若将来水平扩容到多进程/
  多机，需换成数据库级写锁或事务重试（已留 `busy_timeout` 与 WAL 基础），
  当前未做多实例协调。
- 鉴权/用户体系未实现：领队补报、抽题均为开放接口，内网信任场景使用。
- 未做分页与轮次删除/修改接口；数据量上限 12 场/12 题，无需分页。
- **沙箱环境无 Docker 守护进程**（无 `docker`/`docker-compose`/podman，
  无 docker.sock）：镜像未在本机实际 `docker compose up` 验证。已核对的
  替代证据：应用在相同 Python 版本（3.11）+ 相同依赖版本下用
  uvicorn 单进程实跑 `demo.py`、`/docs`、`/openapi.json` 与并发压测；
  Dockerfile 采用官方 `python:3.11-slim` 标准写法并显式单 worker。
- `/docs` 演示顺序：先在 `POST /rounds` 建一轮 → `POST /rounds/{id}/draw`
  抽题（响应里看 `candidate_weights` 与 `reused`）→
  `POST /rounds/{id}/forbidden` 补报 → `GET /rounds/{id}/events` 核对流水；
  多轮并办时重复建轮、分别调用即可。
