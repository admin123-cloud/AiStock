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
