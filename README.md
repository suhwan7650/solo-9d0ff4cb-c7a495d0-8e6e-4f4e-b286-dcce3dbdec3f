# 机房网关断源对时告警演练

网关对时源中断后，告警仍要发出，值班员还要知道这条告警的时间**有多准**。
本项目用 FastAPI + 虚拟时钟做本地演练：录入告警的网关本地时刻，补报带本地时刻和
UTC 范围的对时样本，按漂移上限把样本窗口推到告警时刻取交集；等待上限一到必须
发布，没有可用交集则标 **待核** 且保留原本地时间标注。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 演示
```

本地不用 Docker：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

自动化测试与演练脚本：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python scripts/demo.py            # 需要服务已启动
python scripts/range_check.py     # 时段查询专项：跨界/补报/重置/窄查询检查数，需要服务已启动
```

## 时间语义

| 概念 | 含义 |
| --- | --- |
| `local_ts` | 网关本地墙钟读数（告警和样本都用它做锚点）。可带偏移，或给 `local_offset_minutes`（默认 480，即 +08:00）。 |
| `utc_low` / `utc_high` | 对时样本那个本地读数对应的**真实 UTC 区间**，缺省按 UTC 解析。 |
| `drift_ppm` | 本地钟相对 UTC 的最大速率误差（百万分率），默认 75。 |
| `wait_cap_minutes` | **收件后**必须发布的最长等待，默认 15 分钟。 |
| `report_lag_minutes` | 告警记录本身在采集端积压了多久；只作说明，不推迟等待上限。 |

投影公式（`app/timeline.py: project_sample_to_alarm`）：

```
D      = L_alarm - L_sample                     （本地读数差）
r      = drift_ppm * 1e-6
slack  = |D| * r / (1 - r)                      （自洽的速率误差上界）
window = [utc_low + D - slack, utc_high + D + slack]
```

所有样本投影后取交集；交集为空即“没有可用范围”。`slack` 取 `r|D|/(1-r)` 而不是
`r|D|`：投影误差满足 `|E| <= r|D| + r|E|`，后者会略微低估上界。

## 发布规则

- 告警入队后状态 `待发布`；等待期内可继续收补报样本，窗口会缩小或失效。
- 收到满 `wait_cap_minutes`：
  - 交集非空 → `已发布`，附 UTC 窗口与 `utc_accuracy_seconds`（半宽）；
  - 交集为空 / 无可用样本 → `待核`，不给数值时间声明，原本地时间原样保留。
- 已发布告警的 `utc_window` **冻结**（`window_final: true`）。之后的样本只记录在
  `ignored_after_publish` 与 `review_utc_window`（仅供复核，不参与发布标注）。
- 可选 `target_accuracy_seconds`：窗口半宽达标即可提前发布（默认不启用，必须等满上限）。

## 接口（`/docs` 可交互）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/demo/reset` | 重置演练，可改 `clock_utc`/`drift_ppm`/`wait_cap_minutes`/`target_accuracy_seconds` |
| POST | `/api/samples` | 录入对时样本（本地时刻 + UTC 区间），可迟报 |
| POST | `/api/alarms` | 录入告警本地时刻，开始计算等待上限 |
| POST | `/api/clock/advance` | 推进虚拟时钟，返回本次到点发布的告警 |
| GET | `/api/alarms/{id}` | 单条告警：本地时刻、UTC 窗口、准确度、原因、样本明细 |
| GET | `/api/state` | 无参数：时钟、配置、全部告警/样本（含每条样本对每条告警的投影）与审计尾（原全量查询，保持不变）；带 `start`/`end`：UTC 时段查询模式，只返回命中告警编号与**发布时冻结的 UTC 窗口**，见下节 |
| GET | `/healthz` | 健康检查 |

时钟推进只前进不后退（`advance` 要求 `minutes > 0`）；演练时钟与真实时间无关。

## UTC 时段查询（值班员复盘短时故障）

复盘时先无参数 `GET /api/state` 拉整轮状态，再用时段模式筛故障段：

```bash
# 查 02:10:00Z ~ 02:13:00Z（查询段含起点、不含终点）
curl "http://localhost:8000/api/state?start=2026-12-06T02:10:00Z&end=2026-12-06T02:13:00Z"
# 也可在 http://localhost:8000/docs 的 GET /api/state 里 Try it out 填 start/end
```

