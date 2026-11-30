# -*- coding: utf-8 -*-
"""AR4.8 三项 P0 对齐修复隔离单测：
- P0-1: 冰点 30m 未闭合 bar 过滤、移除 +0.50% 旧日线旁路、盘中巡检放行冰点白盒个股买单；
- P0-2: 进攻期个股持久化持仓账本（掉出买点池不洗出、balanced 不强清、日收 -10% 硬止损/追踪/ERP/防守/满60日退出）；
- P0-3: AR1 五态滞回状态机（N=2 快防守 / N=3 稳进攻 / 极端恐慌 / 极端进攻）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from services.g3.market_regime_gate import compute_ar1_five_state_from_series
from services.g3.offensive_positions import (
    evaluate_offensive_positions_state,
    save_offensive_positions,
)
from services.mining import panic_rebound_monitor as prm
from services.mining.ar3_rebalance_compiler import compile_ar3_rebalance_plan

BJ_TZ = timezone(timedelta(hours=8))


def test_p0_1_panic_30m_blocks_unclosed_bar_and_old_050_bypass():
    """P0-1: 10:15 时未闭合的 10:30 bar 必须忽略；盘中 +0.60% 绝不能绕过 30m 门禁触发。"""
    bars = {
        "sz399006": [
            ("2026-11-25", "15:00", 2000.0, 2000.0),
            ("2026-11-26", "10:00", 2005.0, 2025.0),
            ("2026-11-26", "10:30", 2010.0, 2030.0),  # +1.5% 阳线，但 10:15 时未闭合
        ],
        "sh000852": [
            ("2026-11-25", "15:00", 6000.0, 6000.0),
            ("2026-11-26", "10:00", 6010.0, 6060.0),
            ("2026-11-26", "10:30", 6020.0, 6090.0),  # +1.5% 阳线，但 10:15 时未闭合
        ],
    }

    # 10:15：10:30 bar 未闭合 -> 不触发
    res_1015 = prm._evaluate_live_30m_confirmation(
        "2026-11-26",
        None,
        None,
        now_bj=datetime(2026, 11, 26, 10, 15, 0, tzinfo=BJ_TZ),
        bars_fetcher=lambda sym, _cnt: bars[sym],
    )
    assert res_1015["available"] is True
    assert res_1015["triggered_30m"] is False

    # 10:30：10:30 bar 正式闭合 -> 触发
    res_1030 = prm._evaluate_live_30m_confirmation(
        "2026-11-26",
        None,
        None,
        now_bj=datetime(2026, 11, 26, 10, 30, 0, tzinfo=BJ_TZ),
        bars_fetcher=lambda sym, _cnt: bars[sym],
    )
    assert res_1030["triggered_30m"] is True
    assert res_1030["trigger_30m_hm"] == "10:30"

    # 盘中 10:15 虽实时 ETF 均涨 +1.5%，但 m30 未触发时，旧 +0.50% 规则不得旁路触发
    with (
        patch.object(prm, "_fetch_latest_pair_index_chg_from_ch", return_value={
            "399006.SZ": {"date": "2026-11-25", "close": 2000.0, "change_pct": -2.0},
            "000852.SH": {"date": "2026-11-25", "close": 6000.0, "change_pct": -2.0},
        }),
        patch.object(prm, "_evaluate_live_30m_confirmation", return_value=res_1015),
    ):
        sig = prm.evaluate_panic_rebound_signal(
            market_gate={"sources": {"breadth": {"above_ma20_pct": 10.0}}},
            etf_quote_fetcher=lambda _c: {
                "159915": {"price": 2.10, "change_pct": 1.50},
                "512100": {"price": 2.20, "change_pct": 1.50},
            },
            now_bj=datetime(2026, 11, 26, 10, 15, 0, tzinfo=BJ_TZ),
        )
    assert sig["triggered"] is False
    assert sig["status"] == "ARMED_WAITING_REVERSAL"

    # 离线/盘后回退模式：+0.60%（< +0.80%）不得再触发
    sig_060 = prm.evaluate_panic_rebound_signal(
        market_gate={"sources": {"breadth": {"above_ma20_pct": 10.0}}},
        index_chg_fetcher=lambda: {
            "399006.SZ": {"date": "2026-11-26", "close": 2012.0, "change_pct": 0.60},
            "000852.SH": {"date": "2026-11-26", "close": 6036.0, "change_pct": 0.60},
        },
        etf_quote_fetcher=lambda _c: {},
    )
    assert sig_060["triggered"] is False


def test_p0_2_offensive_positions_trend_hold_and_five_exits(tmp_path: Path):
    """P0-2: 进攻期持仓掉出买点榜 & 切 balanced 均不强清；仅 5 类日收盘规则触发退出。"""
    save_offensive_positions(
        {
            "schema": "ar48_offensive_positions/1",
            "account_id": "acct1",
            "positions": {
                "600519": {
                    "code": "600519",
                    "name": "测试龙头",
                    "entry_date": "2026-10-10",
                    "entry_price": 100.0,
                    "peak_close": 130.0,
                    "last_close": 125.0,
                    "last_close_date": "2026-11-27",
                    "status": "open",
                }
            },
        },
        base_dir=tmp_path,
    )
    holdings = [{"code": "600519", "name": "测试龙头", "shares": 100, "available_quantity": 100, "current_price": 126.0, "cost_price": 100.0, "is_etf": False}]
    daily_ok = {"600519": [("2026-10-10", 102.0), ("2026-11-20", 130.0), ("2026-11-27", 125.0)]}

    # 1. balanced 平衡期 + 掉出 F2A/F3A 买点池：仍应 HOLD_OFFENSIVE（不强清！）
    st_bal = evaluate_offensive_positions_state(
        holdings=holdings,
        live_prices={"600519": 126.0},
        regime="balanced",
        erp_pct=5.8,
        candidate_pool_codes=[],
        now_bj=datetime(2026, 11, 30, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        daily_closes_by_code=daily_ok,
    )
    assert "600519" in st_bal["hold_codes"]
    assert st_bal["positions"]["600519"]["action"] == "HOLD_OFFENSIVE"
    assert st_bal["positions"]["600519"]["trail_stop_price"] == 117.0  # 130 * 0.90

    # 2. 日收盘自峰值 130 回撤 -10.77% 到 116 -> EXIT_TRAILING_STOP
    daily_trail = {"600519": [("2026-10-10", 102.0), ("2026-11-20", 130.0), ("2026-11-27", 116.0)]}
    st_tr = evaluate_offensive_positions_state(
        holdings=holdings,
        live_prices={"600519": 116.0},
        regime="offensive",
        erp_pct=5.8,
        now_bj=datetime(2026, 11, 30, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        daily_closes_by_code=daily_trail,
    )
    assert st_tr["exit_signals"]["600519"]["action"] == "EXIT_TRAILING_STOP"
    assert st_tr["exit_signals"]["600519"]["bypass_floor_guard"] is True

    # 3. ERP < 5.0% -> EXIT_ERP_OVERHEAT
    st_erp = evaluate_offensive_positions_state(
        holdings=holdings,
        live_prices={"600519": 126.0},
        regime="offensive",
        erp_pct=4.85,
        now_bj=datetime(2026, 11, 30, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        daily_closes_by_code=daily_ok,
    )
    assert st_erp["exit_signals"]["600519"]["action"] == "EXIT_ERP_OVERHEAT"

    # 4. defensive -> EXIT_REGIME_DEFENSIVE
    st_def = evaluate_offensive_positions_state(
        holdings=holdings,
        live_prices={"600519": 126.0},
        regime="defensive",
        erp_pct=5.8,
        now_bj=datetime(2026, 11, 30, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        daily_closes_by_code=daily_ok,
    )
    assert st_def["exit_signals"]["600519"]["action"] == "EXIT_REGIME_DEFENSIVE"

    # 5. 端到端接入 compile_ar3_rebalance_plan：balanced 下保留 600519 不生成卖单
    ov = {
        "accounts": [{
            "account_id": "acct1",
            "label": "acct1",
            "capital": {"total_assets": 100000.0, "available_cash": 87400.0, "market_value": 12600.0},
            "holdings": [{
                "code": "600519", "name": "测试龙头", "quantity": 100, "available_quantity": 100,
                "current_price": 126.0, "cost_price": 100.0, "market_value": 12600.0,
            }],
        }]
    }
    radar = {
        "regime": "balanced",
        "is_offensive": False,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 50},
        "etf_radar": {"panic_triggered": False, "targets": [{"code": "511260", "name": "十年国债", "close": 136.0, "ma20": 135.0, "basket_weight_pct": 100.0}]},
        "stock_radar": {"available": True, "is_panic_ab_active": False, "exec_queue": [], "f2a_candidates": [], "f3a_candidates": []},
        "macro_dashboard": {"erp_pct": 5.8},
    }
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value={"600519": {"price": 126.0}, "511260": {"price": 136.0}}):
        plan = compile_ar3_rebalance_plan(
            market_gate={"regime": "balanced", "regime_label": "横盘平衡", "sources": {"breadth": {"above_ma20_pct": 42.0}}},
            account_id="acct1",
            persist=False,
            accounts_overview=ov,
            ar3_radar=radar,
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 11, 30, 10, 0, 0, tzinfo=BJ_TZ),
        )
    assert all(s["code"] != "600519" for s in plan["sell_orders"])
    assert any(t["code"] == "600519" and t["entry_rule"] == "offensive_trend_hold" for t in plan["target_allocation"])


def test_p0_3_ar1_five_state_machine_hysteresis():
    """P0-3: 验证 AR1 五态滞回（N=2 快防守 / N=3 稳进攻 / extreme_panic / extreme_offensive）。"""
    base = datetime(2026, 9, 1)
    # 构造 25 个交易日平稳基线（breadth=45%, close=3500 -> balanced）
    rows = [
        {"trade_date": (base + timedelta(days=i)).strftime("%Y-%m-%d"), "idx_close": 3500.0, "above_ma20_pct": 45.0, "total_amt": 1.0e12}
        for i in range(25)
    ]
    assert compute_ar1_five_state_from_series(rows)["phase_5"] == "balanced"

    # 仅 1 日 raw_def (breadth=28% < 30% 但 >= 25%) -> N=2 未满仍为 balanced
    r1 = rows + [{"trade_date": "2026-09-26", "idx_close": 3480.0, "above_ma20_pct": 28.0, "total_amt": 1.0e12}]
    assert compute_ar1_five_state_from_series(r1)["phase_5"] == "balanced"

    # 连续 2 日 raw_def -> 立即切 defensive；若次日 <= 18% -> extreme_panic
    r2 = r1 + [{"trade_date": "2026-09-27", "idx_close": 3450.0, "above_ma20_pct": 26.0, "total_amt": 1.0e12}]
    assert compute_ar1_five_state_from_series(r2)["phase_5"] == "defensive"
    r2_panic = r1 + [{"trade_date": "2026-09-27", "idx_close": 3400.0, "above_ma20_pct": 16.5, "total_amt": 1.0e12}]
    assert compute_ar1_five_state_from_series(r2_panic)["phase_5"] == "extreme_panic"

    # 连续 2 日 raw_off -> N=3 未满仍为 balanced；连续 3 日 -> offensive；放量高潮 -> extreme_offensive
    o2 = rows + [
        {"trade_date": "2026-09-26", "idx_close": 3580.0, "above_ma20_pct": 60.0, "total_amt": 1.1e12},
        {"trade_date": "2026-09-27", "idx_close": 3600.0, "above_ma20_pct": 62.0, "total_amt": 1.1e12},
    ]
    assert compute_ar1_five_state_from_series(o2)["phase_5"] == "balanced"
    o3 = o2 + [{"trade_date": "2026-09-28", "idx_close": 3620.0, "above_ma20_pct": 65.0, "total_amt": 1.1e12}]
    assert compute_ar1_five_state_from_series(o3)["phase_5"] == "offensive"
    o3_ext = o2 + [{"trade_date": "2026-09-28", "idx_close": 3750.0, "above_ma20_pct": 78.0, "total_amt": 1.4e12}]
    assert compute_ar1_five_state_from_series(o3_ext)["phase_5"] == "extreme_offensive"


def test_p1_7_etf_5day_lock_auto_renew_and_offensive_coverage(tmp_path: Path):
    """#7: 满 5 个交易日自动续写 etf_rebal_lock.json，且进攻期宽基 ETF 同样受 5 日锁保护。"""
    import json

    lock_fp = tmp_path / "etf_rebal_lock.json"
    # 1. 构造 2026-11-26 建锁（5 交易日后 2026-12-03 到期）
    lock_fp.write_text(
        json.dumps({
            "schema": "ar48_etf_rebal_lock/1",
            "account_id": "acct1",
            "last_rebal_date": "2026-11-26",
            "locked_regime": "offensive",
            "rebal_every_days": 5,
            "next_scheduled_rebal_date": "2026-12-03",
        }),
        encoding="utf-8",
    )
    ov_off = {
        "accounts": [{
            "account_id": "acct1",
            "label": "acct1",
            "capital": {"total_assets": 100000.0, "available_cash": 50000.0, "market_value": 50000.0},
            "holdings": [{
                "code": "510300", "name": "沪深300ETF", "quantity": 10000, "available_quantity": 10000,
                "current_price": 5.0, "cost_price": 4.9, "market_value": 50000.0,
            }],
        }]
    }
    radar_off = {
        "regime": "offensive",
        "is_offensive": True,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 50},
        "etf_radar": {
            "panic_triggered": False,
            "universe": [
                {"code": "510300", "name": "沪深300ETF", "asset_class": "cn_broad", "close": 5.0, "ma20": 4.9},
                {"code": "159915", "name": "创业板ETF", "asset_class": "cn_broad", "close": 2.5, "ma20": 2.4},
            ],
            "targets": [{"code": "159915", "name": "创业板ETF", "asset_class": "cn_broad", "close": 2.5, "ma20": 2.4, "basket_weight_pct": 100.0}],
        },
        "stock_radar": {"available": True, "is_panic_ab_active": False, "exec_queue": [], "f2a_candidates": [], "f3a_candidates": []},
    }
    quotes = {"510300": {"price": 5.0}, "159915": {"price": 2.5}}

    # 1a. 2026-12-01（第 3 交易日 < 5）：进攻期宽基 510300 应被锁定不卖出换仓 159915
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value=quotes):
        plan_locked = compile_ar3_rebalance_plan(
            market_gate={"regime": "offensive", "regime_label": "主升进攻", "sources": {"breadth": {"above_ma20_pct": 65.0}}},
            account_id="acct1",
            persist=True,
            accounts_overview=ov_off,
            ar3_radar=radar_off,
            base_dir=tmp_path / "plans",
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 12, 1, 10, 0, 0, tzinfo=BJ_TZ),
        )
    assert all(s["code"] != "510300" for s in plan_locked["sell_orders"])
    assert json.loads(lock_fp.read_text(encoding="utf-8"))["last_rebal_date"] == "2026-11-26"

    # 1b. 2026-12-03（满第 5 交易日）：解锁重评为 159915 并自动续锁至 2026-12-10
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value=quotes):
        plan_renew = compile_ar3_rebalance_plan(
            market_gate={"regime": "offensive", "regime_label": "主升进攻", "sources": {"breadth": {"above_ma20_pct": 65.0}}},
            account_id="acct1",
            persist=True,
            accounts_overview=ov_off,
            ar3_radar=radar_off,
            base_dir=tmp_path / "plans",
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 12, 3, 10, 0, 0, tzinfo=BJ_TZ),
        )
    assert any(s["code"] == "510300" for s in plan_renew["sell_orders"])
    renewed = json.loads(lock_fp.read_text(encoding="utf-8"))
    assert renewed["last_rebal_date"] == "2026-12-03"
    assert renewed["next_scheduled_rebal_date"] == "2026-12-10"
    assert renewed["locked_codes"] == ["159915"]


