# -*- coding: utf-8 -*-
"""Phase 2 第二代高阶正交特征工厂与精确带平仓日(trail10_exit_date)的因果标签底座。

严格遵循防前视泄露与零冲突铁律：
1. 严格只读 ClickHouse（不修改任何正式表或 Phase 1 既有缓存）；
2. 新增四大高阶增量维度（全部 100% 因果，T 日收盘已知）：
   - 维度 A：30m 深度微观结构（Smart Money 聪明钱价差、日内 IBS 承接位置、早盘高点守卫度、
     成交量时间重心、上下行 30m 波动率不对称、尾盘量价冲击、盘中最差 30m 砸盘跌幅、30m 日内量价相关）；
   - 维度 B：145 申万二级行业共振与龙头身位（行业平均超额动量、行业站上 MA20 广度、
     行业资金占比加速度、个股行业内动量排位、行业内业绩排位、强行业真龙交互项）；
   - 维度 C：PIT 深度财报含金量 + 动态估值 + 预告确定性 + PEAD 漂移承接
     （扣非盈利含金量 deduct_eps/basic_eps、年化动态盈利收益率 EP 及行业相对估值、
     净利率及变动、利润-营收经营杠杆剪刀差、业绩预告区间收敛确定性、PEAD 公告后超额承接）；
   - 维度 D：精确带 `trail10_exit_date`（真实触发 -10% 追踪/止损/满60日平仓日）与
     路径回撤调整效用 `fwd_trail10_calmar_u`、截尾稳健收益 `fwd_trail10_clip` 的全量因果目标表，
     用于 100% 零泄露 Purged Expanding Walk-Forward！
"""
from __future__ import annotations

import time
from typing import Any

import numba
import numpy as np
import pandas as pd
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq

from research.factor_mining.alpha_factory import FACTOR_META, build_or_load_factor_panel
from research.factor_mining.ch_data_loader import (
    CACHE_DIR,
    END_DATE,
    build_or_load_7yr_research_panel,
    ch_query_df,
)

