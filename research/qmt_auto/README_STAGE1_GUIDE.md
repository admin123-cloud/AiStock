# AiStock AR4.7/AR4.8 × 完整版国金证券 QMT 阶段一接入指南

## 1. 已验证硬前提（实盘环境快照）
- **QMT 客户端**：国金证券完整版 `D:\国金QMT\国金证券QMT交易端\bin.x64\XtItClient.exe`（v2.1.19 Rev `654567`），实盘资金账号 `<YOUR_QMT_ACCOUNT_ID>`。
- **MiniQMT 状态**：国金终端明确禁用独立交易服务（日志记录 `The XtQuantServer is not allowed to start.`），**严禁使用外置 `xtquant.xttrader`**，唯一合法路线为 **完整版 QMT 内置 Python 策略引擎**。
- **内置 Python 环境**：Python `3.6.8`（`bin.x64\pythonw.exe`），预装 `requests 2.24.0`、`urllib3 1.25.9`、`numpy 1.19.1`、`pandas 0.22.0`、`sqlite3`、`xtquant`（无 `pyyaml`）。
- **无代理启动铁律**：若 Windows 系统代理（如 `127.0.0.1:7897`）处于开启状态，QMT 会触发 `onIllegalIPFind`。务必通过 `D:\国金QMT\国金证券QMT交易端\启动国金QMT_直连无代理.bat` 启动 QMT；脚本内亦显式使用 `urllib.request.ProxyHandler({})` 直连 `127.0.0.1`。
- **微信防误拦截提醒**：宿主机 `F:\Aistock\runtime\acct2_managed\push_routing_policy.json` 对含 `"acct2"` 关键词的推送执行拦截（仅放行 `allowed_sources`）。QMT 推送统一使用 `【QMT·AR4.7镜像】` 前缀与 `source="qmt_ar47_auto"`，避免命中旧 `acct2` 屏蔽词。

## 2. 「AiStock 大脑 ↔ 国金 QMT 执行器」闭环架构

```mermaid
flowchart LR
    BRAIN["AiStock 策略大脑 (127.0.0.1:3000)\n/api/g3/mining/ar3/radar\n/api/g3/mining/ar3/rebalance-plan"] -->|"HTTP GET 无代理"| ADAPT["QMT 内置适配器 (Python 3.6.8)\n1. 权重归一化 (AR4.7_ETF_ONLY_MIRROR)\n2. 5日轮动锁 + KillSwitch 拦截 300/688\n3. 实盘行情 live_px >= MA20 门禁\n4. 整百股资金利用率最大化"]
    FALLBACK["断网本地兜底\nget_market_data_ex / get_full_tick"] -.->|"AiStock 离线时接管"| ADAPT
    ADAPT -->|"DRY_RUN=False 且阶段2批准后"| OMS["OMS 全闭环状态机\n幂等 order_remark\n先卖后买确认回款\n60s 超时撤单+改价追单<=2次"]
    OMS -->|"passorder / cancel\norder_callback / deal_callback"| BROKER["国金完整版 QMT 交易引擎\n账号 <YOUR_QMT_ACCOUNT_ID>"]
    OMS -->|"JSON 原子持久化/本地桥接 :8791"| BRIDGE["F:/Aistock/runtime/qmt_bridge\nqmt_fills / heartbeat / lock"]
    OMS -->|"异常/风控熔断双通道告警"| ALERT["微信 (127.0.0.1:8789/send)\n+ QQ 邮箱 (t_notify qq_email)"]
```

### 三层核心契约说明
1. **信号适配层（为何不直接照抄 `rebalance-plan` 的股数？）**
   - 生产 `/api/g3/mining/ar3/rebalance-plan` 按 THS `acct2` 现有快照算预算，当前 QMT 实盘账号 `<YOUR_QMT_ACCOUNT_ID>` 资金独立（迁入资金前余额为 0）。
   - QMT 正确消费方式：实时读取 `etf_radar.targets`（含 `AR4.8 AllVol_18%` 缩仓系数与 `511260` 国债泊位权重）及 `etf_radar.universe` 的 `ma20` / `panic_triggered`，再结合 **QMT 实盘 `ACCOUNT` / `POSITION` / `get_full_tick` 现价** 在本地实时计算 `live_px >= MA20`、整百股下单股数与资金最优分配。
   - **权限防穿墙提醒**：`300*` / `688*` 个股与一切非白名单个股被硬拦截；如发现无科创板权限导致无法买入 `588000.SH`（科创50ETF），只需将脚本内 `EXCLUDE_588_ETF` 设为 `True` 即可自动顺延其他宽基 ETF。
2. **OMS 执行闭环（阶段二启用真实下单时生效）**
   - **幂等防重**：委托附带 `userOrderId`（写入 `m_strRemark`），格式 `AS_YYMMDD_B1_B159985_R0_XXXXX`（<=32 字符），策略重载或断线恢复绝不重复下母单。
   - **先卖后买确认**：阶段 `1_SELL` 未全部进入终态（`FILLED`/`CANCELED`/`REJECTED`）且回款未入 `m_dAvailable` 前，买单严格挂起。
   - **60 秒超时撤单追单**：未成交超 60 秒自动触发 `cancel()`；收到撤单回执后自动按 `+2` 最小价位改价重发（最多追单 2 次），始终受 `live_px >= MA20` 与不追高上限 `+1.5%` 约束。
