# 集团关账 · 多币种余额人民币净额区间试算 · 报价日报送与选日

FastAPI + SQLite 服务，包含两条互相独立、共用同一套分组/求解内核的流水线：

1. **月度试算（原接口，保留不变）**：按月份、单号保存每个单位原币可兑目标币的
   **正数闭区间**报价；提交某月一组正负余额后，用 **SciPy（HiGHS 线性规划）**
   求出折算后人民币净额可达到的 **最小值 / 最大值**，并在两端各附一套可复算的汇率。
2. **报价日报送与选日（新增，月末关账）**：银行报价按**报价日**成份报送（一份日档
   含当天全部单号，字段与原报价完全一致）；同日重报**整份替换**。选日接口接收月份、
   截止日和要折算的外币，在不晚于截止日的当月已报送日档中，挑出**最近一个**
   「所涉各组都有人民币链且报价相容」的日子，返回选中日期与该日所涉组的报价——
   关账只用同一天的同一份快照，绝不跨日拼汇率。

## 目录

```
app/
  main.py            FastAPI 路由、错误映射、lifespan 装配
  schemas.py         Pydantic 请求校验（月度 + 日报/选日，含字段别名归一）
  models.py          领域类型与格式校验（含 YYYY-MM-DD 报价日）
  db.py              SQLite（WAL、写事务串行化、只读快照事务、历史表、日档表）
  repository.py      月度报价读写、更正、退回、历史
  solver.py          分组、可行性判定、LP、精确角点汇率重建（两条流水线共用）
  day_repository.py  报价日整份档：原子整份替换、版本审计、快照读取
  day_selection.py   选日扫描、按内容指纹的组判定缓存、所涉组过滤
  daily_routes.py    日报送/换报/查询/选日路由（含等价路径与字段别名）
  tests/
    test_api.py          月度接口（原 12 个）
    test_solver.py       求解器（原 10 个）
    test_concurrency.py  并发（原 3 个）
    test_daily.py        日报/换报/选日/缓存/快照/并发（新增 27 个，含 6 组参数化）
demo/
  requests.sh        原月度接口的 curl 演示（报送、更正、退回、阻断）
  daily_requests.sh  新增：报送、换报（整份替换）、选日、回退、缺报的完整 curl 剧本
  seed.py            月度演示种子脚本
Dockerfile / docker-compose.yml
```

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health          # {"status":"ok"}
```

SQLite 文件在 compose 卷 `fx-data` 的 `/data/fx.db`，可用环境变量 `FX_DB_PATH` 覆盖。
本地不带 Docker 运行时：

```bash
python -m pip install -r requirements-dev.txt
FX_DB_PATH=/tmp/fx.db uvicorn app.main:app --port 8000
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/quotes` | 新建报价；同月同单号已存在 → 409 `ticket_exists` |
| PUT | `/quotes/{month}/{ticket_no}` | 按月份+单号更正（全量替换该单的币种与区间）；不存在则创建；可带 `expected` 做乐观并发校验 |
| GET | `/quotes` | `?month=YYYY-MM` 列出该月报价 |
| GET | `/quotes/{month}/{ticket_no}` | 单张报价 |
| POST | `/quotes/{month}/{ticket_no}/revert` | 退回：撤销最近一次更正，恢复上一版 |
| GET | `/quotes/{month}/{ticket_no}/history` | 更正历史（只增不改审计轨迹） |
| POST | `/trials` | 试算某月一组余额，返回 min/max 与两端汇率 |
| POST | `/daily-quotes` | **按报价日报送整份日档**；同日再报=整份替换（首报 201，换报 200） |
| PUT | `/daily-quotes/{quote_date}` | **换报**：按报价日整份替换当天全部单号 |
| GET | `/daily-quotes?month=YYYY-MM` | 列出该月已报送的报价日（版本、单数） |
| GET | `/daily-quotes/{quote_date}` | 取某一天的整份日档 |
| GET | `/daily-quotes/{quote_date}/history` | 该日每次整份报送的版本审计（含完整报文） |
| POST | `/daily-quotes/select` | **选日**：`{month, cutoff_date, currencies}` → 最近可用日与所涉组报价 |
| GET | `/daily-quotes/select?month=&cutoff_date=&currencies=USD,EUR` | 选日的 GET 形式（currencies 逗号分隔） |
| GET | `/health` | 健康检查 |

日报/选日另有等价别名路径：`/quote-days...`、`/daily-reports...`（如
`POST /quote-days/select`、`POST /daily-reports`、`POST /select-day`、
`POST /days/select`、`.../select-day`）；选日请求里 `cutoff`/`as_of_date`
等同 `cutoff_date`，`foreign_currencies`/`currency` 等同 `currencies`，
报送报文里 `date`/`report_date` 等同 `quote_date`。别名与正名共用同一处理核心。

报价字段：`month`(YYYY-MM)、`ticket_no`、`base_ccy`、`quote_ccy`、`rate_min`、`rate_max`
（`1 base_ccy` 可兑 `[rate_min, rate_max]` 个 `quote_ccy`，端点均为正、包含端点）。

试算请求：

```json
{
  "month": "2026-06",
  "balances": [
    {"currency": "USD", "amount": "1000000"},
    {"currency": "EUR", "amount": "-400000"},
    {"currency": "CNY", "amount": "-1200000"}
  ]
}
```

成功响应（每个角点都带 `rates`、逐币 `contributions`、逐单 `quote_checks`，
另附精确分数 `exact` / `cny_net_exact`）：

```json
{
  "month": "2026-06",
  "groups": [{"id": "GBP+USD", "currencies": ["GBP", "USD"],
              "tickets": ["Q-GBP-001", "Q-USD-001"], "anchored_to_cny": true}],
  "minimum": {
    "cny_net": "4696250", "cny_net_exact": "4696250/1", "exact": true,
    "rates": [{"currency": "CNY", "cny_per_unit": "1", "exact": "1/1", "basis": {...}},
              {"currency": "GBP", "cny_per_unit": "8.625", "exact": "69/8", "basis": {...}}],
    "contributions": [...],
    "quote_checks": [{"ticket_no": "Q-GBP-001", "implied_rate": "0.8",
                      "rate_min": "0.75", "rate_max": "0.8", "satisfied": true}]
  },
  "maximum": {...},
  "quotes_read": 4
}
```

暂停试算（HTTP 409，`error.code = trial_blocked`），两类原因用不同 code 区分：

```json
{"error": {"code": "trial_blocked",
  "reasons": [
    {"code": "missing_conversion_chain", "group": "CHF+JPY",
     "currencies": ["CHF"], "tickets": ["Q-CHF-001"]},
    {"code": "contradictory_quotes", "group": "EUR",
     "currencies": ["EUR"], "tickets": ["Q-EUR-001", "Q-EUR-002"]}
  ],
  "solved_groups": [{"id": "USD", "currencies": ["USD"]}],
  "quotes_read": 5}}