PHASE2_FACTOR_META: dict[str, dict[str, str]] = {
    # --- 维度 A：30m 深度微观结构 (Smart Money & 盘中路径) ---
    "smart_money_10d": {"group": "P2_SMART_30M", "desc": "10日30m聪明钱VWAP偏离(高信息bar均价-全天均价)"},
    "smart_money_20d": {"group": "P2_SMART_30M", "desc": "20日30m聪明钱VWAP偏离(高信息bar均价-全天均价)"},
    "intra_ibs_5d": {"group": "P2_SMART_30M", "desc": "5日30m日内收盘相对高低点承接位置IBS均值"},
    "intra_ibs_20d": {"group": "P2_SMART_30M", "desc": "20日30m日内收盘相对高低点承接位置IBS均值"},
    "am_hi_hold_10d": {"group": "P2_SMART_30M", "desc": "10日收盘相对早盘高点守卫度(防早盘诱多回落)"},
    "amt_time_center_20d": {"group": "P2_SMART_30M", "desc": "20日成交额时间重心(越偏午盘/尾盘越稳健)"},
    "intra_up_dn_vol_diff_20d": {"group": "P2_SMART_30M", "desc": "20日30m上行波动减下行波动不对称性"},
    "tail30m_ret_x_share_10d": {"group": "P2_SMART_30M", "desc": "10日尾盘30m收益×尾盘成交占比冲击"},
    "intra_worst_30m_20d": {"group": "P2_SMART_30M", "desc": "20日盘中单根30m最大跌幅均值(越小越防砸盘)"},
    "intra_corr_ra_20d": {"group": "P2_SMART_30M", "desc": "20日盘中30m收益与成交额相关性均值"},
    # --- 维度 B：145 申万二级行业共振与真龙身位 ---
    "ind_rs20_mean": {"group": "P2_IND_LEADER", "desc": "所属行业20日平均超额收益(板块主线动量)"},
    "ind_breadth_ma20": {"group": "P2_IND_LEADER", "desc": "所属行业站上MA20个股占比(板块共振广度)"},
    "ind_amt_share_accel": {"group": "P2_IND_LEADER", "desc": "所属行业全市场成交占比5d/20d吸金加速度"},
    "ind_rank_rs20": {"group": "P2_IND_LEADER", "desc": "个股在所属行业内的20日动量百分位(真龙身位)"},
    "ind_rank_np_yoy": {"group": "P2_IND_LEADER", "desc": "个股在所属行业内的业绩增速百分位"},
    "ind_lead_x_breadth": {"group": "P2_IND_LEADER", "desc": "强广度行业内真龙交互项(rank_rs20 * breadth)"},
    "ind_rs20_spread": {"group": "P2_IND_LEADER", "desc": "个股相对所属行业平均20日超额收益差"},
    # --- 维度 C：PIT 扣非含金量 + 动态估值 + 经营杠杆 + 预告确定性 + PEAD ---
    "pit_ep_ann": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT年化动态盈利收益率(annualized_eps/close)"},
    "pit_ep_ind_rank": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT动态盈利收益率行业内相对便宜度分位"},
    "pit_peg_inv": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT成长估值性价比(clip(np_yoy)*ep_ann)"},
    "pit_deduct_ratio": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT扣非主业盈利含金量(deduct_eps/basic_eps)"},
    "pit_net_margin": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT销售净利率(net_profit/revenue)"},
    "pit_nm_chg": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT销售净利率环比上期改善度"},
    "pit_op_leverage": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT经营杠杆剪刀差(np_yoy - rev_yoy)"},
    "pit_fc_certainty": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT业绩预告区间收敛确定性(越窄越确定)"},
    "pit_fc_surprise_floor": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT业绩预告下限相对上期增速保底跃迁"},
    "pit_pead_drift_30d": {"group": "P2_PIT_QUALITY_VAL", "desc": "PIT财报/预告发布30日内相对强势漂移PEAD"},
    # --- 维度 D：中长周期形态质量与多尺度动量 ---
    "dist_ma60_pct": {"group": "P2_MULTI_HORIZON", "desc": "收盘相对60日均线位置(趋势健康度)"},
    "ma20_vs_ma60_pct": {"group": "P2_MULTI_HORIZON", "desc": "20日均线相对60日均线多头扩张度"},
    "vol_trend_5_60": {"group": "P2_MULTI_HORIZON", "desc": "5日均额相对60日均额温和放量比"},
    "ret_60d_sharpe": {"group": "P2_MULTI_HORIZON", "desc": "60日趋势夏普(ret_60d / std_60d)"},
}


