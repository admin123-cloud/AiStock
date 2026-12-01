# AiStock AR4.7/AR4.8 × 完整版国金证券 QMT 阶段二全自动闭环运行指南

## 1. 阶段一实机探明的关键约束（阶段二已全量适配）
1. **QMT 非对称 FileIO 沙箱已绕开**：`2026-11-30` 实机验证国金 QMT 内置 Python 允许 `open(..., "wb")`，但拦截 `open(..., "rb")`（抛出 `PermissionError: Foribdden FileIO`）。因此阶段二彻底取消在 QMT 内直接读本地 JSON 的逻辑，改由 [qmt_local_bridge_stub.py](file:///F:/Aistock/code/research/qmt_auto/qmt_local_bridge_stub.py)（`http://127.0.0.1:8791`）提供：
   - `GET /qmt/state`：下发非密运行参数、5 日轮动锁状态（`etf_rebal_lock_<acct>.json`）与当日 OMS 断点（`oms_state_<acct>.json`）；
   - `POST /qmt/state`：原子持久化 OMS 委托态与 5 日轮动锁（策略重启/重编译不重复下母单）；
   - `POST /qmt/order` & `POST /qmt/fill`：幂等追加委托轨迹与成交台账至 `F:\Aistock\runtime\qmt_bridge\`；
   - `POST /qmt/reconcile`：持仓与目标组合对齐快照；
   - `POST /qmt/alert/fault`：微信（`127.0.0.1:8789`）+ QQ 邮箱（`t_notify`）双通道故障告警直达。
2. **三重安全锁防止误下单**：
   - `DRY_RUN = True`（默认干跑）
   - `ARM_LIVE_TRADING = False`（默认未上膛）
   - 仅当 **同时** 满足 `DRY_RUN = False`、`ARM_LIVE_TRADING = True`、非回测模式、交易时段（`09:35~11:28`, `13:02~14:55`）且资金账号有效时，才会调用内置 `passorder()` / `cancel()`。
3. **高确定性休眠门禁（`open_gate`，支持在 `qmt_runtime_config.json` 热切换，无需改策略代码）**：
   - `panic_only`（稳健备用库默认推荐）：平时 100% 空仓休眠（`status="standby_cash"`，零主动下单）；仅当 `AR4.8` 触发极端冰点 `panic_triggered=True` 时买入 `159915.SZ + 512100.SH`（豁免 MA20 硬拦截），持有满足 `-6%` 硬止损 / `+12%` 止盈 / 满 `5` 交易日 / 宽度回升 `>=38%` 任一条件即清仓回现金并触发 `2` 日冷却锁。
   - `panic_or_offensive`：仅极端冰点或 `is_offensive=True` 主升期出击，其余横盘/防守期空仓休眠。
   - `always`：全周期跟随 `AR4.8` 跨资产 ETF 镜像。

---

## 2. 全自动闭环时序

```mermaid
sequenceDiagram
    participant Host as 宿主机 :8791 桥接
    participant Brain as AiStock :3000 策略大脑
    participant QMT as QMT 阶段二执行器 (Py3.6.8)
    participant Broker as 国金柜台 (8890729932)

    QMT->>Host: init() GET /qmt/state (恢复配置/5日锁/OMS断点)
    loop 每 60s 信号扫描 + 每 10s OMS 扫描
        QMT->>Brain: GET /api/g3/mining/ar3/radar & /rebalance-plan (失败则本地降级)
        QMT->>QMT: 5日轮动锁评估 + MA20/+1.5%防追高 + 15 ETF 白名单门禁
        QMT->>Broker: [Phase 1_SELL] passorder(24, 1101, ..., remark)
        Broker-->>QMT: order_callback / deal_callback -> 确认卖单全部终态
        QMT->>Broker: 重新查询真实 m_dAvailable 与 POSITION
        QMT->>Broker: [Phase 2_BUY] 按真实可用资金整百股利用率最大化发买单
        alt 委托超过 60s 未全成
            QMT->>Broker: cancel(order_sys_id, ACCOUNT_ID, "STOCK", ContextInfo)
            Broker-->>QMT: 已撤回执 -> 自动 +2 tick 改价重发 (_R1/_R2，受 +1.5% 上限保护)
        end
        QMT->>Host: POST /qmt/fill & /qmt/state & /qmt/reconcile
    end
```

---

## 3. 启动与上线核对清单（Owner 操作步骤）

### 第一步：启动宿主机 `:8791` 本地桥接服务
```powershell
Set-Location F:\Aistock\code
F:\python3.10\python.EXE -m research.qmt_auto.qmt_local_bridge_stub --serve --port 8791
```
*(若尚未配置账号，可在 `F:\Aistock\runtime\qmt_bridge\account_local.json` 写入 `{"account_id": "你的QMT资金账号"}`，桥接服务会通过 `GET /qmt/state` 下发给 QMT，无需将账号硬编码进 Git。)*

### 第二步：在国金 QMT 中导入并先行 Dry-Run 演练
1. 请务必通过 `D:\国金QMT\国金证券QMT交易端\启动国金QMT_直连无代理.bat` 启动完整版 QMT。
2. 新建策略 `AR47_ETF_AUTO_V2`，导入 [qmt_ar47_etf_live_executor.py](file:///F:/Aistock/code/research/qmt_auto/qmt_ar47_etf_live_executor.py)（严格 `#coding:gbk`）。
3. 保持默认 `DRY_RUN = True`、`ARM_LIVE_TRADING = False`，点击编译并在 **模型交易** 下运行 2 分钟：
   - 核对日志出现 `Stage2 初始化完成` 及 `[DRY_RUN_PLAN]`；
   - 核对 `GET http://127.0.0.1:8791/qmt/status` 中 `heartbeat` 正常刷新、`当日委托` 为空。

### 第三步：资金就位后放开实盘（高危动作，仅在资金到账并复核后操作）
1. 将策略顶部的双开关同时改为：
   - `DRY_RUN = False`
   - `ARM_LIVE_TRADING = True`
2. 建议首日用小额测试资金观察首个真实买单/撤单/成交回报：
   - 若 `588000.SH` 因无科创板权限被柜台拒单，`orderError_callback` 会触发微信+QQ邮箱双通道告警；此时将 `EXCLUDE_588_ETF = True`（或在 `qmt_runtime_config.json` 中设置）即可自动剔除并改买其余宽基。
   - **紧急熔断**：点击 QMT `停止` 策略，或将 `ARM_LIVE_TRADING = False` 重新编译保存即可瞬间切断发单。

---

## 路线 A（国金 QMT v2.1.19 实盘强制零网络版）：`qmt_panic_only_native.py`

> **关键发现（2026-12-01 实盘阻断复盘）**：国金 QMT v2.1.19 在**实盘**模式下会启用 `CStrategyTradeManager::onIllegalIPFind` 强封策略进程内任意本地/外部 Socket（含 `127.0.0.1:8791` / `127.0.0.1:3000`，触发即全停运行中策略并弹窗阻断），同时沙箱禁用所有 `open(..., "r*")` 读盘操作（抛出 `PermissionError: Foribdden FileIO`），仅允许出站 `open(..., "wb") + os.replace` 遥测落盘。

因此，作为 `acct1` 极值补充备用资金的 **`panic_only` 实盘入口**请使用纯内置零网络版 [qmt_panic_only_native.py](file:///F:/Aistock/code/research/qmt_auto/qmt_panic_only_native.py)：

1. **零网络 / 零读盘**：仅依赖 QMT 内置 `ContextInfo` 行情与账户回调（`get_stock_list_in_sector("沪深300")`、`get_market_data_ex`、`get_trade_detail_data`、`passorder`），可与 `:8791` 宿主机桥接服务通过只写心跳 `qmt_heartbeat.json` 单向汇报状态。
2. **交易纪律（`panic_only`）**：常态 100% 现金待命（`STANDBY_CASH`）；仅当 `T-1 沪深300收红占比 <= 18%` 且盘中 `10:30~14:50` 期间 `399006.SZ` / `000852.SH` 30m 反转满足 `>= +0.80%` 时，才等权买入 `159915.SZ` / `512100.SH`；出场严格执行 `-6%` 止损 / `+12%` 止盈 / 满 `5` 日 / 广度修复 `>= 38%` 与 `2` 日冷却锁。
3. **Git 安全默认**：仓库内保持 `DRY_RUN = True`、`ARM_LIVE_TRADING = False`、`ACCOUNT_ID = ""`；实盘运行副本在 QMT 本地策略目录中单独打开双锁。