def test_p1_8c_defensive_etf_intraday_below_ma20_warns_without_hard_block(tmp_path: Path):
    """#8c: T-1 已确认站上 MA20 的防守 ETF，盘中瞬时略低于 MA20 仅软提醒而不硬拦截买入。"""
    from services.g3 import acct1_intraday_advisor as adv

    ov = {
        "accounts": [{
            "account_id": "acct1",
            "label": "acct1",
            "funds": {"total_assets": 100000.0, "available": 50000.0, "market_value": 50000.0},
            "holdings": [],
        }]
    }
    radar = {
        "regime": "defensive",
        "is_offensive": False,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 50},
        "etf_radar": {
            "panic_triggered": False,
            "universe": [{"code": "512890", "name": "红利低波", "asset_class": "cn_dividend", "close": 1.26, "ma20": 1.25}],
            "targets": [{"code": "512890", "name": "红利低波", "asset_class": "cn_dividend", "close": 1.26, "ma20": 1.25, "basket_weight_pct": 100.0}],
        },
        "stock_radar": {"available": True, "is_panic_ab_active": False, "exec_queue": [], "f2a_candidates": [], "f3a_candidates": []},
    }
    # 盘中微跌至 1.245（< MA20 1.250）仍应放行（不被 etf_below_ma20 或 below_min_buy 拦截）
    r = adv.run_acct1_advisor(
        mode="intraday",
        dry_run=True,
        now_bj=datetime(2026, 11, 30, 10, 20, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        overview_override=ov,
        radar_override=radar,
        quotes_override={"512890": {"price": 1.245, "change_pct": -0.8}},
    )
    buys = [o for o in r.get("pushed") or [] if o["side"] == "BUY" and o["code"] == "512890"]
    assert len(buys) == 1
    assert not any(
        s["code"] == "512890" and ("etf_below_ma20" in s["reason"] or "below_min_buy" in s["reason"])
        for s in (r.get("skipped") or [])
    )