```

只有**余额所涉**的组参与判定：未被余额触及的组即便报价自相矛盾也不影响出数
（`solved_groups` 仅作诊断，暂停时整体不返回净额）。

## 报价日报送与选日（月末关账，新增）

财务要从几天的银行报价里**挑一天**做月末关账，不能把不同日的汇率拼在一起。
为此新增一条按**报价日**组织的流水线；它与上面的月度 `/quotes`、`/trials`
表和接口完全独立、互不写入，但分组与相容性判定**直接复用 `solver.run_trial`**，
规则与月度试算一致。

### 报送：一份日档 = 当天全部单号

`POST /daily-quotes` 的报文在原报价字段外只多一个报价日，`quotes[]` 里每条
仍沿用原字段 `ticket_no`、`base_ccy`、`quote_ccy`、`rate_min`、`rate_max`
（同样的正数闭区间校验、同样的币种/单号规则；`month` 由报价日派生，给了就必须一致）：

```json
{
  "quote_date": "2026-06-30",
  "quotes": [
    {"ticket_no": "Q-USD-0630", "base_ccy": "USD", "quote_ccy": "CNY",
     "rate_min": "7.00", "rate_max": "7.10"},
    {"ticket_no": "Q-EUR-0630", "base_ccy": "EUR", "quote_ccy": "CNY",
     "rate_min": "7.90", "rate_max": "8.00"}
  ]
}
```

* 首次报送该日 → `201`，响应 `report.version = 1`、`created = true`。
* **同日重报即换报**：对同一 `quote_date` 再调 `POST /daily-quotes`，或显式
  `PUT /daily-quotes/2026-06-30`（body 为 `{"quotes": [...]}`），都会用新报文
  **整份替换**当天的全部单号——新档里没有的旧票一律删除，不是按单号合并。
  成功 → `200`、`version` 加一、`replaced = true`。
* **旧档照用**：整份替换在单个 `BEGIN IMMEDIATE` 事务内完成
  （写版本审计 → 删旧行 → 插新行 → 更新版本号）。报文格式/区间/重复单号等
  校验在入库前完成（`422 invalid_input`）；任何写入异常都会回滚事务
  （`500 daily_report_write_failed`）。两种失败下，上一版日档仍是已提交状态，
  `GET /daily-quotes/{date}` 与选日读到的都是旧档。
* 每次报送的**完整报文**都追加到 `daily_report_versions`，可经
  `GET /daily-quotes/{quote_date}/history` 逐版本审计（只增不改）。
* 格式合规但业务上矛盾的日档照常收录（与月度接口一致），矛盾只在选日判定时拦截。

### 选日：最近一个「可用日」

`POST /daily-quotes/select`（或 `/quote-days/select`、`POST /select-day`）：

```json
{
  "month": "2026-06",
  "cutoff_date": "2026-06-30",
  "currencies": ["USD", "EUR"]
}
```

* 候选范围：`month` 当月、且 `quote_date <= cutoff_date` 的所有**已报送日档**，
  按日期**从近到远**扫描；`cutoff_date` 必须是真实日历日（`YYYY-MM-DD`）。
* 「可用」判定**沿用原试算分组**：把请求的外币加入币种集合后做删 CNY 连通分量
  分组；当天**所涉的每个组**都必须
  1. 有通往 CNY 的报价链（否则 `missing_conversion_chain`），且
  2. 组内全部报价存在共同汇率集（LP 可行；否则 `contradictory_quotes`）。

  判定用 `run_trial` 以各币种单位余额跑同一套分组与 HiGHS 可行性检查，
  因此缺链/矛盾的 code、`group`、`currencies`、`tickets` 与月度暂停响应同构。
* **无关组的矛盾不拦截**：请求只含 USD 时，同一天 EUR/CHF 组自相矛盾也照常选中，
  响应里只回所涉组（USD）的报价；把 EUR 也加入请求才会让该天落选。
* 选中后返回 `selected_date`（同时给 `quote_date`/`date` 别名）、`selected_version`、
  `groups[]`（每组 `id/currencies/tickets/anchored_to_cny/chain_ok/compatible/quotes`）
  以及平铺的 `quotes`（所涉组的全部报价，全部来自选中那一天的同一份档）；
  `evaluated_days`/`days` 给出每个候选日是否可用、命中的原因与缓存标记，
  `cache` 给出本次新判（`computed_dates`）与复用（`reused_dates`）的日期。

成功响应节选（`demo/daily_requests.sh` 第 4、7、9 段有完整真实输出）：

```json
{
  "month": "2026-06", "cutoff_date": "2026-06-30", "currencies": ["USD", "EUR"],
  "status": "selected", "selected": true,
  "selected_date": "2026-06-30", "selected_version": 1,
  "groups": [
    {"id": "EUR", "currencies": ["EUR"], "tickets": ["Q-EUR-0630"],
     "anchored_to_cny": true, "chain_ok": true, "compatible": true,
     "quotes": [{"ticket_no": "Q-EUR-0630", "base_ccy": "EUR",
                 "quote_ccy": "CNY", "rate_min": "7.9", "rate_max": "8"}]},
    {"id": "USD", "currencies": ["USD"], "tickets": ["Q-USD-0630"],
     "anchored_to_cny": true, "chain_ok": true, "compatible": true,
     "quotes": [{"ticket_no": "Q-USD-0630", "base_ccy": "USD",
                 "quote_ccy": "CNY", "rate_min": "7", "rate_max": "7.1"}]}
  ],
  "quotes": [ /* 同上两组报价的平铺 */ ],
  "days": [
    {"quote_date": "2026-06-30", "usable": true, "cached": false,
     "groups": ["EUR", "USD"], "reasons": []},
    {"quote_date": "2026-06-29", "usable": true, "cached": true,
     "groups": ["EUR", "USD"], "reasons": []}
  ],
  "cache": {"computed_dates": ["2026-06-30", "2026-06-29"],
            "reused_dates": []}
}
```

**没有可用日就报缺**：所有候选日均不满足时返回 `409`，
`error.code = "no_available_quote_day"`，并在 `error.days` 中逐天列出
`reasons`（与 `trial_blocked` 相同的原因结构）；该月截止日前根本没有报送日档时
`days` 为空。调用方据此可以让财务改报某一天或调整截止日。

### 换报移动选日与判定复用

* 换报某一天后，该日内容指纹改变，缓存中该日判定失效并重算；若被换报的是
  当前选中日且换入矛盾档，选日会**回退**到更早的可用日；若给原先不可用的
  近日报送/换入相容档，选日会**前移**到更近的日子。
* 其他日期的日档内容未变，其已判过的组判定按
  `(quote_date, 内容指纹)` 继续复用（缓存为进程内 `VerdictCache`，
  随应用生命周期存在；响应 `cache` 段可观察命中情况）。
* **快照一致**：一次选日在一个延迟只读事务里取出全部候选日档（WAL 快照），
  选日与返回报价只使用这次取数的同一份快照；请求处理期间其他请求仍可换报，
  不影响本次结果（缓存仅按内容指纹复用等价判定，渲染报价始终取自本次快照）。

### 一键剧本

```bash
docker compose up --build -d
sh demo/daily_requests.sh          # 报送三天 -> 选 06-30 -> 换报矛盾 -> 回退 06-29
                                    # -> 再换报相容 -> 回到 06-30 -> 缺报 409 -> 审计历史
