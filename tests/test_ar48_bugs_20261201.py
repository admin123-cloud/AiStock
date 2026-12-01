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
