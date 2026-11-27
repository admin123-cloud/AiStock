# -*- coding: utf-8 -*-
"""AR4.7 生产升级全链路隔离单元测试（CleanDual 进攻重排 + 冰点透明白盒 + Fail-Closed 降级 + 双通道告警 + 热回滚）。

严守测试隔离铁律：所有文件落盘均走 tmp_path，绝不读写宿主机生产目录或生产 AI Bus 队列。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd

from services.mining import ar3_dual_core_live as live_mod
from services.mining import ar47_cleandual_service as cd_mod
from services.mining.ar47_panic_whitebox import (
    apply_panic_whitebox_rerank,
    compute_corr_pv_5d_from_kline,
)


def _write_score_snapshot(
    sdir: Path,
    trade_date: str,
    *,
    count: int = 1200,
    sha_ok: bool = True,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> None:
    smap: dict[str, dict[str, Any]] = {}
    for i in range(count):
        c6 = f"{600000 + i:06d}"
        ts = f"{c6}.SH"
        rec = {
            "ts_code": ts,
            "cleandual_score": 0.50,
            "rank_base60_mse": 0.50,
            "rank_v2_ranker": 0.50,
            "pit_deduct_ratio": 0.90,
            "pit_fc_surprise": 0.0,
        }
        smap[ts] = rec
        smap[c6] = rec
    if overrides:
        for k, v in overrides.items():
            c6 = k.split(".")[0].zfill(6)
            smap[k] = v
            smap[c6] = v
    doc = {
        "schema_version": "ar47_cleandual_scores/1",
        "trade_date": trade_date,
        "generated_at_bj": f"{trade_date} 17:40:00+08:00",
        "model_version": "cleandual_20261127",
        "model_as_of_date": "2026-11-27",
        "model_sha_ok": sha_ok,
        "liq200_count": len(smap) // 2,
        "feature_min_cov_pct": 99.6,
        "feature_cov_map": {"pit_deduct_ratio": 99.9, "neg_ret_std_60d": 100.0},
        "scores_by_code": smap,
    }
    (sdir / f"{trade_date}.json").write_text(json.dumps(doc), encoding="utf-8")
    (sdir / "latest.json").write_text(json.dumps(doc), encoding="utf-8")


def test_panic_whitebox_corr_and_rerank() -> None:
    dates = [f"2026-11-0{i}" for i in range(1, 8)]
    kline = pd.DataFrame({
        "code": ["000001.SZ"] * 7 + ["000002.SZ"] * 7,
        "trade_date": dates * 2,
        "close": [10, 11, 12, 13, 14, 15, 16] * 2,
        "amount": [1e8, 2e8, 3e8, 4e8, 5e8, 6e8, 7e8] + [7e8, 6e8, 5e8, 4e8, 3e8, 2e8, 1e8],
    })
    cpv = compute_corr_pv_5d_from_kline(kline)
    assert float(cpv.iloc[6]) > 0.95
    assert float(cpv.iloc[13]) < -0.95

    pool = pd.DataFrame([
        {"code": "000001.SZ", "score": 0.85, "roe_pct": 8.0, "corr_pv_5d": 0.90},
        {"code": "000002.SZ", "score": 0.80, "roe_pct": 25.0, "corr_pv_5d": -0.85},
    ])
    ranked = apply_panic_whitebox_rerank(pool)
    assert ranked.iloc[0]["code"] == "000002.SZ"
    assert float(ranked.iloc[0]["score"]) > float(ranked.iloc[1]["score"])


def test_cleandual_fail_closed_on_stale_or_bad_sha(tmp_path: Path) -> None:
    sdir = tmp_path / "ar47_scores"
    sdir.mkdir()

    # 1. 快照完全缺失 -> Fail-Closed
    r0 = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-11-27", scores_dir=sdir)
    assert r0["available"] is False and r0["fallback_to_ar46"] is True

    # 2. 日期滞后 -> Fail-Closed（绝不混用昨日陈旧分）
    _write_score_snapshot(sdir, "2026-11-26")
    r1 = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-11-27", scores_dir=sdir)
    assert r1["available"] is False and r1["fallback_to_ar46"] is True
    assert "滞后" in r1["reason"]

    # 3. 模型 SHA256 异常 -> Fail-Closed
    _write_score_snapshot(sdir, "2026-11-27", sha_ok=False)
    r2 = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-11-27", scores_dir=sdir)
    assert r2["available"] is False and r2["fallback_to_ar46"] is True
    assert "SHA256" in r2["reason"]

    # 4. 覆盖股数不足 -> Fail-Closed
    _write_score_snapshot(sdir, "2026-11-27", count=100, sha_ok=True)
    r3 = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-11-27", scores_dir=sdir)
    assert r3["available"] is False and r3["fallback_to_ar46"] is True

    # 5. 全部合格 -> 放行
    _write_score_snapshot(sdir, "2026-11-27", count=1200, sha_ok=True)
    r4 = cd_mod.load_ar47_daily_scores(expected_trade_date="2026-11-27", scores_dir=sdir)
    assert r4["available"] is True and r4["fallback_to_ar46"] is False
    assert r4["model_version"] == "cleandual_20261127"


def test_cleandual_offensive_rerank_and_attribution() -> None:
    pool = pd.DataFrame([
        {"code": "000010.SZ", "score": 0.90},
        {"code": "000011.SZ", "score": 0.82},
    ])
    smap = {
        "000010.SZ": {"cleandual_score": 0.15, "rank_base60_mse": 0.12, "rank_v2_ranker": 0.18, "pit_deduct_ratio": 0.35, "pit_fc_surprise": 0.0},
        "000011.SZ": {"cleandual_score": 0.96, "rank_base60_mse": 0.94, "rank_v2_ranker": 0.98, "pit_deduct_ratio": 0.99, "pit_fc_surprise": 40.0},
    }
    ranked = cd_mod.apply_cleandual_offensive_rerank(pool, smap, alpha=0.60)
    assert ranked.iloc[0]["code"] == "000011.SZ"
    assert round(float(ranked.iloc[0]["ar47_deduct_ratio"]), 2) == 0.99
    assert round(float(ranked.iloc[0]["ar47_ranker_pct"]), 1) == 98.0


def test_ar47_dual_channel_alert_and_weekly_drift(tmp_path: Path) -> None:
    sdir = tmp_path / "ar47_scores"
    sdir.mkdir()
    sent: list[tuple[str, str, str]] = []

    def _fake_notify(ch: str, title: str, body: str):
        sent.append((ch, title, body))
        return {"ok": True}

    res = cd_mod.send_ar47_dual_channel_alert(
        "测试告警", "测试内容", cooldown_key="k1", cooldown_sec=600.0, scores_dir=sdir, notify_fn=_fake_notify
    )
    assert res["ok"] is True and res["skipped"] is False
    assert {x[0] for x in sent} == {"ilink_bridge", "qq_email"}

    # 冷却期内去重不刷屏
    res2 = cd_mod.send_ar47_dual_channel_alert(
        "测试告警", "测试内容", cooldown_key="k1", cooldown_sec=600.0, scores_dir=sdir, notify_fn=_fake_notify
    )
    assert res2["skipped"] is True
    assert len(sent) == 2

    # 周度漂移巡检正常与断供场景
    _write_score_snapshot(sdir, "2026-11-27")
    w_ok = cd_mod.run_ar47_weekly_feature_drift_audit(scores_dir=sdir, notify_on_fail=False)
    assert w_ok["healthy"] is True


def test_ar3_config_ar47_hot_rollback_switches(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "ar3_dual_core_config.json"
    monkeypatch.setattr(live_mod, "_config_path", lambda: cfg_file)

    c0 = live_mod.load_ar3_config()
    assert c0["enable_cleandual_offensive"] is True
    assert c0["cleandual_alpha"] == 0.60
    assert c0["enable_panic_whitebox"] is True

    c1 = live_mod.save_ar3_config(enable_cleandual_offensive=False, cleandual_alpha=0.50, enable_panic_whitebox=False)
    assert c1["enable_cleandual_offensive"] is False
    assert c1["cleandual_alpha"] == 0.50
    assert c1["enable_panic_whitebox"] is False

    c2 = live_mod.load_ar3_config()
    assert c2["enable_cleandual_offensive"] is False
    assert c2["enable_panic_whitebox"] is False


def test_backtest_trades_attaches_and_summarizes_pnl_yuan(tmp_path: Path, monkeypatch) -> None:
    import json
    from services.mining import backtest_benchmark as bb

    rep_p = tmp_path / "ar1_historical_backtest_latest.json"
    led_p = tmp_path / "ar47_ar46_trade_ledger_latest.json"
    rep_p.write_text(
        json.dumps({
            "curve_points": [
                {"date": "2026-11-16", "ar47": 5.0, "ar46": 4.0},
                {"date": "2026-11-23", "ar47": 5.5, "ar46": 4.5},
            ]
        }),
        encoding="utf-8",
    )
    led_p.write_text(
        json.dumps({
            "generated_at": "2026-11-27T21:49:48+08:00",
            "period": {"start": "2023-01-03", "end": "2026-11-26", "trade_days": 944},
            "strategies": {
                "ar47": {
                    "label": "AR4.7",
                    "trades": [
                        {
                            "leg": "panic_30m_stock",
                            "leg_label": "冰点30m白盒真龙(AR4.7)",
                            "code": "605117",
                            "ts_code": "605117.SH",
                            "name": "德业股份",
                            "industry": "电气设备",
                            "entry_date": "2026-11-23",
                            "exit_date": "2026-11-24",
                            "days_held": 1,
                            "entry_px": 76.2,
                            "exit_px": 77.52,
                            "ret_pct": 2.0,
                            "weight_pct": 10.0,
                            "exit_reason": "测试止盈",
                            "status": "closed",
                        },
                        {
                            "leg": "cross_asset_etf",
                            "leg_label": "跨资产ETF轮动",
                            "code": "511260",
                            "ts_code": "511260.SH",
                            "name": "十年国债",
                            "industry": "利率债ETF",
                            "entry_date": "2026-11-16",
                            "exit_date": "2026-11-20",
                            "days_held": 4,
                            "entry_px": 135.0,
                            "exit_px": 134.0,
                            "ret_pct": -1.0,
                            "weight_pct": 50.0,
                            "invested_yuan": 250000.0,
                            "pnl_yuan": -2500.0,
                            "exit_reason": "测试轮动",
                            "status": "closed",
                        },
                    ],
                }
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(bb, "_report_path", lambda: rep_p)
    monkeypatch.setattr(bb, "_trade_ledger_path", lambda: led_p)

    res = bb.get_ar47_ar46_backtest_trades(strategy="ar47")
    assert res["available"] is True
    assert res["base_capital_yuan"] == 100000.0
    t0, t1 = res["trades"]
    # 第一笔缺失 pnl_yuan：100000 * 5.5 * 10% = 55000 投入，+2% = +1100，股数 round(55000/76.2)=722
    assert t0["invested_yuan"] == 55000.0
    assert t0["pnl_yuan"] == 1100.0
    assert t0["shares"] == 722
    # 第二笔保留台账原值
    assert t1["invested_yuan"] == 250000.0
    assert t1["pnl_yuan"] == -2500.0
    assert t1["shares"] == 1852
    assert res["filtered_summary"]["total_pnl_yuan"] == -1400.0
    assert res["filtered_summary"]["max_win_yuan"] == 1100.0
    assert res["filtered_summary"]["max_loss_yuan"] == -2500.0
