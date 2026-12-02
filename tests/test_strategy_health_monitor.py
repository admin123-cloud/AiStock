# -*- coding: utf-8 -*-
"""策略生命体征心电图与市场风格显微镜单元测试（纯内存隔离，不触碰生产队列）。"""
from __future__ import annotations

import pandas as pd

import pytest

from services.mining.strategy_health_monitor import (
    SHADOW_STRATEGY_SPECS,
    _compute_ar48_blend_stats,
    _compute_regime_matrix,
    _simulate_etf_defense_series,
    compute_rolling_pf_stats,
    evaluate_overall_health_verdict,
    select_shadow_candidates_with_count,
    simulate_shadow_strategy_series,
)


def test_compute_rolling_pf_stats_lights_and_cusum() -> None:
    # 构造 15 笔高胜率盈利股票闭环单 + 1 笔 ETF 单（应被过滤不计入个股腿 PF）
    good_trades = [
        {"leg": "cross_asset_etf", "exit_date": "2026-09-01", "ret_pct": -10.0, "status": "closed"},
    ] + [
        {
            "leg": "offensive_stock" if i % 3 else "panic_30m_stock",
            "exit_date": f"2026-10-{i+1:02d}",
            "code": f"6000{i:02d}",
            "name": f"测试股{i}",
            "ret_pct": 6.0 if i % 3 != 0 else -3.0,
            "status": "closed",
        }
        for i in range(15)
    ]
    res = compute_rolling_pf_stats(good_trades, window=15)
    assert res["sample_count"] == 15
    assert res["light"] == "green"
    assert res["latest_pf"] == 4.0
    assert res["panic_recent_count"] == 5
    assert len(res["series"]) == 15
    assert res["series"][-1]["cusum_ret_pct"] == 45.0

    # 连续亏损应亮红灯
    bad_trades = [
        {"leg": "offensive_stock", "exit_date": f"2026-10-{i+1:02d}", "ret_pct": -4.0 if i < 10 else 1.5, "status": "closed"}
        for i in range(15)
    ]
    res_bad = compute_rolling_pf_stats(bad_trades, window=15)
    assert res_bad["light"] == "red"
    assert res_bad["latest_pf"] < 1.0


def test_evaluate_overall_health_verdict_rules() -> None:
    assert evaluate_overall_health_verdict(ic_light="green", excess_light="green", pf_light="green", slip_light="unknown")["status"] == "HEALTHY"
    assert evaluate_overall_health_verdict(ic_light="yellow", excess_light="yellow", pf_light="green", slip_light="unknown")["status"] == "CAUTION"
    assert evaluate_overall_health_verdict(ic_light="red", excess_light="green", pf_light="green", slip_light="unknown")["status"] == "CAUTION"
    assert evaluate_overall_health_verdict(ic_light="red", excess_light="red", pf_light="green", slip_light="unknown")["status"] == "FUSE_TO_B0"
    assert evaluate_overall_health_verdict(ic_light="green", excess_light="red", pf_light="red", slip_light="unknown")["status"] == "FUSE_TO_B0"


def test_simulate_etf_defense_series_excludes_hk_and_respects_bond_fallback() -> None:
    dts = [f"2026-01-{d:02d}" for d in range(1, 31)] + [f"2026-02-{d:02d}" for d in range(1, 29)] + [f"2026-03-{d:02d}" for d in range(1, 25)]
    rows = []
    for idx, d in enumerate(dts):
        # 511260 国债稳步上行；513180 恒生科技剧烈暴涨但必须被 B0 排除
        rows.append({"code": "511260.SH", "name": "十年国债ETF", "asset_class": "bond", "trade_date": d, "open": 100.0 + idx * 0.05, "close": 100.0 + idx * 0.05})
        rows.append({"code": "513180.SH", "name": "恒生科技ETF", "asset_class": "overseas", "trade_date": d, "open": 1.0 + idx * 0.03, "close": 1.0 + idx * 0.03})
    df = pd.DataFrame(rows)
    nav, holds = _simulate_etf_defense_series(df, dts, mode="b0_lowvol")
    assert len(nav) == len(dts)
    assert float(nav.iloc[-1]) > 1.0
    assert all(h["ts_code"] != "513180.SH" for h in holds)


