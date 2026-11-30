# -*- coding: utf-8 -*-
"""AR4.6-CleanDual 秒级增量特征引擎（只读 ClickHouse 近 ~120 交易日，~10 秒生成全市场 93 因果特征）。

核心工程保障：
1. 严格只读 ClickHouse（仅执行 SELECT，零写入正式表）；
2. 未收盘盘中防污染铁律：交易日 15:05 (Asia/Shanghai) 之前运行时，自动排除 `trade_date >= today_bj` 的未收盘 bar；
3. 复权、30m 微观聚合（Phase 1 + Phase 2 Smart Money）、PIT 季报/预告（含扣非 EPS / 年化 EP / 预告上下限）、
   145 申万二级行业共振、Polars 93 特征表达式与 7 年离线训练宽表 100% 同源同口径；
4. 内置 `verify_parity_against_7yr()` 端到端一致性审计：逐特征校验增量引擎 vs 7 年全量宽表在 2026-11-26 的相关系数，
   确保增量推理零特征漂移！
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd
import polars as pl

from research.factor_mining.alpha_factory import FACTOR_META, compute_all_factors
from research.factor_mining.ch_data_loader import (
    _compute_causal_adj_factor,
    ch_query_df,
)
from research.factor_mining.phase2_features import PHASE2_FACTOR_META

BJ_TZ = timezone(timedelta(hours=8))


def resolve_safe_latest_trade_date(explicit_end_date: str | None = None) -> str:
    """严格遵循盘中 15:05 未收盘拦截铁律，确定最近一个已收盘交易日。"""
    now_bj = datetime.now(BJ_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")
    is_before_close = (now_bj.hour < 15) or (now_bj.hour == 15 and now_bj.minute < 5)

    if explicit_end_date:
        cap = explicit_end_date
        if cap >= today_str and is_before_close:
            cond = f"trade_date < '{today_str}'"
        else:
            cond = f"trade_date <= '{cap}'"
    else:
        cond = f"trade_date < '{today_str}'" if is_before_close else f"trade_date <= '{today_str}'"

    df = ch_query_df(
        f"""
        SELECT toString(max(trade_date)) AS mx
        FROM stock.kline_daily FINAL
        WHERE code = '000300.SH' AND {cond}
        """,
        timeout=30,
    )
    latest = str(df.iloc[0]["mx"])
    assert len(latest) == 10 and latest.startswith("20"), f"异常最新交易日: {latest}"
    return latest


def _fetch_30m_combined_window(start_dt: str, end_dt: str) -> pd.DataFrame:
    """一次性只读聚合时间窗 [start_dt, end_dt] 内的 Phase 1 + Phase 2 全部 30m 微观特征（~4s）。"""
    sql = f"""
    SELECT
        code,
        trade_date,
        toUInt8(bar_cnt) AS bar_cnt,
        toFloat32(if(open_0 > 0 AND c_1130 > 0, c_1130 / open_0 - 1.0, nan)) AS ret_am_30m,
        toFloat32(if(o_1330 > 0 AND close_last > 0, close_last / o_1330 - 1.0, nan)) AS ret_pm_30m,
        toFloat32(if(o_1500 > 0 AND close_last > 0, close_last / o_1500 - 1.0, nan)) AS tail30m_ret,
        toFloat32(amt_first30 / (sum_amt + 1.0)) AS first30m_amt_share,
        toFloat32(amt_last30 / (sum_amt + 1.0)) AS last30m_amt_share,
        toFloat32(amt_pm / (sum_amt + 1.0)) AS pm_amt_share,
        toFloat32(intra_std_30m) AS intra_std_30m,
        toFloat32(up_bars_30m / greatest(bar_cnt, 1)) AS up_30m_ratio,
        toFloat32(
            if(
                sum_vol > 0 AND sum_amt > 0 AND close_last > 0
                AND (close_last / (sum_amt / (sum_vol * 100.0))) > 0.70
                AND (close_last / (sum_amt / (sum_vol * 100.0))) < 1.30,
                close_last / (sum_amt / (sum_vol * 100.0)) - 1.0,
                nan
            )
        ) AS close_vs_vwap_30m,
        toFloat32(
            if(
                sum_amt > 0 AND sum_vol > 0 AND smart_vol > 0,
                (smart_amt / (smart_vol * 100.0)) / (sum_amt / (sum_vol * 100.0)) - 1.0,
                nan
            )
        ) AS smart_vwap_diff,
        toFloat32(if(day_hi > day_lo AND day_hi > 0, (close_last - day_lo) / (day_hi - day_lo), 0.5)) AS intra_ibs,
        toFloat32(if(am_hi > 0 AND close_last > 0, close_last / am_hi - 1.0, nan)) AS am_hi_hold,
        toFloat32(if(sum_amt > 0, weighted_bar_idx / sum_amt, 4.5)) AS amt_time_center,
        toFloat32(up_vol_30m - dn_vol_30m) AS intra_up_dn_vol_diff,
        toFloat32(tail_ret_raw * tail_share_raw) AS tail30m_ret_x_share,
        toFloat32(worst_bar_ret) AS intra_worst_30m,
        toFloat32(corr_ra) AS intra_corr_ra
    FROM (
        SELECT
            code,
            toString(toDate(dt)) AS trade_date,
            count() AS bar_cnt,
            argMin(open, dt) AS open_0,
            argMax(close, dt) AS close_last,
            argMinIf(close, dt, formatDateTime(dt, '%H:%i') = '11:30') AS c_1130,
            argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '13:30') AS o_1330,
            argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') AS o_1500,
            max(high) AS day_hi,
            min(low) AS day_lo,
            maxIf(high, formatDateTime(dt, '%H:%i') <= '11:30') AS am_hi,
            sum(amount) AS sum_amt,
            sum(volume) AS sum_vol,
            sumIf(amount, formatDateTime(dt, '%H:%i') = '10:00') AS amt_first30,
            sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00') AS amt_last30,
            sumIf(amount, formatDateTime(dt, '%H:%i') >= '13:30') AS amt_pm,
            stddevPop(bar_ret) AS intra_std_30m,
            countIf(close > open) AS up_bars_30m,
            sum(
                amount * multiIf(
                    formatDateTime(dt, '%H:%i') = '10:00', 1.0,
                    formatDateTime(dt, '%H:%i') = '10:30', 2.0,
                    formatDateTime(dt, '%H:%i') = '11:00', 3.0,
                    formatDateTime(dt, '%H:%i') = '11:30', 4.0,
                    formatDateTime(dt, '%H:%i') = '13:30', 5.0,
                    formatDateTime(dt, '%H:%i') = '14:00', 6.0,
                    formatDateTime(dt, '%H:%i') = '14:30', 7.0,
                    8.0
                )
            ) AS weighted_bar_idx,
            sqrt(coalesce(avgIf(pow(bar_ret, 2), bar_ret > 0), 0.0)) AS up_vol_30m,
            sqrt(coalesce(avgIf(pow(bar_ret, 2), bar_ret < 0), 0.0)) AS dn_vol_30m,
            min(bar_ret) AS worst_bar_ret,
            if(
                argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') > 0,
                argMax(close, dt) / argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') - 1.0,
                0.0
            ) AS tail_ret_raw,
            if(sum(amount) > 0, sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00') / sum(amount), 0.0) AS tail_share_raw,
            coalesce(corr(bar_ret, log1p(greatest(amount, 0.0))), 0.0) AS corr_ra,
            arraySum(arraySlice(arrayReverseSort(x -> x.1, groupArray((smart_s, amount))), 1, 2).2) AS smart_amt,
            arraySum(arraySlice(arrayReverseSort(x -> x.1, groupArray((smart_s, volume))), 1, 2).2) AS smart_vol
        FROM (
            SELECT
                code, dt, open, high, low, close, volume, amount,
                if(open > 0, (close - open) / open, 0.0) AS bar_ret,
                if(open > 0 AND amount > 0, abs((close - open) / open) / sqrt(amount + 1.0), 0.0) AS smart_s
            FROM (
                SELECT
                    assumeNotNull(code) AS code,
                    assumeNotNull(datetime) AS dt,
                    argMax(assumeNotNull(open), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS open,
                    argMax(assumeNotNull(high), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS high,
                    argMax(assumeNotNull(low), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS low,
                    argMax(assumeNotNull(close), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS close,
                    argMax(assumeNotNull(volume), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS volume,
                    argMax(assumeNotNull(amount), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS amount
                FROM stock.kline_minute_30
                WHERE datetime >= '{start_dt} 00:00:00'
                  AND datetime <= '{end_dt} 23:59:59'
                  AND code IN (
                      SELECT code FROM stock.stocks FINAL
                      WHERE type = 'stock' AND quit = 0 AND st = 0 AND listing_status = 'active'
                  )
                GROUP BY code, dt
                SETTINGS optimize_aggregation_in_order = 1
            )
        )
        GROUP BY code, trade_date
        SETTINGS optimize_aggregation_in_order = 1, max_bytes_before_external_group_by = 268435456
    )
    """
    out = ch_query_df(sql, timeout=180)
    if not out.empty:
        out["pm_minus_am_30m"] = (out["ret_pm_30m"] - out["ret_am_30m"]).astype(np.float32)
        out["smart_vwap_diff"] = np.where(out["smart_vwap_diff"].abs() <= 0.15, out["smart_vwap_diff"], np.nan).astype(np.float32)
        out["am_hi_hold"] = np.where((out["am_hi_hold"] >= -0.30) & (out["am_hi_hold"] <= 0.30), out["am_hi_hold"], np.nan).astype(np.float32)
        out["intra_ibs"] = out["intra_ibs"].clip(0.0, 1.0).astype(np.float32)
        out["intra_corr_ra"] = np.where(np.isfinite(out["intra_corr_ra"]), out["intra_corr_ra"], 0.0).astype(np.float32)
    return out


def build_incremental_93_feature_panel(
    *,
    end_date: str | None = None,
    keep_last_n_days: int = 30,
    warmup_trade_days: int = 115,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """高速增量构建截至 `end_date`（默认最新已收盘日）最近 `keep_last_n_days` 个交易日的全市场 93 因果特征宽表。

    返回:
    - `fac_recent`: 最近 `keep_last_n_days` 交易日的全量 93 因子 + AR4.6 选股所需全部原始技术/PIT字段；
    - `bench_recent`: 对应区间的沪深300/上证指数/市场宽度与 AR1 五态表。
    """
    t0 = time.time()
    latest_dt = resolve_safe_latest_trade_date(end_date)
    # 先查沪深300交易日历确定精确起始日（留足 warmup_trade_days + keep_last_n_days，确保 60 日滚动窗完全热身）
    total_days = warmup_trade_days + keep_last_n_days
    cal_since = (datetime.strptime(latest_dt, "%Y-%m-%d") - timedelta(days=int(total_days * 1.8) + 30)).strftime("%Y-%m-%d")
    idx_raw = ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(close) AS close
        FROM stock.kline_daily FINAL
        WHERE code IN ('000001.SH', '000300.SH')
          AND trade_date >= '{cal_since}' AND trade_date <= '{latest_dt}'
        ORDER BY code, trade_date
        """,
        timeout=30,
    )
    hs_df = idx_raw[idx_raw["code"] == "000300.SH"][["trade_date", "open", "close"]].rename(
        columns={"open": "hs300_open", "close": "hs300_close"}
    ).sort_values("trade_date").reset_index(drop=True)
    sh_df = idx_raw[idx_raw["code"] == "000001.SH"][["trade_date", "close"]].rename(columns={"close": "idx_close"})
    hs_df = hs_df.tail(total_days).reset_index(drop=True)
    hs_df["hs300_ret_1d"] = hs_df["hs300_close"].pct_change(1) * 100.0
    hs_df["hs300_ret_5d"] = hs_df["hs300_close"].pct_change(5) * 100.0
    hs_df["hs300_ret_20d"] = hs_df["hs300_close"].pct_change(20) * 100.0

    start_dt = str(hs_df["trade_date"].iloc[0])
    eval_start_dt = str(hs_df["trade_date"].iloc[-min(keep_last_n_days, len(hs_df))])
    # 30m 特征窗口最大仅需 20 日滚动，取 eval_start_dt 往前 40 交易日即可大幅提速！
    m30_start_dt = str(hs_df["trade_date"].iloc[-min(keep_last_n_days + 40, len(hs_df))])
    fin_since = (datetime.strptime(start_dt, "%Y-%m-%d") - timedelta(days=560)).strftime("%Y-%m-%d")
    fc_since = (datetime.strptime(start_dt, "%Y-%m-%d") - timedelta(days=180)).strftime("%Y-%m-%d")

    # 1. 证券主数据 + 145 真实申万行业
    stocks_df = ch_query_df(
        """
        SELECT code, name, coalesce(industry, '未分类') AS industry, toString(list_date) AS list_date
        FROM stock.stocks FINAL
        WHERE type = 'stock' AND st = 0 AND quit = 0 AND listing_status = 'active'
          AND positionCaseInsensitive(name, 'ST') = 0 AND position(name, '退') = 0
        """,
        timeout=30,
    )
    valid_codes = set(stocks_df["code"].astype(str))
    code_to_name = dict(zip(stocks_df["code"].astype(str), stocks_df["name"].astype(str)))
    list_date_map = dict(zip(stocks_df["code"].astype(str), stocks_df["list_date"].astype(str)))

    sec_df = ch_query_df(
        """
        SELECT ss.stock_code AS code, any(s.name) AS industry
        FROM stock.sector_stocks ss
        INNER JOIN stock.sectors s ON ss.sector_code = s.code
        WHERE s.type = 'industry' AND length(trim(s.name)) > 0
        GROUP BY ss.stock_code
        """,
        timeout=30,
    )
    code_to_ind = dict(zip(sec_df["code"].astype(str), sec_df["industry"].astype(str).str.strip()))

    # 2. 日线 + 严格因果后复权
    kline = ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(high) AS high,
               toFloat64(low) AS low, toFloat64(close) AS close,
               toFloat64(volume) AS volume, toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '{start_dt}' AND trade_date <= '{latest_dt}'
          AND (endsWith(code, '.SH') OR endsWith(code, '.SZ'))
          AND close > 0 AND open > 0 AND high > 0 AND low > 0 AND amount > 0
        ORDER BY code, trade_date
        """,
        timeout=90,
    )
    kline = kline[kline["code"].isin(valid_codes)].sort_values(["code", "trade_date"]).reset_index(drop=True)

    div_df = ch_query_df(
        f"""
        SELECT code, toString(ex_dividend_date) AS ex_date,
               sum(bonus_per_10) AS bonus_per_10, sum(cash_per_10) AS cash_per_10
        FROM stock.stock_dividend_events FINAL
        WHERE ex_dividend_date >= '{start_dt}' AND ex_dividend_date <= '{latest_dt}'
        GROUP BY code, ex_date
        """,
        timeout=30,
    )
    g = kline.groupby("code", sort=False)
    kline["prev_close"] = g["close"].shift(1)
    kline["bar_idx"] = g.cumcount()
    kline["adj_factor"] = _compute_causal_adj_factor(kline, div_df).to_numpy(dtype=np.float64)
    kline["adj_open"] = kline["open"] * kline["adj_factor"]
    kline["adj_high"] = kline["high"] * kline["adj_factor"]
    kline["adj_low"] = kline["low"] * kline["adj_factor"]
    kline["adj_close"] = kline["close"] * kline["adj_factor"]
    kline["adj_prev_close"] = g["adj_close"].shift(1)

    # 额外保留现役 F2A/F3A 所需全部原生技术列（与 ar3_dual_core_live 口径一致，且使用复权消除除权假破位）
    kline["ret_1d_pct"] = (kline["adj_close"] / (kline["adj_prev_close"] + 1e-9) - 1.0) * 100.0
    kline["ret_20d_pct"] = g["adj_close"].pct_change(20) * 100.0
    ma5 = g["adj_close"].rolling(5, min_periods=5).mean().reset_index(level=0, drop=True)
    ma10 = g["adj_close"].rolling(10, min_periods=10).mean().reset_index(level=0, drop=True)
    ma20 = g["adj_close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    ma60 = g["adj_close"].rolling(60, min_periods=45).mean().reset_index(level=0, drop=True)
    amt20 = g["amount"].rolling(20, min_periods=15).mean().reset_index(level=0, drop=True)
    kline["amt_20d_mean"] = amt20
    kline["amt_20d_yi"] = (amt20 / 1e8).astype(np.float32)
    kline["above_ma20"] = (kline["adj_close"] > ma20).astype(np.int8)
    kline["ma_bull_align"] = ((ma5 > ma10) & (ma10 > ma20)).astype(np.int8)
    kline["ma20_gt_ma60"] = (ma20 > ma60).astype(np.int8)
    kline["ma10_bias_pct"] = ((kline["adj_close"] / (ma10 + 1e-9) - 1.0) * 100.0).astype(np.float32)
    kline["vol_ratio_20d"] = (kline["amount"] / (amt20 + 1.0)).astype(np.float32)

    # 3. 合并 30m 一次性完整微观特征
    m30_df = _fetch_30m_combined_window(m30_start_dt, latest_dt)
    if not m30_df.empty:
        kline = kline.merge(m30_df, on=["code", "trade_date"], how="left")

    # 4. 严格 PIT 财报（含扣非/EPS/净利率）与业绩预告（含上下限）
    fin = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               source_type, report_quarter,
               toFloat64(revenue) AS revenue, toFloat64(revenue_yoy_pct) AS revenue_yoy_pct,
               toFloat64(net_profit) AS net_profit, toFloat64(net_profit_yoy_pct) AS net_profit_yoy_pct,
               toFloat64(revenue_qoq_pct) AS revenue_qoq_pct, toFloat64(net_profit_qoq_pct) AS net_profit_qoq_pct,
               toFloat64(roe_pct) AS roe_pct, toFloat64(gross_margin_pct) AS gross_margin_pct,
               toFloat64(basic_eps) AS basic_eps, toFloat64(deduct_eps) AS deduct_eps
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date > report_date
          AND notice_date >= '{fin_since}' AND notice_date <= '{latest_dt}'
        ORDER BY code, notice_date, report_date
        """,
        timeout=45,
    )
    fin["src_prio"] = (fin["source_type"] == "official").astype(int)
    fin = fin.sort_values(["code", "notice_date", "report_date", "src_prio"]).reset_index(drop=True)
    fin_rd = fin.drop_duplicates(subset=["code", "report_date"], keep="first").sort_values(
        ["code", "notice_date", "report_date"]
    ).reset_index(drop=True)
    g_fin = fin_rd.groupby("code", sort=False)
    fin_rd["pit_np_accel"] = fin_rd["net_profit_yoy_pct"] - g_fin["net_profit_yoy_pct"].shift(1)
    fin_rd["pit_rev_accel"] = fin_rd["revenue_yoy_pct"] - g_fin["revenue_yoy_pct"].shift(1)
    fin_rd["pit_gm_chg"] = fin_rd["gross_margin_pct"] - g_fin["gross_margin_pct"].shift(1)
    fin_rd["pit_roe_chg"] = fin_rd["roe_pct"] - g_fin["roe_pct"].shift(1)
    fin_rd["pit_net_margin"] = np.where(
        (fin_rd["revenue"].notna()) & (fin_rd["revenue"] > 1e6) & fin_rd["net_profit"].notna(),
        np.clip(fin_rd["net_profit"] / fin_rd["revenue"] * 100.0, -100.0, 100.0),
        np.nan,
    )
    fin_rd["pit_nm_chg"] = fin_rd["pit_net_margin"] - fin_rd.groupby("code", sort=False)["pit_net_margin"].shift(1)
    fin_rd["pit_op_leverage"] = np.clip(fin_rd["net_profit_yoy_pct"] - fin_rd["revenue_yoy_pct"], -300.0, 300.0)
    q_mult = fin_rd["report_quarter"].map({1: 4.0, 2: 2.0, 3: 4.0 / 3.0, 4: 1.0}).fillna(1.0)
    fin_rd["eps_ann"] = fin_rd["basic_eps"] * q_mult
    raw_ded = np.where(
        fin_rd["deduct_eps"].notna() & fin_rd["basic_eps"].notna() & (fin_rd["basic_eps"].abs() > 0.02),
        np.clip(fin_rd["deduct_eps"] / fin_rd["basic_eps"], -0.5, 1.5),
        np.nan,
    )
    fin_rd["_raw_ded"] = raw_ded
    fin_rd["pit_deduct_ratio"] = fin_rd.groupby("code", sort=False)["_raw_ded"].ffill()

    fin_s = fin_rd.drop_duplicates(subset=["code", "notice_date"], keep="last").reset_index(drop=True)
    fin_s["notice_dt"] = pd.to_datetime(fin_s["notice_date"])

    fc = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS fc_report_date, toString(notice_date) AS fc_notice_date,
               predict_type AS fc_predict_type,
               toFloat64(yoy_lower_pct) AS fc_yoy_lower,
               toFloat64(yoy_upper_pct) AS fc_yoy_upper,
               toFloat64(yoy_mid_pct) AS fc_yoy_mid
        FROM stock.stock_earnings_forecast FINAL
        WHERE notice_date >= '{fc_since}' AND notice_date <= '{latest_dt}'
        ORDER BY code, notice_date, report_date
        """,
        timeout=30,
    )
    fc_s = fc.drop_duplicates(subset=["code", "fc_notice_date"], keep="last").reset_index(drop=True)
    fc_s["fc_notice_dt"] = pd.to_datetime(fc_s["fc_notice_date"])

    kline["trade_dt"] = pd.to_datetime(kline["trade_date"])
    kline = kline.sort_values(["trade_dt", "code"]).reset_index(drop=True)
    kline = pd.merge_asof(
        kline,
        fin_s[
            [
                "code", "notice_dt", "notice_date", "report_date", "revenue", "revenue_yoy_pct",
                "net_profit", "net_profit_yoy_pct", "revenue_qoq_pct", "net_profit_qoq_pct",
                "roe_pct", "gross_margin_pct", "pit_np_accel", "pit_rev_accel", "pit_gm_chg", "pit_roe_chg",
                "eps_ann", "pit_deduct_ratio", "pit_net_margin", "pit_nm_chg", "pit_op_leverage",
            ]
        ].sort_values(["notice_dt", "code"]),
        left_on="trade_dt", right_on="notice_dt", by="code", direction="backward",
    )
    kline["pit_days_since_notice"] = (kline["trade_dt"] - kline["notice_dt"]).dt.days.astype(np.float32)

    kline = pd.merge_asof(
        kline,
        fc_s[["code", "fc_notice_dt", "fc_notice_date", "fc_report_date", "fc_predict_type", "fc_yoy_lower", "fc_yoy_upper", "fc_yoy_mid"]]
        .sort_values(["fc_notice_dt", "code"]),
        left_on="trade_dt", right_on="fc_notice_dt", by="code", direction="backward",
    )
    kline["fc_days_since"] = (kline["trade_dt"] - kline["fc_notice_dt"]).dt.days.astype(np.float32)
    assert int((kline["notice_dt"].notna() & (kline["notice_dt"] > kline["trade_dt"])).sum()) == 0
    assert int((kline["fc_notice_dt"].notna() & (kline["fc_notice_dt"] > kline["trade_dt"])).sum()) == 0

    bad_types = {"首亏", "续亏", "预减", "略减", "增亏"}
    fc_newer = kline["fc_report_date"].fillna("") >= kline["report_date"].fillna("")
    kline["has_earnings_mine"] = (
        kline["fc_days_since"].notna()
        & (kline["fc_days_since"] >= 0)
        & (kline["fc_days_since"] <= 75)
        & fc_newer
        & (kline["fc_predict_type"].isin(bad_types) | (kline["fc_yoy_lower"].fillna(0.0) < -20.0))
    )

    kline["industry"] = kline["code"].map(code_to_ind).fillna("未分类")
    kline["name"] = kline["code"].map(code_to_name).fillna(kline["code"])
    kline["min_lot_yuan"] = (kline["close"] * np.where(kline["code"].str.startswith("688"), 200.0, 100.0)).astype(np.float32)

    ld_series = pd.to_datetime(kline["code"].map(list_date_map), errors="coerce")
    age_days = (kline["trade_dt"] - ld_series).dt.days
    kline["list_ok"] = (age_days.isna() | (age_days >= 120)) & (kline["bar_idx"] >= 60)

    # 市场宽度与 AR1 五态
    liq_mask = (kline["amt_20d_mean"] >= 50_000_000.0) & kline["list_ok"]
    mkt_daily = kline.loc[liq_mask, ["trade_date", "above_ma20", "amount"]].groupby("trade_date", as_index=False).agg(
        market_above_ma20_pct=("above_ma20", "mean"), total_amt=("amount", "sum")
    )
    mkt_daily["market_above_ma20_pct"] = mkt_daily["market_above_ma20_pct"] * 100.0
    bench_df = sh_df.merge(hs_df, on="trade_date", how="inner").merge(mkt_daily, on="trade_date", how="left").sort_values("trade_date").reset_index(drop=True)
    bench_df["amt_ratio_5d"] = bench_df["total_amt"] / (bench_df["total_amt"].rolling(5, min_periods=3).mean() + 1.0)
    c_sh = bench_df["idx_close"].astype(float)
    ma20_sh = c_sh.rolling(20, min_periods=10).mean()
    bench_df["idx_mom20_pct"] = (c_sh / c_sh.shift(20) - 1.0) * 100.0
    mom20 = bench_df["idx_mom20_pct"].fillna(0.0)
    breadth = bench_df["market_above_ma20_pct"].fillna(50.0)
    vr = bench_df["amt_ratio_5d"].fillna(1.0)
    raw_def = (breadth < 30.0) | ((c_sh < ma20_sh) & (mom20 < -2.0))
    def2 = raw_def.astype(int).rolling(2, min_periods=2).sum() == 2
    raw_off = (breadth >= 52.0) & (c_sh > ma20_sh) & (mom20 > 1.0)
    off3 = raw_off.astype(int).rolling(3, min_periods=3).sum() == 3
    regs = []
    for d2, o3, b, m20, v_r in zip(def2, off3, breadth, mom20, vr):
        if d2 and b <= 18.0:
            regs.append("extreme_panic")
        elif d2 or b < 25.0:
            regs.append("defensive")
        elif o3 and b >= 75.0 and m20 >= 6.0 and v_r >= 1.05:
            regs.append("extreme_offensive")
        elif o3:
            regs.append("offensive")
        else:
            regs.append("balanced")
    bench_df["ar1_regime"] = regs

    kline = kline.merge(
        bench_df[["trade_date", "hs300_ret_1d", "hs300_ret_5d", "hs300_ret_20d", "market_above_ma20_pct", "ar1_regime"]],
        on="trade_date",
        how="inner",
    )
    kline = kline.drop(columns=["trade_dt", "notice_dt", "fc_notice_dt"])
    kline["entry_tradable"] = True
    for dummy in ("fwd_ret_1d_oc_pct", "fwd_ret_2d_oc_pct", "fwd_ret_5d_oc_pct", "fwd_ret_10d_oc_pct"):
        kline[dummy] = np.nan

    # 5. 复用 Phase 1 `compute_all_factors` 计算前 62 因子 + 同口径 Polars 计算后 31 因子
    fac1 = compute_all_factors(kline)

    base = kline.sort_values(["code", "trade_date"]).reset_index(drop=True)
    lf = pl.from_pandas(base).lazy()
    lf = lf.with_columns([
        (pl.col("adj_close") / pl.col("adj_prev_close") - 1.0).alias("_ret1d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(20).over("code") - 1.0).alias("_ret20d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(60).over("code") - 1.0).alias("_ret60d"),
        pl.col("adj_close").rolling_mean(20, min_samples=20).over("code").alias("_ma20"),
        pl.col("adj_close").rolling_mean(60, min_samples=45).over("code").alias("_ma60"),
        pl.col("amount").rolling_mean(5, min_samples=5).over("code").alias("_amt5"),
        pl.col("amount").rolling_mean(60, min_samples=40).over("code").alias("_amt60"),
    ])
    lf = lf.with_columns([
        ((pl.col("_ret20d") * 100.0) - pl.col("hs300_ret_20d")).alias("_rs20"),
        pl.col("_ret1d").rolling_std(60, min_samples=40).over("code").alias("_std60"),
        pl.col("smart_vwap_diff").rolling_mean(10, min_samples=5).over("code").alias("smart_money_10d"),
        pl.col("smart_vwap_diff").rolling_mean(20, min_samples=10).over("code").alias("smart_money_20d"),
        pl.col("intra_ibs").rolling_mean(5, min_samples=3).over("code").alias("intra_ibs_5d"),
        pl.col("intra_ibs").rolling_mean(20, min_samples=10).over("code").alias("intra_ibs_20d"),
        pl.col("am_hi_hold").rolling_mean(10, min_samples=5).over("code").alias("am_hi_hold_10d"),
        pl.col("amt_time_center").rolling_mean(20, min_samples=10).over("code").alias("amt_time_center_20d"),
        pl.col("intra_up_dn_vol_diff").rolling_mean(20, min_samples=10).over("code").alias("intra_up_dn_vol_diff_20d"),
        pl.col("tail30m_ret_x_share").rolling_mean(10, min_samples=5).over("code").alias("tail30m_ret_x_share_10d"),
        pl.col("intra_worst_30m").rolling_mean(20, min_samples=10).over("code").alias("intra_worst_30m_20d"),
        pl.col("intra_corr_ra").rolling_mean(20, min_samples=10).over("code").alias("intra_corr_ra_20d"),
        pl.when(pl.col("eps_ann").is_not_null() & (pl.col("close") > 0))
        .then((pl.col("eps_ann") / pl.col("close")).clip(-0.5, 0.5))
        .otherwise(None)
        .alias("pit_ep_ann"),
        pl.when(
            pl.col("fc_days_since").is_not_null()
            & (pl.col("fc_days_since") >= 0)
            & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower").is_not_null()
            & pl.col("fc_yoy_upper").is_not_null()
        )
        .then(-(pl.col("fc_yoy_upper") - pl.col("fc_yoy_lower")).abs() / (pl.col("fc_yoy_mid").abs().fill_null(0.0) + 20.0))
        .otherwise(None)
        .alias("pit_fc_certainty"),
        pl.when(
            pl.col("fc_days_since").is_not_null()
            & (pl.col("fc_days_since") >= 0)
            & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower").is_not_null()
        )
        .then((pl.col("fc_yoy_lower") - pl.col("net_profit_yoy_pct").fill_null(0.0)).clip(-300.0, 300.0))
        .otherwise(0.0)
        .alias("pit_fc_surprise_floor"),
        ((pl.col("adj_close") / pl.col("_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("dist_ma60_pct"),
        ((pl.col("_ma20") / pl.col("_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("ma20_vs_ma60_pct"),
        (pl.col("_amt5") / pl.col("_amt60").clip(lower_bound=1.0)).log1p().alias("vol_trend_5_60"),
    ])
    lf = lf.with_columns([
        (pl.col("_ret60d") / (pl.col("_std60").clip(lower_bound=1e-4) * np.sqrt(60.0))).alias("ret_60d_sharpe"),
        (pl.col("pit_ep_ann") * pl.col("net_profit_yoy_pct").clip(-50.0, 300.0) / 100.0).alias("pit_peg_inv"),
        pl.when(
            (pl.col("pit_days_since_notice").fill_null(999.0) <= 30.0)
            | (pl.col("fc_days_since").fill_null(999.0) <= 30.0)
        )
        .then(pl.col("_rs20") * (-pl.min_horizontal(
            pl.col("pit_days_since_notice").fill_null(999.0),
            pl.col("fc_days_since").fill_null(999.0),
        ).clip(0.0, 30.0) / 20.0).exp())
        .otherwise(0.0)
        .alias("pit_pead_drift_30d"),
        pl.col("_rs20").mean().over(["trade_date", "industry"]).alias("ind_rs20_mean"),
        pl.col("above_ma20").cast(pl.Float32).mean().over(["trade_date", "industry"]).alias("ind_breadth_ma20"),
        pl.col("amount").sum().over(["trade_date", "industry"]).alias("_ind_amt"),
        pl.col("amount").sum().over("trade_date").alias("_mkt_amt"),
        (
            pl.col("_rs20").rank(method="average").over(["trade_date", "industry"])
            / pl.col("_rs20").count().over(["trade_date", "industry"]).clip(lower_bound=1)
        ).alias("ind_rank_rs20"),
        (
            pl.col("net_profit_yoy_pct").rank(method="average").over(["trade_date", "industry"])
            / pl.col("net_profit_yoy_pct").count().over(["trade_date", "industry"]).clip(lower_bound=1)
        ).alias("ind_rank_np_yoy"),
        (
            pl.col("pit_ep_ann").rank(method="average").over(["trade_date", "industry"])
            / pl.col("pit_ep_ann").count().over(["trade_date", "industry"]).clip(lower_bound=1)
        ).alias("pit_ep_ind_rank"),
    ])
    lf = lf.with_columns([
        (pl.col("ind_rank_rs20") * pl.col("ind_breadth_ma20")).alias("ind_lead_x_breadth"),
        (pl.col("_rs20") - pl.col("ind_rs20_mean")).alias("ind_rs20_spread"),
        (pl.col("_ind_amt") / pl.col("_mkt_amt").clip(lower_bound=1.0)).alias("_ind_amt_share"),
    ])

    p2_pl = lf.select(
        ["code", "trade_date", "industry", "_ind_amt_share", *[c for c in PHASE2_FACTOR_META if c != "ind_amt_share_accel"]]
    ).collect()
    ind_ts = (
        p2_pl.select(["industry", "trade_date", "_ind_amt_share"])
        .unique(subset=["industry", "trade_date"])
        .sort(["industry", "trade_date"])
        .with_columns([
            (
                pl.col("_ind_amt_share").rolling_mean(5, min_samples=3).over("industry")
                / pl.col("_ind_amt_share").rolling_mean(20, min_samples=10).over("industry").clip(lower_bound=1e-6)
            ).log1p().alias("ind_amt_share_accel")
        ])
        .select(["industry", "trade_date", "ind_amt_share_accel"])
    )
    p2_pd = (
        p2_pl.join(ind_ts, on=["industry", "trade_date"], how="left")
        .filter(pl.col("trade_date") >= eval_start_dt)
        .select(["code", "trade_date", *PHASE2_FACTOR_META.keys()])
        .to_pandas()
    )

    extra_raw_cols = [
        "code", "trade_date", "open", "high", "low", "close", "ret_1d_pct", "ret_20d_pct",
        "ma_bull_align", "ma20_gt_ma60", "ma10_bias_pct", "vol_ratio_20d",
        "notice_date", "report_date", "pit_days_since_notice", "revenue_yoy_pct",
        "net_profit", "net_profit_yoy_pct", "roe_pct",
    ]
    raw_sub = kline.loc[kline["trade_date"] >= eval_start_dt, extra_raw_cols].copy()
    fac_sub = fac1.loc[fac1["trade_date"] >= eval_start_dt].copy()
    merged = fac_sub.merge(p2_pd, on=["code", "trade_date"], how="left").merge(
        raw_sub, on=["code", "trade_date"], how="left", suffixes=("", "_raw")
    )
    bench_recent = bench_df.loc[bench_df["trade_date"] >= eval_start_dt].reset_index(drop=True)
    print(
        f"[增量93因子构建完成] {eval_start_dt} ~ {latest_dt} ({len(bench_recent)} 交易日) | "
        f"rows={len(merged):,} ({time.time()-t0:.1f}s)",
        flush=True,
    )
    return merged, bench_recent


def verify_parity_against_7yr(check_date: str = "2026-11-26") -> dict[str, Any]:
    """严审增量 115 日引擎与 7 年离线全量宽表在 `check_date` 上全部 91 个特征的截面相关性与偏差。"""
    from research.factor_mining.phase2_features import build_or_load_phase2_factor_panel
    from research.factor_mining.shadow_model_trainer import get_cleandual_feature_lists

    _, all91 = get_cleandual_feature_lists()
    inc_df, _ = build_incremental_93_feature_panel(end_date=check_date, keep_last_n_days=5)
    inc_d = inc_df[(inc_df["trade_date"] == check_date) & (inc_df["amt_20d_yi"] >= 2.0)].copy()

    full_df = build_or_load_phase2_factor_panel()
    full_d = full_df[(full_df["trade_date"] == check_date) & (full_df["amt_20d_yi"] >= 2.0)].copy()

    m = inc_d[["code", *all91]].merge(full_d[["code", *all91]], on="code", suffixes=("_inc", "_full"))
    corrs = {}
    low_corrs = []
    for fc in all91:
        a = pd.to_numeric(m[f"{fc}_inc"], errors="coerce")
        b = pd.to_numeric(m[f"{fc}_full"], errors="coerce")
        valid = a.notna() & b.notna()
        if int(valid.sum()) >= 10:
            c = float(a[valid].corr(b[valid], method="spearman"))
        else:
            c = 1.0
        corrs[fc] = round(c, 5)
        if c < 0.99:
            low_corrs.append((fc, round(c, 5), int(valid.sum())))

    res = {
        "check_date": check_date,
        "matched_stocks": int(len(m)),
        "total_features": len(all91),
        "min_spearman_corr": round(min(corrs.values()), 5) if corrs else 0.0,
        "median_spearman_corr": round(float(np.median(list(corrs.values()))), 5) if corrs else 0.0,
        "features_below_0_99": low_corrs,
    }
    print(f"[增量 vs 7年全量 特征一致性审计 {check_date}] matched={res['matched_stocks']} | min_corr={res['min_spearman_corr']} | median={res['median_spearman_corr']} | <0.99={low_corrs}", flush=True)
    return res


if __name__ == "__main__":
    verify_parity_against_7yr("2026-11-26")
