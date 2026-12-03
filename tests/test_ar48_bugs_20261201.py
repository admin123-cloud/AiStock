"""AR4.8 2026-12-01 6 项 Bug 修复与每天自省闭环隔离回归测试。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd

BJ_TZ = timezone(timedelta(hours=8))


# ── 1. 每天自省 19:00 AI Bus 闭环 ──────────────────────────────────────────

def test_daily_self_reflection_non_trading_day_skipped():
    from scripts.pipeline_scheduler import _run_daily_self_reflection_job

    called = {"n": 0}

    def _runner(**_kwargs):
        called["n"] += 1
        return {"ok": True}

    res = _run_daily_self_reflection_job(
        now_bj=datetime(2026, 12, 5, 19, 0, tzinfo=BJ_TZ),
        trading_day_checker=lambda _d: False,
        reflection_runner=_runner,
    )
    assert res["skipped"] is True
    assert res["reason"] == "non_trading_day"
    assert called["n"] == 0


def test_daily_self_reflection_collect_fault_tolerant_and_submit(tmp_path: Path):
    from services.g3.daily_self_reflection import SECTIONS, submit_daily_self_reflection

    inbox_dir = tmp_path / "weixin_ilink" / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    (inbox_dir / "outbound_index.jsonl").write_text(
        json.dumps({"ts": "2026-12-01 15:05:00", "id": "id0001", "text": "ok"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    def _broken_fetcher(url: str, _timeout: float) -> Any:
        if "market-gate" in url:
            return {"regime": "balanced", "decision_framework": "AR4.8"}
        raise RuntimeError("mock connection refused")

    submitted: list[dict[str, Any]] = []

    def _fake_submit(**kwargs):
        submitted.append(kwargs)
        return {"ok": True, "status": "pending", "job_id": "ai_test_001"}

    out = submit_daily_self_reflection(
        today_bj=datetime(2026, 12, 1, 19, 0, tzinfo=BJ_TZ),
        rt_root=tmp_path,
        http_fetcher=_broken_fetcher,
        job_submitter=_fake_submit,
    )
    assert out["ok"] is True
    assert len(submitted) == 1
    req = submitted[0]
    assert req["kind"] == "daily_self_reflection"
    assert req["source"] == "pipeline_scheduler"
    assert len(SECTIONS) == 6
    for sec in SECTIONS:
        assert sec in req["prompt"]
    assert "主流热点" in req["prompt"]
    assert "提高收益" in req["prompt"]
    assert "review_20261201.md" in req["prompt"]
    assert "daily_self_reflection_2026-12-01" in req["prompt"]
    assert "respond-job" in req["prompt"]
    assert req["context"]["snapshots"]["market_gate"]["regime"] == "balanced"
    assert "_error" in req["context"]["snapshots"]["radar"]
    assert req["context"]["logs"]["weixin_outbound"]["count"] == 1


# ── 2. Bug-1: acct2 小资金整手计算缺陷 ───────────────────────────────────────

def test_acct2_small_capital_etf_lot_completion_zero_leverage(tmp_path: Path):
    from services.mining.ar3_rebalance_compiler import CASH_SAFETY_BUFFER, compile_ar3_rebalance_plan

    total_cash = 14153.05
    overview = {
        "accounts": [
            {
                "account_id": "acct2",
                "label": "acct2小资金镜像",
                "generated_at": "2026-12-01 14:50:00",
                "funds": {
                    "available": total_cash,
                    "market_value": 0.0,
                    "total_assets": total_cash,
                },
                "holdings": [],
                "fills": [],
            }
        ]
    }
    market_gate = {"regime": "balanced", "phase_5": "balanced", "decision_framework": "AR4.8"}
    ar3_radar = {
        "regime": "balanced",
        "is_offensive": False,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 0},
        "etf_radar": {
            "available": True,
            "targets": [
                {
                    "code": "511260",
                    "name": "十年国债ETF",
                    "close": 136.26,
                    "ma20": 135.0,
                    "basket_weight_pct": 89.8,
                    "account_weight_pct": 89.8,
                    "reason": "AllVol_18% 避险泊车",
                },
                {
                    "code": "159985",
                    "name": "豆粕ETF",
                    "close": 19.50,
                    "ma20": 19.0,
                    "basket_weight_pct": 10.2,
                    "account_weight_pct": 10.2,
                    "reason": "逆波Top2",
                },
            ],
        },
        "stock_radar": {"is_panic_ab_active": False, "exec_queue": []},
    }
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value={}):
        plan = compile_ar3_rebalance_plan(
            account_id="acct2",
            smooth_step=True,
            persist=False,
            base_dir=tmp_path,
            accounts_overview=overview,
            market_gate=market_gate,
            ar3_radar=ar3_radar,
            now_bj=datetime(2026, 12, 1, 14, 55, tzinfo=BJ_TZ),
        )

    buys = {b["code"]: b for b in plan["buy_orders"]}
    assert "511260" in buys
    assert buys["511260"]["immediate_shares"] == 100
    assert buys["511260"]["suggested_shares"] == 100
    total_buy_amt = sum(b["est_immediate_amount"] for b in plan["buy_orders"])
    assert total_buy_amt <= total_cash * CASH_SAFETY_BUFFER + 1e-6


# ── 3. Bug-3: market-gate 与 radar 宽度日期错位 ─────────────────────────────

def test_market_gate_refreshes_stale_t_tracker_breadth_from_ar1_sm(tmp_path: Path):
    from services.g3.market_regime_gate import evaluate_market_regime_gate

    stale_breadth = {
        "date": "2026-11-28",
        "above_ma20_pct": 31.2,
        "level": "neutral",
    }
    ar1_fresh = {
        "available": True,
        "trade_date": "2026-12-01",
        "regime": "balanced",
        "phase_5": "balanced",
        "idx_mom20_pct": 1.25,
        "above_ma20_pct": 44.8,
        "def2_confirmed": False,
        "off3_confirmed": False,
    }
    with patch("services.g3.market_regime_gate.evaluate_ar1_five_state_regime", return_value=ar1_fresh), \
         patch("services.g3.market_regime_gate._fetch_sh_index_closes_from_ch", return_value=("2026-12-01", [3300.0] * 70)), \
         patch("services.g3.market_regime_gate._load_turnover_forecast", return_value={"status": "fresh", "date": "2026-12-01", "turnover_yi": 15000.0}):
        gate = evaluate_market_regime_gate(
            today=date(2026, 12, 1),
            breadth=stale_breadth,
            forecast_dir=tmp_path,
        )

    assert gate["decision_framework"] == "AR4.8"
    b_src = gate["sources"]["breadth"]
    assert b_src["date"] == "2026-12-01"
    assert b_src["above_ma20_pct"] == 44.8
    assert b_src["status"] == "fresh"
    assert b_src["lag_days"] == 0


def test_etf_radar_includes_breadth_pct():
    from services.mining.ar3_dual_core_live import _RADAR_CACHE, build_ar3_dual_core_radar

    dates = pd.date_range("2026-10-01", periods=30, freq="B").strftime("%Y-%m-%d").tolist()
    rows = []
    for d in dates:
        rows.append({
            "code": "511260.SH",
            "name": "十年国债ETF",
            "asset_class": "bond",
            "trade_date": d,
            "open": 135.0,
            "close": 136.0,
        })
    fake_df = pd.DataFrame(rows)
    _RADAR_CACHE["payload"] = None

    with patch("services.mining.ar3_dual_core_live._ch_query_df", return_value=fake_df), \
         patch("services.mining.ar4_macro_service.get_ar4_macro_snapshot", return_value={"available": False, "decision": {"effective_stock_cap_pct": 0}}), \
         patch("services.mining.ar3_dual_core_live._scan_f2a_f3a_and_money_effect", return_value={"ar47_meta": {"strategy_version": "AR4.8"}}):
        radar = build_ar3_dual_core_radar(
            market_gate={"regime": "balanced", "sources": {"breadth": {"above_ma20_pct": 44.8}}},
            force_refresh=True,
            include_live_quotes=False,
        )
    assert radar["etf_radar"]["breadth_pct"] == 44.8


# ── 4. Bug-4: 南向资金晚间门禁时窗 ───────────────────────────────────────────

def _run_health_matrix_at(hour: int, minute: int) -> dict[str, Any]:
    from services.ops import data_center_service as dcs

    fake_now = datetime(2026, 12, 1, hour, minute, tzinfo=BJ_TZ)

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake_now if tz is None else fake_now.astimezone(tz)

    def _fake_query(sql: str, params=None):
        if "FROM stock.trade_calendar" in sql:
            return [("2026-11-30",), ("2026-12-01",)]
        if "FROM stock.kline_minute_" in sql and "groupUniqArray" in sql:
            return [("2026-11-30", ["000001.SH"]), ("2026-12-01", ["000001.SH"])]
        if "FROM stock.kline_minute_" in sql:
            return [("2026-11-30", 5000), ("2026-12-01", 5000)]
        if "FROM stock.kline_daily" in sql and "groupUniqArray" in sql:
            return [("2026-11-30", ["000001.SH"]), ("2026-12-01", ["000001.SH"])]
        if "FROM stock.kline_daily" in sql:
            return [("2026-11-30", 5000), ("2026-12-01", 5000)]
        if "FROM stock.stocks FINAL" in sql:
            return [(5000,)]
        if "FROM stock.sectors FINAL" in sql:
            return [(100,)]
        if "FROM stock.sector_kline_daily FINAL" in sql:
            return [("2026-11-30", 100), ("2026-12-01", 100)]
        if "FROM stock.etf_kline_daily FINAL GROUP BY code" in sql:
            return [("510300.SH", "沪深300ETF", "a_broad")]
        if "FROM stock.etf_kline_daily FINAL" in sql:
            return [("2026-11-30", ["510300.SH"]), ("2026-12-01", ["510300.SH"])]
        if "FROM stock.ar4_etf_share_daily FINAL" in sql:
            return [("2026-11-30", ["510300.SH"])]
        if "FROM stock.ar4_macro_daily FINAL" in sql:
            return [("2026-11-30", 1), ("2026-12-01", 1)]
        if "FROM stock.ar4_southbound_daily FINAL" in sql:
            # 2026-12-01 尚未入库
            return [("2026-11-30", 1)]
        return []

    with patch.object(dcs, "datetime", _FakeDateTime), \
         patch.object(dcs, "_query", side_effect=_fake_query), \
         patch("services.mining.ar47_cleandual_service.get_ar47_ops_health_snapshot", return_value={}):
        return dcs._compute_health_matrix(days=2)


def test_southbound_daily_window_pending_before_2135_and_blocked_after():
    mat_1940 = _run_health_matrix_at(19, 40)
    sb_1940 = next(ds for ds in mat_1940["datasets"] if ds["id"] == "ar4_southbound_daily")
    today_1940 = next(c for c in sb_1940["cells"] if c["date"] == "2026-12-01")
    assert today_1940["status"] == "pending"

    mat_2140 = _run_health_matrix_at(21, 40)
    sb_2140 = next(ds for ds in mat_2140["datasets"] if ds["id"] == "ar4_southbound_daily")
    today_2140 = next(c for c in sb_2140["cells"] if c["date"] == "2026-12-01")
    assert today_2140["status"] == "missing"


# ── 5. Bug-5: fills 导出 & 滑点审计对齐 ─────────────────────────────────────

def test_ths_desktop_bridge_exports_autosync_fills_including_empty(tmp_path: Path):
    from host_bridges.ths_desktop_bridge import _sync_fills_to_l2_closure
    from services.broker.broker_state_autosync import load_fills_payload, normalize_fills_rows

    multi_report = {
        "accounts": {
            "acct1": {
                "read_account": {
                    "fills": {"rows": []},
                    "today_fills": {"rows": []},
                }
            },
            "acct2": {
                "read_account": {
                    "fills": {"rows": []},
                    "today_fills": {
                        "rows": [
                            {
                                "date": "2026-12-01",
                                "time": "10:05:12",
                                "code": "511260",
                                "name": "十年国债ETF",
                                "side": "买入",
                                "qty": 100,
                                "px": 136.26,
                                "fill_no": "F001",
                            }
                        ]
                    },
                }
            },
        }
    }
    with patch("host_bridges.ths_desktop_bridge.l2_fill_closure.reconcile_account_fills_closure", return_value={"applied_buys": 1, "applied_sells": 0, "idempotent_skipped": 0}):
        summary = _sync_fills_to_l2_closure(multi_report, for_date=date(2026, 12, 1), t_tracker_root=tmp_path)

    assert summary["acct1"]["status"] == "no_fills"
    f1 = tmp_path / "fills" / "20261201_acct1.json"
    f2 = tmp_path / "fills" / "20261201_acct2.json"
    assert f1.is_file()
    assert f2.is_file()

    p1 = load_fills_payload(f1)
    assert p1["status"] == "ok"
    assert p1["fills"] == []

    p2 = load_fills_payload(f2)
    norm2 = normalize_fills_rows(p2["fills"])
    assert len(norm2) == 1
    assert norm2[0]["code"] == "511260"
    assert norm2[0]["side"] == "BUY"
    assert norm2[0]["shares"] == 100


def test_reconcile_shadow_ledger_provides_summary_for_strategy_health(tmp_path: Path):
    from services.mining.ar3_rebalance_compiler import reconcile_ar3_shadow_ledger

    (tmp_path / "20261201_acct1.json").write_text(
        json.dumps({
            "date": "2026-12-01",
            "regime": "balanced",
            "order_intents": [
                {"code": "511260", "name": "十年国债ETF", "side": "BUY", "shares": 100, "price": 136.0}
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    overview = {
        "accounts": [
            {
                "account_id": "acct1",
                "label": "acct1",
                "fills": [
                    {"date": "2026-12-01", "code": "511260", "side": "BUY", "quantity": 100, "price": 136.136}
                ],
            }
        ]
    }
    with patch("services.mining.ar3_rebalance_compiler.load_intraday_executions", return_value=[]):
        rec = reconcile_ar3_shadow_ledger(
            account_id="acct1",
            days=20,
            base_dir=tmp_path,
            accounts_overview=overview,
        )

    assert "summary" in rec
    assert rec["summary"]["matched_count"] == 1
    assert rec["summary"]["avg_abs_slippage_pct"] == 0.1


# ── 6. 对外展示 AR4.8 文案一致性清理回归 ─────────────────────────────────────

def test_ar48_outward_reason_and_copy_consistency(tmp_path: Path):
    from services.g3 import ar45_review_service as rev_mod
    from services.g3.order_prefill import evaluate_and_build_prefill_draft
    from services.g3.premarket_brief import generate_premarket_brief
    from services.mining import ar3_dual_core_live as live_mod
    from services.mining import ar47_cleandual_service as cd_mod
    from services.mining import panic_rebound_monitor as prm
    from services.mining.ar4_macro_service import evaluate_ar4_macro_decision
    from services.mining.strategy_health_monitor import evaluate_overall_health_verdict

    sample_df = pd.DataFrame([
        {
            "code": "000001.SZ",
            "name": "测试龙头",
            "industry": "电子",
            "close": 20.0,
            "ret_1d_pct": 1.2,
            "ret_20d_pct": 8.5,
            "rs_20d_vs_hs300": 6.0,
            "amt_20d_yi": 5.0,
            "ma10_bias_pct": 1.5,
            "dd_from_high20_pct": -4.0,
            "vol_ratio_20d": 1.1,
            "notice_date": "2026-10-30",
            "report_date": "2026-09-30",
            "net_profit_yoy_pct": 35.0,
            "revenue_yoy_pct": 22.0,
            "roe_pct": 18.5,
            "score": 0.85,
            "corr_pv_5d": -0.45,
        }
    ])
    fake_base = {
        "available": True,
        "latest_dt": "2026-12-01",
        "f2a_df": sample_df,
        "f3a_df": sample_df,
        "f2a_codes": {"000001.SZ"},
        "f3a_codes": {"000001.SZ"},
        "eval_dts": ["2026-11-28", "2026-12-01"],
        "me_f2a": {"avg_5d_ret_pct": 1.0, "win_rate_pct": 55.0, "samples": 10},
        "me_f3a": {"avg_5d_ret_pct": 0.8, "win_rate_pct": 54.0, "samples": 10},
    }
    fake_ops = {
        "snapshot_available": True,
        "snapshot_trade_date": "2026-12-01",
        "model_version": "cleandual_20261127",
        "liq200_count": 1731,
        "feature_min_cov_pct": 95.0,
        "weekly_audit_healthy": True,
    }
    fake_snap = {
        "available": True,
        "trade_date": "2026-12-01",
        "model_version": "cleandual_20261127",
        "liq200_count": 1731,
        "feature_min_cov_pct": 95.0,
        "scores_by_code": {
            "000001.SZ": {"cleandual_score": 0.92, "rank_base60_mse": 0.90, "rank_v2_ranker": 0.94, "pit_deduct_ratio": 0.95, "pit_fc_surprise": 10.0}
        },
    }

    with patch.object(live_mod, "_get_stock_scan_base", return_value=fake_base), \
         patch("services.mining.ar47_cleandual_service.get_ar47_ops_health_snapshot", return_value=fake_ops), \
         patch("services.mining.ar47_cleandual_service.load_ar47_daily_scores", return_value=fake_snap), \
         patch("services.mining.ar47_cleandual_service.record_ar47_vs_ar46_shadow_snapshot", return_value=None), \
         patch("services.g3.ai_screening.load_saved_screening", return_value={}), \
         patch("services.g3.ai_screening.get_screening_freshness", return_value={"is_stale": False, "decision_date": "2026-12-01"}), \
         patch("services.g3.ai_screening.load_recent_st_alias_map", return_value={}):
        # 默认 AR4.8 (etf_vol_target_pct=18.0) -> reason 必须标注 AR4.8
        res_cd_48 = live_mod._scan_f2a_f3a_and_money_effect(
            active_stock_mode="ab_blend",
            max_slots=4,
            stock_budget_cap_pct=50,
            is_offensive=True,
            is_panic_ab_active=False,
            etf_vol_target_pct=18.0,
        )
        assert res_cd_48["ar47_meta"]["strategy_version"] == "AR4.8"
        assert res_cd_48["ar47_meta"]["reason"].startswith("AR4.8 CleanDual")

        # 冰点白盒分支 -> reason 必须标注 AR4.8
        res_wb_48 = live_mod._scan_f2a_f3a_and_money_effect(
            active_stock_mode="ab_blend",
            max_slots=4,
            stock_budget_cap_pct=50,
            is_offensive=False,
            is_panic_ab_active=True,
            etf_vol_target_pct=18.0,
        )
        assert res_wb_48["ar47_meta"]["strategy_version"] == "AR4.8"
        assert res_wb_48["ar47_meta"]["reason"].startswith("AR4.8 冰点 30m 透明白盒")

        # 热回滚关闭 AllVol (etf_vol_target_pct=0.0) -> reason 保留 AR4.7
        res_cd_47 = live_mod._scan_f2a_f3a_and_money_effect(
            active_stock_mode="ab_blend",
            max_slots=4,
            stock_budget_cap_pct=50,
            is_offensive=True,
            is_panic_ab_active=False,
            etf_vol_target_pct=0.0,
        )
        assert res_cd_47["ar47_meta"]["strategy_version"] == "AR4.7"
        assert res_cd_47["ar47_meta"]["reason"].startswith("AR4.7 CleanDual")

    # CleanDual 缺失降级原因使用 AR4.8 CleanDual（保留 AR4.6 降级目标）
    miss_snap = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-12-01", scores_dir=tmp_path / "empty_scores")
    assert miss_snap["available"] is False
    assert "AR4.8 CleanDual" in miss_snap["reason"]

    # 冰点雷达对外文案统一 AR4.8（内部 strategy_id 不改）
    with patch.object(prm, "_fetch_latest_pair_index_chg_from_ch", return_value={}):
        sig = prm.evaluate_panic_rebound_signal(
            market_gate={"sources": {"breadth": {"above_ma20_pct": 31.16}}},
            etf_quote_fetcher=lambda _codes: {},
            now_bj=datetime(2026, 12, 1, 14, 0, tzinfo=BJ_TZ),
        )
    assert sig["strategy_version"] == "AR4.8"
    assert sig["strategy_id"] == "AR4.6_Panic_30m_AB"
    assert "AR4.8" in sig["headline"]
    assert "AR4.7" not in sig["headline"]

    # 宏观决策建议与健康绿灯统一 AR4.8
    dec = evaluate_ar4_macro_decision(nt_pctile_250d=80.4, broad6_inflow_5d_yi=100.0, erp_pct=6.0)
    assert "AR4.8" in dec["advice"]
    assert "AR4.7" not in dec["advice"]

    v_ok = evaluate_overall_health_verdict(ic_light="green", excess_light="green", pf_light="green", slip_light="green")
    assert "AR4.8" in v_ok["label"]
    assert "AR4.7" not in v_ok["label"] and "AR4.7" not in v_ok["action"]

    # 盘前简报 active_strategy_name 统一 AR4.8
    brief = generate_premarket_brief(
        market_gate={"regime": "balanced", "regime_label": "横盘平衡", "allow_new_mainwave": False, "r51_waterline": {}},
        ar3_plan={
            "account": {"label": "acct1", "total_assets": 100000.0, "available_cash": 50000.0, "position_pct": 50.0},
            "cash_flow": {},
            "config": {"effective_stock_budget_cap_pct": 65, "active_stock_mode": "ab_blend", "etf_core_mode": "regime_focus"},
            "sell_orders": [],
            "buy_orders": [],
        },
        trade_date="2026-12-01",
        base_dir=tmp_path,
    )
    assert brief["active_strategy_name"].startswith("AR4.8")

    # L2 预填单大盘总闸门白名单放行文案统一 AR4.8
    draft = evaluate_and_build_prefill_draft(
        code="511260",
        name="十年国债ETF",
        side="BUY",
        price=136.0,
        shares=100,
        order_type="base_rebalance",
        live_price=136.0,
        available_cash=50000.0,
        market_gate={"allow_new_mainwave": False, "is_panic_ab_active": False, "regime_label": "横盘平衡"},
        now_bj=datetime(2026, 12, 1, 10, 0, tzinfo=BJ_TZ),
        tracker_dir=tmp_path / "tracker",
        persist=False,
    )
    gate_chk = next(c for c in draft["checks"] if c["check"] == "market_regime_gate")
    assert "AR4.8" in gate_chk["detail"]

    # 复盘归因三腿文案统一 AR4.8（保留 leg_id 为 ar45_etf / ar45_stock）
    with patch.object(rev_mod, "_fetch_hs300_close_map", return_value={}), \
         patch.object(rev_mod, "_load_ar45_backtest_curve_map", return_value={}), \
         patch.object(rev_mod, "reconcile_ar3_shadow_ledger", return_value={"days_tracked": 0}), \
         patch.object(rev_mod, "build_four_dim_attribution", return_value={"summary": {"t_trade_pnl": 0.0}}), \
         patch.object(rev_mod, "build_trading_coach_report", return_value={"score": 90}):
        rep = rev_mod.build_ar45_review_report(
            account_id="acct1",
            accounts_overview={
                "accounts": [
                    {
                        "account_id": "acct1",
                        "label": "acct1",
                        "funds": {"total_assets": 100000.0, "market_value": 50000.0, "available": 50000.0},
                        "holdings": [{"code": "511260", "name": "十年国债ETF", "quantity": 100, "current_price": 136.0, "cost_price": 135.0}],
                    }
                ]
            },
            snap_dir=tmp_path / "snaps",
        )
    assert all("AR4.8" in leg["label"] for leg in rep["legs"][:2])
    assert rep["legs"][0]["leg_id"] == "ar45_etf"


def test_acct1_intraday_session_allows_1131_close_check_blocks_1141():
    from services.g3.acct1_intraday_advisor import _in_intraday_session

    t1131 = datetime(2026, 12, 2, 11, 31, 0, tzinfo=BJ_TZ)
    t1141 = datetime(2026, 12, 2, 11, 41, 0, tzinfo=BJ_TZ)
    assert _in_intraday_session(t1131, for_buy=False) is True
    assert _in_intraday_session(t1131, for_buy=True) is False
    assert _in_intraday_session(t1141, for_buy=False) is False


def test_acct2_ar48_live_alerts_dedup_and_bridge_source(tmp_path: Path):
    from scripts.acct2_dryrun_runner import dispatch_acct2_ar48_live_alerts

    sent: list[tuple[str, str, str]] = []

    def _fake_notify(title: str, body: str, *, dedup_key: str | None = None):
        sent.append((title, body, dedup_key or ""))
        return {"ok": True, "detail": "ok"}

    mock_plan = {
        "regime": "balanced",
        "regime_label": "横盘平衡·结构轮动",
        "account": {"total_assets": 14153.05, "available_cash": 14153.05},
        "sell_orders": [],
        "buy_orders": [
            {
                "code": "511260",
                "name": "十年国债ETF",
                "immediate_shares": 100,
                "limit_price": 136.534,
                "target_weight_pct": 88.6,
                "stop_loss_price": 135.934,
                "max_buy_price": 138.305,
                "buy_price_status": "ok",
                "reason": "AR4.8 逆波泊车",
            }
        ],
    }
    r1 = dispatch_acct2_ar48_live_alerts(
        runtime_dir=tmp_path,
        trade_date="2026-12-03",
        mode="intraday",
        plan_override=mock_plan,
        notify_fn=_fake_notify,
    )
    assert r1["pushed_count"] == 1
    assert "【🟢 acct2·AI决策 买入】十年国债ETF(511260) 100股" in sent[0][0]
    assert sent[0][2] == "acct2_ar48_2026-12-03:BUY:511260:100"

    # 同日同标的同股数二次巡检不刷屏
    r2 = dispatch_acct2_ar48_live_alerts(
        runtime_dir=tmp_path,
        trade_date="2026-12-03",
        mode="intraday",
        plan_override=mock_plan,
        notify_fn=_fake_notify,
    )
    assert r2["pushed_count"] == 0
    assert len(sent) == 1

    # 验证不传 plan_override 时能正确调用 evaluate_market_regime_gate + compile_ar3_rebalance_plan
    with patch("services.g3.market_regime_gate.evaluate_market_regime_gate", return_value={"regime": "balanced"}), \
         patch("services.mining.ar3_rebalance_compiler.compile_ar3_rebalance_plan", return_value=mock_plan) as m_compile:
        r3 = dispatch_acct2_ar48_live_alerts(
            runtime_dir=tmp_path,
            trade_date="2026-12-04",
            mode="intraday",
            notify_fn=_fake_notify,
        )
        assert r3["pushed_count"] == 1
        assert m_compile.call_args.kwargs["market_gate"] == {"regime": "balanced"}
        assert m_compile.call_args.kwargs["account_id"] == "acct2"