```

剧本里每一步都带 curl 请求体与中文说明，可直接照搬到关账流程；
原月度接口的请求仍在 `demo/requests.sh`。

## 模型与算法

* 记 `v[c]` 为 1 单位 `c` 的人民币价值，`v[CNY]=1`。报价 `b→q` 即
  `v[b]/v[q] ∈ [min, max]`，展开为两条 **线性** 不等式；目标 `Σ amount[c]·v[c]`
  也是线性的，所以 min/max 是线性规划，用 `scipy.optimize.linprog(method="highs")` 求解。
* **分组**：删除人民币节点后取报价图的连通分量；含人民币报价的分量才可能被“锚定”。
  因此 USD–CNY 与 EUR–CNY 只通过人民币相连，分属两组、各自独立求解、互不牵连。
* **可行性**：先检查该组是否有任何通往人民币的报价，没有 → `missing_conversion_chain`
  （缺链优先：连兑换都无从谈起）；有锚定则求解 min/max 两个 LP，HiGHS 报不可行
  → `contradictory_quotes`。两者 code、`group`、`tickets` 均不同，可区分原因。
* **两端汇率可复算**：从 LP 顶点识别紧约束端点，用 `Fraction` 精确传播；目标未触及的
  零余额币种用区间端点补齐并逐单校验。最终汇率集必须同时通过
  * 该组每条报价的区间校验，且
  * 与 LP 最优净额一致（相对误差 1e-7）。
  任一不通过则退回数值顶点并在 `exact=false` 标记；正常情形两端均为精确有理数。
  响应中的 `basis` 说明每个汇率来自哪张单、哪个端点、由谁推导，可直接手算复核。

## 更正语义

* 每次试算对该月报价**只做一次 SELECT**，因此同一次试算内所有组共用一套已入库快照；
  更正提交后才对下一次试算可见（WAL 下读事务不会被半写状态打断）。
* 更正是单行 `BEGIN IMMEDIATE` 事务，行级 `revision` 条件更新，全部成功或全部回滚。
* 带 `expected` 的更正若已被他人先改 → 409 `concurrent_correction`，不落库，旧值继续生效。
* `revert` 撤销最近一次更正并恢复上一版；再次 revert 继续向前回溯（不会来回跳），
  历史只增不改，可审计。
* 格式合规但业务上矛盾的报价照常收录（只在涉及余额的试算中判定矛盾）。

## 自测

```bash
python -m pytest tests -q          # 52 passed（原 25 + 日报/选日 27）
python -m pytest tests -q -p no:cacheprovider
```

原 25 个测试覆盖：单报价端点、反向报价（CNY→外币）、多跳链、仅经人民币相连的
分组隔离、缺链 vs 矛盾分类、无关组矛盾不阻断、闭区间端点、相关汇率联合取值、
精确分数复算、零余额免链、更正生效/乐观并发/退回回溯/快照一致性、并发试算与并发更正。
`tests/test_concurrency.py` 起多线程反复试算同时更正，断言每次净额 min≤max、
`quotes_read` 稳定、无 5xx。

新增 `tests/test_daily.py`（27 个收集用例）覆盖：

* 日报字段与原字段一致、往返序列化（含小数规范化）；
* 同日重报/`PUT` 整份替换（旧票消失、版本递增、三版审计完整）；
* 区间倒置/非正/币种非法/单内重复单号/非法日历日/月份不一致均 422 且旧档照用
  （非法报文 6 组参数化）；
* 路由层写入失败 500 且旧档仍在；用 SQLite 触发器制造事务中途失败，验证
  `DELETE+INSERT` 整体回滚、版本不增；
* 选日选中最近可用日且只回该日报价；近日矛盾/缺链时逐级回退并给逐日原因；
* 全无日档/全不可用 → 409 `no_available_quote_day`；坏 CNY/CNY 锚点报价拦截当日；
* 无关组矛盾不拦截、多组请求要求所涉组全部合格；截止日与月份过滤；
* 换报使选日前移/回退，缓存仅重算变化日、复用其他日期（HTTP 响应 `cache` 段与
  选择器单测双重断言）；别名路径与别名字段；
* 日档表与月度 `quotes` 表隔离、原 `/trials` 不受影响；
* 6 线程并发同日换报后最终档恰好是某一整份、版本与审计行数正确；
* 3 选日线线程 × 12 次交替换报下无 5xx，且每次 200 返回的报价经原试算引擎
  复算仍可行（快照不跨日拼档）。

另外在本机用干净虚拟环境（`requirements-dev.txt` pinned 依赖）启动
`uvicorn app.main:app`，实际执行了 `demo/daily_requests.sh` 与
`demo/requests.sh` 全流程并核对输出（选日移动、回退、409、审计、原月度
`4696250/5226666.67…` 等数字均符合预期）；`/openapi.json` 含全部新路径，
`/docs` 可打开。测试连续多轮运行无抖动。

## 已知限制 / 未完成

* 未内置鉴权、限流、审计导出与 OpenAPI 之外的前端；按题目范围只做接口。
* 报价默认“每单一条区间”，同一币种对允许存在多张不同单号（这正是矛盾判定所需）；
  未做单号自动生成或软删除。
* 精确角点回填在极端退化 LP 上可能失败，此时 `exact=false` 且汇率为数值解，
  净额仍以分数形式给出（分数来自数值顶点，未做区间证明）；已在 190 个随机实例上与
  独立 LP 交叉核对，无偏差，但这不等于对所有输入的形式化保证。
* 本沙箱没有 Docker 可执行文件/守护进程，`docker compose up --build` **未**在此环境
  实际构建；已以干净虚拟环境按 `requirements-dev.txt`（pinned，Python 3.11）装包、
  跑完整 52 个测试（连续多轮无抖动），并用 `uvicorn app.main:app` 实际启动服务
  执行两个 demo 脚本与额外 curl 核对（含全部别名路径）。本次新增代码只用标准库
  （`hashlib/json/dataclasses/datetime`），`requirements.txt`、
  `docker-compose.yml` 均无需改动；`.dockerignore` 补充排除了本地 `.venv/`；
  Dockerfile 的 `COPY app ./app` 会自动带上新模块，镜像仍带 healthcheck。
* `tests/test_concurrency.py` 与日报并发测试用的是进程内线程 + 单进程 SQLite 的并发；
  选日判定缓存 `VerdictCache` 也是**进程内**缓存：单容器单 uvicorn 进程（compose
  默认）下跨请求复用；若用多 worker/多副本，各进程缓存独立（仅少复用、不影响正确性，
  指纹键保证不会把换报后的旧判定当新档用），且 SQLite 单文件本身不适合横向扩展，
  多副本部署需换外部数据库。
* 选日目前只做「能不能用」的可行性判定并回报价，不返回该日折算的 min/max 净额
  （关账选日只要求选定唯一一天；选中后可对该日档按原 `/trials` 语义另算）；
  日报档没有删除/作废接口，错误日档靠同日整份重报覆盖，历史版本保留审计。
