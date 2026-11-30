# -*- coding: utf-8 -*-
"""ClickHouse 7 年全量只读数据底座与零未来函数全收益复权加载器（2019-06 ~ 2026-11-26）。

核心铁律：
1. 严格只读 ClickHouse（仅执行 SELECT，直连 127.0.0.1:8123 并绕过本地代理）；
2. `kline_daily` 为不复权原始报价：通过 `stock_dividend_events` 构建严格因果（仅依赖 <= t 的除权除息事件）
   后复权因子 `adj_factor`，彻底消除高送转/大额分红造成的假暴跌与伪负动量；
3. `kline_minute_30` 严格按年分区裁剪（`datetime >= ... AND datetime <= ...`）+ `(code, dt)` 子查询去重 +
   `optimize_aggregation_in_order = 1`，高速提取每日盘中微观结构特征；
4. 财报与业绩预告 100% 按 `notice_date <= trade_date` Point-in-Time 对齐（硬断言零未来函数）；
5. 所有缓存产物落盘于 `F:\\Aistock\\storage\\artifacts\\factor_mining\\cache\\`。
"""
from __future__ import annotations

import io
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ARTIFACT_ROOT = Path(r"F:\Aistock\storage\artifacts\factor_mining")
CACHE_DIR = ARTIFACT_ROOT / "cache"
REPORT_DIR = ARTIFACT_ROOT / "reports"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)

START_WARMUP = "2019-06-01"
START_EVAL = "2020-01-02"
END_DATE = "2026-11-26"
CORE_ETF_CLASSES = ("cn_broad", "cn_dividend", "gold", "overseas", "bond")