def load_or_build_30m_v2_features(
    *,
    years: tuple[int, ...] = (2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026),
    force_rebuild: bool = False,
) -> pd.DataFrame:
    """按年分区裁剪从 `stock.kline_minute_30` 一次性提取第二代 30m Smart Money 与日内微观路径特征。"""
    cache_path = CACHE_DIR / f"intraday_30m_v2_{years[0]}_{years[-1]}.parquet"
    if not force_rebuild and cache_path.exists():
        t0 = time.time()
        df = pq.read_table(cache_path).to_pandas()
        print(f"[加载30m二代微观缓存] {len(df):,} 行 ({time.time()-t0:.1f}s)", flush=True)
        return df

    frames: list[pd.DataFrame] = []
    for yr in years:
        t0 = time.time()
        # 在 ClickHouse 内按 (code, trade_date) 聚合并用 arraySort 直接算 Smart Money 前2根最聪明30m bar的VWAP！
        sql = f"""
        SELECT
            code,
            trade_date,
            toFloat32(
                if(
                    sum_amt > 0 AND sum_vol > 0 AND smart_vol > 0,
                    (smart_amt / (smart_vol * 100.0)) / (sum_amt / (sum_vol * 100.0)) - 1.0,
                    nan
                )
            ) AS smart_vwap_diff,
            toFloat32(
                if(day_hi > day_lo AND day_hi > 0, (close_last - day_lo) / (day_hi - day_lo), 0.5)
            ) AS intra_ibs,
            toFloat32(
                if(am_hi > 0 AND close_last > 0, close_last / am_hi - 1.0, nan)
            ) AS am_hi_hold,
            toFloat32(
                if(sum_amt > 0, weighted_bar_idx / sum_amt, 4.5)
            ) AS amt_time_center,
            toFloat32(up_vol_30m - dn_vol_30m) AS intra_up_dn_vol_diff,
            toFloat32(tail_ret * tail_share) AS tail30m_ret_x_share,
            toFloat32(worst_bar_ret) AS intra_worst_30m,
            toFloat32(corr_ra) AS intra_corr_ra
        FROM (
            SELECT
                code,
                toString(toDate(dt)) AS trade_date,
                argMax(close, dt) AS close_last,
                max(high) AS day_hi,
                min(low) AS day_lo,
                maxIf(high, formatDateTime(dt, '%H:%i') <= '11:30') AS am_hi,
                sum(amount) AS sum_amt,
                sum(volume) AS sum_vol,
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
                ) AS tail_ret,
                if(sum(amount) > 0, sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00') / sum(amount), 0.0) AS tail_share,
                coalesce(corr(bar_ret, log1p(greatest(amount, 0.0))), 0.0) AS corr_ra,
                -- Smart Money: 按 S = |bar_ret| / sqrt(amount + 1) 降序取前 2 根高信息量 bar（约前25%）的 VWAP
                arraySum(
                    arraySlice(
                        arrayReverseSort(x -> x.1, groupArray((smart_s, amount))),
                        1, 2
                    ).2
                ) AS smart_amt,
                arraySum(
                    arraySlice(
                        arrayReverseSort(x -> x.1, groupArray((smart_s, volume))),
                        1, 2
                    ).2
                ) AS smart_vol
            FROM (
                SELECT
                    code,
                    dt,
                    open,
                    high,
                    low,
                    close,
                    volume,
                    amount,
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
                    WHERE datetime >= '{yr}-01-01 00:00:00'
                      AND datetime <= '{yr}-12-31 23:59:59'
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
        df_y = ch_query_df(sql, timeout=240)
        print(f"  [30m二代微观聚合] {yr}年: {len(df_y):,} 行 ({time.time()-t0:.1f}s)", flush=True)
        if not df_y.empty:
            frames.append(df_y)

    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if not out.empty:
        # 裁剪极端异常值（如偶发除权/数据毛刺）
        out["smart_vwap_diff"] = np.where(
            out["smart_vwap_diff"].abs() <= 0.15, out["smart_vwap_diff"], np.nan
        ).astype(np.float32)
        out["am_hi_hold"] = np.where(
            (out["am_hi_hold"] >= -0.30) & (out["am_hi_hold"] <= 0.30), out["am_hi_hold"], np.nan
        ).astype(np.float32)
        out["intra_ibs"] = out["intra_ibs"].clip(0.0, 1.0).astype(np.float32)
        out["intra_corr_ra"] = np.where(np.isfinite(out["intra_corr_ra"]), out["intra_corr_ra"], 0.0).astype(np.float32)
        pq.write_table(pa.Table.from_pandas(out, preserve_index=False), cache_path)
        print(f"[30m二代微观特征缓存完成] {len(out):,} 行 -> {cache_path}", flush=True)
    return out


def load_or_build_pit_v2_extra(*, force_rebuild: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    """只读提取 `stock_financial_disclosure` 扣非/EPS/净利率 与 `stock_earnings_forecast` 上下限区间，做严格 PIT 准备。"""
    fin_cache = CACHE_DIR / "pit_fin_v2_extra.parquet"
    fc_cache = CACHE_DIR / "pit_fc_v2_extra.parquet"
    if not force_rebuild and fin_cache.exists() and fc_cache.exists():
        return pd.read_parquet(fin_cache), pd.read_parquet(fc_cache)

    t0 = time.time()
    fin = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               source_type, report_quarter,
               toFloat64(revenue) AS revenue,
               toFloat64(net_profit) AS net_profit,
               toFloat64(revenue_yoy_pct) AS revenue_yoy_pct,
               toFloat64(net_profit_yoy_pct) AS net_profit_yoy_pct,
               toFloat64(basic_eps) AS basic_eps,
               toFloat64(deduct_eps) AS deduct_eps
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date > report_date
          AND notice_date >= '2018-06-01' AND notice_date <= '{END_DATE}'
        ORDER BY code, notice_date, report_date
        """
    )
    fin["src_prio"] = (fin["source_type"] == "official").astype(int)
    fin = fin.sort_values(["code", "notice_date", "report_date", "src_prio"]).reset_index(drop=True)
    # 逐报告期先算净利率与环比变动、经营杠杆、年化 EPS、扣非含金量（含向后 ffill 最新中报/年报扣非占比）
    fin_rd = fin.drop_duplicates(subset=["code", "report_date"], keep="first").sort_values(
        ["code", "notice_date", "report_date"]
    ).reset_index(drop=True)
    fin_rd["pit_net_margin"] = np.where(
        (fin_rd["revenue"].notna()) & (fin_rd["revenue"] > 1e6) & fin_rd["net_profit"].notna(),
        np.clip(fin_rd["net_profit"] / fin_rd["revenue"] * 100.0, -100.0, 100.0),
        np.nan,
    )
    g_fin = fin_rd.groupby("code", sort=False)
    fin_rd["pit_nm_chg"] = fin_rd["pit_net_margin"] - g_fin["pit_net_margin"].shift(1)
    fin_rd["pit_op_leverage"] = np.clip(
        fin_rd["net_profit_yoy_pct"] - fin_rd["revenue_yoy_pct"], -300.0, 300.0
    )
    q_mult = fin_rd["report_quarter"].map({1: 4.0, 2: 2.0, 3: 4.0 / 3.0, 4: 1.0}).fillna(1.0)
    fin_rd["eps_ann"] = fin_rd["basic_eps"] * q_mult
    raw_ded_ratio = np.where(
        fin_rd["deduct_eps"].notna() & fin_rd["basic_eps"].notna() & (fin_rd["basic_eps"].abs() > 0.02),
        np.clip(fin_rd["deduct_eps"] / fin_rd["basic_eps"], -0.5, 1.5),
        np.nan,
    )
    fin_rd["_raw_ded_ratio"] = raw_ded_ratio
    # 仅向后（严格按 notice_date 升序）填补最新已公告的扣非含金量（因一季报/三季报常不披露 deduct_eps）
    fin_rd["pit_deduct_ratio"] = fin_rd.groupby("code", sort=False)["_raw_ded_ratio"].ffill()

    fin_out = fin_rd[
        ["code", "notice_date", "report_date", "eps_ann", "pit_deduct_ratio", "pit_net_margin", "pit_nm_chg", "pit_op_leverage"]
    ].drop_duplicates(subset=["code", "notice_date"], keep="last").reset_index(drop=True)

    fc = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS fc_report_date, toString(notice_date) AS fc_notice_date,
               toFloat64(yoy_lower_pct) AS fc_yoy_lower_v2,
               toFloat64(yoy_upper_pct) AS fc_yoy_upper_v2,
               toFloat64(yoy_mid_pct) AS fc_yoy_mid_v2
        FROM stock.stock_earnings_forecast FINAL
        WHERE notice_date >= '2018-06-01' AND notice_date <= '{END_DATE}'
        ORDER BY code, notice_date, report_date
        """
    )
    fc_out = fc.drop_duplicates(subset=["code", "fc_notice_date"], keep="last").reset_index(drop=True)
    fin_out.to_parquet(fin_cache, index=False)
    fc_out.to_parquet(fc_cache, index=False)
    print(f"[PIT二代财务/预告扩展缓存完成] fin={len(fin_out):,}, fc={len(fc_out):,} ({time.time()-t0:.1f}s)", flush=True)
    return fin_out, fc_out


@numba.njit
def _calc_trail10_v2_arrays(
    code_starts: np.ndarray,
    code_ends: np.ndarray,
    date_int: np.ndarray,
    adj_open: np.ndarray,
    adj_close: np.ndarray,
    entry_tradable: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Numba 高速逐股计算 AR4.6 (-10% 止损 / -10% 追踪 / <=60日) 的：
    - 净收益 fwd_trail10_ret_pct
    - 截尾稳健净收益 fwd_trail10_clip (-15% ~ +45%)
    - 路径回撤调整效用 fwd_trail10_calmar_u = clip_ret / (max_intra_dd_pct + 5.0)
    - 持有交易日数 fwd_trail10_hold_days
    - 真实平仓日期编码 fwd_trail10_exit_date_int (用于 100% 物理零泄露 Purged Walk-Forward!)
    """
    n = len(adj_open)
    trail_ret = np.full(n, np.nan, dtype=np.float32)
    trail_clip = np.full(n, np.nan, dtype=np.float32)
    trail_calmar = np.full(n, np.nan, dtype=np.float32)
    hold_days = np.full(n, -1, dtype=np.int16)
    exit_dt = np.full(n, 99999999, dtype=np.int32)

    n_codes = len(code_starts)
    for ci in range(n_codes):
        s = code_starts[ci]
        e = code_ends[ci]
        for i in range(s, e - 2):
            if not entry_tradable[i]:
                continue
            epx = adj_open[i + 1]
            if not (epx > 0.0):
                continue
            if i + 2 >= e:
                continue

            peak_c = epx
            max_dd = 0.0
            c1 = adj_close[i + 1]
            if c1 > peak_c:
                peak_c = c1
            if c1 > 0.0:
                dd1 = (1.0 - c1 / peak_c) * 100.0
                if dd1 > max_dd:
                    max_dd = dd1

            prev_c = c1
            exit_px = np.nan
            exit_j = -1
            max_j = min(e - 1, i + 60)
            sold = False
            for j in range(i + 2, max_j + 1):
                if prev_c / epx - 1.0 <= -0.10 or prev_c / peak_c - 1.0 <= -0.10 or (j - (i + 1)) >= 60:
                    op_j = adj_open[j]
                    if op_j > 0.0:
                        exit_px = op_j
                        exit_j = j
                        sold = True
                        break
                cj = adj_close[j]
                if cj > 0.0:
                    prev_c = cj
                    if cj > peak_c:
                        peak_c = cj
                    ddj = (1.0 - cj / peak_c) * 100.0
                    if ddj > max_dd:
                        max_dd = ddj

            if not sold:
                # 样本末尾未平仓：不纳入严格 Purged 训练集（exit_dt 保持 99999999）
                continue
            if exit_px > 0.0 and exit_j > i:
                r = (exit_px / epx - 1.0) * 100.0 - 0.26
                rc = r
                if rc > 45.0:
                    rc = 45.0
                elif rc < -15.0:
                    rc = -15.0
                trail_ret[i] = np.float32(r)
                trail_clip[i] = np.float32(rc)
                trail_calmar[i] = np.float32(rc / (max_dd + 5.0))
                hold_days[i] = np.int16(exit_j - (i + 1))
                exit_dt[i] = date_int[exit_j]

    return trail_ret, trail_clip, trail_calmar, hold_days, exit_dt