3. **双通道熔断保险丝**
   - 代码白名单（15 只核心 ETF）、单笔金额上限、单日最大委托笔数、全局熔断开关。
   - 任何异常或风控触发：阶段一直接告警微信（`:8789`），阶段二配合 `qmt_local_bridge_stub.py`（`:8791`）直达 **微信 + QQ 邮箱双通道** 并写回 `qmt_fills_YYYY-MM-DD.jsonl` 对账账本。

## 3. 阶段一实测操作步骤（零真实下单、`DRY_RUN = True`）

### 第一步：启动与检查
1. 确认 AiStock 本地后端（`http://127.0.0.1:3000/api/health/runtime`）与微信桥接（`http://127.0.0.1:8789/health`）在线。
2. 请务必使用 **无代理启动脚本** 打开国金 QMT：`D:\国金QMT\国金证券QMT交易端\启动国金QMT_直连无代理.bat`，确认实盘资金账号 `<YOUR_QMT_ACCOUNT_ID>` 已登录。

### 第二步：导入阶段一脚本
1. 打开文件：[qmt_stage1_probe_and_dryrun.py](file:///F:/Aistock/code/research/qmt_auto/qmt_stage1_probe_and_dryrun.py)（该文件按 QMT 要求采用 `#coding:gbk` + GBK 编码）。
2. 在国金 QMT 顶部菜单进入 **「我的」→「策略交易」→「我的策略」→「新建策略」（选择 Python 模型）**，起名 `AR47_ETF_STAGE1_PROBE`。
3. 两种导入方式二选一：
   - **方式 A（推荐，避免剪贴板编码问题）**：直接在 QMT 编辑器中点击「导入」打开 `F:\Aistock\code\research\qmt_auto\qmt_stage1_probe_and_dryrun.py`。
   - **方式 B（复制粘贴）**：全选脚本内容粘贴进 QMT 编辑器，核对第一行必须为 `#coding:gbk`，且顶部保持 `DRY_RUN = True`、`STAGE1_ALLOW_PASSORDER = False`。
4. 核对顶部配置参数：
   - `ACCOUNT_ID = "<YOUR_QMT_ACCOUNT_ID>"`
   - `SIMULATE_CAPITAL_YUAN = 100000.0`（当账户尚未迁入资金、真实余额为 `0` 时，额外输出 10 万元模拟算仓预览；真实账户资金查询照常真实读取！）
   - `ENABLE_WECHAT_TEST_PING = False`（如需顺带验证 QMT 内置发微信，可改为 `True`；会调用 `http://127.0.0.1:8789/send`）
5. 点击编辑器工具栏 **「编译」**（确认无语法/编码报错）。

### 第三步：在「模型研究 / 模型交易」试跑（不触发任何委托）
1. 点击 **「运行」**（首次建议在「模型研究」或「模型交易（绑定 `<YOUR_QMT_ACCOUNT_ID>`）」运行，周期选 **日线** 即可，基准标的填 `000300.SH`）。
2. 观察底部日志输出，并将关键几项结果反馈给开发继续阶段二：
   - `[PROBE_HTTP_3000]`：`OK` 与返回版本 `AR4.8` / `defensive` 等状态；
   - `[PROBE_HTTP_8789]`：`OK`（`peer_ready=True`）；
   - `[PROBE_FILE_IO]`：`PASS`（成功写入 `F:\Aistock\runtime\qmt_bridge\stage1_probe.json`）或被沙箱拦截日志；
   - `[PROBE_QMT_ACCOUNT]`：实盘可用资金/总资产、`POSITION` 持仓列表、以及最重要的 **`[PROBE_SCHEMA_ORDER]` / `[PROBE_SCHEMA_DEAL]` 实测字段名**；
   - `[DRY_RUN_ORDER]` & `[DRY_RUN_SIM_100K]`：打印拟卖/拟买 ETF 代码、MA20 门禁校验、整百股数与幂等 `order_remark`。

## 4. 阶段一验收标准（全部通过后才可设计阶段二实盘）
- [ ] QMT 策略编译通过，无 GBK/UTF-8 解码异常与 `IllegalIP` 日志。
- [ ] QMT 成功访问 `http://127.0.0.1:3000` 并拿到 `ar3/radar` 与 `ar3/rebalance-plan`。
- [ ] 明确证实 **模型交易模式下** `F:\Aistock\runtime\qmt_bridge\` 文件读写权限状态（PASS 或需走 `:8791` HTTP 桥接）。
- [ ] 拿到国金实盘 `get_trade_detail_data` 返回的 `ACCOUNT/POSITION/ORDER/DEAL` 准确字段快照。
- [ ] 确认当日未产生任何真实委托（QMT 当日委托列表为空）。