def _make_shadow_day_df(rows: list[dict]) -> pd.DataFrame:
    defaults = {
        "amt_20d": 1e8,
        "amount": 1e8,
        "volume": 1e6,
        "prev_vol": 1.2e6,
        "vol_ratio_5_20": 1.3,
        "roe_pct": 15.0,
        "net_profit": 1e8,
        "net_profit_yoy_pct": 30.0,
        "net_profit_qoq_pct": 10.0,
        "revenue_yoy_pct": 20.0,
        "pe_proxy": 15.0,
        "days_since_notice": 2,
        "ret_5d": 0.02,
        "ret_20d": 0.08,
        "ret_60d": 0.05,
        "adj_c": 12.0,
        "ma20": 11.0,
        "ma60": 10.0,
        "high_60d": 12.0,
        "ma20_bias": 0.05,
        "vol_20d": 0.02,
        "turn_std_20d": 1.0,
        "turnover_rate": 8.0,
        "ov_1d": 0.02,
        "ov_20d": 0.05,
        "id_20d": 0.01,
        "corr_pv_5d": -0.2,
        "circ_mv": 5e9,
        "open": 10.0,
        "close": 10.5,
        "r1": 0.10,
        "is_board_limit_up": 1,
        "prev_limit_up": 0,
        "is_one_word_up": 0,
        "lu_cnt_10d": 1,
        "ind_rank_20d": 1.0,
        "industry": "电子",
        "cannot_buy_next": 0,
        "cannot_sell_next": 0,
        "fwd_1d": 0.05,
        "fwd_o2c_1d": 0.02,
    }
    out = []
    for r in rows:
        item = dict(defaults)
        item.update(r)
        out.append(item)
    return pd.DataFrame(out)


def test_shadow_strategy_specs_complete_and_unique() -> None:
    assert len(SHADOW_STRATEGY_SPECS) == 12
    ids = [s["id"] for s in SHADOW_STRATEGY_SPECS]
    ckeys = [s["curve_key"] for s in SHADOW_STRATEGY_SPECS]
    assert len(set(ids)) == 12
    assert len(set(ckeys)) == 12
    assert "core" in ckeys and "rev" in ckeys


def test_simulate_shadow_strategy_skips_one_word_and_uses_o2c_and_costs() -> None:
    # 场景：Day 1 选股（仅考虑 bench_first_board_relay，top_k=5，fill_cash_on_shortage=True）
    # 000001.SZ 成交额更大排第1，但次日一字板买不进(cannot_buy_next=1)，必须跳过；
    # 000002.SZ 可买(cannot_buy_next=0)，且新买入只吃 fwd_o2c_1d=0.04（不偷吃跳空 fwd_1d=0.10）；
    # 权重 1/5=0.20，买入手续费 0.0020 -> Day 2 净收益 = 0.20 * 0.04 - 0.20 * 0.0020 = 0.0076
    spec = next(s for s in SHADOW_STRATEGY_SPECS if s["id"] == "bench_first_board_relay")
    d1 = _make_shadow_day_df([
        {"code": "000001.SZ", "name": "一字买不进", "amount": 5e8, "cannot_buy_next": 1, "fwd_1d": 0.10, "fwd_o2c_1d": 0.00},
        {"code": "000002.SZ", "name": "可买真龙", "amount": 2e8, "cannot_buy_next": 0, "fwd_1d": 0.10, "fwd_o2c_1d": 0.04},
    ])
    # Day 2 无任何首板信号 -> 清仓 000002.SZ，卖出费 0.0025 * 0.20 = 0.0005，现金收益 0
    d2 = _make_shadow_day_df([
        {"code": "000002.SZ", "name": "可买真龙", "is_board_limit_up": 0, "r1": 0.01, "fwd_1d": 0.03, "fwd_o2c_1d": 0.01},
    ])
    d3 = d2.copy()

    by_dt = {"2026-11-01": d1, "2026-11-02": d2, "2026-11-03": d3}
    res = simulate_shadow_strategy_series(by_dt, ["2026-11-01", "2026-11-02", "2026-11-03"], spec)
    rets = res["daily_rets"]
    assert rets.iloc[0] == 0.0
    assert rets.iloc[1] == pytest.approx(0.20 * 0.04 - 0.20 * 0.0020, abs=1e-9)
    assert rets.iloc[2] == pytest.approx(-0.20 * 0.0025, abs=1e-9)
    assert res["active_days_pct"] == pytest.approx(50.0, abs=1e-6)


def test_simulate_shadow_strategy_keeps_cash_when_no_signal() -> None:
    spec = next(s for s in SHADOW_STRATEGY_SPECS if s["id"] == "bench_oversold_bounce")
    # 全部处于上涨多头，没有任何超跌信号 -> 保持空仓现金，净值恒为 1.0
    d_empty_sig = _make_shadow_day_df([
        {"code": "000001.SZ", "name": "强势股", "ma20_bias": 0.15, "ret_5d": 0.08},
    ])
    by_dt = {"2026-11-01": d_empty_sig, "2026-11-02": d_empty_sig, "2026-11-03": d_empty_sig}
    res = simulate_shadow_strategy_series(by_dt, ["2026-11-01", "2026-11-02", "2026-11-03"], spec)
    assert float(res["nav"].iloc[-1]) == pytest.approx(1.0, abs=1e-12)
    assert res["active_days_pct"] == 0.0