- 参数 `start`/`end` 为 UTC ISO-8601（带 `Z`/偏移按 UTC 归一； naive 按 UTC 解析，与其它 UTC 端点一致）。
  兼容别名：`utc_start`/`utc_end`、`start_utc`/`end_utc`、`start_time`/`end_time`、`from`/`to`。
- **校验**：两个参数必须同时给出；时间不可解析、只给一个、`start >= end`（含相等的零宽段）一律 `422`。
- **区间语义**：查询段为半开 `[start, end)`。
  - 非零宽发布窗口 `[low, high)`：与查询段有**实际正长度交叠**才命中，即 `low < end 且 high > start`。
    窗口高端恰好等于 `start`（相切）不命中；窗口低端恰好等于 `end` 不命中。
  - 零宽窗口（`low == high` 的时点）：按时点是否落在段内判断，`start <= point < end`
    —— 恰在 `start` 命中，恰在 `end` 不命中。
- **以发布时窗口为准**：只有发布时带 UTC 窗口的告警（`status=published`，含达上限发布与
  命中 `target_accuracy_seconds` 提前发布）才进入索引，发布即刻可查；`待核`（无窗口）与
  仍 `待发布` 的告警不命中。发布后的补报只进 `ignored_after_publish`/`review_utc_window`，
  时段查询返回的仍是 `published_window` 冻结值；`POST /api/demo/reset` 清空索引，只查新一轮。
- **窄查询走索引、不重做投影**：`DrillStore` 维护按窗口起点排序的冻结窗口索引
  （`app/store.py: query_state_range`）：`bisect` 先把 `low >= end` 的记录排除，
  正宽窗口再按 16 条一块的块最大高端跳过 `max_high <= start` 的整批历史块；零宽时点走
  独立有序数组的 `bisect`。查询路径不调用 `estimate_alarm`/`project_sample_to_alarm`，
  也不构建全量 `state_view`。响应里：
  - `matches`、`hits` 与 `alarms` 是同一份命中列表（`alarms` 与全量视图同名，便于复用读取逻辑），
    每项含 `alarm_id`、`status`、`local_ts`、`published_at`、`utc_window`（发布时窗口视图）、
    `zero_width_window`、`match_rule`；
  - `count` 命中数；`inspected_alarms` 实际逐条执行匹配判定的告警数（叶节点检查；
    另以 `inspected`/`scanned_alarms`/`checked_alarms` 同值别名暴露）；
    `skipped_alarms` 被块索引整批跳过的记录数；`indexed_windows` 本轮已索引窗口总数；
  - 每次时段查询写一条 `state.range_query` 审计事件（含同样的计数）。
- 无参数调用的响应与旧版完全一致（全量视图），原 30 项测试不受影响。

## 演练脚本覆盖的场景

`scripts/demo.py`（仅标准库，直接打 HTTP）：

1. 断源：10:12 告警只带本地时间 → `待发布`，无 UTC 声明。
2. 迟报：09:50 的样本在 10:00 才到（`late_by_seconds = 600`），锚点仍是 09:50。
3. 等待上限 15 分钟到点 → `已发布`，窗口 `02:12:08.9Z ~ 02:12:11.1Z`，半宽
   1.099 s（源区间 ±1 s 加 12 分钟 ×75 ppm 的漂移余量）。
4. 发布后再来更准样本 → 窗口不变，该样本进 `ignored_after_publish`。
5. 重置后无任何样本的告警 → 10:30 本地时刻保留，状态 `待核`，`utc_window = null`。

`scripts/range_check.py`（仅标准库，直接打 HTTP，可选参数 `[base_url] [history_count]`）
专项验证时段查询：跨界相切/半开边界、零宽时点、422 校验与别名、补报后重查窗口不变、
重置后索引清空，以及 120 条成批历史告警下窄时段查询的实际检查数。

## 实测结果（2026-12-06，本机 Python 3.11.2）

本轮时段查询改动后：

- `python -m pytest -q` → **53 passed**（原 30 项全部保持通过；新增
  `tests/test_state_range.py` 23 项，覆盖边界语义、零宽时点、422/别名、提前发布即索引、
  补报冻结、重置隔离、查询路径不投影样本、窄查询检查数上界）。
