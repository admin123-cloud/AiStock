# -*- coding: utf-8 -*-
"""AiStock AR4.7/AR4.8 QMT 自动交易阶段一离线与仿真测试集（纯隔离，零宿主机生产写入）。"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from research.qmt_auto import ar47_etf_planner as planner
from research.qmt_auto.qmt_local_bridge_stub import QmtBridgeStateService, make_http_handler

SCRIPT_PATH = Path(__file__).resolve().parent / "qmt_stage1_probe_and_dryrun.py"
QMT_PYTHONW = Path(r"D:\国金QMT\国金证券QMT交易端\bin.x64\pythonw.exe")


def _load_stage1_module():
    spec = importlib.util.spec_from_file_location("qmt_stage1_probe_and_dryrun", str(SCRIPT_PATH))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_stage1_script_gbk_safety_and_dry_run_locks() -> None:
    """硬合规门禁：脚本首行必须为 #coding:gbk、严格 GBK 可解码、通过 QMT Python 3.6.8 编译且锁死 DRY_RUN。"""
    raw = SCRIPT_PATH.read_bytes()
    assert raw.startswith(b"#coding:gbk"), "QMT 编辑器按 GBK 存盘编译，首行必须为 #coding:gbk"
    text = raw.decode("gbk", errors="strict")
    tree = ast.parse(text)

    # 不允许导入 xtquant（严禁 MiniQMT 外连模式）
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "xtquant" not in imported

    mod = _load_stage1_module()
    assert mod.DRY_RUN is True
    assert mod.STAGE1_ALLOW_PASSORDER is False

    # 若 QMT pythonw.exe 存在，验证真实 Python 3.6.8 语法编译
    if QMT_PYTHONW.is_file():
        res = subprocess.run(
            [str(QMT_PYTHONW), "-m", "py_compile", str(SCRIPT_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, f"QMT pythonw 编译失败: {res.stderr}"


def test_kill_switch_blocks_300_688_and_individual_stocks() -> None:
    """风控保险丝必须硬拦截 300/688/个股，以及超过单笔金额或日委托次数上限的指令。"""
    cfg = planner.KillSwitchConfig(
        strategy_mode="AR4.7_ETF_ONLY_MIRROR",
        allow_individual_stocks=False,
        allow_chinext_300=False,
        allow_star_688=False,
        max_single_order_yuan=50000.0,
        max_daily_orders=3,
    )

    for bad in ("300750.SZ", "301234.SZ", "688981.SH", "000001.SZ", "600519.SH", "835185.BJ"):
        ok, reason = planner.check_symbol_permission(bad, cfg)
        assert ok is False, f"应拦截无权限/非白名单标的 {bad}"
        assert "blocked_" in reason

    ok_etf, _ = planner.check_symbol_permission("159985.SZ", cfg)
    assert ok_etf is True

    # 可选关闭 588000.SH（若券商要求科创板权限才可买 588 科创 ETF）
    cfg_no_588 = planner.KillSwitchConfig(exclude_588_etf=True)
    ok_588, reason_588 = planner.check_symbol_permission("588000.SH", cfg_no_588)
    assert ok_588 is False
    assert "588_star_etf" in reason_588

    # 单笔超额 & 日次数上限拦截
    ok_cap, r_cap = planner.validate_order_against_kill_switch(
        {"code": "159985.SZ", "side": "BUY", "shares": 30000, "limit_price": 2.2},
        cfg,
        daily_order_count=0,
    )
    assert ok_cap is False and "single_order_cap" in r_cap

    ok_cnt, r_cnt = planner.validate_order_against_kill_switch(
        {"code": "159985.SZ", "side": "BUY", "shares": 1000, "limit_price": 2.2},
        cfg,
        daily_order_count=3,
    )
    assert ok_cnt is False and "max_daily_orders" in r_cnt


def test_intraday_ma20_hard_gate_and_lot_utilization_and_sell_first() -> None:
    """验证 live_px < MA20 硬拒买、非目标 ETF 先卖、目标仓整百股资金利用率最大化。"""
    cfg = planner.KillSwitchConfig(max_single_order_yuan=200000.0)
    holdings = {
        "002015.SZ": {"volume": 2000, "can_use": 2000, "open_price": 12.0},  # 非白名单个股：绝不误卖
        "510300.SH": {"volume": 10000, "can_use": 10000, "open_price": 4.0}, # 非目标 ETF：先卖退出
    }
    targets = {
        "159985.SZ": {"code": "159985.SZ", "name": "豆粕ETF", "weight": 0.779, "ma20": 2.140, "ref_price": 2.192, "entry_rule": "trend_above_ma20"},
        "511260.SH": {"code": "511260.SH", "name": "十年国债ETF", "weight": 0.221, "ma20": 135.88, "ref_price": 135.67, "entry_rule": "trend_above_ma20"},
    }
    live_prices = {
        "002015.SZ": 12.0,
        "510300.SH": 4.0,
        "159985.SZ": 2.192,   # >= MA20(2.140) 放行
        "511260.SH": 135.67,  # < MA20(135.88) 必须拦截
    }
    res = planner.build_rebalance_instructions(
        total_assets=100000.0,
        available_cash=60000.0,
        holdings=holdings,
        target_weights_or_meta=targets,
        live_prices=live_prices,
        cfg=cfg,
        trade_date="2026-11-28",
        batch_seq=1,
    )
    assert [o["code"] for o in res["sell_orders"]] == ["510300.SH"]
    assert res["sell_orders"][0]["shares"] == 10000
    assert [o["code"] for o in res["post_sell_buy_orders"]] == ["159985.SZ"]
    assert any(g["code"] == "511260.SH" and "below_ma20" in g["reason"] for g in res["gate_rejections"])
    buy_159985 = res["post_sell_buy_orders"][0]
    assert buy_159985["shares"] % 100 == 0 and buy_159985["shares"] > 0
    assert len(buy_159985["order_remark"]) <= 32


def test_five_day_rotation_lock_hold_and_unlock_triggers() -> None:
    """验证 5 日轮动锁：持有期未满且周期未变不换手；满 5 日或跌破 MA20/周期切换立即解锁。"""
    signal = {
        "is_offensive": False,
        "panic_triggered": False,
        "targets": {"518880.SH": {"code": "518880.SH", "weight": 1.0, "ma20": 7.80}},
        "universe_meta": {"159985.SZ": {"code": "159985.SZ", "ma20": 2.14}, "518880.SH": {"code": "518880.SH", "ma20": 7.80}},
    }
    holdings = {"159985.SZ": {"volume": 10000, "can_use": 10000}}
    lock_st = {"last_rebal_date": "2026-11-25", "locked_regime": "defensive", "panic_triggered": False}

    # 仅过 2 个工作日且未破 MA20 -> 锁仓持有 159985.SZ
    unlock1, eff1, r1 = planner.evaluate_rebalance_lock(lock_st, "2026-11-27", signal, holdings, {"159985.SZ": 2.19})
    assert unlock1 is False and "locked_within" in r1
    assert set(eff1.keys()) == {"159985.SZ"}

    # 159985 跌破 MA20 -> 立即解锁切换 518880
    unlock2, eff2, r2 = planner.evaluate_rebalance_lock(lock_st, "2026-11-27", signal, holdings, {"159985.SZ": 2.10})
    assert unlock2 is True and "below_ma20" in r2
    assert set(eff2.keys()) == {"518880.SH"}

    # 经过 >= 5 个交易日 -> 正常换仓解锁
    unlock3, _, r3 = planner.evaluate_rebalance_lock(lock_st, "2026-12-03", signal, holdings, {"159985.SZ": 2.19})
    assert unlock3 is True and "rebal_cycle" in r3


def test_oms_idempotency_sell_first_and_60s_cancel_max2_chase() -> None:
    """验证 OMS 幂等防重、先卖后买隔离门禁、60s 超时撤单并最多追单 2 次后放弃。"""
    cfg = planner.KillSwitchConfig(max_single_order_yuan=200000.0)
    oms = planner.OmsOrderManager(cfg=cfg, cancel_timeout_sec=60.0, max_chase_retries=2, chase_ticks=2)
    oms.reset_for_new_day("2026-11-28")

    sell_ord = {
        "code": "510300.SH", "name": "沪深300ETF", "side": "SELL",
        "shares": 1000, "limit_price": 4.000, "order_remark": "AS_261128_1_S510300_R0_AAAAA",
    }
    buy_ord = {
        "code": "159985.SZ", "name": "豆粕ETF", "side": "BUY",
        "shares": 2000, "limit_price": 2.200, "order_remark": "AS_261128_1_B159985_R0_BBBBB",
    }
    assert oms.register_intent(sell_ord, now_ts=1000.0)[0] is True
    # 同 remark 二次注册必须幂等拦截
    assert oms.register_intent(sell_ord, now_ts=1001.0)[0] is False
    assert oms.register_intent(buy_ord, now_ts=1000.0)[0] is True

    # 卖单未结束前，只放行 SELL，严禁提前发 BUY
    sub1 = oms.next_submittable_orders(now_ts=1000.0, sell_first=True)
    assert [x["side"] for x in sub1] == ["SELL"]
    oms.mark_submitted(sell_ord["order_remark"], sell_ord["order_remark"], now_ts=1000.0)
    oms.on_order_update({"m_strRemark": sell_ord["order_remark"], "m_strOrderSysID": "S001", "m_nBusinessVol": 1000, "m_nOrderStatus": 56})

    # 卖单全部成交后，才放行 BUY
    sub2 = oms.next_submittable_orders(now_ts=1005.0, sell_first=True)
    assert [x["side"] for x in sub2] == ["BUY"]
    oms.mark_submitted(buy_ord["order_remark"], buy_ord["order_remark"], now_ts=1005.0)
    oms.on_order_update({"m_strRemark": buy_ord["order_remark"], "m_strOrderSysID": "B001", "m_nBusinessVol": 0, "m_nOrderStatus": 50})

    # 60s 超时撤单追单 #1
    cancels1 = oms.collect_timeout_cancellations(now_ts=1066.0)
    assert len(cancels1) == 1 and cancels1[0]["will_chase"] is True
    oms.on_order_update({"m_strOrderSysID": "B001", "m_nBusinessVol": 0, "m_nOrderStatus": 54})
    sub3 = oms.next_submittable_orders(now_ts=1067.0, sell_first=True)
    assert len(sub3) == 1 and sub3[0]["retry_count"] == 1 and "_R1_" in sub3[0]["order_remark"]
    assert abs(sub3[0]["limit_price"] - 2.202) < 1e-6

    # 第 1 次追单再次 60s 超时 -> 追单 #2
    oms.mark_submitted(buy_ord["order_remark"], sub3[0]["order_remark"], now_ts=1067.0)
    oms.on_order_update({"m_strRemark": sub3[0]["order_remark"], "m_strOrderSysID": "B002", "m_nBusinessVol": 0, "m_nOrderStatus": 50})
    cancels2 = oms.collect_timeout_cancellations(now_ts=1130.0)
    assert len(cancels2) == 1 and cancels2[0]["will_chase"] is True
    oms.on_order_update({"m_strOrderSysID": "B002", "m_nBusinessVol": 0, "m_nOrderStatus": 54})
    sub4 = oms.next_submittable_orders(now_ts=1131.0, sell_first=True)
    assert len(sub4) == 1 and sub4[0]["retry_count"] == 2 and "_R2_" in sub4[0]["order_remark"]

    # 第 2 次追单再次超时 -> 撤单后终态停追，绝不第 3 次追单
    oms.mark_submitted(buy_ord["order_remark"], sub4[0]["order_remark"], now_ts=1131.0)
    oms.on_order_update({"m_strRemark": sub4[0]["order_remark"], "m_strOrderSysID": "B003", "m_nBusinessVol": 0, "m_nOrderStatus": 50})
    cancels3 = oms.collect_timeout_cancellations(now_ts=1195.0)
    assert len(cancels3) == 1 and cancels3[0]["will_chase"] is False
    oms.on_order_update({"m_strOrderSysID": "B003", "m_nBusinessVol": 0, "m_nOrderStatus": 54})
    assert oms.next_submittable_orders(now_ts=1196.0, sell_first=True) == []


def test_stage1_script_offline_dryrun_cycle_and_zero_passorder(monkeypatch, tmp_path) -> None:
    """用模拟 QMT ContextInfo 跑通 qmt_stage1_probe_and_dryrun 完整周期，确认零 passorder 且可隔离测试 FileIO/回调。"""
    mod = _load_stage1_module()
    passorder_calls = []

    class _FakeCtx(object):
        def is_last_bar(self):
            return True

        def set_universe(self, univ):
            self.univ = univ

        def run_time(self, fn, period, start, exchange="SH"):
            self.timer = (fn, period, start)

        def get_market_data_ex(self, fields, stock_code, **kwargs):
            out = {}
            for code in stock_code:
                if code == "000001.SH":
                    vals = [3400.0 - i * 4.0 for i in range(40)]
                elif code == "159985.SZ":
                    vals = [2.05 + i * 0.004 for i in range(40)]
                else:
                    vals = [1.50 - i * 0.005 for i in range(40)]
                out[code] = {"close": vals}
            return out

        def get_full_tick(self, stock_code):
            return {"159985.SZ": {"lastPrice": 2.21, "lastClose": 2.18}}

    fake_acc = SimpleNamespace(m_dBalance=0.0, m_dAvailable=0.0, m_dAssetBalance=0.0)
    fake_order = SimpleNamespace(m_strOrderSysID="SYS1", m_strRemark="AS_TEST", m_strInstrumentID="159985", m_nOrderStatus=56)

    def _fake_trade_detail(acc, acct_type, dtype, *args):
        if dtype == "ACCOUNT":
            return [fake_acc]
        if dtype == "ORDER":
            return [fake_order]
        return []

    monkeypatch.setattr(mod, "BRIDGE_DIR", str(tmp_path / "qmt_bridge_test"))
    monkeypatch.setattr(mod, "get_trade_detail_data", _fake_trade_detail, raising=False)
    monkeypatch.setattr(mod, "passorder", lambda *a, **k: passorder_calls.append(a), raising=False)
    monkeypatch.setattr(
        mod,
        "_http_get_json_direct",
        lambda url, timeout_sec=5.0: (
            200,
            {"status": "healthy"} if "health" in url else {
                "version": "AR4.8",
                "regime": "defensive",
                "is_offensive": False,
                "etf_radar": {
                    "panic_triggered": False,
                    "targets": [{"code": "159985", "ts_code": "159985.SZ", "name": "豆粕ETF", "ma20": 2.14, "live_price": 2.21, "basket_weight_pct": 100.0}],
                    "universe": [{"code": "159985", "name": "豆粕ETF", "asset_class": "commodity", "ma20": 2.14, "above_ma20": True, "eligible": True}],
                },
            },
        ),
    )

    ctx = _FakeCtx()
    mod.init(ctx)
    summary = mod.run_stage1_probe_and_dryrun(ctx, trigger_source="unit_test")
    assert summary["file_io_ok"] is True
    assert (tmp_path / "qmt_bridge_test" / "stage1_probe.json").is_file()
    assert summary["dry_run"] is True
    assert summary["sim_plan"] and summary["sim_plan"]["buys"][0]["code"] == "159985.SZ"
    assert len(passorder_calls) == 0, "阶段一无论何种场景都绝不允许调用 passorder"

    # 验证三大主推回调无报错
    mod.order_callback(ctx, fake_order)
    mod.deal_callback(ctx, SimpleNamespace(m_strOrderSysID="SYS1", m_strInstrumentID="159985", m_nVolume=100, m_dPrice=2.21))
    mod.orderError_callback(ctx, SimpleNamespace(orderCode="159985.SZ"), "dry_run_test_err")


def test_local_bridge_stub_isolation_and_dual_channel_fault_alert(tmp_path) -> None:
    """验证本地桥接原型：幂等写成交 + 心跳 + 双通道（微信+QQ邮箱）故障告警，绝不碰宿主机路径。"""
    sent_alerts = []

    def _mock_notify(channel: str, title: str, body: str) -> dict:
        sent_alerts.append((channel, title, body))
        return {"ok": True, "channel": channel}

    svc = QmtBridgeStateService(base_dir=tmp_path / "qmt_bridge", notify_fn=_mock_notify, fault_cooldown_sec=300.0)
    hb = svc.handle_heartbeat({"account_id": "TEST_QMT_ACCT_001", "balance": 100000.0, "available": 100000.0, "dry_run": True})
    assert hb["ok"] is True

    from datetime import datetime, timedelta, timezone

    today_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    f1 = svc.handle_fill({"trade_date": today_str, "trade_id": "T001", "code": "159985.SZ", "side": "BUY", "shares": 1000, "price": 2.19})
    f2 = svc.handle_fill({"trade_date": today_str, "trade_id": "T001", "code": "159985.SZ", "side": "BUY", "shares": 1000, "price": 2.19})
    assert f1["inserted"] is True and f2["inserted"] is False

    a1 = svc.handle_fault_alert({"cooldown_key": "qmt_err_1", "title": "测试熔断", "body": "触发测试"})
    a2 = svc.handle_fault_alert({"cooldown_key": "qmt_err_1", "title": "测试熔断", "body": "重复触发应冷却"})
    assert a1["skipped"] is False and a2["skipped"] is True
    assert [x[0] for x in sent_alerts] == ["ilink_bridge", "qq_email"]
    assert svc.get_status()["today_fills_count"] == 1
    assert make_http_handler(svc) is not None


EXECUTOR_PATH = Path(__file__).resolve().parent / "qmt_ar47_etf_live_executor.py"


def _load_executor_module():
    spec = importlib.util.spec_from_file_location("qmt_ar47_etf_live_executor", str(EXECUTOR_PATH))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_phase2_executor_gbk_zero_file_read_and_safety_locks(monkeypatch) -> None:
    """阶段二执行器必须严格 GBK、零 xtquant/builtins.open 读依赖、通过 QMT 3.6.8 编译且默认双锁零实盘发单。"""
    raw = EXECUTOR_PATH.read_bytes()
    assert raw.startswith(b"#coding:gbk")
    text = raw.decode("gbk", errors="strict")
    tree = ast.parse(text)

    imported: set[str] = set()
    bare_open_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            bare_open_calls += 1

    assert "xtquant" not in imported
    assert bare_open_calls == 0, "阶段二脚本必须完全通过 :8791 HTTP 读写状态，禁用 open() 防 Foribdden FileIO"

    if QMT_PYTHONW.is_file():
        res = subprocess.run(
            [str(QMT_PYTHONW), "-m", "py_compile", str(EXECUTOR_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, f"QMT pythonw 编译阶段二执行器失败: {res.stderr}"

    mod = _load_executor_module()
    assert mod.DRY_RUN is True
    assert mod.ARM_LIVE_TRADING is False

    calls = []
    monkeypatch.setattr(mod, "passorder", lambda *a, **k: calls.append(("passorder", a)), raising=False)
    monkeypatch.setattr(mod, "cancel", lambda *a, **k: calls.append(("cancel", a)), raising=False)
    monkeypatch.setattr(mod, "get_trade_detail_data", lambda *a: [], raising=False)
    monkeypatch.setattr(mod, "_http_get_direct", lambda url, timeout_sec=5.0: (
        200,
        {"ok": True, "account_id": "TEST_DRY", "lock_state": {}, "oms_state": {}, "runtime_config": {}}
        if "/qmt/state" in url else {
            "version": "AR4.8", "regime": "defensive", "is_offensive": False,
            "etf_radar": {"targets": [{"code": "511260", "ts_code": "511260.SH", "name": "十年国债ETF", "ma20": 135.8, "live_price": 136.0, "basket_weight_pct": 100.0}], "universe": []},
        }
    ))
    monkeypatch.setattr(mod, "_http_post_direct", lambda url, payload, timeout_sec=5.0: (200, {"ok": True}))

    class _Ctx(object):
        do_back_test = False
        def is_last_bar(self): return True
        def set_account(self, a): self.acc = a
        def set_universe(self, u): self.univ = u
        def run_time(self, *a): pass
        def get_market_data_ex(self, *a, **k): return {"511260.SH": {"close": [135.8] * 25 + [136.0]}}
        def get_full_tick(self, codes): return {"511260.SH": {"lastPrice": 136.0}}

    ctx = _Ctx()
    mod.init(ctx)
    mod.run_executor_tick(ctx, trigger_source="unit_dryrun")
    assert calls == []


def test_phase2_bridge_state_order_reconcile_and_http_roundtrip(tmp_path) -> None:
    """验证 :8791 桥接的 /qmt/state、/qmt/order、/qmt/reconcile 与瞬态 HTTP 服务闭环。"""
    import threading
    import urllib.request
    from datetime import datetime
    from http.server import ThreadingHTTPServer
    from research.qmt_auto.qmt_local_bridge_stub import BJ_TZ

    today_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    bridge_dir = tmp_path / "qmt_bridge"
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "account_local.json").write_text('{"account_id": "TEST_ACCT_8791"}', encoding="utf-8")
    (bridge_dir / "qmt_runtime_config.json").write_text(
        '{"exclude_588_etf": true, "panic_mirror_mode": "PANIC_30_30_40", "max_single_order_yuan": 80000}',
        encoding="utf-8",
    )

    svc = QmtBridgeStateService(base_dir=bridge_dir, notify_fn=lambda c, t, b: {"ok": True})
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_http_handler(svc))
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/qmt/state?account_id=YOUR_QMT_ACCOUNT_ID", timeout=3.0) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        assert st["ok"] is True and st["account_id"] == "TEST_ACCT_8791"
        assert st["runtime_config"]["exclude_588_etf"] is True
        assert st["runtime_config"]["panic_mirror_mode"] == "PANIC_30_30_40"

        for route, body in (
            ("/qmt/state", {"account_id": "TEST_ACCT_8791", "lock_state": {"last_rebal_date": today_str, "locked_regime": "defensive"}, "oms_state": {"trade_date": today_str, "daily_order_count": 2}}),
            ("/qmt/order", {"trade_date": today_str, "order_remark": "AS_1", "code": "511260.SH", "side": "BUY", "status": "SUBMITTED", "filled_shares": 0}),
            ("/qmt/order", {"trade_date": today_str, "order_remark": "AS_1", "code": "511260.SH", "status": "SUBMITTED", "filled_shares": 0}),
            ("/qmt/reconcile", {"account_id": "TEST_ACCT_8791", "holdings": {"511260.SH": {"volume": 100}}, "target_codes": ["511260.SH", "159985.SZ"]}),
        ):
            req = urllib.request.Request(base + route, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                assert res["ok"] is True

        with urllib.request.urlopen(base + "/qmt/status?account_id=TEST_ACCT_8791", timeout=3.0) as resp:
            status_doc = json.loads(resp.read().decode("utf-8"))
        assert status_doc["today_orders_count"] == 1
        assert status_doc["lock_state"]["last_rebal_date"] == today_str
        assert status_doc["reconcile"]["aligned"] is False
        assert status_doc["reconcile"]["missing_targets"] == ["159985.SZ"]
    finally:
        server.shutdown()
        server.server_close()


def test_phase2_oms_state_roundtrip_deal_dedup_and_chase_cap() -> None:
    """验证 OMS 断点持久化/跨日清理、trade_id 成交去重、追单 +1.5% 上限保护及续锁生成。"""
    cfg = planner.KillSwitchConfig(max_single_order_yuan=200000.0)
    oms = planner.OmsOrderManager(cfg=cfg, cancel_timeout_sec=60.0, max_chase_retries=2, chase_ticks=20, max_chase_pct=0.015)
    oms.reset_for_new_day("2026-11-30")
    oms.register_intent({"code": "159985.SZ", "name": "豆粕ETF", "side": "BUY", "shares": 1000, "ref_price": 2.200, "limit_price": 2.228, "order_remark": "AS_261130_1_B159985_R0_X1"}, now_ts=100.0)
    oms.mark_submitted("AS_261130_1_B159985_R0_X1", "AS_261130_1_B159985_R0_X1", now_ts=100.0)
    oms.on_order_update({"m_strRemark": "AS_261130_1_B159985_R0_X1", "m_strOrderSysID": "S10", "m_nOrderStatus": 50})

    # +20 ticks -> 2.248 > 2.200 * 1.015 (2.233)，撤单后应停追 EXHAUSTED 而非破上限追买
    oms.collect_timeout_cancellations(now_ts=170.0)
    rec = oms.on_order_update({"m_strOrderSysID": "S10", "m_nOrderStatus": 54})
    assert rec["status"] == "EXHAUSTED" and "chase_cap_exceeded" in rec["last_error"]

    # trade_id 成交严格去重
    oms.register_intent({"code": "511260.SH", "name": "十年国债ETF", "side": "BUY", "shares": 200, "limit_price": 136.0, "order_remark": "AS_261130_1_B511260_R0_X2"}, now_ts=200.0)
    d1 = oms.on_deal_update({"m_strRemark": "AS_261130_1_B511260_R0_X2", "m_strTradeID": "TRD_99", "m_strInstrumentID": "511260", "m_nVolume": 100, "m_dPrice": 136.0})
    d2 = oms.on_deal_update({"m_strRemark": "AS_261130_1_B511260_R0_X2", "m_strTradeID": "TRD_99", "m_strInstrumentID": "511260", "m_nVolume": 100, "m_dPrice": 136.0})
    assert d1["duplicated"] is False and d2["duplicated"] is True
    assert oms.records_by_remark["AS_261130_1_B511260_R0_X2"]["filled_shares"] == 100

    # 状态序列化与同日恢复 / 跨日清零
    snap = oms.export_state()
    oms2 = planner.OmsOrderManager(cfg=cfg)
    assert oms2.load_state(snap, today_str="2026-11-30") is True
    assert "TRD_99" in oms2.seen_trade_ids and oms2.daily_order_count == 1
    assert oms2.load_state(snap, today_str="2026-12-01") is False
    assert oms2.daily_order_count == 0 and oms2.records_by_remark == {}

    lock_doc = planner.build_renewed_lock_state("2026-11-30", {"is_offensive": False, "panic_triggered": False}, {"511260.SH": {}})
    assert lock_doc["last_rebal_date"] == "2026-11-30" and lock_doc["target_codes"] == ["511260.SH"]


def test_phase2_live_executor_e2e_sell_first_recalc_cancel_chase_and_circuit_breaker(monkeypatch) -> None:
    """全流程实盘仿真：:8791恢复 -> 1_SELL先卖 -> 按回款算2_BUY -> 60s撤单追单 -> 成交回写&续锁 -> 错单熔断。"""
    import datetime as dt_mod

    mod = _load_executor_module()
    now_holder = {"ts": 1764470000.0}

    class _FakeDt(dt_mod.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt_mod.datetime.fromtimestamp(now_holder["ts"])

    pass_calls = []
    cancel_calls = []
    posted_routes = []
    broker_state = {
        "available": 0.0,
        "total_asset": 100000.0,
        "holdings": {"510300.SH": {"volume": 10000, "can_use": 10000, "open_price": 4.0}},
        "orders": [],
        "deals": [],
    }

    def _fake_trade_detail(acc, acct_type, dtype, *args):
        if dtype == "ACCOUNT":
            return [SimpleNamespace(m_dBalance=broker_state["total_asset"], m_dAvailable=broker_state["available"], m_dAssetBalance=broker_state["total_asset"])]
        if dtype == "POSITION":
            rows = []
            for qc, info in broker_state["holdings"].items():
                code6, exch = qc.split(".")
                rows.append(SimpleNamespace(m_strInstrumentID=code6, m_strExchangeID=exch, m_nVolume=info["volume"], m_nCanUseVolume=info["can_use"], m_dOpenPrice=info["open_price"], m_dLastPrice=info["open_price"]))
            return rows
        if dtype == "ORDER":
            return list(broker_state["orders"])
        if dtype == "DEAL":
            return list(broker_state["deals"])
        return []

    def _fake_http_get(url, timeout_sec=5.0):
        if "/qmt/state" in url:
            return 200, {"ok": True, "account_id": "TEST_LIVE_ACCT", "lock_state": {}, "oms_state": {}, "runtime_config": {"account_id": "TEST_LIVE_ACCT", "exclude_588_etf": True}}
        return 200, {
            "version": "AR4.8", "regime": "defensive", "is_offensive": False,
            "etf_radar": {"targets": [{"code": "159985", "ts_code": "159985.SZ", "name": "豆粕ETF", "ma20": 2.10, "live_price": 2.20, "basket_weight_pct": 100.0}], "universe": []},
        }

    def _fake_http_post(url, payload, timeout_sec=5.0):
        posted_routes.append((url.split("127.0.0.1:8791")[-1], payload))
        return 200, {"ok": True}

    def _fake_passorder(op, ot, acc, qc, prt, px, vol, stg, qt, remark, ctx):
        pass_calls.append({"op": op, "code": qc, "vol": vol, "px": px, "remark": remark})

    def _fake_cancel(sys_id, acc, atype, ctx):
        cancel_calls.append(sys_id)
        return True

    class _Ctx(object):
        do_back_test = False
        def is_last_bar(self): return True
        def set_account(self, a): pass
        def set_universe(self, u): pass
        def run_time(self, *a): pass
        def get_market_data_ex(self, *a, **k): return {"510300.SH": {"close": [4.0] * 25}, "159985.SZ": {"close": [2.10] * 24 + [2.20]}}
        def get_full_tick(self, codes): return {"510300.SH": {"lastPrice": 4.0}, "159985.SZ": {"lastPrice": 2.20}}

    monkeypatch.setattr(mod.datetime, "datetime", _FakeDt)
    monkeypatch.setattr(mod, "DRY_RUN", False)
    monkeypatch.setattr(mod, "ARM_LIVE_TRADING", True)
    monkeypatch.setattr(mod, "_is_trading_window", lambda: True)
    monkeypatch.setattr(mod, "_http_get_direct", _fake_http_get)
    monkeypatch.setattr(mod, "_http_post_direct", _fake_http_post)
    monkeypatch.setattr(mod, "get_trade_detail_data", _fake_trade_detail, raising=False)
    monkeypatch.setattr(mod, "passorder", _fake_passorder, raising=False)
    monkeypatch.setattr(mod, "cancel", _fake_cancel, raising=False)

    ctx = _Ctx()
    mod.init(ctx)
    assert mod.ACCOUNT_ID == "TEST_LIVE_ACCT" and mod.CFG.exclude_588_etf is True

    # Tick 1: 只允许先发 1_SELL 卖出 510300.SH，买单不得提前发出
    mod.run_executor_tick(ctx, trigger_source="t1")
    assert len(pass_calls) == 1 and pass_calls[0]["op"] == 24 and pass_calls[0]["code"] == "510300.SH"

    # 卖出全部成交 -> 资金真实回款至 40,000 元
    sell_remark = pass_calls[0]["remark"]
    broker_state["holdings"] = {}
    broker_state["available"] = 40000.0
    broker_state["orders"] = [SimpleNamespace(m_strRemark=sell_remark, m_strOrderSysID="SYS_S1", m_nBusinessVol=10000, m_nOrderStatus=56)]
    broker_state["deals"] = [SimpleNamespace(m_strRemark=sell_remark, m_strOrderSysID="SYS_S1", m_strTradeID="D_S1", m_strInstrumentID="510300", m_nVolume=10000, m_dPrice=4.0)]

    # Tick 2: 确认卖单终态后按真实 40,000 元计算并发送 2_BUY 买入 159985.SZ
    now_holder["ts"] += 15.0
    mod.run_executor_tick(ctx, trigger_source="t2")
    assert len(pass_calls) == 2 and pass_calls[1]["op"] == 23 and pass_calls[1]["code"] == "159985.SZ"
    buy_remark = pass_calls[1]["remark"]
    buy_vol = pass_calls[1]["vol"]
    assert buy_vol > 0 and buy_vol % 100 == 0

    # 买单挂单 65s 未成 -> Tick 3 触发 cancel()；模拟撤单回调后再发 _R1_ 追单
    broker_state["orders"].append(SimpleNamespace(m_strRemark=buy_remark, m_strOrderSysID="SYS_B1", m_nBusinessVol=0, m_nOrderStatus=50))
    now_holder["ts"] += 65.0
    mod.run_executor_tick(ctx, trigger_source="t3")
    assert cancel_calls == ["SYS_B1"]

    mod.order_callback(ctx, SimpleNamespace(m_strOrderSysID="SYS_B1", m_nBusinessVol=0, m_nOrderStatus=54))
    broker_state["orders"][-1] = SimpleNamespace(m_strRemark=buy_remark, m_strOrderSysID="SYS_B1", m_nBusinessVol=0, m_nOrderStatus=54)
    now_holder["ts"] += 10.0
    mod.run_executor_tick(ctx, trigger_source="t4")
    assert len(pass_calls) == 3 and "_R1_" in pass_calls[2]["remark"]

    # 追单成交 + 重复成交回调去重 -> 触发续锁 (/qmt/state lock_state) 与对账 (/qmt/reconcile)
    r1_remark = pass_calls[2]["remark"]
    deal_b1 = SimpleNamespace(m_strRemark=r1_remark, m_strOrderSysID="SYS_B2", m_strTradeID="D_B1", m_strInstrumentID="159985", m_nVolume=buy_vol, m_dPrice=2.203)
    mod.deal_callback(ctx, deal_b1)
    mod.deal_callback(ctx, deal_b1)
    broker_state["holdings"] = {"159985.SZ": {"volume": buy_vol, "can_use": 0, "open_price": 2.203}}
    broker_state["orders"].append(SimpleNamespace(m_strRemark=r1_remark, m_strOrderSysID="SYS_B2", m_nBusinessVol=buy_vol, m_nOrderStatus=56))
    now_holder["ts"] += 10.0
    mod.run_executor_tick(ctx, trigger_source="t5")

    assert any(route == "/qmt/state" and "lock_state" in pl for route, pl in posted_routes)
    assert any(
        route == "/qmt/reconcile" and pl.get("target_codes") == ["159985.SZ"] and "159985.SZ" in (pl.get("holdings") or {})
        for route, pl in posted_routes
    )
    fill_posts = [pl for route, pl in posted_routes if route == "/qmt/fill" and pl.get("trade_id") == "D_B1"]
    assert len(fill_posts) == 1

    # 连续 3 次柜台错单 -> 自动触发熔断开关 + 双通道故障告警
    for i in range(3):
        mod.orderError_callback(ctx, SimpleNamespace(orderCode="159985.SZ", userOrderId=f"ERR_{i}"), "permission_denied")
    assert mod.OMS.circuit_tripped is True
    assert any(route == "/qmt/alert/fault" for route, _ in posted_routes)


def test_open_gate_panic_only_standby_entry_hold_exit_and_cooldown() -> None:
    """验证 open_gate=panic_only / panic_or_offensive 的休眠、冰点入场豁免MA20、T+1锁仓、T+5/止损清仓与2日冷却。"""
    cfg = planner.KillSwitchConfig()
    radar_bal = {
        "version": "AR4.8",
        "regime": "balanced",
        "is_offensive": False,
        "etf_radar": {
            "panic_triggered": False,
            "targets": [{"ts_code": "511260.SH", "name": "十年国债ETF", "ma20": 135.9, "live_price": 136.0, "basket_weight_pct": 100.0}],
            "universe": [
                {"code": "159915", "name": "创业板ETF", "asset_class": "cn_broad", "ma20": 2.65, "above_ma20": False},
                {"code": "512100", "name": "中证1000ETF", "asset_class": "cn_broad", "ma20": 2.65, "above_ma20": False},
            ],
        },
    }
    sig_bal = planner.extract_signal_from_aistock(radar_bal, cfg=cfg, open_gate="panic_only")
    assert sig_bal["targets"] == {}
    rebal0, eff0, reason0 = planner.evaluate_rebalance_lock({}, "2026-12-01", sig_bal, {}, {"159915.SZ": 2.50}, open_gate="panic_only")
    assert rebal0 is False and eff0 == {} and reason0 == "panic_only_standby_cash"

    # 仅在 panic_or_offensive 下 balanced 同样空仓待命，转 offensive 才出击
    sig_po_bal = planner.extract_signal_from_aistock(radar_bal, cfg=cfg, open_gate="panic_or_offensive")
    assert sig_po_bal["targets"] == {}

    # 极端冰点触发：即使低于 MA20 仍允许买入 159915.SZ + 512100.SH 各 50%
    radar_panic = dict(radar_bal)
    radar_panic["etf_radar"] = dict(radar_bal["etf_radar"], panic_triggered=True)
    sig_panic = planner.extract_signal_from_aistock(radar_panic, cfg=cfg, open_gate="panic_only")
    assert sorted(sig_panic["targets"].keys()) == ["159915.SZ", "512100.SH"]
    assert sig_panic["targets"]["159915.SZ"]["entry_rule"] == "panic_rebound_30m"
    plan_entry = planner.build_rebalance_instructions(
        20000.0, 20000.0, {}, sig_panic["targets"], {"159915.SZ": 2.50, "512100.SH": 2.50},
        cfg=cfg, trade_date="2026-12-02", hard_ma20_gate=True,
    )
    assert len(plan_entry["immediate_buy_orders"]) == 2

    # T+1 /radar 变回 balanced(panic=False) -> 仍在 5 日窗口且未触发止损，必须继续锁仓持有
    lock_entry = planner.build_renewed_lock_state("2026-12-02", sig_panic, sig_panic["targets"])
    held = {
        "159915.SZ": {"volume": 3900, "can_use": 3900, "open_price": 2.50},
        "512100.SH": {"volume": 3900, "can_use": 3900, "open_price": 2.50},
    }
    rebal_t1, eff_t1, reason_t1 = planner.evaluate_rebalance_lock(
        lock_entry, "2026-12-03", sig_bal, held, {"159915.SZ": 2.52, "512100.SH": 2.51}, open_gate="panic_only"
    )
    assert rebal_t1 is False and set(eff_t1.keys()) == {"159915.SZ", "512100.SH"} and "panic_only_holding" in reason_t1

    # 触发 -6% 硬止损 -> 立刻解锁清仓回 100% 现金
    rebal_sl, eff_sl, reason_sl = planner.evaluate_rebalance_lock(
        lock_entry, "2026-12-03", sig_bal, held, {"159915.SZ": 2.33, "512100.SH": 2.34}, open_gate="panic_only"
    )
    assert rebal_sl is True and eff_sl == {} and "hard_stop" in reason_sl

    # 满 5 个交易日（12-02 -> 12-09 经过 5 个工作日）-> 清仓并记录冷却锁，T+1日内禁止重复入场
    rebal_t5, eff_t5, reason_t5 = planner.evaluate_rebalance_lock(
        lock_entry, "2026-12-09", sig_bal, held, {"159915.SZ": 2.55, "512100.SH": 2.55}, open_gate="panic_only"
    )
    assert rebal_t5 is True and eff_t5 == {} and "max_hold" in reason_t5
    lock_after_exit = planner.build_renewed_lock_state("2026-12-09", sig_bal, {}, prev_lock_state=lock_entry)
    assert lock_after_exit["last_panic_exit_date"] == "2026-12-09"
    rebal_cd, eff_cd, reason_cd = planner.evaluate_rebalance_lock(
        lock_after_exit, "2026-12-10", sig_panic, {}, {"159915.SZ": 2.50, "512100.SH": 2.50}, open_gate="panic_only"
    )
    assert rebal_cd is False and eff_cd == {} and reason_cd == "panic_only_cooldown_lock"


def test_phase2_executor_open_gate_panic_only_e2e(monkeypatch) -> None:
    """验证阶段二执行器在 open_gate=panic_only 下：平时空仓休眠、冰点豁免MA20买入、到期清仓并续写冷却锁。"""
    import datetime as dt_mod

    mod = _load_executor_module()
    now_holder = {"ts": 1796090000.0}  # 2026-12-01 工作日盘中

    class _FakeDt(dt_mod.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt_mod.datetime.fromtimestamp(now_holder["ts"])

    pass_calls = []
    posted = []
    radar_state = {
        "version": "AR4.8",
        "regime": "balanced",
        "is_offensive": False,
        "etf_radar": {
            "panic_triggered": False,
            "targets": [{"ts_code": "511260.SH", "name": "十年国债ETF", "ma20": 135.9, "live_price": 136.0, "basket_weight_pct": 100.0}],
            "universe": [
                {"code": "159915", "name": "创业板ETF", "asset_class": "cn_broad", "ma20": 2.65, "above_ma20": False},
                {"code": "512100", "name": "中证1000ETF", "asset_class": "cn_broad", "ma20": 2.65, "above_ma20": False},
            ],
        },
    }
    broker_state = {"available": 20000.0, "holdings": {}, "orders": [], "deals": []}

    persisted_lock = {}

    def _fake_get(url, timeout_sec=5.0):
        if "/qmt/state" in url:
            return 200, {"ok": True, "account_id": "8890729932", "lock_state": dict(persisted_lock), "oms_state": {}, "runtime_config": {"open_gate": "panic_only", "hard_ma20_gate": True}}
        if "/rebalance-plan" in url:
            return 200, {}
        return 200, radar_state

    def _fake_post(url, payload, timeout_sec=5.0):
        route = "/" + url.split(":8791/", 1)[-1].split(":8789/", 1)[-1]
        if route == "/qmt/state" and isinstance(payload.get("lock_state"), dict):
            persisted_lock.clear()
            persisted_lock.update(payload["lock_state"])
        posted.append((route, payload))
        return 200, {"ok": True}

    def _fake_detail(acct, atype, dtype):
        if dtype == "ACCOUNT":
            return [SimpleNamespace(m_dBalance=20000.0, m_dAvailable=broker_state["available"], m_dAssetBalance=20000.0)]
        if dtype == "POSITION":
            return [SimpleNamespace(m_strInstrumentID=k.split(".")[0], m_strInstrumentName=k, m_nVolume=v["volume"], m_nCanUseVolume=v["can_use"], m_dOpenPrice=v["open_price"], m_dLastPrice=2.50) for k, v in broker_state["holdings"].items()]
        return broker_state["orders"] if dtype == "ORDER" else broker_state["deals"]

    def _fake_pass(op, ot, acct, code, pt, lp, shares, sn, qt, remark, ctx):
        pass_calls.append({"op": op, "code": code, "shares": shares, "remark": remark})

    class _Ctx(object):
        do_back_test = False
        def is_last_bar(self): return True
        def set_account(self, a): pass
        def set_universe(self, u): pass
        def run_time(self, *a): pass
        def get_market_data_ex(self, *a, **k): return {"159915.SZ": {"close": [2.65] * 25}, "512100.SH": {"close": [2.65] * 25}}
        def get_full_tick(self, codes): return {"159915.SZ": {"lastPrice": 2.50}, "512100.SH": {"lastPrice": 2.50}}

    monkeypatch.setattr(mod.datetime, "datetime", _FakeDt)
    monkeypatch.setattr(mod, "DRY_RUN", False)
    monkeypatch.setattr(mod, "ARM_LIVE_TRADING", True)
    monkeypatch.setattr(mod, "_is_trading_window", lambda: True)
    monkeypatch.setattr(mod, "_http_get_direct", _fake_get)
    monkeypatch.setattr(mod, "_http_post_direct", _fake_post)
    monkeypatch.setattr(mod, "get_trade_detail_data", _fake_detail, raising=False)
    monkeypatch.setattr(mod, "passorder", _fake_pass, raising=False)

    ctx = _Ctx()
    mod.init(ctx)
    assert mod.CFG.open_gate == "panic_only"

    # 1. balanced 下保持 100% 空仓休眠，上报 standby_cash 心跳
    mod.run_executor_tick(ctx, trigger_source="standby")
    assert pass_calls == []
    hbs = [pl for r, pl in posted if r == "/qmt/heartbeat"]
    assert hbs and hbs[-1]["status"] == "standby_cash" and "open_gate=panic_only" in hbs[-1]["detail"]

    # 2. 次日触发冰点 30m -> 豁免 MA20 硬拦截买入 159915.SZ + 512100.SH
    now_holder["ts"] += 86400.0
    radar_state["etf_radar"]["panic_triggered"] = True
    mod.run_executor_tick(ctx, trigger_source="panic_entry")
    assert len(pass_calls) == 2 and sorted([c["code"] for c in pass_calls]) == ["159915.SZ", "512100.SH"]

    # 模拟买入成交并跨 5 个工作日（+7 自然日 = +5 工作日）后到期清仓回 100% 现金
    buy_remarks = {c["remark"] for c in pass_calls if c["op"] == 23}
    broker_state["holdings"] = {
        "159915.SZ": {"volume": 3900, "can_use": 3900, "open_price": 2.50},
        "512100.SH": {"volume": 3900, "can_use": 3900, "open_price": 2.50},
    }
    broker_state["orders"] = [SimpleNamespace(m_strRemark=r, m_strOrderSysID=f"B_{i}", m_nBusinessVol=3900, m_nOrderStatus=56) for i, r in enumerate(buy_remarks)]
    now_holder["ts"] += 15.0
    mod.run_executor_tick(ctx, trigger_source="sync_buy_done")
    assert persisted_lock.get("last_rebal_date") == "2026-12-02" and persisted_lock.get("locked_mode") == "panic"
    now_holder["ts"] += 7 * 86400.0
    radar_state["etf_radar"]["panic_triggered"] = False
    mod.run_executor_tick(ctx, trigger_source="panic_exit")
    sells = [c for c in pass_calls if c["op"] == 24]
    assert len(sells) == 2
    sell_remarks = {c["remark"] for c in sells}
    broker_state["holdings"] = {}
    broker_state["orders"] = [SimpleNamespace(m_strRemark=r, m_strOrderSysID=f"S_{i}", m_nBusinessVol=3900, m_nOrderStatus=56) for i, r in enumerate(sell_remarks)]
    now_holder["ts"] += 15.0
    mod.run_executor_tick(ctx, trigger_source="confirm_cash_exit")
    lock_posts = [pl["lock_state"] for r, pl in posted if r == "/qmt/state" and "lock_state" in pl]
    assert lock_posts and lock_posts[-1]["target_codes"] == [] and lock_posts[-1]["last_panic_exit_date"] == "2026-12-09"


def test_panic_only_native_zero_socket_zero_fileread_and_e2e(monkeypatch, tmp_path) -> None:
    """严格 AST 审计纯内置执行器：零网络(urllib/socket/http)、零 open('r*') 读盘、GBK 兼容、实盘冰点完整闭环。"""
    import ast
    import datetime as dt_mod
    import importlib.util
    import subprocess
    import pandas as pd

    native_path = Path(__file__).resolve().parent / "qmt_panic_only_native.py"
    raw = native_path.read_bytes()
    assert raw.startswith(b"#coding:gbk")
    text = raw.decode("gbk", errors="strict")

    tree = ast.parse(text)
    imported = set()
    read_open_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            mode_arg = node.args[1].value if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) else "r"
            if "w" not in str(mode_arg) and "a" not in str(mode_arg):
                read_open_calls += 1

    assert not (imported & {"urllib", "socket", "http", "requests", "xtquant"}), f"发现违禁网络/xtquant模块: {imported}"
    assert read_open_calls == 0, "QMT v2.1.19 禁止任何 open('r*') 读盘调用"

    if QMT_PYTHONW.is_file():
        res = subprocess.run([str(QMT_PYTHONW), "-m", "py_compile", str(native_path)], capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, f"QMT pythonw 编译失败: {res.stderr}"

    spec = importlib.util.spec_from_file_location("qmt_panic_only_native_test", native_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.DRY_RUN is True and mod.ARM_LIVE_TRADING is False

    now_holder = {"ts": 1796090000.0}  # 2026-12-01 09:53 工作日

    class _FakeDt(dt_mod.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt_mod.datetime.fromtimestamp(now_holder["ts"])

    pass_calls = []
    broker_state = {"available": 20000.0, "holdings": {}, "orders": [], "deals": []}
    breadth_ctrl = {"t1_above": 30, "cur_above": 30}  # 30/60 = 50%

    def _fake_detail(acct, atype, dtype):
        if dtype == "ACCOUNT":
            return [SimpleNamespace(m_dBalance=20000.0, m_dAvailable=broker_state["available"], m_dAssetBalance=20000.0)]
        if dtype == "POSITION":
            return [SimpleNamespace(m_strInstrumentID=k.split(".")[0], m_strExchangeID=k.split(".")[1], m_nVolume=v["volume"], m_nCanUseVolume=v["can_use"], m_dOpenPrice=v["open_price"], m_dLastPrice=v.get("last_price", 2.50)) for k, v in broker_state["holdings"].items()]
        return broker_state["orders"] if dtype == "ORDER" else broker_state["deals"]

    def _fake_pass(op, ot, acct, code, pt, lp, shares, sn, qt, remark, ctx):
        pass_calls.append({"op": op, "code": code, "shares": shares, "remark": remark})

    tick_ctrl = {"cyb": 1.0, "zz1000": 1.0, "etf_px": 2.50}

    class _Ctx(object):
        do_back_test = False
        def is_last_bar(self): return True
        def set_account(self, a): pass
        def set_universe(self, u): pass
        def run_time(self, *a): pass
        def get_stock_list_in_sector(self, name): return [f"{600000+i}.SH" for i in range(60)]
        def get_market_data_ex(self, fields, stock_code=None, period="1d", count=25, **kw):
            if period == "30m":
                return {c: pd.DataFrame({"open": [2000.0], "close": [2030.0]}) for c in (stock_code or [])}
            out = {}
            for idx_i, c in enumerate(stock_code or []):
                t1_c = 12.0 if idx_i < breadth_ctrl["t1_above"] else 8.0
                cur_c = 12.0 if idx_i < breadth_ctrl["cur_above"] else 8.0
                out[c] = pd.DataFrame({"close": [10.0] * 21 + [t1_c, cur_c]}, index=[f"202611{i:02d}" for i in range(1, 23)] + [dt_mod.datetime.fromtimestamp(now_holder["ts"]).strftime("%Y%m%d")])
            return out
        def get_full_tick(self, codes):
            return {
                "399006.SZ": {"lastPrice": 100.0 * (1.0 + tick_ctrl["cyb"] / 100.0), "lastClose": 100.0},
                "000852.SH": {"lastPrice": 100.0 * (1.0 + tick_ctrl["zz1000"] / 100.0), "lastClose": 100.0},
                "159915.SZ": {"lastPrice": tick_ctrl["etf_px"]},
                "512100.SH": {"lastPrice": tick_ctrl["etf_px"]},
            }

    hb_file = tmp_path / "hb.json"
    snap_file = tmp_path / "snap.json"
    monkeypatch.setattr(mod.datetime, "datetime", _FakeDt)
    monkeypatch.setattr(mod, "ACCOUNT_ID", "8890729932")
    monkeypatch.setattr(mod, "DRY_RUN", False)
    monkeypatch.setattr(mod, "ARM_LIVE_TRADING", True)
    monkeypatch.setattr(mod, "HEARTBEAT_FILE", str(hb_file))
    monkeypatch.setattr(mod, "SNAPSHOT_FILE", str(snap_file))
    monkeypatch.setattr(mod, "get_trade_detail_data", _fake_detail, raising=False)
    monkeypatch.setattr(mod, "passorder", _fake_pass, raising=False)

    ctx = _Ctx()
    mod.init(ctx)

    # 1. 正常市宽度 50% (>18%) -> 100% 空仓休眠，仅写出 standby_cash 心跳
    mod.run_native_tick(ctx, trigger_source="t1")
    assert pass_calls == []
    hb_doc = json.loads(hb_file.read_text(encoding="utf-8"))
    assert hb_doc["status"] == "standby_cash" and hb_doc["balance"] == 20000.0

    # 2. 次日 10:35 T-1 宽度 10% (<=18%) + 双创 30m 双阳均涨 +1.0% -> 自动买入 159915.SZ + 512100.SH
    now_holder["ts"] += 86400.0 + 3000.0  # ~10:43
    breadth_ctrl["t1_above"] = 6
    breadth_ctrl["cur_above"] = 6
    mod.run_native_tick(ctx, trigger_source="t2_panic")
    assert len(pass_calls) == 2 and sorted([c["code"] for c in pass_calls]) == ["159915.SZ", "512100.SH"]

    # 3. 持仓次日触发宽度回升 >=38% -> 清仓回 100% 现金并入冷却
    broker_state["holdings"] = {
        "159915.SZ": {"volume": 4000, "can_use": 4000, "open_price": 2.50, "last_price": 2.55},
        "512100.SH": {"volume": 3900, "can_use": 3900, "open_price": 2.50, "last_price": 2.55},
    }
    now_holder["ts"] += 86400.0
    breadth_ctrl["cur_above"] = 25  # 25/60 = 41.7% >= 38%
    mod.run_native_tick(ctx, trigger_source="t3_exit")
    assert len([c for c in pass_calls if c["op"] == 24]) == 2