def test_simulate_shielded_stop_loss_and_b0_idle_parking() -> None:
    # 构造 3 日数据：rebal_every=3（仅第1天调仓买入），1/8 仓位(0.125)买入 000001.SZ，
    # 首日 o2c = -0.10 触发 <= -8% 止损线，次日开盘强制止损（扣卖出费0.0015*0.125），
    # 其余 7/8 闲置仓位泊入 B0 日收益 (+0.02/天)；次日止损后全仓泊入 B0
    spec = next(s for s in SHADOW_STRATEGY_SPECS if s["id"] == "bench_oversold_bounce")
    d1 = _make_shadow_day_df([
        {"code": "000001.SZ", "name": "跌停飞刀", "ma20_bias": -0.15, "ret_5d": -0.10, "vol_ratio_5_20": 0.8, "r1": -0.02, "fwd_1d": -0.10, "fwd_o2c_1d": -0.10},
    ])
    d2 = _make_shadow_day_df([
        {"code": "000001.SZ", "name": "跌停飞刀", "ma20_bias": -0.25, "ret_5d": -0.20, "vol_ratio_5_20": 0.8, "r1": -0.02, "fwd_1d": -0.05, "fwd_o2c_1d": -0.05},
    ])
    d3 = d2.copy()

    codes_matched, total_cnt = select_shadow_candidates_with_count("bench_oversold_bounce", d1)
    assert codes_matched == ["000001.SZ"]
    assert total_cnt == 1

    idle_r = {"2026-11-02": 0.02, "2026-11-03": 0.02}
    res = simulate_shadow_strategy_series(
        {"2026-11-01": d1, "2026-11-02": d2, "2026-11-03": d3},
        ["2026-11-01", "2026-11-02", "2026-11-03"],
        spec,
        stop_loss_pct=-0.08,
        idle_daily_rets=idle_r,
    )
    rets = res["daily_rets"]
    # Day 2: 0.125 * (-0.10) + 0.875 * 0.02 - 0.125 * 0.0010 = 0.004875
    assert rets.iloc[1] == pytest.approx(0.125 * (-0.10) + 0.875 * 0.02 - 0.125 * 0.0010, abs=1e-9)
    # Day 3: 000001.SZ 在 Day 3 开盘止损卖出（不吃 fwd_1d=-0.05），全仓 1.0 吃 B0(+0.02)，扣卖出费 0.125*0.0015
    assert rets.iloc[2] == pytest.approx(1.0 * 0.02 - 0.125 * 0.0015, abs=1e-9)
    assert res["signal_counts"][0]["count"] == 1


def test_regime_matrix_and_ar48_blend_stats() -> None:
    dts = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"]
    r_ar48 = pd.Series([0.0, 0.02, -0.01, 0.0], index=dts)
    r_cand = pd.Series([0.0, 0.0, 0.04, 0.02], index=dts)
    r_cand_sh = pd.Series([0.0, 0.01, 0.04, 0.02], index=dts)

    # 凑够 >=20 个样本测 blend
    long_dts = [f"2026-01-{i+1:02d}" for i in range(25)]
    ar48_l = pd.Series([0.0] + [0.01 if i % 2 == 0 else -0.01 for i in range(24)], index=long_dts)
    cand_l = pd.Series([0.0] + [-0.01 if i % 2 == 0 else 0.02 for i in range(24)], index=long_dts)
    blend = _compute_ar48_blend_stats(ar48_l, cand_l, weight=0.20)
    assert blend["weight_pct"] == 20
    assert blend["blend_ret_1y_pct"] > blend["base_ret_1y_pct"]
    assert blend["delta_dd_pct"] <= 0.0

    mat = _compute_regime_matrix(
        dts,
        ["offensive", "offensive", "defensive", "extreme_panic"],
        [
            {
                "id": "bench_x",
                "curve_key": "x",
                "name": "测试战法",
                "role": "bench",
                "category": "reversal",
                "category_label": "反转",
                "color": "#fff",
                "daily_rets": r_cand,
                "shielded_daily_rets": r_cand_sh,
            }
        ],
    )
    row = mat["rows"][0]
    assert row["cells"]["defensive"]["cum_ret_pct"] == pytest.approx(4.0, abs=1e-6)
    assert row["cells"]["offensive"]["shielded_cum_ret_pct"] == pytest.approx(1.0, abs=1e-6)
    assert row["best_regime"] == "defensive"


