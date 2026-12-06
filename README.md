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
| GET | `/api/state` | 时钟、配置、全部告警/样本（含每条样本对每条告警的投影）与审计尾 |
| GET | `/healthz` | 健康检查 |

时钟推进只前进不后退（`advance` 要求 `minutes > 0`）；演练时钟与真实时间无关。

## 演练脚本覆盖的场景

`scripts/demo.py`（仅标准库，直接打 HTTP）：

1. 断源：10:12 告警只带本地时间 → `待发布`，无 UTC 声明。
2. 迟报：09:50 的样本在 10:00 才到（`late_by_seconds = 600`），锚点仍是 09:50。
3. 等待上限 15 分钟到点 → `已发布`，窗口 `02:12:08.9Z ~ 02:12:11.1Z`，半宽
   1.099 s（源区间 ±1 s 加 12 分钟 ×75 ppm 的漂移余量）。
4. 发布后再来更准样本 → 窗口不变，该样本进 `ignored_after_publish`。
5. 重置后无任何样本的告警 → 10:30 本地时刻保留，状态 `待核`，`utc_window = null`。

## 实测结果（2026-12-06，本机 Python 3.11.2）

- `python -m pytest -q` → **30 passed**（模型/状态机/API,含错误码 404/409/422）。
- `scripts/demo.py` 对真实 uvicorn 进程 → 16 项断言全 PASS，`/docs` 返回 200。
- 漂移上界的随机性质检查（`r` 取 ±800 ppm 边界，本地差最长 10 h，各 4 万次）：
  **0 次越界**，说明投影窗口在声明漂移内不会漏掉真实时刻。
- 空 `local_offset_minutes` + 显式偏移、UTC 本地读数、错序 `utc_low/high`、
  >60 分钟“对时样本”、重复 id、负向时钟均已实测得到预期响应。
- 按镜像内文件布局（仅 `app/` + `requirements.txt`）在干净 venv 安装锁定版本并
  起服务 → 健康检查 200，demo 全 PASS。

## 余项

- **未在 Docker 中实跑**：当前环境没有 docker/podman，也没有 `/var/run/docker.sock`。
  `compose.yaml`/`Dockerfile` 已写好并用 YAML 解析 + 等价文件布局验证，但
  `docker compose up --build` 本身未执行，需在有 Docker 的机器上补跑一次。
- 时间样本的 UTC 范围被当作硬上界；真实 NTP 的误差是统计量，这里不做置信区间。
- 只模拟单向单调本地钟 + 固定速率上限，不建模跳变、回拨、闰秒或温度曲线。
- 状态存在进程内存：多 worker 会各持一份状态，重启即清空；演练用途，未接持久化。
- 并发靠单进程内的 `RLock`，未做多实例/分布式一致性。
- 虚拟时钟按 UTC 推进，网关时区固定 `+08:00`（`gateway_offset_minutes`），未做夏令时。