def build_or_load_targets_v2(*, force_rebuild: bool = False) -> pd.DataFrame:
    cache_t = CACHE_DIR / "ar46_targets_v2_7yr.parquet"
    if not force_rebuild and cache_t.exists():
        return pd.read_parquet(cache_t)
    t0 = time.time()
    raw_panel, _ = build_or_load_7yr_research_panel()
    raw_panel = raw_panel.sort_values(["code", "trade_date"]).reset_index(drop=True)
    codes = raw_panel["code"].astype(str).to_numpy()
    date_int = raw_panel["trade_date"].str.replace("-", "", regex=False).astype(np.int32).to_numpy()

    starts, ends = [], []
    n = len(codes)
    if n > 0:
        cur = codes[0]
        s = 0
        for i in range(1, n):
            if codes[i] != cur:
                starts.append(s)
                ends.append(i)
                cur = codes[i]
                s = i
        starts.append(s)
        ends.append(n)

    t_ret, t_clip, t_cal, h_days, ex_dt = _calc_trail10_v2_arrays(
        np.array(starts, dtype=np.int64),
        np.array(ends, dtype=np.int64),
        date_int,
        raw_panel["adj_open"].to_numpy(dtype=np.float64),
        raw_panel["adj_close"].to_numpy(dtype=np.float64),
        raw_panel["entry_tradable"].to_numpy(dtype=np.bool_),
    )
    mask_20 = (raw_panel["trade_date"] >= "2020-01-02").to_numpy()
    out = raw_panel.loc[mask_20, ["code", "trade_date"]].copy()
    out["fwd_trail10_ret_pct"] = t_ret[mask_20]
    out["fwd_trail10_clip"] = t_clip[mask_20]
    out["fwd_trail10_calmar_u"] = t_cal[mask_20]
    out["fwd_trail10_hold_days"] = h_days[mask_20]
    ex_s = pd.Series(ex_dt[mask_20], index=out.index)
    out["fwd_trail10_exit_date"] = np.where(
        ex_s < 99999999,
        ex_s.astype(str).str.slice(0, 4) + "-" + ex_s.astype(str).str.slice(4, 6) + "-" + ex_s.astype(str).str.slice(6, 8),
        "9999-12-31",
    )
    out.to_parquet(cache_t, index=False)
    print(f"[AR4.6 二代精确平仓目标表构建完成] {len(out):,} 行 ({time.time()-t0:.1f}s) -> {cache_t}", flush=True)
    return out


