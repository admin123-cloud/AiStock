# -*- coding: utf-8 -*-
"""AR5.0 因果特征与 PIT 基本面研究面板构建器（2013-01-01 ~ 2021-12-31 默认锁箱）。

防污染铁律：
1. 默认 `end_date = "2021-12-31"`（物理禁止加载 2022~2026 盲测数据）；
   只有 Stage 4 经 Owner 书面冻结参数后传入 `unlock_token="AR50_FINAL_ONE_SHOT_UNLOCK"` 才允许扩展至 2026-11-27；
2. 全部技术面采用严格因果除权调整因子（仅使用 ex_dividend_date <= trade_date 的真实除权事件）计算，
   避免送转/分红日产生假暴跌信号，同时撮合价格保留真实未复权成交价 + 真实分红除权派息结算；
3. 全市场大盘宽度、等权指数与行业主线动量均包含 2013~2021 期间已退市股票（零生存者偏差）；
4. 财报与业绩预告严格采用 Point-in-Time 公告日 `asof` 对齐，硬断言 `pit_violations == 0`。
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
import polars as pl
import pyarrow.parquet as pq

os.environ["NO_PROXY"] = "*"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

AR50_ROOT = Path(r"F:\Aistock\storage\artifacts\ar50_research")
DATA_DIR = AR50_ROOT / "data"
CACHE_DIR = AR50_ROOT / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

VAULT_UNLOCK_TOKEN = "AR50_FINAL_ONE_SHOT_UNLOCK"
LOCKED_END_DATE = "2021-12-31"
FULL_END_DATE = "2026-11-27"


def _ch_query_df(sql: str, timeout: int = 120) -> pd.DataFrame:
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    req = urllib.request.Request(
        f"http://{host}:{port}/",
        data=(sql.strip() + "\nFORMAT Parquet").encode("utf-8"),
        method="POST",
    )
    with OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return pq.read_table(io.BytesIO(raw)).to_pandas() if raw else pd.DataFrame()


def build_or_load_ar50_panel(
    *,
    force_rebuild: bool = False,
    unlock_token: str = "",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """构建或加载 AR5.0 研究面板 (stock_panel_df, market_day_df)。"""
    unlocked = unlock_token == VAULT_UNLOCK_TOKEN
    end_date = FULL_END_DATE if unlocked else LOCKED_END_DATE
    tag = "2013_2026_FULL" if unlocked else "2013_2021_LOCKED"
    p_stock = CACHE_DIR / f"ar50_stock_panel_{tag}.parquet"
    p_mkt = CACHE_DIR / f"ar50_market_day_{tag}.parquet"

    if not force_rebuild and p_stock.is_file() and p_mkt.is_file():
        return pd.read_parquet(p_stock), pd.read_parquet(p_mkt)

    t0 = time.time()
    print(f"[AR5.0 Panel] 开始构建因果面板 tag={tag} (2013-01-01 ~ {end_date})...", flush=True)

    # 1. 拉取基础参考：行业映射、股票名称与上市日期
    ind_df = _ch_query_df(
        """
        SELECT ss.stock_code AS code, any(s.name) AS industry
        FROM stock.sector_stocks ss
        INNER JOIN stock.sectors s ON ss.sector_code = s.code
        WHERE s.type = 'industry' AND length(s.name) > 0
        GROUP BY ss.stock_code
        """
    )
    ind_map = dict(zip(ind_df["code"].astype(str), ind_df["industry"].astype(str)))

    stk_ref = _ch_query_df("SELECT code, any(name) AS name, any(toString(list_date)) AS list_date FROM stock.stocks GROUP BY code")
    name_map = dict(zip(stk_ref["code"].astype(str), stk_ref["name"].astype(str)))

    # 2. 拉取核心基准指数（沪深300、上证、创业板、中证1000）
    idx_df = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date, open, close
        FROM stock.kline_daily FINAL
        WHERE code IN ('000300.SH', '000001.SH', '399006.SZ', '000852.SH')
          AND trade_date >= '2013-01-01' AND trade_date <= '{end_date}'
        ORDER BY code, trade_date
        """
    )

    # 3. 拉取全市场真实 A 股日线（含退市股 + 原生 turnover_rate & amplitude，严格只保留 A 股代码段 60/68.SH, 00/30.SZ）
    kd_pd = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat32(open) AS open, toFloat32(high) AS high,
               toFloat32(low) AS low, toFloat32(close) AS close,
               toFloat32(change_pct) AS ch_change_pct,
               toFloat32(turnover_rate) AS turnover_rate,
               toFloat32(amplitude) AS amplitude,
               toFloat64(volume) AS volume, toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '2013-01-01' AND trade_date <= '{end_date}'
          AND close > 0 AND open > 0 AND volume > 0
          AND (
            (endsWith(code, '.SH') AND (startsWith(code, '60') OR startsWith(code, '68')))
            OR (endsWith(code, '.SZ') AND (startsWith(code, '00') OR startsWith(code, '30')))
          )
        ORDER BY code, trade_date
        """,
        timeout=180,
    )
    print(f"  -> ClickHouse 日线加载完成: {len(kd_pd):,} 行, {kd_pd['code'].nunique():,} 只股票 ({time.time()-t0:.1f}s)", flush=True)

    # 4. 加载 2013~2026 真实除权除息表，并将“停牌期间除权”严格因果映射到该股票复牌首日（>= ex_dividend_date）
    div_df = pd.read_parquet(DATA_DIR / "dividend_events_2013_2026.parquet")
    div_df = div_df[(div_df["ex_dividend_date"] >= "2013-01-01") & (div_df["ex_dividend_date"] <= end_date)].copy()

    lf = pl.from_pandas(kd_pd).with_columns(
        pl.col("trade_date").str.to_date("%Y-%m-%d").alias("td_dt")
    ).sort(["code", "td_dt"])

    # 将每个除权事件映射到该股票 >= ex_dividend_date 的首个真实有成交交易日（解决停牌期除权漏匹配！）
    stk_dates_pl = lf.select(["code", "td_dt", "trade_date"]).sort(["code", "td_dt"])
    div_pl_raw = (
        pl.from_pandas(div_df[["code", "ex_dividend_date", "bonus_per_10", "cash_per_10"]])
        .with_columns([
            pl.col("ex_dividend_date").str.to_date("%Y-%m-%d").alias("ex_dt"),
            pl.col("bonus_per_10").cast(pl.Float64).fill_null(0.0),
            pl.col("cash_per_10").cast(pl.Float64).fill_null(0.0),
        ])
        .sort(["code", "ex_dt"])
    )
    div_mapped = (
        div_pl_raw.join_asof(
            stk_dates_pl,
            left_on="ex_dt",
            right_on="td_dt",
            by="code",
            strategy="forward",
        )
        .filter(pl.col("trade_date").is_not_null())
        .group_by(["code", "trade_date"])
        .agg([
            # 停牌期间若有多次送转，按乘积复合 (prod(1 + b/10) - 1) * 10
            (((1.0 + pl.col("bonus_per_10") / 10.0).product() - 1.0) * 10.0).alias("bonus_per_10"),
            pl.col("cash_per_10").sum().alias("cash_per_10"),
        ])
    )

    lf = (
        lf.join(div_mapped, on=["code", "trade_date"], how="left")
        .with_columns([
            pl.col("bonus_per_10").fill_null(0.0),
            pl.col("cash_per_10").fill_null(0.0),
            pl.col("close").shift(1).over("code").alias("prev_close_raw"),
            pl.int_range(1, pl.len() + 1).over("code").alias("listed_days"),
        ])
        .with_columns(
            # 显式除权乘数
            pl.when((pl.col("prev_close_raw") > 0) & ((pl.col("bonus_per_10") > 0) | (pl.col("cash_per_10") > 0)))
            .then(
                pl.col("prev_close_raw")
                / (
                    ((pl.col("prev_close_raw") - pl.col("cash_per_10") / 10.0).clip(lower_bound=0.01))
                    / (1.0 + pl.col("bonus_per_10") / 10.0)
                )
            )
            .otherwise(1.0)
            .clip(lower_bound=0.5, upper_bound=5.0)
            .alias("ex_mult_explicit")
        )
        .with_columns(
            # 隐式除权兜底（退市股在东财分红表缺失，但 ClickHouse change_pct 保留了真实除权涨跌幅，如 000413.SZ 2014-05-28）
            pl.when(
                (pl.col("ex_mult_explicit") == 1.0)
                & (pl.col("prev_close_raw") > 0)
                & ((pl.col("close") / pl.col("prev_close_raw") - 1.0) < -0.15)
                & (pl.col("ch_change_pct").is_not_null())
                & (pl.col("ch_change_pct") >= -11.0)
                & (pl.col("ch_change_pct") <= 11.0)
            )
            .then((pl.col("prev_close_raw") * (1.0 + pl.col("ch_change_pct") / 100.0)) / pl.col("close"))
            .otherwise(pl.col("ex_mult_explicit"))
            .clip(lower_bound=0.5, upper_bound=5.0)
            .alias("ex_mult")
        )
        .with_columns(pl.col("ex_mult").cum_prod().over("code").alias("adj_factor"))
        .with_columns([
            (pl.col("close") * pl.col("adj_factor")).cast(pl.Float64).alias("adj_c"),
            (pl.col("open") * pl.col("adj_factor")).cast(pl.Float64).alias("adj_o"),
            (pl.col("high") * pl.col("adj_factor")).cast(pl.Float64).alias("adj_h"),
            (pl.col("low") * pl.col("adj_factor")).cast(pl.Float64).alias("adj_l"),
        ])
    )

    # 导出停牌对齐后的有效除权与退市股隐式拆细表，供撮合引擎精确结算（杜绝停牌期除权与退市股假暴跌！）
    eff_div_df = (
        lf.filter((pl.col("bonus_per_10") > 0) | (pl.col("cash_per_10") > 0) | (pl.col("ex_mult") != pl.col("ex_mult_explicit")))
        .select([
            "code",
            "trade_date",
            pl.when(pl.col("ex_mult") != pl.col("ex_mult_explicit"))
            .then((pl.col("ex_mult") - 1.0) * 10.0)
            .otherwise(pl.col("bonus_per_10"))
            .alias("bonus_per_10"),
            "cash_per_10",
        ])
        .to_pandas()
    )
    eff_div_path = CACHE_DIR / f"ar50_effective_div_{tag}.parquet"
    eff_div_df.to_parquet(eff_div_path, index=False)
    impl_cnt = int(lf.filter(pl.col("ex_mult") != pl.col("ex_mult_explicit")).height)
    print(f"  -> 除权对齐完成: 有效除权 {len(eff_div_df):,} 条 (含停牌对齐 + 退市股隐式兜底 {impl_cnt} 条)", flush=True)

    # 5. 计算个股全量因果技术与微结构特征（含精确流通市值、换手率稳定性、隔夜/日内剪刀差、零未来函数）
    lf = lf.with_columns([
        (pl.col("adj_c") / pl.col("adj_c").shift(1).over("code") - 1.0).alias("ret_1d"),
        (pl.col("adj_c") / pl.col("adj_c").shift(5).over("code") - 1.0).alias("ret_5d"),
        (pl.col("adj_c") / pl.col("adj_c").shift(10).over("code") - 1.0).alias("ret_10d"),
        (pl.col("adj_c") / pl.col("adj_c").shift(20).over("code") - 1.0).alias("ret_20d"),
        (pl.col("adj_c") / pl.col("adj_c").shift(60).over("code") - 1.0).alias("ret_60d"),
        (pl.col("adj_c") / pl.col("adj_c").shift(120).over("code") - 1.0).alias("ret_120d"),
        (pl.col("adj_o") / pl.col("adj_c").shift(1).over("code") - 1.0).clip(-0.15, 0.15).alias("ov_ret_1d"),
        (pl.col("adj_c") / pl.col("adj_o") - 1.0).clip(-0.15, 0.15).alias("id_ret_1d"),
        # 实时精确流通市值 = amount / (turnover_rate / 100)，99.6% 覆盖含退市股
        pl.when((pl.col("turnover_rate") > 0.005) & (pl.col("amount") > 0))
        .then(pl.col("amount") / (pl.col("turnover_rate") / 100.0))
        .otherwise(None)
        .alias("circ_mv_raw"),
        pl.col("adj_c").rolling_mean(10).over("code").alias("ma10"),
        pl.col("adj_c").rolling_mean(20).over("code").alias("ma20"),
        pl.col("adj_c").rolling_mean(60).over("code").alias("ma60"),
        pl.col("amount").rolling_mean(5).over("code").alias("amt_5d"),
        pl.col("amount").rolling_mean(20).over("code").alias("amt_20d"),
        pl.col("volume").rolling_mean(5).over("code").alias("vol_5d"),
        pl.col("volume").rolling_mean(20).over("code").alias("vol_20d_ma"),
        pl.col("turnover_rate").rolling_mean(5).over("code").alias("turn_5d"),
        pl.col("turnover_rate").rolling_mean(20).over("code").alias("turn_20d"),
        pl.col("turnover_rate").rolling_std(20).over("code").alias("turn_std_20d"),
        pl.col("amplitude").rolling_mean(20).over("code").alias("amp_20d"),
        pl.col("adj_h").rolling_max(20).over("code").alias("hi20"),
    ]).with_columns([
        pl.col("circ_mv_raw").rolling_mean(5, min_samples=1).over("code").alias("circ_mv"),
        pl.col("ret_1d").rolling_std(20).over("code").alias("vol_20d"),
        pl.col("ov_ret_1d").rolling_sum(20).over("code").alias("overnight_20d"),
        pl.col("id_ret_1d").rolling_sum(20).over("code").alias("intraday_20d"),
        (pl.col("ret_1d").abs() / (pl.col("amount") / 1e8 + 1e-4)).rolling_mean(20).over("code").alias("amihud_20d"),
        pl.rolling_corr(pl.col("adj_c"), pl.col("volume"), window_size=5).over("code").alias("corr_pv_5d"),
        pl.rolling_corr(pl.col("ret_1d"), pl.col("turnover_rate"), window_size=20).over("code").alias("corr_rt_20d"),
        (pl.col("adj_c") > pl.col("ma20")).cast(pl.Int8).alias("above_ma20"),
        (pl.col("adj_c") > pl.col("ma60")).cast(pl.Int8).alias("above_ma60"),
        ((pl.col("adj_c") > pl.col("ma20")) & (pl.col("ma20") > pl.col("ma60"))).cast(pl.Int8).alias("ma_bull"),
        ((pl.col("adj_c") / pl.col("ma10") - 1.0) * 100.0).alias("ma10_bias_pct"),
        ((pl.col("adj_c") / pl.col("ma20") - 1.0) * 100.0).alias("ma20_bias_pct"),
        ((pl.col("adj_c") / pl.col("hi20") - 1.0) * 100.0).alias("dist_hi20_pct"),
        (pl.col("vol_5d") / (pl.col("vol_20d_ma") + 1e-6)).alias("vol_ratio_5_20"),
        (pl.col("volume") / (pl.col("vol_20d_ma") + 1e-6)).alias("vol_ratio_1_20"),
        (pl.col("turn_5d") / (pl.col("turn_20d") + 1e-4)).alias("turn_ratio_5_20"),
    ])

    # 附加行业与名称
    ind_pl = pl.DataFrame({"code": list(ind_map.keys()), "industry": list(ind_map.values())})
    nm_pl = pl.DataFrame({"code": list(name_map.keys()), "name": list(name_map.values())})
    lf = (
        lf.join(ind_pl, on="code", how="left")
        .join(nm_pl, on="code", how="left")
        .with_columns([
            pl.col("industry").fill_null("未分类"),
            pl.col("name").fill_null(pl.col("code")),
        ])
    )

    # 6. 构建全市场原生大盘指标（含退市股！）
    mkt_pl = (
        lf.filter(pl.col("listed_days") >= 25)
        .group_by("trade_date")
        .agg([
            pl.len().alias("mkt_stocks"),
            (pl.col("above_ma20").mean() * 100.0).alias("breadth_ma20_pct"),
            (pl.col("above_ma60").mean() * 100.0).alias("breadth_ma60_pct"),
            pl.col("ret_1d").clip(-0.22, 0.22).mean().alias("eq_ret_1d"),
            pl.col("amount").sum().alias("mkt_total_amt"),
            (pl.col("ret_1d") >= 0.095).sum().alias("limit_up_cnt"),
            (pl.col("ret_1d") <= -0.095).sum().alias("limit_dn_cnt"),
        ])
        .sort("trade_date")
        .with_columns((1.0 + pl.col("eq_ret_1d").fill_null(0.0)).cum_prod().alias("eq_idx"))
        .with_columns([
            pl.col("eq_idx").rolling_mean(20).alias("eq_ma20"),
            pl.col("eq_idx").rolling_mean(60).alias("eq_ma60"),
            (pl.col("eq_idx") / pl.col("eq_idx").shift(20) - 1.0).alias("eq_ret_20d"),
            (pl.col("eq_idx") / pl.col("eq_idx").shift(60) - 1.0).alias("eq_ret_60d"),
            (pl.col("eq_ret_1d").rolling_std(20) * np.sqrt(252.0) * 100.0).alias("mkt_vol20_ann_pct"),
        ])
    )

    # 合并基准指数收盘价到 market_day
    idx_piv = idx_df.pivot(index="trade_date", columns="code", values="close").reset_index()
    idx_piv = idx_piv.rename(columns={
        "000300.SH": "hs300_close",
        "000001.SH": "sh_close",
        "399006.SZ": "cyb_close",
        "000852.SH": "zz1000_close",
    })
    mkt_pd = mkt_pl.to_pandas().merge(idx_piv, on="trade_date", how="left").sort_values("trade_date").reset_index(drop=True)
    for col in ("hs300_close", "sh_close", "cyb_close", "zz1000_close"):
        if col in mkt_pd.columns:
            mkt_pd[col] = mkt_pd[col].ffill()
    mkt_pd["hs300_ma20"] = mkt_pd["hs300_close"].rolling(20).mean()
    mkt_pd["hs300_ret20"] = mkt_pd["hs300_close"].pct_change(20)
    mkt_pd["sh_ma20"] = mkt_pd["sh_close"].rolling(20).mean()
    mkt_pd["sh_ret20"] = mkt_pd["sh_close"].pct_change(20)
    mkt_pd["panic_pair_ret1d"] = 0.5 * (mkt_pd["cyb_close"].pct_change(1) + mkt_pd["zz1000_close"].pct_change(1))

    # 7. 计算横截面相对强度、成交额/市值分位与行业主线动量
    mkt_join = pl.from_pandas(mkt_pd[["trade_date", "eq_ret_20d", "eq_ret_60d", "mkt_total_amt"]])
    lf = lf.join(mkt_join, on="trade_date", how="left").with_columns([
        ((pl.col("ret_20d") - pl.col("eq_ret_20d")) * 100.0).alias("rs_20d_pct"),
        ((pl.col("ret_60d") - pl.col("eq_ret_60d")) * 100.0).alias("rs_60d_pct"),
        (pl.col("amt_20d").rank().over("trade_date") / pl.len().over("trade_date")).alias("amt_20d_pctile"),
        (pl.col("circ_mv").rank().over("trade_date") / pl.col("circ_mv").is_not_null().sum().over("trade_date")).alias("circ_mv_pctile"),
    ])

    # 行业主线指标：行业 20 日等权超额 + 行业成交占比 5/20 抬升比
    ind_day = (
        lf.filter((pl.col("industry") != "未分类") & (pl.col("listed_days") >= 60))
        .group_by(["trade_date", "industry"])
        .agg([
            pl.len().alias("ind_n"),
            pl.col("rs_20d_pct").median().alias("ind_rs20_med"),
            pl.col("amt_5d").sum().alias("ind_amt5"),
            pl.col("amt_20d").sum().alias("ind_amt20"),
            pl.col("above_ma20").mean().alias("ind_breadth"),
        ])
        .filter(pl.col("ind_n") >= 5)
        .with_columns((pl.col("ind_amt5") / (pl.col("ind_amt20") + 1.0)).alias("ind_amt_accel"))
        .with_columns(
            (
                0.55 * (pl.col("ind_rs20_med").rank().over("trade_date") / pl.len().over("trade_date"))
                + 0.25 * (pl.col("ind_amt_accel").rank().over("trade_date") / pl.len().over("trade_date"))
                + 0.20 * (pl.col("ind_breadth").rank().over("trade_date") / pl.len().over("trade_date"))
            ).alias("ind_mom_score")
        )
        .with_columns(pl.col("ind_mom_score").rank(descending=True).over("trade_date").alias("ind_rank"))
        .select(["trade_date", "industry", "ind_rs20_med", "ind_amt_accel", "ind_mom_score", "ind_rank"])
    )
    lf = lf.join(ind_day, on=["trade_date", "industry"], how="left")

    # 8. 严格 PIT 财报与业绩预告 asof 对齐（notice_date <= trade_date，零未来泄露！）
    fin_pd = pd.read_parquet(DATA_DIR / "financial_disclosure_2013_2026.parquet")
    fin_pd = fin_pd[(fin_pd["notice_date"] <= end_date) & (fin_pd["notice_date"] > fin_pd["report_date"])].copy()
    # 同一股票同一公告日优先取正式财报 official
    fin_pd["src_pri"] = (fin_pd["source_type"] == "official").astype(np.int8)
    fin_pd = (
        fin_pd.sort_values(["code", "notice_date", "report_date", "src_pri"])
        .drop_duplicates(subset=["code", "notice_date"], keep="last")
        .reset_index(drop=True)
    )
    fin_pd["pit_deduct_ratio"] = np.where(
        (fin_pd["basic_eps"].notna()) & (fin_pd["deduct_eps"].notna()) & (fin_pd["basic_eps"].abs() > 0.02),
        (fin_pd["deduct_eps"] / fin_pd["basic_eps"]).clip(-1.0, 2.0),
        np.nan,
    )
    # 严格 PIT 年化每股收益与 PIT 总股本推算（用于实时因果估值 EP = annual_eps / close）
    q_map = fin_pd["report_quarter"].replace({0: np.nan}).astype(float)
    fin_pd["pit_ann_eps"] = np.where(
        fin_pd["basic_eps"].notna() & q_map.notna(),
        fin_pd["basic_eps"] * (4.0 / q_map),
        np.nan,
    )
    fin_pl = (
        pl.from_pandas(
            fin_pd[
                [
                    "code", "notice_date", "report_date", "revenue_yoy_pct", "revenue_qoq_pct",
                    "net_profit", "net_profit_yoy_pct", "net_profit_qoq_pct",
                    "roe_pct", "gross_margin_pct", "pit_deduct_ratio", "pit_ann_eps",
                ]
            ]
        )
        .with_columns([
            pl.col("notice_date").str.to_date("%Y-%m-%d").alias("td_dt"),
            pl.col("notice_date").alias("pit_notice_date"),
            pl.col("report_date").alias("pit_report_date"),
        ])
        .sort(["code", "td_dt"])
    )

    fc_pd = pd.read_parquet(DATA_DIR / "earnings_forecast_2013_2026.parquet")
    fc_pd = fc_pd[fc_pd["notice_date"] <= end_date].copy()
    bad_types = {"预减", "略减", "续亏", "首亏", "增亏"}
    fc_pd["fc_is_mine"] = (
        fc_pd["predict_type"].isin(bad_types)
        | (fc_pd["yoy_mid_pct"].fillna(0.0) <= -20.0)
        | (fc_pd["profit_upper"].fillna(1.0) < 0.0)
    ).astype(np.int8)
    fc_pd = (
        fc_pd.sort_values(["code", "notice_date", "report_date"])
        .drop_duplicates(subset=["code", "notice_date"], keep="last")
        .reset_index(drop=True)
    )
    fc_pl = (
        pl.from_pandas(fc_pd[["code", "notice_date", "yoy_mid_pct", "fc_is_mine"]])
        .with_columns([
            pl.col("notice_date").str.to_date("%Y-%m-%d").alias("td_dt"),
            pl.col("notice_date").alias("fc_notice_date"),
            pl.col("yoy_mid_pct").alias("fc_yoy_mid_pct"),
        ])
        .sort(["code", "td_dt"])
    )

    lf = lf.with_columns(pl.col("trade_date").str.to_date("%Y-%m-%d").alias("td_dt")).sort(["code", "td_dt"])
    lf = lf.join_asof(
        fin_pl.drop("notice_date").drop("report_date"),
        on="td_dt",
        by="code",
        strategy="backward",
    )
    lf = lf.join_asof(
        fc_pl.drop("notice_date"),
        on="td_dt",
        by="code",
        strategy="backward",
    )

    # 校验零未来函数泄露
    pit_v = lf.filter(pl.col("pit_notice_date").is_not_null() & (pl.col("pit_notice_date") > pl.col("trade_date"))).height
    assert pit_v == 0, f"PIT 公告日泄露断言失败: pit_v={pit_v}"

    lf = lf.with_columns([
        (pl.col("td_dt") - pl.col("pit_notice_date").str.to_date("%Y-%m-%d")).dt.total_days().alias("pit_days_since_notice"),
        (pl.col("td_dt") - pl.col("fc_notice_date").str.to_date("%Y-%m-%d")).dt.total_days().alias("fc_days_since_notice"),
        (pl.col("roe_pct").rank().over("trade_date") / pl.col("roe_pct").is_not_null().sum().over("trade_date")).alias("pit_roe_pctile"),
        # 严格因果实时估值 EP (年化盈利收益率 = pit_ann_eps / close)，低 PE = 高 EP
        (pl.col("pit_ann_eps") / pl.col("close")).clip(-0.5, 0.5).alias("pit_ep"),
    ]).with_columns([
        (pl.col("pit_ep").rank().over("trade_date") / pl.col("pit_ep").is_not_null().sum().over("trade_date")).alias("pit_ep_pctile"),
        (
            (pl.col("fc_is_mine") == 1)
            & (pl.col("fc_days_since_notice") <= 90)
            & (
                pl.col("pit_notice_date").is_null()
                | (pl.col("fc_notice_date") >= pl.col("pit_notice_date"))
            )
        )
        .fill_null(False)
        .cast(pl.Int8)
        .alias("has_earnings_mine"),
    ])

    keep_cols = [
        "code", "name", "industry", "trade_date",
        "open", "high", "low", "close", "prev_close_raw", "volume", "amount", "turnover_rate", "amplitude", "listed_days",
        "circ_mv", "circ_mv_pctile",
        "ret_1d", "ret_5d", "ret_10d", "ret_20d", "ret_60d", "ret_120d", "rs_20d_pct", "rs_60d_pct",
        "overnight_20d", "intraday_20d",
        "ma10_bias_pct", "ma20_bias_pct", "dist_hi20_pct",
        "above_ma20", "above_ma60", "ma_bull",
        "amt_20d", "amt_20d_pctile", "vol_20d", "amp_20d",
        "turn_5d", "turn_20d", "turn_std_20d", "turn_ratio_5_20", "amihud_20d",
        "vol_ratio_5_20", "vol_ratio_1_20", "corr_pv_5d", "corr_rt_20d",
        "ind_rs20_med", "ind_amt_accel", "ind_mom_score", "ind_rank",
        "pit_notice_date", "pit_report_date", "pit_days_since_notice", "fc_days_since_notice",
        "revenue_yoy_pct", "revenue_qoq_pct", "net_profit", "net_profit_yoy_pct", "net_profit_qoq_pct",
        "roe_pct", "pit_roe_pctile", "pit_ep", "pit_ep_pctile",
        "gross_margin_pct", "pit_deduct_ratio", "fc_yoy_mid_pct", "has_earnings_mine",
    ]
    stock_pd = lf.select(keep_cols).to_pandas()

    # 降精度压缩存储（大幅加速后续所有实验加载）
    f32_cols = [c for c in stock_pd.columns if stock_pd[c].dtype == np.float64 and c not in ("amount", "amt_20d", "circ_mv", "net_profit")]
    for c in f32_cols:
        stock_pd[c] = stock_pd[c].astype(np.float32)

    stock_pd.to_parquet(p_stock, index=False)
    mkt_pd.to_parquet(p_mkt, index=False)
    print(
        f"[AR5.0 Panel] 完成 {tag}: stock_panel={len(stock_pd):,} 行, market_day={len(mkt_pd):,} 天, PIT违规=0 ({time.time()-t0:.1f}s)",
        flush=True,
    )
    return stock_pd, mkt_pd


if __name__ == "__main__":
    build_or_load_ar50_panel(force_rebuild=False)
