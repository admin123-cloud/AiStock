"""AR4.8 AllVol_18% 防守控仓升级与回测契约隔离单元测试（零真实 IO / 零数据库 / 零生产文件读写）。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from services.mining import ar3_dual_core_live as live
from services.mining import backtest_benchmark as bb


def _make_series(
    code: str,
    name: str,
    asset_class: str,
    daily_rets: list[float],
    start_price: float = 1.0,
) -> list[dict]:
    """构造带交易日序列的合成 ETF 日线数据。"""
    rows: list[dict] = []
    px = float(start_price)
    d = date(2026, 9, 1)
    idx = 0
    while idx < len(daily_rets):
        if d.weekday() < 5:
            prev = px
            px = round(px * (1.0 + daily_rets[idx]), 4)
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "asset_class": asset_class,
                    "trade_date": d.isoformat(),
                    "open": round(prev, 4),
                    "close": px,
                }
            )
            idx += 1
        d += timedelta(days=1)
    return rows


def _make_mock_etf_df(
    *,
    overseas_high_vol: bool = True,
    gold_high_vol: bool = False,
    bond_ret20_positive: bool = True,
    include_cn_broad: bool = True,
) -> pd.DataFrame:
    n = 30
    overseas_rets = [0.026 if i % 2 == 0 else -0.019 for i in range(n)] if overseas_high_vol else [0.004 if i % 2 == 0 else -0.001 for i in range(n)]
    gold_rets = [0.025 if i % 2 == 0 else -0.018 for i in range(n)] if gold_high_vol else [0.004 if i % 2 == 0 else -0.001 for i in range(n)]
    bond_rets = [0.0018 if i % 2 == 0 else 0.0005 for i in range(n)] if bond_ret20_positive else [-0.0018 for _ in range(n)]
    rows: list[dict] = []
    rows.extend(_make_series("513130.SH", "恒生科技ETF", "overseas", overseas_rets, 0.8))
    rows.extend(_make_series("518880.SH", "黄金ETF", "gold", gold_rets, 5.0))
    rows.extend(_make_series("511260.SH", "十年国债ETF", "bond", bond_rets, 120.0))
    if include_cn_broad:
        cn1_rets = [0.028 if i % 2 == 0 else -0.020 for i in range(n)]
        cn2_rets = [0.024 if i % 2 == 0 else -0.017 for i in range(n)]
        rows.extend(_make_series("510300.SH", "沪深300ETF", "cn_broad", cn1_rets, 4.0))
        rows.extend(_make_series("512100.SH", "中证1000ETF", "cn_broad", cn2_rets, 2.5))
    return pd.DataFrame(rows)


def test_config_persists_etf_vol_target_pct_with_default_18(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "ar3_dual_core_config.json"
    monkeypatch.setattr(live, "_config_path", lambda: cfg_file)

    default_cfg = live.load_ar3_config()
    assert default_cfg["etf_vol_target_pct"] == 18.0

    saved = live.save_ar3_config(etf_vol_target_pct=0.0)
    assert saved["etf_vol_target_pct"] == 0.0
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["etf_vol_target_pct"] == 0.0


def test_allvol_no_scale_when_candidates_below_18_vol(monkeypatch) -> None:
    # 两只非债资产波动率均低于 18%（且高于下跌的国债，从而被选为 Top2）
    df = _make_mock_etf_df(
        overseas_high_vol=False,
        gold_high_vol=False,
        bond_ret20_positive=False,
    )
    monkeypatch.setattr(live, "_ch_query_df", lambda *a, **k: df)

    res = live._build_etf_radar(
        regime="defensive",
        etf_core_mode="regime_focus",
        stock_budget_cap_pct=0,
        panic_signal=None,
        sb_net_20d_yi=100.0,
        etf_vol_target_pct=18.0,
    )
    assert res["available"] is True
    assert res["vol_parked_pct"] == 0.0
    assert res["vol_parked_mode"] == "none"
    assert res["cash_defense_pct"] == 0.0
    total_acct_pct = sum(float(t["account_weight_pct"]) for t in res["targets"])
    assert abs(total_acct_pct - 100.0) < 0.3


def test_allvol_scales_high_vol_and_merges_511260_when_already_in_top2(monkeypatch) -> None:
    # 511260 稳定小涨（低波+高Sharpe会进入Top2）+ 高波商品/跨境ETF：
    # 既不能让 511260 在 targets 里出现两行重复代码，且总账户仓位必须严格加总到 100%
    df = _make_mock_etf_df(
        overseas_high_vol=True,
        gold_high_vol=True,
        bond_ret20_positive=True,
    )
    monkeypatch.setattr(live, "_ch_query_df", lambda *a, **k: df)

    res = live._build_etf_radar(
        regime="defensive",
        etf_core_mode="regime_focus",
        stock_budget_cap_pct=0,
        panic_signal=None,
        sb_net_20d_yi=100.0,
        etf_vol_target_pct=18.0,
    )
    codes = [t["ts_code"] for t in res["targets"]]
    assert len(codes) == len(set(codes)), "511260.SH 必须合并成单行，禁止重复目标代码"
    assert "511260.SH" in codes
    assert res["vol_parked_mode"] == "bond_park"
    assert res["vol_parked_pct"] > 0.0
    assert abs(sum(float(t["account_weight_pct"]) for t in res["targets"]) - 100.0) < 0.5


def test_allvol_parks_to_f3_cash_when_511260_ret20_non_positive(monkeypatch) -> None:
    df = _make_mock_etf_df(
        overseas_high_vol=True,
        gold_high_vol=True,
        bond_ret20_positive=False,
    )
    monkeypatch.setattr(live, "_ch_query_df", lambda *a, **k: df)

    res = live._build_etf_radar(
        regime="defensive",
        etf_core_mode="regime_focus",
        stock_budget_cap_pct=0,
        panic_signal=None,
        sb_net_20d_yi=100.0,
        etf_vol_target_pct=18.0,
    )
    assert res["vol_parked_mode"] == "f3_cash_park"
    assert res["vol_parked_pct"] > 0.0
    assert res["cash_defense_pct"] >= res["vol_parked_pct"]
    target_sum = sum(float(t["account_weight_pct"]) for t in res["targets"])
    assert abs(target_sum + res["cash_defense_pct"] - 100.0) < 0.5


def test_allvol_never_scales_offensive_cn_broad_etf(monkeypatch) -> None:
    df = _make_mock_etf_df(
        overseas_high_vol=True,
        gold_high_vol=True,
        bond_ret20_positive=True,
    )
    monkeypatch.setattr(live, "_ch_query_df", lambda *a, **k: df)

    res = live._build_etf_radar(
        regime="offensive",
        etf_core_mode="regime_focus",
        stock_budget_cap_pct=50,
        panic_signal=None,
        sb_net_20d_yi=100.0,
        etf_vol_target_pct=18.0,
    )
    assert res["vol_parked_pct"] == 0.0
    assert res["vol_parked_mode"] == "none"
    assert res["cash_defense_pct"] == 0.0
    assert len(res["targets"]) == 2
    assert all(t["ts_code"] in {"510300.SH", "512100.SH"} for t in res["targets"])
    assert abs(sum(float(t["account_weight_pct"]) for t in res["targets"]) - 50.0) < 0.3


def test_allvol_hot_rollback_zero_disables_scaling(monkeypatch) -> None:
    df = _make_mock_etf_df(
        overseas_high_vol=True,
        gold_high_vol=True,
        bond_ret20_positive=False,
    )
    monkeypatch.setattr(live, "_ch_query_df", lambda *a, **k: df)

    res = live._build_etf_radar(
        regime="defensive",
        etf_core_mode="regime_focus",
        stock_budget_cap_pct=0,
        panic_signal=None,
        sb_net_20d_yi=100.0,
        etf_vol_target_pct=0.0,
    )
    assert res["etf_vol_target_pct"] == 0.0
    assert res["vol_parked_pct"] == 0.0
    assert res["vol_parked_mode"] == "none"
    assert res["cash_defense_pct"] == 0.0
    assert abs(sum(float(t["account_weight_pct"]) for t in res["targets"]) - 100.0) < 0.3


def test_backtest_trades_defaults_to_ar48_and_falls_back_cleanly(tmp_path: Path, monkeypatch) -> None:
    report_file = tmp_path / "ar1_historical_backtest_latest.json"
    ledger_file = tmp_path / "ar47_ar46_trade_ledger_latest.json"
    report_file.write_text(
        json.dumps(
            {
                "curve_points": [
                    {"date": "2026-01-05", "ar48": 4.2, "ar47": 3.9, "ar46": 3.6},
                ]
            }
        ),
        encoding="utf-8",
    )
    ledger_file.write_text(
        json.dumps(
            {
                "generated_at": "2026-11-28T20:00:00",
                "period": {"start": "2023-01-03", "end": "2026-11-27"},
                "strategies": {
                    "ar47": {
                        "strategy": "AR4.7",
                        "total_trades": 1,
                        "trades": [{"code": "600519.SH", "entry_date": "2026-01-05"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(bb, "_report_path", lambda: report_file)
    monkeypatch.setattr(bb, "_trade_ledger_path", lambda: ledger_file)

    # 台账暂缺 ar48 时优雅回退 ar47
    fb = bb.get_ar47_ar46_backtest_trades()
    assert fb["available"] is True
    assert fb["strategy"] == "ar47"
    assert fb["total"] == 1

    # 写入 ar48 后默认优先返回 ar48
    ledger_obj = json.loads(ledger_file.read_text(encoding="utf-8"))
    ledger_obj["strategies"]["ar48"] = {
        "strategy": "AR4.8",
        "total_trades": 2,
        "trades": [
            {"code": "600519.SH", "entry_date": "2026-01-05"},
            {"code": "518880.SH", "entry_date": "2026-01-06"},
        ],
    }
    ledger_file.write_text(json.dumps(ledger_obj), encoding="utf-8")

    ok = bb.get_ar47_ar46_backtest_trades()
    assert ok["available"] is True
    assert ok["strategy"] == "ar48"
    assert ok["total"] == 2