def build_or_load_phase2_factor_panel(*, force_rebuild: bool = False) -> pd.DataFrame:
    """构建并缓存 Phase 2 扩展因子宽表（包含 Phase 1 全部 62 因子 + Phase 2 新增 31 高阶正交因子 = 93 因子）。"""
    cache_p2 = CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet"
    if not force_rebuild and cache_p2.exists():
        t0 = time.time()
        df = pq.read_table(cache_p2).to_pandas()
        print(f"[加载Phase2全量因子宽表缓存] {len(df):,} 行 x {df.shape[1]} 列 ({time.time()-t0:.1f}s)", flush=True)
        return df

    t0 = time.time()
    raw_panel, _ = build_or_load_7yr_research_panel()
    m30_v2 = load_or_build_30m_v2_features()
    fin_v2, fc_v2 = load_or_build_pit_v2_extra()

    # 1. 严格 PIT 合并二代财务/预告扩展字段
    base = raw_panel[
        [
            "code", "trade_date", "industry", "close", "amount", "amt_20d_mean",
            "adj_close", "adj_prev_close", "above_ma20", "hs300_ret_1d", "hs300_ret_20d",
            "net_profit_yoy_pct", "notice_date", "report_date", "pit_days_since_notice",
            "fc_notice_date", "fc_report_date", "fc_days_since",
        ]
    ].copy()
    base["trade_dt"] = pd.to_datetime(base["trade_date"])
    fin_v2["notice_dt"] = pd.to_datetime(fin_v2["notice_date"])
    fc_v2["fc_notice_dt"] = pd.to_datetime(fc_v2["fc_notice_date"])

    base = base.sort_values(["trade_dt", "code"]).reset_index(drop=True)
    base = pd.merge_asof(
        base,
        fin_v2[["code", "notice_dt", "eps_ann", "pit_deduct_ratio", "pit_net_margin", "pit_nm_chg", "pit_op_leverage"]]
        .sort_values(["notice_dt", "code"]),
        left_on="trade_dt", right_on="notice_dt", by="code", direction="backward",
    )
    base = pd.merge_asof(
        base,
        fc_v2[["code", "fc_notice_dt", "fc_yoy_lower_v2", "fc_yoy_upper_v2", "fc_yoy_mid_v2"]]
        .sort_values(["fc_notice_dt", "code"]),
        left_on="trade_dt", right_on="fc_notice_dt", by="code", direction="backward",
    )
    assert int((base["notice_dt"].notna() & (base["notice_dt"] > base["trade_dt"])).sum()) == 0, "PIT fin_v2 违规"
    assert int((base["fc_notice_dt"].notna() & (base["fc_notice_dt"] > base["trade_dt"])).sum()) == 0, "PIT fc_v2 违规"
    base.drop(columns=["trade_dt", "notice_dt", "fc_notice_dt"], inplace=True)

    # 合并 30m 二代微观结构
    base = base.merge(m30_v2, on=["code", "trade_date"], how="left")
    base = base.sort_values(["code", "trade_date"]).reset_index(drop=True)

    # 2. 用 Polars 高速计算全部 31 个第二代高阶因果特征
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
        # 维度 A：30m Smart Money & 路径滚动均值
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
        # 维度 C：PIT 动态估值 + 扣非含金量 + 预告确定性
        pl.when(pl.col("eps_ann").is_not_null() & (pl.col("close") > 0))
        .then((pl.col("eps_ann") / pl.col("close")).clip(-0.5, 0.5))
        .otherwise(None)
        .alias("pit_ep_ann"),
        pl.when(
            pl.col("fc_days_since").is_not_null()
            & (pl.col("fc_days_since") >= 0)
            & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower_v2").is_not_null()
            & pl.col("fc_yoy_upper_v2").is_not_null()
        )
        .then(-(pl.col("fc_yoy_upper_v2") - pl.col("fc_yoy_lower_v2")).abs() / (pl.col("fc_yoy_mid_v2").abs().fill_null(0.0) + 20.0))
        .otherwise(None)
        .alias("pit_fc_certainty"),
        pl.when(
            pl.col("fc_days_since").is_not_null()
            & (pl.col("fc_days_since") >= 0)
            & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower_v2").is_not_null()
        )
        .then((pl.col("fc_yoy_lower_v2") - pl.col("net_profit_yoy_pct").fill_null(0.0)).clip(-300.0, 300.0))
        .otherwise(0.0)
        .alias("pit_fc_surprise_floor"),
        # 维度 D：中长周期多尺度动量与形态质量
        ((pl.col("adj_close") / pl.col("_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("dist_ma60_pct"),
        ((pl.col("_ma20") / pl.col("_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("ma20_vs_ma60_pct"),
        (pl.col("_amt5") / pl.col("_amt60").clip(lower_bound=1.0)).log1p().alias("vol_trend_5_60"),
    ])

    lf = lf.with_columns([
        (pl.col("_ret60d") / (pl.col("_std60").clip(lower_bound=1e-4) * np.sqrt(60.0))).alias("ret_60d_sharpe"),
        (pl.col("pit_ep_ann") * pl.col("net_profit_yoy_pct").clip(-50.0, 300.0) / 100.0).alias("pit_peg_inv"),
        # 公告/预告 30 日内 PEAD 漂移：用最近有效公告日之后是否走强（近似用 min(pit_days, fc_days) <= 30 时的超额动量衰减加权）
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
        # 维度 B：145 行业横截面共振与龙头身位（严格当日同截面计算，零未来函数）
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

    # 行业资金占比加速度：需按行业时间序列算 5d/20d，先聚成 (trade_date, industry) 再 join 回主表确保严格 1 对 1
    p2_df = lf.filter(pl.col("trade_date") >= "2019-11-01").select(
        ["code", "trade_date", "industry", "_ind_amt_share", *[c for c in PHASE2_FACTOR_META if c != "ind_amt_share_accel"]]
    ).collect()

    ind_ts = (
        p2_df.select(["industry", "trade_date", "_ind_amt_share"])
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

    p2_df = (
        p2_df.join(ind_ts, on=["industry", "trade_date"], how="left")
        .filter(pl.col("trade_date") >= "2020-01-02")
        .select(["code", "trade_date", *PHASE2_FACTOR_META.keys()])
    )
    p2_pd = p2_df.to_pandas()
    for col in PHASE2_FACTOR_META.keys():
        if col in p2_pd.columns:
            p2_pd[col] = pd.to_numeric(p2_pd[col], errors="coerce").astype(np.float32)

    # 与 Phase 1 的 62 因子表合并成统一 93 因子宽表
    fac1 = build_or_load_factor_panel()
    merged = fac1.merge(p2_pd, on=["code", "trade_date"], how="left")
    pq.write_table(pa.Table.from_pandas(merged, preserve_index=False), cache_p2)
    print(
        f"[Phase 2 全量93因子宽表构建完成] {len(merged):,} 行 x {merged.shape[1]} 列 "
        f"(新增 {len(PHASE2_FACTOR_META)} 因子, {time.time()-t0:.1f}s) -> {cache_p2}",
        flush=True,
    )
    return merged


if __name__ == "__main__":
    t0 = time.time()
    t2 = build_or_load_targets_v2()
    f2 = build_or_load_phase2_factor_panel()
    print("\n=== Phase 2 新增 31 因子非空率核查 ===")
    liq = f2[f2["amt_20d_yi"] >= 2.0]
    for k, meta in PHASE2_FACTOR_META.items():
        cov = liq[k].notna().mean() * 100.0 if k in liq.columns else 0.0
        print(f"  {k:26s} | cov={cov:5.1f}% | {meta['group']:18s} | {meta['desc']}")
    print(f"\nTargets v2: total={len(t2):,} | closed_valid={(t2['fwd_trail10_exit_date'] < '9999-12-31').sum():,} | elapsed={time.time()-t0:.1f}s")