- `scripts/range_check.py http://127.0.0.1:8000 120` 对真实 uvicorn 进程 →
  **30 项检查全 PASS**，`/docs` 与 `/openapi.json` 返回 200 且列出 `start`/`end` 参数。
- **窄时段查询实际检查的告警数**：121 个已索引窗口（120 条散布在 00:00–01:39 的历史
  告警 + 1 条 02:12 故障告警），查询段 `[02:11:50Z, 02:12:20Z)`（30 s）只命中
  `FAULT-R`；响应 `inspected_alarms=9`（边界块内逐条判定，含同块 8 条邻近历史）、
  `skipped_alarms=112`（16 条/块中 7 个整块因块最大高端 ≤ 起点被跳过），
  `9 + 112 = 121 = indexed_windows`。
  加大批量的直接 store 测量：501/1001 个窗口（按 50 s 间隔铺到 06:56）时同一窄段
  `inspected_alarms=16`（恰一个边界块），bisect 右界之外的后续窗口不进入扫描域，
  命中仍只有故障告警。
- `scripts/demo.py` 对同一 uvicorn 进程 → 16 项断言全 PASS（原流程无回归）。
- 服务日志 294 次请求无 traceback/5xx；仅有的 4 个 422 是脚本故意构造的非法时段。
- 环境无 pip/venv，依赖按 `requirements*.txt` 锁定版本安装到 `/tmp/drill-pylibs`
  （fastapi 0.165.2 / pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0 / uvicorn 0.55.0），
  以 `PYTHONPATH=/tmp/drill-pylibs:/workspace python -m uvicorn app.main:app` 启动，
  与 Dockerfile 的启动命令一致；`compose.yaml` 经 YAML 解析、Dockerfile 的 `COPY` 源
  （`requirements.txt`、`app/`）均存在。

基线（初始归档自带记录）：

- 此前 `python -m pytest -q` → **30 passed**（模型/状态机/API,含错误码 404/409/422）。
- `scripts/demo.py` 对真实 uvicorn 进程 → 16 项断言全 PASS，`/docs` 返回 200。
- 漂移上界的随机性质检查（`r` 取 ±800 ppm 边界，本地差最长 10 h，各 4 万次）：
  **0 次越界**，说明投影窗口在声明漂移内不会漏掉真实时刻。
- 空 `local_offset_minutes` + 显式偏移、UTC 本地读数、错序 `utc_low/high`、
  >60 分钟“对时样本”、重复 id、负向时钟均已实测得到预期响应。
- 按镜像内文件布局（仅 `app/` + `requirements.txt`）在干净 venv 安装锁定版本并
  起服务 → 健康检查 200，demo 全 PASS。

## 余项

- **未在 Docker 中实跑**：当前环境没有 docker/podman/containerd，没有
  `/var/run/docker.sock` 或任何 `DOCKER_HOST`，也无 root 安装运行时
  （`/usr/local/bin/docker-entrypoint.sh` 只是 Node 镜像的入口脚本）。
  `compose.yaml`/`Dockerfile` 已通过 YAML 解析、`COPY` 源核对与等价的锁定依赖
  uvicorn 实跑（含 `/docs`、demo、range_check），但 `docker compose up --build`
  本身仍需在有 Docker 的机器上补跑一次；届时按任务要求从 `http://localhost:8000/docs`
  的 `GET /api/state` 填入故障时段 `start`/`end` 即可复核。
- 时段索引是进程内结构，与现有状态一样不跨 worker/重启持久化；多 worker 部署下每个
  进程各有一份索引（演练用途）。索引插入用 `insort` 式 O(n) 移位、块最大在每次发布后
  重建（O(n)），面向演练规模（数百至数千告警）；更大规模应换区间树/数据库索引。
- 时间样本的 UTC 范围被当作硬上界；真实 NTP 的误差是统计量，这里不做置信区间。
- 只模拟单向单调本地钟 + 固定速率上限，不建模跳变、回拨、闰秒或温度曲线。
- 状态存在进程内存：多 worker 会各持一份状态，重启即清空；演练用途，未接持久化。
- 并发靠单进程内的 `RLock`，未做多实例/分布式一致性。
- 虚拟时钟按 UTC 推进，网关时区固定 `+08:00`（`gateway_offset_minutes`），未做夏令时。
