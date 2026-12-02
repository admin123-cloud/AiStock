# -*- coding: utf-8 -*-
"""AR4.6 跨日 T+1 自动解冻与冰点战役跨日持久化（B 档退出纪律）单元测试。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from services.g3.panic_campaign import (
    evaluate_panic_campaign_state,
    save_active_panic_campaign,
)
from services.mining.ar3_rebalance_compiler import (
    _extract_account_snapshot,
    compile_ar3_rebalance_plan,
)

BJ_TZ = timezone(timedelta(hours=8))


def _sample_overview(*, generated_at: str, avail_stocks: int = 0, today_locked: int = 0) -> dict:
    return {
        "accounts": [
            {
                "account_id": "acct1",
                "label": "广发证券-曾*",
                "generated_at": generated_at,
                "funds": {
                    "total_assets": 101183.16,
                    "available": 2167.26,
                    "market_value": 98915.90,
                },
                "holdings": [
                    {
                        "code": "511260",
                        "name": "十年国债",
                        "quantity": 200,
                        "available_quantity": 200,
                        "current_price": 135.926,
                        "cost_price": 136.115,
                        "market_value": 27185.20,
                    },
                    {
                        "code": "512890",
                        "name": "红利低波",
                        "quantity": 20700,
                        "available_quantity": 20700,
                        "current_price": 1.261,
                        "cost_price": 1.269,
                        "market_value": 26102.70,
                    },
                    {
                        "code": "600801",
                        "name": "华新建材",
                        "quantity": 400,
                        "available_quantity": avail_stocks,
                        "today_locked_shares": today_locked,
                        "current_price": 27.20,
                        "cost_price": 27.188,
                        "market_value": 10880.00,
                    },
                    {
                        "code": "000711",
                        "name": "京蓝科技",
                        "quantity": 2900,
                        "available_quantity": avail_stocks,
                        "current_price": 4.12,
                        "cost_price": 4.272,
                        "market_value": 11948.00,
                    },
                    {
                        "code": "301606",
                        "name": "绿联科技",
                        "quantity": 200,
                        "available_quantity": avail_stocks,
                        "current_price": 62.10,
                        "cost_price": 62.406,
                        "market_value": 12420.00,
                    },
                    {
                        "code": "301697",
                        "name": "贝特利",
                        "quantity": 400,
                        "available_quantity": avail_stocks,
                        "current_price": 25.95,
                        "cost_price": 26.043,
                        "market_value": 10380.00,
                    },
                ],
                "fills": [],
            }
        ]
    }


def _sample_radar() -> dict:
    return {
        "regime": "defensive",
        "is_offensive": False,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 50},
        "etf_radar": {
            "panic_triggered": False,
            "targets": [
                {"code": "511260", "name": "十年国债", "basket_weight_pct": 73.5, "close": 135.926, "ma20": 135.80},
                {"code": "512890", "name": "红利低波", "basket_weight_pct": 26.5, "close": 1.261, "ma20": 1.245},
            ],
        },
        "stock_radar": {
            "available": True,
            "is_panic_ab_active": False,
            "f2a_candidates": [],
            "f3a_candidates": [],
            "exec_queue": [],
        },
    }


def _seed_campaign(tmp_path: Path) -> None:
    save_active_panic_campaign(
        {
            "schema": "ar46_panic_campaign/1",
            "account_id": "acct1",
            "status": "active",
            "entry_date": "2026-11-26",
            "max_hold_trading_days": 5,
            "cooldown_trading_days": 6,
            "positions": {
                "600801": {"code": "600801", "name": "华新建材", "entry_price": 27.188, "shares": 400, "peak_price": 27.20, "screening_violation": False},
                "301606": {"code": "301606", "name": "绿联科技", "entry_price": 62.406, "shares": 200, "peak_price": 62.406, "screening_violation": False},
                "301697": {"code": "301697", "name": "贝特利", "entry_price": 26.043, "shares": 400, "peak_price": 26.043, "screening_violation": False},
                "000711": {
                    "code": "000711",
                    "name": "京蓝科技",
                    "entry_price": 4.272,
                    "shares": 2900,
                    "peak_price": 4.272,
                    "screening_violation": True,
                    "violation_note": "排雷黄灯 2/5 + 近12个月刚摘帽",
                },
            },
        },
        base_dir=tmp_path,
    )


def test_prev_day_snapshot_auto_unlocks_t1_but_preserves_today_buys():
    # 昨日 15:56 快照（2026-11-26T07:56:12Z），在今日 2026-11-27 应自动推算 T+1 解冻，但今日新买 100 股保持锁仓
    ov = _sample_overview(generated_at="2026-11-26T07:56:12+00:00", avail_stocks=0, today_locked=100)
    acct = _extract_account_snapshot(ov, account_id="acct1", today_str="2026-11-27")
    assert acct["snapshot_stale_prev_day"] is True
    assert acct["t1_inferred_unlocked_count"] == 4
    by_code = {h["code"]: h for h in acct["holdings"]}
    assert by_code["600801"]["available_shares"] == 300  # 400 - 今日新买锁仓 100
    assert by_code["000711"]["available_shares"] == 2900
    assert by_code["000711"]["t1_inferred_unlocked"] is True


def test_same_day_snapshot_respects_broker_t1_lock():
    # 今日快照若券商明确返回 available_quantity=0，不应被错误解冻
    ov = _sample_overview(generated_at="2026-11-27T01:40:00+00:00", avail_stocks=0)
    acct = _extract_account_snapshot(ov, account_id="acct1", today_str="2026-11-27")
    assert acct["snapshot_stale_prev_day"] is False
    assert acct["t1_inferred_unlocked_count"] == 0
    by_code = {h["code"]: h for h in acct["holdings"]}
    assert by_code["600801"]["available_shares"] == 0


def test_panic_campaign_t1_keeps_compliant_stocks_aligned_and_flags_violation(tmp_path: Path):
    _seed_campaign(tmp_path)
    ov = _sample_overview(generated_at="2026-11-26T07:56:12+00:00", avail_stocks=0)
    gate = {"regime": "defensive", "regime_label": "防守退潮·趋势下跌", "sources": {"breadth": {"above_ma20_pct": 6.49}}}

    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value={}):
        plan = compile_ar3_rebalance_plan(
            market_gate=gate,
            account_id="acct1",
            smooth_step=True,
            persist=False,
            accounts_overview=ov,
            ar3_radar=_sample_radar(),
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 11, 27, 9, 15, 0, tzinfo=BJ_TZ),
        )

    assert plan["panic_campaign"]["active"] is True
    assert plan["panic_campaign"]["held_days"] == 1
    assert plan["panic_campaign"]["in_cooldown"] is True

    by_code = {r["code"]: r for r in plan["decision_holdings"]}
    # 3 只合规冰点真龙：策略预期内、无卖出按钮
    for code in ("600801", "301606", "301697"):
        assert by_code[code]["alignment"] == "aligned"
        assert by_code[code]["can_execute"] is False
        assert by_code[code]["action_side"] is None
        assert "冰点 B 档持有 (T+1/5)" in by_code[code]["ai_status_label"]
        assert by_code[code]["available_shares"] > 0  # 已自动跨日解冻

    # 000711 排雷硬违规遗留票：预期外 + 可立即一键卖出
    assert by_code["000711"]["alignment"] == "unexpected"
    assert by_code["000711"]["can_execute"] is True
    assert by_code["000711"]["action_side"] == "SELL"
    assert "排雷违规" in by_code["000711"]["ai_status_label"]


def test_panic_campaign_btier_hard_stop_and_trailing_stop_trigger_sell(tmp_path: Path):
    _seed_campaign(tmp_path)
    ov = _sample_overview(generated_at="2026-11-27T01:13:15+00:00", avail_stocks=400)
    gate = {"regime": "defensive", "regime_label": "防守退潮·趋势下跌", "sources": {"breadth": {"above_ma20_pct": 12.0}}}

    # 600801 跌破 -6% 硬止损（27.188 * 0.93 = 25.28）；301606 冲高 +8% 后不触发，再测追踪回撤
    quotes = {
        "600801": {"price": 25.20},
        "301606": {"price": 67.50},  # +8.16% 刷新峰值
        "301697": {"price": 26.20},
        "000711": {"price": 4.10},
    }
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value=quotes):
        plan1 = compile_ar3_rebalance_plan(
            market_gate=gate,
            account_id="acct1",
            smooth_step=True,
            persist=True,
            accounts_overview=ov,
            ar3_radar=_sample_radar(),
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 11, 27, 10, 15, 0, tzinfo=BJ_TZ),
        )

    by_code1 = {r["code"]: r for r in plan1["decision_holdings"]}
    assert by_code1["600801"]["alignment"] == "unexpected"
    assert by_code1["600801"]["can_execute"] is True
    assert "-6% 硬止损" in by_code1["600801"]["ai_status_label"]
    sell_600801 = next(s for s in plan1["sell_orders"] if s["code"] == "600801")
    assert sell_600801["bypass_panic_floor_guard"] is True
    assert by_code1["301606"]["alignment"] == "aligned"  # 创峰值 +8.16%，未回撤继续持有

    # 随后 301606 从 67.50 回撤 -4.0% 到 64.80 → 触发追踪止盈
    quotes2 = {**quotes, "301606": {"price": 64.80}}
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value=quotes2):
        plan2 = compile_ar3_rebalance_plan(
            market_gate=gate,
            account_id="acct1",
            smooth_step=True,
            persist=False,
            accounts_overview=ov,
            ar3_radar=_sample_radar(),
            panic_campaign_dir=tmp_path,
            now_bj=datetime(2026, 11, 27, 13, 30, 0, tzinfo=BJ_TZ),
        )
    by_code2 = {r["code"]: r for r in plan2["decision_holdings"]}
    assert by_code2["301606"]["can_execute"] is True
    assert "追踪止盈" in by_code2["301606"]["ai_status_label"]


def test_panic_campaign_breadth_and_time_stop(tmp_path: Path):
    _seed_campaign(tmp_path)
    holdings = [{"code": "600801", "name": "华新建材", "shares": 400, "current_price": 27.5, "cost_price": 27.188}]
    # 宽度 >= 38% 触发清退
    st_b = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 27.5},
        breadth_pct=39.2,
        now_bj=datetime(2026, 11, 27, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
    )
    assert st_b["exit_signals"]["600801"]["action"] == "EXIT_BREADTH_RECOVERY"

    # T0+5（2026-12-03）14:42 触发时间止损
    st_t = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 27.5},
        breadth_pct=20.0,
        now_bj=datetime(2026, 12, 3, 14, 42, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
    )
    assert st_t["held_days"] == 5
    assert st_t["exit_signals"]["600801"]["action"] == "EXIT_TIME_STOP"


def test_panic_campaign_a0_15m_close_blocks_call_auction_and_unclosed_spikes(tmp_path: Path):
    """复现 2026-11-30 301697 案例：验证严格对齐 A0 15m 收盘确认。"""
    # 故意种入已被 09:17:02 集合竞价虚高污染的旧峰值 29.0
    save_active_panic_campaign(
        {
            "schema": "ar46_panic_campaign/1",
            "account_id": "acct1",
            "status": "active",
            "entry_date": "2026-11-26",
            "max_hold_trading_days": 5,
            "cooldown_trading_days": 6,
            "positions": {
                "301697": {
                    "code": "301697",
                    "name": "贝特利",
                    "entry_price": 26.043,
                    "shares": 400,
                    "peak_price": 29.0,
                    "peak_updated_at": "2026-11-30 09:17:02",
                    "screening_violation": False,
                    "status": "open",
                },
            },
        },
        base_dir=tmp_path,
    )
    holdings = [{"code": "301697", "name": "贝特利", "shares": 400, "current_price": 27.67, "cost_price": 26.043}]

    # 1. 回退模式（无 15m K 线）：09:17 集合竞价 & 09:38 早盘未闭合均不得刷新峰值或触发卖出
    st_pre = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 30.50},
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 9, 17, 2, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=True,
    )
    assert st_pre["positions"]["301697"]["peak_price"] == 29.0
    assert st_pre["positions"]["301697"]["action"] == "HOLD_BTIER"

    st_am = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 24.00},  # 即使盘中瞬时大跌，未到 15m 闭合整点也不得触发
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 9, 38, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
    )
    assert st_am["positions"]["301697"]["action"] == "HOLD_BTIER"
    assert st_am["positions"]["301697"]["confirm_source"] == "pending_15m_close"

    # 2. 真实 15m K 线模式：自动丢弃 T0 盘前高点与未闭合 bar，自愈清除 29.0 集合竞价污染
    bars_15m = {
        "301697": [
            {"datetime": "2026-11-26 09:45", "close": 29.99},  # T0 入场前高点：必须忽略
            {"datetime": "2026-11-26 15:00", "close": 25.95},  # T0 收盘
            {"datetime": "2026-11-27 14:45", "close": 28.24},  # T+1 15m 峰值
            {"datetime": "2026-11-27 15:00", "close": 28.19},
            {"datetime": "2026-11-30 09:45", "close": 27.44},
            {"datetime": "2026-11-30 10:00", "close": 28.49},
            {"datetime": "2026-11-30 10:15", "close": 28.41},
            {"datetime": "2026-11-30 10:30", "close": 26.90},  # 10:20 时未闭合，10:30 闭合破 -3.5%
        ]
    }

    # 2a. 09:40：尚未闭合 09:45 bar，峰值自愈为 28.24，确认价为前日 15:00 (28.19)，绝不误卖
    st_0940 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 27.67},
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 9, 40, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=True,
        bars_15m_by_code=bars_15m,
    )
    p0940 = st_0940["positions"]["301697"]
    assert p0940["peak_price"] == 28.24
    assert p0940["confirm_price"] == 28.19
    assert p0940["confirm_bar_dt"] == "2026-11-27 15:00"
    assert p0940["action"] == "HOLD_BTIER"

    # 2b. 09:45：首根 15m 闭合在 27.44（相对 28.24 仅回撤 -2.83% > -3.5%），继续持有
    st_0945 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 27.44},
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 9, 45, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        bars_15m_by_code=bars_15m,
    )
    assert st_0945["positions"]["301697"]["confirm_price"] == 27.44
    assert st_0945["positions"]["301697"]["action"] == "HOLD_BTIER"

    # 2c. 10:20：10:00 收 28.49 刷新峰值，10:15 收 28.41；未闭合的 10:30(26.90) 被过滤，不提前触发
    st_1020 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 26.90},
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 10, 20, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=True,
        bars_15m_by_code=bars_15m,
    )
    p1020 = st_1020["positions"]["301697"]
    assert p1020["peak_price"] == 28.49
    assert p1020["confirm_price"] == 28.41
    assert p1020["confirm_bar_dt"] == "2026-11-30 10:15"
    assert p1020["action"] == "HOLD_BTIER"

    # 2d. 10:30：10:30 15m bar 正式闭合于 26.90（回撤 -5.58% <= -3.5%），立刻触发追踪止盈卖出
    st_1030 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"301697": 26.90},
        breadth_pct=12.0,
        now_bj=datetime(2026, 11, 30, 10, 30, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        bars_15m_by_code=bars_15m,
    )
    p1030 = st_1030["positions"]["301697"]
    assert p1030["action"] == "EXIT_TRAILING_STOP"
    assert p1030["bypass_floor_guard"] is True
    assert "15m 收盘(2026-11-30 10:30)" in p1030["exit_reason"]


def test_panic_campaign_a0_15m_hard_stop_and_cache_slot_rollover(tmp_path: Path):
    """验证 -6% 硬止损同样严格走 15m 收盘确认，且 15m 缓存跨整点自动刷新。"""
    from services.g3 import panic_campaign as pc

    _seed_campaign(tmp_path)
    holdings = [{"code": "600801", "name": "华新建材", "shares": 400, "current_price": 25.0, "cost_price": 27.188}]
    bars = {
        "600801": [
            {"datetime": "2026-11-26 15:00", "close": 27.20},
            {"datetime": "2026-11-27 09:45", "close": 26.50},
            {"datetime": "2026-11-27 10:00", "close": 25.40},  # -6.58% <= -6.0%
        ]
    }
    # 09:55 时 10:00 尚未闭合，即使实时价已跌破 -6%，也不抢跑触发硬止损
    st_955 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 25.0},
        breadth_pct=10.0,
        now_bj=datetime(2026, 11, 27, 9, 55, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        bars_15m_by_code=bars,
    )
    assert st_955["positions"]["600801"]["action"] == "HOLD_BTIER"

    # 10:00 闭合后立即触发 -6% 硬止损
    st_1000 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 25.40},
        breadth_pct=10.0,
        now_bj=datetime(2026, 11, 27, 10, 0, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
        bars_15m_by_code=bars,
    )
    assert st_1000["positions"]["600801"]["action"] == "EXIT_HARD_STOP"
    assert st_1000["positions"]["600801"]["bypass_floor_guard"] is True

    # 验证跨 15m 整点槽位自动刷新缓存（10:14:50 -> 10:15:01）
    pc._M15_CACHE.clear()
    calls = {"n": 0}

    def _fake_fetch(code: str, period: str, count: int):
        calls["n"] += 1
        return {"rows": [{"datetime": "2026-11-30 10:15", "close": 28.41}]}

    with patch("utils.market_sources.tencent_kline.fetch_minute_kline", side_effect=_fake_fetch):
        pc.fetch_panic_15m_bars(["301697"], now_bj=datetime(2026, 11, 30, 10, 14, 50, tzinfo=BJ_TZ))
        pc.fetch_panic_15m_bars(["301697"], now_bj=datetime(2026, 11, 30, 10, 14, 55, tzinfo=BJ_TZ))
        assert calls["n"] == 1  # 同槽位 30s 内命中缓存
        pc.fetch_panic_15m_bars(["301697"], now_bj=datetime(2026, 11, 30, 10, 15, 1, tzinfo=BJ_TZ))
        assert calls["n"] == 2  # 跨 10:15 整点立即刷新
    pc._M15_CACHE.clear()


def test_panic_campaign_exit_trigger_latched_across_subsequent_15m_bounce(tmp_path: Path):
    """复现 2026-12-02 600801 案例：11:30 15m 收盘已触发 -6% 硬止损，14:00 反弹至 -5.99% 绝不能撤回卖出指令。"""
    _seed_campaign(tmp_path)
    holdings = [{"code": "600801", "name": "华新建材", "shares": 400, "current_price": 25.48, "cost_price": 27.188}]
    bars = {
        "600801": [
            {"datetime": "2026-11-26 15:00", "close": 27.20},
            {"datetime": "2026-12-02 11:30", "close": 25.45},  # -6.39% 触发硬止损
            {"datetime": "2026-12-02 14:00", "close": 25.56},  # -5.99% 微弱反抽
        ]
    }
    st = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 25.48},
        breadth_pct=31.0,
        now_bj=datetime(2026, 12, 2, 14, 4, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=True,
        bars_15m_by_code=bars,
    )
    assert st["positions"]["600801"]["action"] == "EXIT_HARD_STOP"
    assert st["positions"]["600801"]["bypass_floor_guard"] is True
    assert "2026-12-02 11:30" in st["positions"]["600801"]["exit_reason"]

    # 无 bars 回退或后续继续查询也应保持不可逆锁存
    st2 = evaluate_panic_campaign_state(
        holdings=holdings,
        live_prices={"600801": 25.60},
        breadth_pct=31.0,
        now_bj=datetime(2026, 12, 2, 14, 10, 0, tzinfo=BJ_TZ),
        base_dir=tmp_path,
        persist_updates=False,
    )
    assert st2["positions"]["600801"]["action"] == "EXIT_HARD_STOP"