def ch_query_df(sql: str, timeout: int = 180) -> pd.DataFrame:
    """只读直连 ClickHouse，Parquet 二进制高速返回 DataFrame。"""
    sql_clean = sql.strip()
    head = sql_clean.lstrip("(").upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        raise ValueError("仅允许只读 SELECT / WITH 查询")
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    payload = (sql_clean + "\nFORMAT Parquet").encode("utf-8")
    req = urllib.request.Request(f"http://{host}:{port}/", data=payload, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    if not raw:
        return pd.DataFrame()
    return pq.read_table(io.BytesIO(raw)).to_pandas()


def _limit_up_thresh(code: str) -> float:
    if code.startswith(("300", "301", "688", "689")):
        return 1.192
    if code.endswith(".BJ") or code.startswith(("8", "4", "92")):
        return 1.292
    return 1.095


def _limit_down_thresh(code: str) -> float:
    if code.startswith(("300", "301", "688", "689")):
        return 0.808
    if code.endswith(".BJ") or code.startswith(("8", "4", "92")):
        return 0.708
    return 0.905


def load_30m_intraday_daily_summary(
    *,
    years: tuple[int, ...] = (2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026),
    force_rebuild: bool = False,
) -> pd.DataFrame:
    """按年分区裁剪从 `stock.kline_minute_30` 聚合每日 30m 盘中微观结构特征（年均 ~10s，零全表扫）。"""
    cache_path = CACHE_DIR / f"intraday_30m_daily_{years[0]}_{years[-1]}.parquet"
    if not force_rebuild and cache_path.exists():
        return pq.read_table(cache_path).to_pandas()

    frames: list[pd.DataFrame] = []
    for yr in years:
        t0 = time.time()
        sql = f"""
        SELECT
            code,
            toString(toDate(dt)) AS trade_date,
            toUInt8(count()) AS bar_cnt,
            toFloat32(argMin(open, dt)) AS open_0,
            toFloat32(argMax(close, dt)) AS close_last,
            toFloat32(argMinIf(close, dt, formatDateTime(dt, '%H:%i') = '11:30')) AS c_1130,
            toFloat32(argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '13:30')) AS o_1330,
            toFloat32(argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00')) AS o_1500,
            toFloat64(sum(amount)) AS sum_amt_30m,
            toFloat64(sum(volume)) AS sum_vol_30m,
            toFloat64(sumIf(amount, formatDateTime(dt, '%H:%i') = '10:00')) AS amt_first30,
            toFloat64(sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00')) AS amt_last30,
            toFloat64(sumIf(amount, formatDateTime(dt, '%H:%i') <= '11:30')) AS amt_am,
            toFloat64(sumIf(amount, formatDateTime(dt, '%H:%i') >= '13:30')) AS amt_pm,
            toFloat32(stddevPop(if(open > 0, (close - open) / open, 0.0))) AS intra_std_30m,
            toUInt8(countIf(close > open)) AS up_bars_30m
        FROM (
            SELECT
                assumeNotNull(code) AS code,
                assumeNotNull(datetime) AS dt,
                argMax(assumeNotNull(open), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS open,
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
        GROUP BY code, trade_date
        SETTINGS optimize_aggregation_in_order = 1, max_bytes_before_external_group_by = 268435456
        """
        df_y = ch_query_df(sql, timeout=180)
        print(f"  [30m分钟聚合] {yr}年: {len(df_y):,} 行 ({time.time()-t0:.1f}s)", flush=True)
        if not df_y.empty:
            frames.append(df_y)

    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if not out.empty:
        # 派生干净的日内收益与量能比率（缺失时段做安全防护）
        o0 = out["open_0"].replace(0, np.nan)
        c_last = out["close_last"].replace(0, np.nan)
        c1130 = out["c_1130"].replace(0, np.nan)
        o1330 = out["o_1330"].replace(0, np.nan)
        o1500 = out["o_1500"].replace(0, np.nan)

        out["ret_am_30m"] = ((c1130 / o0) - 1.0).astype(np.float32)
        out["ret_pm_30m"] = ((c_last / o1330) - 1.0).astype(np.float32)
        out["pm_minus_am_30m"] = (out["ret_pm_30m"] - out["ret_am_30m"]).astype(np.float32)
        out["tail30m_ret"] = ((c_last / o1500) - 1.0).astype(np.float32)
        out["first30m_amt_share"] = (out["amt_first30"] / (out["sum_amt_30m"] + 1.0)).astype(np.float32)
        out["last30m_amt_share"] = (out["amt_last30"] / (out["sum_amt_30m"] + 1.0)).astype(np.float32)
        out["pm_amt_share"] = (out["amt_pm"] / (out["sum_amt_30m"] + 1.0)).astype(np.float32)
        out["up_30m_ratio"] = (out["up_bars_30m"] / out["bar_cnt"].clip(lower=1)).astype(np.float32)
        # 日内 VWAP 与收盘偏离（30m 聚合口径：元 / (手*100)）
        vwap_30m = out["sum_amt_30m"] / (out["sum_vol_30m"].replace(0, np.nan) * 100.0)
        ratio = c_last / vwap_30m
        # 清洗偶发异常单位（仅保留合理 [0.7, 1.3] 区间）
        valid_vwap = ratio.notna() & (ratio > 0.70) & (ratio < 1.30)
        out["close_vs_vwap_30m"] = np.where(valid_vwap, ratio - 1.0, np.nan).astype(np.float32)

        keep_cols = [
            "code", "trade_date", "bar_cnt",
            "ret_am_30m", "ret_pm_30m", "pm_minus_am_30m", "tail30m_ret",
            "first30m_amt_share", "last30m_amt_share", "pm_amt_share",
            "intra_std_30m", "up_30m_ratio", "close_vs_vwap_30m",
        ]
        out = out[keep_cols].copy()
        pq.write_table(pa.Table.from_pandas(out, preserve_index=False), cache_path)
        print(f"[30m微观特征缓存完成] {len(out):,} 行 -> {cache_path}", flush=True)
    return out


def _compute_causal_adj_factor(kline_df: pd.DataFrame, div_df: pd.DataFrame) -> pd.Series:
    """严格因果（仅依赖 <= t 的除权除息事件）计算后复权乘数 adj_factor。"""
    if div_df.empty:
        return pd.Series(1.0, index=kline_df.index, dtype=np.float64)

    # 合并当日分红送转（仅在除权除息日 ex_date == trade_date 生效）
    div_agg = (
        div_df.groupby(["code", "ex_date"], as_index=False)
        .agg(bonus_per_10=("bonus_per_10", "sum"), cash_per_10=("cash_per_10", "sum"))
    )
    tmp = kline_df[["code", "trade_date", "prev_close"]].merge(
        div_agg,
        left_on=["code", "trade_date"],
        right_on=["code", "ex_date"],
        how="left",
    )
    b10 = tmp["bonus_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
    c10 = tmp["cash_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
    pc = tmp["prev_close"].fillna(0.0).to_numpy(dtype=np.float64)

    has_ev = (b10 > 0.0) | (c10 > 0.0)
    daily_mult = np.ones(len(tmp), dtype=np.float64)
    valid = has_ev & (pc > 0.0)
    p_ex = (pc[valid] - c10[valid] / 10.0) / (1.0 + b10[valid] / 10.0)
    # 防止极端除权分母过小
    p_ex = np.maximum(p_ex, pc[valid] * 0.15)
    daily_mult[valid] = np.clip(pc[valid] / p_ex, 0.5, 5.0)

    tmp["_mult"] = daily_mult
    adj = tmp.groupby("code", sort=False)["_mult"].cumprod()
    return adj


def build_or_load_7yr_research_panel(
    *,
    start_warmup: str = START_WARMUP,
    start_eval: str = START_EVAL,
    end_date: str = END_DATE,
    force_rebuild: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """构建或读取 2019-06 ~ 2026-11-26 全市场日线+30m微观+PIT财报+因果复权研究宽表与指数基准表。"""
    panel_cache = CACHE_DIR / f"research_panel_7yr_{start_eval}_{end_date}.parquet"
    bench_cache = CACHE_DIR / f"research_bench_7yr_{start_eval}_{end_date}.parquet"
    if not force_rebuild and panel_cache.exists() and bench_cache.exists():
        t0 = time.time()
        p = pq.read_table(panel_cache).to_pandas()
        b = pq.read_table(bench_cache).to_pandas()
        print(f"[加载7年研究缓存] {len(p):,} 行 ({time.time()-t0:.1f}s)", flush=True)
        return p, b

    t0_all = time.time()
    print("[1/6] 读取证券主数据与 145 真实行业映射...", flush=True)
    stocks_df = ch_query_df(
        """
        SELECT code, name, coalesce(industry, '未分类') AS industry,
               toString(list_date) AS list_date
        FROM stock.stocks FINAL
        WHERE type = 'stock'
          AND st = 0
          AND quit = 0
          AND listing_status = 'active'
          AND positionCaseInsensitive(name, 'ST') = 0
          AND position(name, '退') = 0
        """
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
        """
    )
    code_to_ind = dict(zip(sec_df["code"].astype(str), sec_df["industry"].astype(str).str.strip()))

    print("[2/6] 读取基准指数与全市场日线 (2019-06 ~ 2026-11-26)...", flush=True)
    idx_raw = ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(close) AS close
        FROM stock.kline_daily FINAL
        WHERE code IN ('000001.SH', '000300.SH')
          AND trade_date >= '{start_warmup}' AND trade_date <= '{end_date}'
        ORDER BY code, trade_date
        """
    )
    sh_df = idx_raw[idx_raw["code"] == "000001.SH"][["trade_date", "close"]].rename(columns={"close": "idx_close"})
    hs_df = idx_raw[idx_raw["code"] == "000300.SH"][["trade_date", "open", "close"]].rename(
        columns={"open": "hs300_open", "close": "hs300_close"}
    ).sort_values("trade_date").reset_index(drop=True)
    hs_df["hs300_ret_1d"] = hs_df["hs300_close"].pct_change(1) * 100.0
    hs_df["hs300_ret_5d"] = hs_df["hs300_close"].pct_change(5) * 100.0
    hs_df["hs300_ret_20d"] = hs_df["hs300_close"].pct_change(20) * 100.0

    kline = ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(high) AS high,
               toFloat64(low) AS low, toFloat64(close) AS close,
               toFloat64(volume) AS volume, toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '{start_warmup}' AND trade_date <= '{end_date}'
          AND (endsWith(code, '.SH') OR endsWith(code, '.SZ'))
          AND close > 0 AND open > 0 AND high > 0 AND low > 0 AND amount > 0
        ORDER BY code, trade_date
        """,
        timeout=240,
    )
    kline = kline[kline["code"].isin(valid_codes)].sort_values(["code", "trade_date"]).reset_index(drop=True)
    print(f"  日线原始行数: {len(kline):,}", flush=True)

    print("[3/6] 计算严格因果后复权因子 adj_factor 与前向可成交标签...", flush=True)
    div_df = ch_query_df(
        f"""
        SELECT code, toString(ex_dividend_date) AS ex_date,
               sum(bonus_per_10) AS bonus_per_10, sum(cash_per_10) AS cash_per_10
        FROM stock.stock_dividend_events FINAL
        WHERE ex_dividend_date >= '{start_warmup}' AND ex_dividend_date <= '2026-11-30'
        GROUP BY code, ex_date
        """
    )
    g = kline.groupby("code", sort=False)
    kline["prev_close"] = g["close"].shift(1)
    kline["bar_idx"] = g.cumcount()
    kline["adj_factor"] = _compute_causal_adj_factor(kline, div_df).to_numpy(dtype=np.float64)

    # 后复权价格（仅用于收益率/均线/动量/波动率，完全消除除权断崖）
    kline["adj_open"] = kline["open"] * kline["adj_factor"]
    kline["adj_high"] = kline["high"] * kline["adj_factor"]
    kline["adj_low"] = kline["low"] * kline["adj_factor"]
    kline["adj_close"] = kline["close"] * kline["adj_factor"]
    kline["adj_prev_close"] = g["adj_close"].shift(1)

    # 严格 T+1 开盘买入、T+6 收盘/T+11 收盘卖出全收益标签（扣除双边 0.26% 摩擦）
    # 注意：raw next_open < raw close * lu_thresh 过滤一字涨停买不进
    lu_thresh = kline["code"].map(_limit_up_thresh).astype(np.float32)
    ld_thresh = kline["code"].map(_limit_down_thresh).astype(np.float32)
    kline["next_open_raw"] = g["open"].shift(-1)
    kline["next_close_raw"] = g["close"].shift(-1)
    kline["lu_thresh"] = lu_thresh
    kline["ld_thresh"] = ld_thresh
    kline["entry_tradable"] = (
        kline["next_open_raw"].notna()
        & (kline["next_open_raw"] > 0)
        & (kline["next_open_raw"] < kline["close"] * lu_thresh)
    )

    adj_o1 = g["adj_open"].shift(-1)
    adj_c1 = g["adj_close"].shift(-1)
    adj_c2 = g["adj_close"].shift(-2)
    adj_c6 = g["adj_close"].shift(-6)
    adj_c11 = g["adj_close"].shift(-11)

    kline["fwd_ret_1d_oc_pct"] = ((adj_c1 / adj_o1 - 1.0) * 100.0).astype(np.float32)
    kline["fwd_ret_2d_oc_pct"] = ((adj_c2 / adj_o1 - 1.0) * 100.0 - 0.26).astype(np.float32)
    kline["fwd_ret_5d_oc_pct"] = ((adj_c6 / adj_o1 - 1.0) * 100.0 - 0.26).astype(np.float32)
    kline["fwd_ret_10d_oc_pct"] = ((adj_c11 / adj_o1 - 1.0) * 100.0 - 0.26).astype(np.float32)

    print("[4/6] 合并 30m 分钟线盘中微观结构特征...", flush=True)
    m30_df = load_30m_intraday_daily_summary()
    if not m30_df.empty:
        kline = kline.merge(m30_df, on=["code", "trade_date"], how="left")

    print("[5/6] 严格 Point-in-Time 对齐财报与业绩预告 (notice_date <= trade_date)...", flush=True)
    fin = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               source_type, report_quarter, revenue, revenue_yoy_pct, net_profit,
               net_profit_yoy_pct, revenue_qoq_pct, net_profit_qoq_pct,
               roe_pct, gross_margin_pct
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date > report_date
          AND notice_date >= '2018-06-01' AND notice_date <= '{end_date}'
        ORDER BY code, notice_date, report_date
        """
    )
    fin["src_prio"] = (fin["source_type"] == "official").astype(int)
    fin = fin.sort_values(["code", "notice_date", "report_date", "src_prio"]).reset_index(drop=True)
    fin_rd = fin.drop_duplicates(subset=["code", "report_date"], keep="first").sort_values(
        ["code", "notice_date", "report_date"]
    )
    g_fin = fin_rd.groupby("code", sort=False)
    fin_rd["pit_np_accel"] = fin_rd["net_profit_yoy_pct"] - g_fin["net_profit_yoy_pct"].shift(1)
    fin_rd["pit_rev_accel"] = fin_rd["revenue_yoy_pct"] - g_fin["revenue_yoy_pct"].shift(1)
    fin_rd["pit_gm_chg"] = fin_rd["gross_margin_pct"] - g_fin["gross_margin_pct"].shift(1)
    fin_rd["pit_roe_chg"] = fin_rd["roe_pct"] - g_fin["roe_pct"].shift(1)
    fin = fin.merge(
        fin_rd[["code", "report_date", "pit_np_accel", "pit_rev_accel", "pit_gm_chg", "pit_roe_chg"]],
        on=["code", "report_date"],
        how="left",
    )
    fin = fin.drop_duplicates(subset=["code", "notice_date"], keep="last").reset_index(drop=True)
    fin["notice_dt"] = pd.to_datetime(fin["notice_date"])

    fc = ch_query_df(
        f"""
        SELECT code, toString(report_date) AS fc_report_date, toString(notice_date) AS fc_notice_date,
               predict_type AS fc_predict_type, yoy_lower_pct AS fc_yoy_lower, yoy_mid_pct AS fc_yoy_mid
        FROM stock.stock_earnings_forecast FINAL
        WHERE notice_date >= '2018-06-01' AND notice_date <= '{end_date}'
        ORDER BY code, notice_date, report_date
        """
    )
    fc = fc.drop_duplicates(subset=["code", "fc_notice_date"], keep="last").reset_index(drop=True)
    fc["fc_notice_dt"] = pd.to_datetime(fc["fc_notice_date"])

    kline["trade_dt"] = pd.to_datetime(kline["trade_date"])
    kline = kline.sort_values(["trade_dt", "code"]).reset_index(drop=True)
    fin_s = fin.sort_values(["notice_dt", "code"]).reset_index(drop=True)
    kline = pd.merge_asof(
        kline,
        fin_s[
            [
                "code", "notice_dt", "notice_date", "report_date", "revenue", "revenue_yoy_pct",
                "net_profit", "net_profit_yoy_pct", "revenue_qoq_pct", "net_profit_qoq_pct",
                "roe_pct", "gross_margin_pct", "pit_np_accel", "pit_rev_accel", "pit_gm_chg", "pit_roe_chg",
            ]
        ],
        left_on="trade_dt", right_on="notice_dt", by="code", direction="backward",
    )
    kline["pit_days_since_notice"] = (kline["trade_dt"] - kline["notice_dt"]).dt.days.astype(np.float32)

    fc_s = fc.sort_values(["fc_notice_dt", "code"]).reset_index(drop=True)
    kline = pd.merge_asof(
        kline,
        fc_s[["code", "fc_notice_dt", "fc_notice_date", "fc_report_date", "fc_predict_type", "fc_yoy_lower", "fc_yoy_mid"]],
        left_on="trade_dt", right_on="fc_notice_dt", by="code", direction="backward",
    )
    kline["fc_days_since"] = (kline["trade_dt"] - kline["fc_notice_dt"]).dt.days.astype(np.float32)

    bad_fin = int((kline["notice_dt"].notna() & (kline["notice_dt"] > kline["trade_dt"])).sum())
    bad_fc = int((kline["fc_notice_dt"].notna() & (kline["fc_notice_dt"] > kline["trade_dt"])).sum())
    assert bad_fin == 0 and bad_fc == 0, f"PIT 违规: bad_fin={bad_fin}, bad_fc={bad_fc}"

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
    kline["min_lot_yuan"] = (
        kline["close"] * np.where(kline["code"].str.startswith("688"), 200.0, 100.0)
    ).astype(np.float32)

    print("[6/6] 构建大盘五态周期与基础流动性筛选，落盘缓存...", flush=True)
    # 先按 (code, trade_date) 排序算 20 日均额与 ma20（以计算全市场宽度，与 feature_store 口径一致）
    kline = kline.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g2 = kline.groupby("code", sort=False)
    amt20 = g2["amount"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    # 宽度采用后复权 MA20 判定（消除除权当日伪破 MA20 噪声）
    adj_ma20 = g2["adj_close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    kline["amt_20d_mean"] = amt20
    kline["amt_20d_yi"] = (amt20 / 1e8).astype(np.float32)
    kline["above_ma20"] = (kline["adj_close"] > adj_ma20).astype(np.int8)

    # 全市场宽度与总成交额（仅流动性 >= 5000万 & 上市满120日，与 AR1/AR4.6 一致）
    ld_series = pd.to_datetime(kline["code"].map(list_date_map), errors="coerce")
    age_days = (kline["trade_dt"] - ld_series).dt.days
    kline["list_ok"] = (age_days.isna() | (age_days >= 120)) & (kline["bar_idx"] >= 60)
    liq_mask = (kline["amt_20d_mean"] >= 50_000_000.0) & kline["list_ok"]

    mkt_sub = kline.loc[liq_mask, ["trade_date", "above_ma20", "amount"]]
    mkt_daily = mkt_sub.groupby("trade_date", as_index=False).agg(
        market_above_ma20_pct=("above_ma20", "mean"),
        total_amt=("amount", "sum"),
    )
    mkt_daily["market_above_ma20_pct"] = mkt_daily["market_above_ma20_pct"] * 100.0

    bench_df = sh_df.merge(hs_df, on="trade_date", how="inner").merge(mkt_daily, on="trade_date", how="left").sort_values("trade_date").reset_index(drop=True)
    bench_df["amt_ratio_5d"] = bench_df["total_amt"] / (bench_df["total_amt"].rolling(5, min_periods=3).mean() + 1.0)
    c_sh = bench_df["idx_close"].astype(float)
    ma20_sh = c_sh.rolling(20, min_periods=10).mean()
    bench_df["idx_mom20_pct"] = (c_sh / c_sh.shift(20) - 1.0) * 100.0
    bench_df["idx_mom60_pct"] = (c_sh / c_sh.shift(60) - 1.0) * 100.0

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

    # 保留 >= 2019-09-01 以便因子滚动窗口热身完毕，落盘后供 alpha_factory 直接计算
    keep_kline = kline.loc[(kline["trade_date"] >= "2019-09-01") & (kline["trade_date"] <= end_date)].copy()
    keep_kline = keep_kline.merge(
        bench_df[["trade_date", "hs300_ret_1d", "hs300_ret_5d", "hs300_ret_20d", "market_above_ma20_pct", "ar1_regime"]],
        on="trade_date",
        how="inner",
    )
    # 剔除临时 datetime 列并用 float32 压缩以节省磁盘与内存
    drop_cols = ["trade_dt", "notice_dt", "fc_notice_dt"]
    keep_kline.drop(columns=[c for c in drop_cols if c in keep_kline.columns], inplace=True)
    for col in keep_kline.columns:
        if keep_kline[col].dtype == np.float64 and col not in ("amount", "volume", "amt_20d_mean", "adj_factor", "adj_open", "adj_high", "adj_low", "adj_close", "adj_prev_close"):
            keep_kline[col] = keep_kline[col].astype(np.float32)

    keep_kline.sort_values(["code", "trade_date"], inplace=True)
    keep_kline.reset_index(drop=True, inplace=True)

    bench_out = bench_df.loc[(bench_df["trade_date"] >= "2019-09-01") & (bench_df["trade_date"] <= end_date)].reset_index(drop=True)
    pq.write_table(pa.Table.from_pandas(keep_kline, preserve_index=False), panel_cache)
    pq.write_table(pa.Table.from_pandas(bench_out, preserve_index=False), bench_cache)
    print(f"[7年研究数据底座构建完成] {len(keep_kline):,} 行 ({time.time()-t0_all:.1f}s) -> {panel_cache}", flush=True)
    return keep_kline, bench_out


if __name__ == "__main__":
    p, b = build_or_load_7yr_research_panel()
    sub = p[(p["trade_date"] >= "2020-01-02") & (p["amt_20d_mean"] >= 50_000_000.0) & p["list_ok"]]
    print(f"2020~2026 达标样本: {len(sub):,} 行 | 股票数={sub['code'].nunique()} | 交易日={sub['trade_date'].nunique()}")
    print("五态分布:", b[b["trade_date"] >= "2020-01-02"]["ar1_regime"].value_counts().to_dict())