def test_ar48_defense_timing_shadow_defer_reentry_trim_and_stagger() -> None:
    from services.mining.strategy_health_monitor import (
        DEFENSE_ETF_TIMING_SHADOW_SPECS,
        build_defense_etf_timing_shadow_section,
        simulate_ar48_defense_timing_shadow,
    )

    # 构造 45 个交易日合成数据：
    # - 511260 国债稳步微涨
    # - 518880 黄金前 21 天横盘小幅震荡，idx=22..25 连续 4 天上冲 +2.5%/日（建立高正乖离 bias ~ +8%, daily_std20 ~ 0.01 -> bias_z > 5.0），
    #   刚好在 idx=25（第 2 次 5 日评估重评点 prev_dt）触发 I1_z50 新买拦截暂泊现金！
    # - idx=26..27 回撤到 MA5 以下但仍显著高于 MA20，触发次日开盘回踩切入！
    dts = [f"2026-10-{d:02d}" for d in range(1, 32)] + [f"2026-11-{d:02d}" for d in range(1, 15)]
    rows = []
    gold_px = 1.00
    for idx, d in enumerate(dts):
        bond_px = 100.0 + idx * 0.05
        if idx < 22:
            gold_px = 1.00 + (0.003 if idx % 2 == 0 else -0.002)
        elif idx in (22, 23, 24, 25):
            gold_px *= 1.028  # 连续 4 天爬坡，累计涨幅 ~ +11.7%，bias_z ~ 7.5 > 5.0
        elif idx in (26, 27):
            gold_px *= 0.975  # 两日回调跌破 MA5，但仍显著高于 MA20 -> 触发回踩切入
        else:
            gold_px *= 1.002
        rows.append({
            "code": "511260.SH", "name": "十年国债ETF", "asset_class": "bond",
            "trade_date": d, "open": bond_px, "close": bond_px,
        })
        rows.append({
            "code": "518880.SH", "name": "黄金ETF", "asset_class": "gold",
            "trade_date": d, "open": gold_px, "close": gold_px,
        })
    df = pd.DataFrame(rows)
    eval_dts = dts[20:]  # 从第 21 天起开始模拟，保证前 20 日均线/波动率完整

    spec_map = {s["id"]: s for s in DEFENSE_ETF_TIMING_SHADOW_SPECS}
    res_b0 = simulate_ar48_defense_timing_shadow(df, eval_dts, spec=spec_map["ar48_etf_b0"], launch_date=eval_dts[-5])
    res_z50 = simulate_ar48_defense_timing_shadow(df, eval_dts, spec=spec_map["ar48_etf_i1_z50"], launch_date=eval_dts[-5])
    res_trim = simulate_ar48_defense_timing_shadow(df, eval_dts, spec=spec_map["ar48_etf_c_z50_trimz75"], launch_date=eval_dts[-5])
    res_s2 = simulate_ar48_defense_timing_shadow(df, eval_dts, spec=spec_map["ar48_etf_c_z50_s2"], launch_date=eval_dts[-5])

    assert len(res_b0["nav"]) == len(eval_dts)
    assert res_b0["stats"]["defer_count"] == 0
    assert res_z50["stats"]["defer_count"] >= 1
    assert res_z50["stats"]["reentry_count"] >= 1
    assert res_trim["stats"]["defer_count"] >= 1
    assert res_s2["stats"]["defer_count"] >= 1
    assert res_z50["stats"]["since_launch_ret_pct"] is not None

    sec = build_defense_etf_timing_shadow_section(df, eval_dts, launch_date=eval_dts[-5])
    assert len(sec["rows"]) == 4
    assert len(sec["curve_120d"]) == len(eval_dts)
    assert {r["curve_key"] for r in sec["rows"]} == {"ar48_b0", "i1_z50", "z50_trim75", "z50_s2"}

    # 专项校验 C_z50_trimz75 老仓减半逻辑：先让黄金轻微正动量并被买入持有，再连续爬坡拉出 bias_z > 7.5
    rows_trim = []
    px_t = 1.00
    for idx, d in enumerate(dts):
        if idx < 21:
            px_t = 1.00 + idx * 0.001 + (0.0005 if idx % 2 == 0 else -0.0002)
        elif idx in (21, 22, 23):
            px_t *= 1.025  # 已持老仓连续拉涨出高 z 值 (>7.5)
        else:
            px_t *= 1.001
        rows_trim.append({"code": "511260.SH", "name": "十年国债ETF", "asset_class": "bond", "trade_date": d, "open": 100.0 + idx * 0.002, "close": 100.0 + idx * 0.002})
        rows_trim.append({"code": "518880.SH", "name": "黄金ETF", "asset_class": "gold", "trade_date": d, "open": px_t, "close": px_t})
    df_trim = pd.DataFrame(rows_trim)
    res_trim2 = simulate_ar48_defense_timing_shadow(df_trim, dts[20:], spec=spec_map["ar48_etf_c_z50_trimz75"])
    assert res_trim2["stats"]["trim_count"] == 1  # 同锁期内只减一次，绝不连续每日重复减仓
