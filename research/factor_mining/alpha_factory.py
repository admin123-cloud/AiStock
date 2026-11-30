# -*- coding: utf-8 -*-
"""高信息比多维横截面 Alpha 因子工厂（Qlib Alpha158 核心量价结构 + A股微观结构 + 严格 PIT 基本面）。

设计原则：
1. 100% 因果（严格使用 <= T 日收盘已知数据与公告日 <= T 的 PIT 财报），零未来函数；
2. 全量基于 Polars 表达式引擎与因果后复权价格计算，600万行 58+ 因子全市场构造仅需数秒；
3. 显式包含现役 AR4.6 锚点因子（f2a_base_score / f3a_base_score）用于严格正交性审计与增量对比。
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np
import pandas as pd
import polars as pl

from research.factor_mining.ch_data_loader import CACHE_DIR, build_or_load_7yr_research_panel

FACTOR_META: dict[str, dict[str, str]] = {
    # --- 现役 AR4.6 基准锚点 ---
    "rs_20d_vs_hs300": {"group": "AR46_ANCHOR", "desc": "20日相对沪深300超额(%)"},
    "np_yoy_pct": {"group": "AR46_ANCHOR", "desc": "PIT净利润同比增速(%)"},
    "f2a_base_score": {"group": "AR46_ANCHOR", "desc": "现役F2A打分(0.55*rs20+0.45*np_yoy)"},
    "f3a_base_score": {"group": "AR46_ANCHOR", "desc": "现役F3A打分(0.50*rs20+0.50*np_yoy)"},
    # --- Qlib Alpha158 量价相关性与K线结构 ---
    "corr_pv_5d": {"group": "PV_CORR_CANDLE", "desc": "5日量价相关性corr(adj_close, log1p(amt))"},
    "corr_pv_10d": {"group": "PV_CORR_CANDLE", "desc": "10日量价相关性corr(adj_close, log1p(amt))"},
    "corr_pv_20d": {"group": "PV_CORR_CANDLE", "desc": "20日量价相关性corr(adj_close, log1p(amt))"},
    "corr_ret_dv_10d": {"group": "PV_CORR_CANDLE", "desc": "10日收益与放量相关性corr(ret1d, d_log_amt)"},
    "corr_ret_dv_20d": {"group": "PV_CORR_CANDLE", "desc": "20日收益与放量相关性corr(ret1d, d_log_amt)"},
    "rsv_20d": {"group": "PV_CORR_CANDLE", "desc": "20日价格区间位置RSV"},
    "rsv_60d": {"group": "PV_CORR_CANDLE", "desc": "60日价格区间位置RSV"},
    "kmid_10d": {"group": "PV_CORR_CANDLE", "desc": "10日K线实体方向强度均值"},
    "kmid_20d": {"group": "PV_CORR_CANDLE", "desc": "20日K线实体方向强度均值"},
    "shadow_imbal_10d": {"group": "PV_CORR_CANDLE", "desc": "10日下影线减上影线承接力"},
    "shadow_imbal_20d": {"group": "PV_CORR_CANDLE", "desc": "20日下影线减上影线承接力"},
    "vol_up_down_20d": {"group": "PV_CORR_CANDLE", "desc": "20日涨日均额/跌日均额对数比(吸筹度)"},
    "amt_ratio_5_20": {"group": "PV_CORR_CANDLE", "desc": "5日均额/20日均额量比"},
    "amt_cv_20d": {"group": "PV_CORR_CANDLE", "desc": "20日成交额稳定性(-std/mean)"},
    # --- 波动率、下行风险与非流动性 ---
    "neg_ret_std_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日负波动率(低波异象)"},
    "neg_ret_std_60d": {"group": "VOL_ILLIQ_TAIL", "desc": "60日负波动率(长周期低波)"},
    "vol_compress_5_20": {"group": "VOL_ILLIQ_TAIL", "desc": "5日/20日波动率负比值(VCP收敛度)"},
    "neg_downside_vol_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日下行半方差负值"},
    "neg_ret_skew_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日收益负偏度(反彩票股)"},
    "neg_max_ret_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日最大单日涨幅负值(MAX异象)"},
    "amihud_illiq_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日Amihud非流动性对数"},
    "illiq_improve_5_20": {"group": "VOL_ILLIQ_TAIL", "desc": "5日/20日Amihud冲击下降度"},
    "neg_beta_60d": {"group": "VOL_ILLIQ_TAIL", "desc": "60日相对沪深300负Beta(BAB)"},
    "neg_idio_vol_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日剥离大盘后特质负波动率"},
    "vol_of_vol_20d": {"group": "VOL_ILLIQ_TAIL", "desc": "20日振幅标准差负值"},
    # --- 正交残差动量与路径质量 ---
    "mom_skip3_20d": {"group": "MOM_PATH_ORTHO", "desc": "剔除近3日过热的20日中期动量"},
    "mom_skip5_60d": {"group": "MOM_PATH_ORTHO", "desc": "剔除近5日的60日中期动量"},
    "rev_3d": {"group": "MOM_PATH_ORTHO", "desc": "3日短线反转(-ret_3d)"},
    "rev_5d": {"group": "MOM_PATH_ORTHO", "desc": "5日短线反转(-ret_5d)"},
    "frog_in_pan_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日动量路径连续性(温水煮青蛙ID)"},
    "up_days_ratio_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日收涨天数占比"},
    "resid_mom_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日剥离Beta特质残差动量"},
    "ind_neut_ret_5d": {"group": "MOM_PATH_ORTHO", "desc": "5日行业中性化超额动量"},
    "ind_neut_ret_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日行业中性化超额动量"},
    "ind_neut_rev_5d": {"group": "MOM_PATH_ORTHO", "desc": "5日行业内短线反转"},
    "intra_ret_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日累计日内(open->close)收益"},
    "neg_overnight_ret_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日累计隔夜跳空负收益(隔夜反转)"},
    "intra_minus_on_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日日内强于隔夜剪刀差"},
    "dd_from_high20_pct": {"group": "MOM_PATH_ORTHO", "desc": "收盘距20日高点回撤(%)"},
    "ma_slope_20d": {"group": "MOM_PATH_ORTHO", "desc": "20日均线5日斜率"},
    # --- ClickHouse 30m 盘中微观结构 ---
    "vwap_dev_5d": {"group": "INTRADAY_30M", "desc": "5日收盘偏离30m全天VWAP均值"},
    "vwap_dev_20d": {"group": "INTRADAY_30M", "desc": "20日收盘偏离30m全天VWAP均值"},
    "pm_minus_am_5d": {"group": "INTRADAY_30M", "desc": "5日午后收益减早盘收益均值"},
    "pm_minus_am_20d": {"group": "INTRADAY_30M", "desc": "20日午后收益减早盘收益均值"},
    "tail30m_ret_5d": {"group": "INTRADAY_30M", "desc": "5日尾盘最后30m收益均值"},
    "tail30m_ret_20d": {"group": "INTRADAY_30M", "desc": "20日尾盘最后30m收益均值"},
    "tail_amt_share_20d": {"group": "INTRADAY_30M", "desc": "20日尾盘成交占比减开盘30m占比"},
    "neg_intra_std_30m_20d": {"group": "INTRADAY_30M", "desc": "20日盘中30m波动率负均值"},
    "up_30m_ratio_20d": {"group": "INTRADAY_30M", "desc": "20日30m K线收阳比例均值"},
    # --- 严格 PIT 财报质量与预期差 ---
    "pit_roe": {"group": "PIT_FUNDAMENTAL", "desc": "PIT净资产收益率ROE(%)"},
    "pit_gm": {"group": "PIT_FUNDAMENTAL", "desc": "PIT销售毛利率(%)"},
    "pit_np_accel": {"group": "PIT_FUNDAMENTAL", "desc": "PIT净利润同比加速度(环比上期)"},
    "pit_rev_accel": {"group": "PIT_FUNDAMENTAL", "desc": "PIT营收同比加速度(环比上期)"},
    "pit_gm_chg": {"group": "PIT_FUNDAMENTAL", "desc": "PIT毛利率环比变动"},
    "pit_roe_x_gm": {"group": "PIT_FUNDAMENTAL", "desc": "PIT盈利质量乘积(ROE*毛利率)"},
    "pit_np_qoq": {"group": "PIT_FUNDAMENTAL", "desc": "PIT单季净利润环比增速(%)"},
    "pit_freshness": {"group": "PIT_FUNDAMENTAL", "desc": "PIT财报披露新鲜度exp(-days/60)"},
    "pit_fc_surprise": {"group": "PIT_FUNDAMENTAL", "desc": "PIT业绩预告相对最新季报增幅跃迁"},
}


def compute_all_factors(panel_pd: pd.DataFrame) -> pd.DataFrame:
    """基于 Polars 对 7 年日线+30m+PIT宽表高速计算全部 60+ 横截面因子（严格 T 日收盘已知）。"""
    t0 = time.time()
    # 确保按 (code, trade_date) 严格升序
    panel_pd = panel_pd.sort_values(["code", "trade_date"]).reset_index(drop=True)
    lf = pl.from_pandas(panel_pd).lazy()

    # 基础日频中间变量（使用严格因果后复权价格）
    lf = lf.with_columns([
        (pl.col("adj_close") / pl.col("adj_prev_close") - 1.0).alias("_ret_1d"),
        (pl.col("adj_close") / pl.col("adj_open") - 1.0).alias("_intra_ret_1d"),
        (pl.col("adj_open") / pl.col("adj_prev_close") - 1.0).alias("_on_ret_1d"),
        ((pl.col("adj_high") - pl.col("adj_low")) / pl.col("adj_open")).alias("_klen"),
        (
            (pl.col("adj_close") - pl.col("adj_open"))
            / (pl.col("adj_high") - pl.col("adj_low")).clip(lower_bound=1e-6)
        ).alias("_kmid"),
        (
            (
                (pl.min_horizontal("adj_open", "adj_close") - pl.col("adj_low"))
                - (pl.col("adj_high") - pl.max_horizontal("adj_open", "adj_close"))
            )
            / pl.col("adj_close").clip(lower_bound=1e-6)
        ).alias("_shadow_imbal"),
        (pl.col("amount") / 1e8).alias("_amt_yi"),
        pl.col("amount").log1p().alias("_log_amt"),
        (pl.col("hs300_ret_1d") / 100.0).alias("_mkt_ret_1d"),
    ])

    lf = lf.with_columns([
        (pl.col("_log_amt") - pl.col("_log_amt").shift(1).over("code")).alias("_d_log_amt"),
        (pl.col("_ret_1d").abs() / pl.col("_amt_yi").clip(lower_bound=0.01)).alias("_amihud_1d"),
        pl.when(pl.col("_ret_1d") < 0.0).then(pl.col("_ret_1d").pow(2)).otherwise(0.0).alias("_neg_ret2"),
        pl.when(pl.col("_ret_1d") > 0.0).then(pl.col("amount")).otherwise(None).alias("_amt_up"),
        pl.when(pl.col("_ret_1d") < 0.0).then(pl.col("amount")).otherwise(None).alias("_amt_dn"),
        (pl.col("_ret_1d") > 0.0).cast(pl.Float32).alias("_is_up"),
        (pl.col("adj_close") / pl.col("adj_close").shift(3).over("code") - 1.0).alias("_ret_3d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(5).over("code") - 1.0).alias("_ret_5d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(20).over("code") - 1.0).alias("_ret_20d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(60).over("code") - 1.0).alias("_ret_60d"),
        pl.col("adj_close").rolling_mean(20, min_samples=20).over("code").alias("_adj_ma20"),
        pl.col("adj_high").rolling_max(20, min_samples=20).over("code").alias("_hi20"),
        pl.col("adj_low").rolling_min(20, min_samples=20).over("code").alias("_lo20"),
        pl.col("adj_high").rolling_max(60, min_samples=60).over("code").alias("_hi60"),
        pl.col("adj_low").rolling_min(60, min_samples=60).over("code").alias("_lo60"),
        pl.col("amount").rolling_mean(5, min_samples=5).over("code").alias("_amt_5d"),
        pl.col("amount").rolling_std(20, min_samples=15).over("code").alias("_amt_std_20d"),
    ])

    # 滚动 Beta（需先算 60d cov 与 var）
    lf = lf.with_columns([
        (
            pl.rolling_cov(pl.col("_ret_1d"), pl.col("_mkt_ret_1d"), window_size=60, min_samples=40).over("code")
            / pl.col("_mkt_ret_1d").rolling_var(60, min_samples=40).over("code").clip(lower_bound=1e-8)
        ).clip(-2.0, 4.0).alias("_beta_60d"),
    ])
    lf = lf.with_columns([
        (pl.col("_ret_1d") - pl.col("_beta_60d") * pl.col("_mkt_ret_1d")).alias("_resid_1d"),
    ])

    # 计算 60+ 因子列
    lf = lf.with_columns([
        # 1. 现役锚点基础量
        ((pl.col("_ret_20d") * 100.0) - pl.col("hs300_ret_20d")).alias("rs_20d_vs_hs300"),
        pl.col("net_profit_yoy_pct").alias("np_yoy_pct"),
        # 2. Alpha158 量价相关性与K线结构
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=5, min_samples=4).over("code").alias("corr_pv_5d"),
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=10, min_samples=8).over("code").alias("corr_pv_10d"),
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=20, min_samples=15).over("code").alias("corr_pv_20d"),
        pl.rolling_corr(pl.col("_ret_1d"), pl.col("_d_log_amt"), window_size=10, min_samples=8).over("code").alias("corr_ret_dv_10d"),
        pl.rolling_corr(pl.col("_ret_1d"), pl.col("_d_log_amt"), window_size=20, min_samples=15).over("code").alias("corr_ret_dv_20d"),
        ((pl.col("adj_close") - pl.col("_lo20")) / (pl.col("_hi20") - pl.col("_lo20")).clip(lower_bound=1e-6)).alias("rsv_20d"),
        ((pl.col("adj_close") - pl.col("_lo60")) / (pl.col("_hi60") - pl.col("_lo60")).clip(lower_bound=1e-6)).alias("rsv_60d"),
        pl.col("_kmid").rolling_mean(10, min_samples=8).over("code").alias("kmid_10d"),
        pl.col("_kmid").rolling_mean(20, min_samples=15).over("code").alias("kmid_20d"),
        pl.col("_shadow_imbal").rolling_mean(10, min_samples=8).over("code").alias("shadow_imbal_10d"),
        pl.col("_shadow_imbal").rolling_mean(20, min_samples=15).over("code").alias("shadow_imbal_20d"),
        (
            (pl.col("_amt_up").rolling_mean(20, min_samples=3).over("code") + 1.0)
            / (pl.col("_amt_dn").rolling_mean(20, min_samples=3).over("code") + 1.0)
        ).log().alias("vol_up_down_20d"),
        (pl.col("_amt_5d") / pl.col("amt_20d_mean").clip(lower_bound=1.0)).alias("amt_ratio_5_20"),
        (-(pl.col("_amt_std_20d") / pl.col("amt_20d_mean").clip(lower_bound=1.0))).alias("amt_cv_20d"),
        # 3. 波动率、下行风险与非流动性
        (-pl.col("_ret_1d").rolling_std(20, min_samples=15).over("code")).alias("neg_ret_std_20d"),
        (-pl.col("_ret_1d").rolling_std(60, min_samples=40).over("code")).alias("neg_ret_std_60d"),
        (
            -(
                pl.col("_ret_1d").rolling_std(5, min_samples=4).over("code")
                / pl.col("_ret_1d").rolling_std(20, min_samples=15).over("code").clip(lower_bound=1e-4)
            )
        ).alias("vol_compress_5_20"),
        (-(pl.col("_neg_ret2").rolling_mean(20, min_samples=15).over("code").sqrt())).alias("neg_downside_vol_20d"),
        (-pl.col("_ret_1d").rolling_skew(20).over("code")).alias("neg_ret_skew_20d"),
        (-pl.col("_ret_1d").rolling_max(20, min_samples=15).over("code")).alias("neg_max_ret_20d"),
        pl.col("_amihud_1d").rolling_mean(20, min_samples=15).over("code").log1p().alias("amihud_illiq_20d"),
        (
            -(
                pl.col("_amihud_1d").rolling_mean(5, min_samples=4).over("code")
                / pl.col("_amihud_1d").rolling_mean(20, min_samples=15).over("code").clip(lower_bound=1e-5)
            )
        ).alias("illiq_improve_5_20"),
        (-pl.col("_beta_60d")).alias("neg_beta_60d"),
        (-pl.col("_resid_1d").rolling_std(20, min_samples=15).over("code")).alias("neg_idio_vol_20d"),
        (-pl.col("_klen").rolling_std(20, min_samples=15).over("code")).alias("vol_of_vol_20d"),
        # 4. 正交残差动量与路径质量
        (pl.col("adj_close").shift(3).over("code") / pl.col("adj_close").shift(20).over("code") - 1.0).alias("mom_skip3_20d"),
        (pl.col("adj_close").shift(5).over("code") / pl.col("adj_close").shift(60).over("code") - 1.0).alias("mom_skip5_60d"),
        (-pl.col("_ret_3d")).alias("rev_3d"),
        (-pl.col("_ret_5d")).alias("rev_5d"),
        (
            pl.col("_ret_20d")
            / (pl.col("_ret_1d").abs().rolling_sum(20, min_samples=15).over("code") + 1e-4)
        ).alias("frog_in_pan_20d"),
        pl.col("_is_up").rolling_mean(20, min_samples=15).over("code").alias("up_days_ratio_20d"),
        (pl.col("_ret_20d") * 100.0 - pl.col("_beta_60d") * pl.col("hs300_ret_20d")).alias("resid_mom_20d"),
        pl.col("_intra_ret_1d").rolling_sum(20, min_samples=15).over("code").alias("intra_ret_20d"),
        (-pl.col("_on_ret_1d").rolling_sum(20, min_samples=15).over("code")).alias("neg_overnight_ret_20d"),
        ((pl.col("adj_close") / pl.col("_hi20").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("dd_from_high20_pct"),
        (pl.col("_adj_ma20") / pl.col("_adj_ma20").shift(5).over("code") - 1.0).alias("ma_slope_20d"),
        # 5. ClickHouse 30m 盘中微观结构因子
        pl.col("close_vs_vwap_30m").rolling_mean(5, min_samples=3).over("code").alias("vwap_dev_5d"),
        pl.col("close_vs_vwap_30m").rolling_mean(20, min_samples=10).over("code").alias("vwap_dev_20d"),
        pl.col("pm_minus_am_30m").rolling_mean(5, min_samples=3).over("code").alias("pm_minus_am_5d"),
        pl.col("pm_minus_am_30m").rolling_mean(20, min_samples=10).over("code").alias("pm_minus_am_20d"),
        pl.col("tail30m_ret").rolling_mean(5, min_samples=3).over("code").alias("tail30m_ret_5d"),
        pl.col("tail30m_ret").rolling_mean(20, min_samples=10).over("code").alias("tail30m_ret_20d"),
        (pl.col("last30m_amt_share") - pl.col("first30m_amt_share")).rolling_mean(20, min_samples=10).over("code").alias("tail_amt_share_20d"),
        (-pl.col("intra_std_30m").rolling_mean(20, min_samples=10).over("code")).alias("neg_intra_std_30m_20d"),
        pl.col("up_30m_ratio").rolling_mean(20, min_samples=10).over("code").alias("up_30m_ratio_20d"),
        # 6. 严格 PIT 财报质量与预期差
        pl.col("roe_pct").alias("pit_roe"),
        pl.col("gross_margin_pct").alias("pit_gm"),
        pl.col("pit_np_accel").alias("pit_np_accel"),
        pl.col("pit_rev_accel").alias("pit_rev_accel"),
        pl.col("pit_gm_chg").alias("pit_gm_chg"),
        (pl.col("roe_pct") * pl.col("gross_margin_pct").clip(0.0, 100.0) / 100.0).alias("pit_roe_x_gm"),
        pl.col("net_profit_qoq_pct").alias("pit_np_qoq"),
        ((-pl.col("pit_days_since_notice").clip(0.0, 365.0) / 60.0).exp()).alias("pit_freshness"),
        pl.when(
            pl.col("fc_days_since").is_not_null()
            & (pl.col("fc_days_since") >= 0)
            & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_mid").is_not_null()
        )
        .then(pl.col("fc_yoy_mid") - pl.col("net_profit_yoy_pct").fill_null(0.0))
        .otherwise(0.0)
        .alias("pit_fc_surprise"),
    ])

    # 派生组合与截面行业中性化（严格同日截面上操作）
    lf = lf.with_columns([
        (pl.col("intra_ret_20d") + pl.col("neg_overnight_ret_20d")).alias("intra_minus_on_20d"),
        (
            pl.col("_ret_5d") - pl.col("_ret_5d").mean().over(["trade_date", "industry"])
        ).alias("ind_neut_ret_5d"),
        (
            pl.col("_ret_20d") - pl.col("_ret_20d").mean().over(["trade_date", "industry"])
        ).alias("ind_neut_ret_20d"),
    ])
    lf = lf.with_columns([
        (-pl.col("ind_neut_ret_5d")).alias("ind_neut_rev_5d"),
    ])

    # 现役 F2A / F3A 截面打分（严格截面百分位）
    lf = lf.with_columns([
        (
            pl.col("rs_20d_vs_hs300").rank(method="average").over("trade_date")
            / pl.col("rs_20d_vs_hs300").count().over("trade_date").clip(lower_bound=1)
        ).alias("_rs20_rank"),
        (
            pl.col("np_yoy_pct").rank(method="average").over("trade_date")
            / pl.col("np_yoy_pct").count().over("trade_date").clip(lower_bound=1)
        ).alias("_np_yoy_rank"),
    ])
    lf = lf.with_columns([
        (0.55 * pl.col("_rs20_rank").fill_null(0.5) + 0.45 * pl.col("_np_yoy_rank").fill_null(0.5)).alias("f2a_base_score"),
        (0.50 * pl.col("_rs20_rank").fill_null(0.5) + 0.50 * pl.col("_np_yoy_rank").fill_null(0.5)).alias("f3a_base_score"),
    ])

    # 过滤掉 2020-01-02 之前预热行 & 未达基础流动性门槛的行（20日均额 >= 5000万 & 上市满120日）
    lf = lf.filter(
        (pl.col("trade_date") >= "2020-01-02")
        & (pl.col("amt_20d_mean") >= 50_000_000.0)
        & pl.col("list_ok")
    )

    # 清洗所有因子列中的 inf / NaN -> float32
    factor_cols = list(FACTOR_META.keys())
    clean_exprs = []
    for fc in factor_cols:
        clean_exprs.append(
            pl.when(pl.col(fc).is_finite()).then(pl.col(fc)).otherwise(None).cast(pl.Float32).alias(fc)
        )
    # 同时保留必要辅助列
    keep_base = [
        "code", "name", "industry", "trade_date", "open", "high", "low", "close",
        "prev_close", "amount", "amt_20d_yi", "min_lot_yuan", "entry_tradable",
        "above_ma20", "ar1_regime", "market_above_ma20_pct",
        "fwd_ret_1d_oc_pct", "fwd_ret_2d_oc_pct", "fwd_ret_5d_oc_pct", "fwd_ret_10d_oc_pct",
        "notice_date", "report_date", "pit_days_since_notice", "revenue_yoy_pct",
        "net_profit", "net_profit_yoy_pct", "roe_pct", "has_earnings_mine",
        "_ret_1d", "_ret_20d",
    ]
    # 也加上 AR4.6 选股所需原始技术字段
    lf = lf.with_columns([
        (
            (pl.col("adj_close").rolling_mean(5, min_samples=5).over("code") > pl.col("adj_close").rolling_mean(10, min_samples=10).over("code"))
            & (pl.col("adj_close").rolling_mean(10, min_samples=10).over("code") > pl.col("_adj_ma20"))
        ).cast(pl.Int8).alias("ma_bull_align"),
        (
            pl.col("_adj_ma20") > pl.col("adj_close").rolling_mean(60, min_samples=45).over("code")
        ).cast(pl.Int8).alias("ma20_gt_ma60"),
        (
            (pl.col("adj_close") / pl.col("adj_close").rolling_mean(10, min_samples=10).over("code") - 1.0) * 100.0
        ).cast(pl.Float32).alias("ma10_bias_pct"),
        (pl.col("_ret_1d") * 100.0).cast(pl.Float32).alias("ret_1d_pct"),
        (pl.col("_ret_20d") * 100.0).cast(pl.Float32).alias("ret_20d_pct"),
        (pl.col("amount") / (pl.col("amt_20d_mean") + 1.0)).cast(pl.Float32).alias("vol_ratio_20d"),
    ])

    extra_cols = ["ma_bull_align", "ma20_gt_ma60", "ma10_bias_pct", "ret_1d_pct", "ret_20d_pct", "vol_ratio_20d"]
    sel_cols = list(dict.fromkeys([c for c in keep_base if not c.startswith("_")] + extra_cols + factor_cols))
    lf = lf.with_columns(clean_exprs).select(sel_cols)

    df_out = lf.collect().to_pandas()
    print(f"[因子工厂计算完成] {len(df_out):,} 行 × {len(factor_cols)} 因子 ({time.time()-t0:.1f}s)", flush=True)
    return df_out


def build_or_load_factor_panel(*, force_rebuild: bool = False) -> pd.DataFrame:
    cache_path = CACHE_DIR / "factor_panel_7yr_2020_2026.parquet"
    if not force_rebuild and cache_path.exists():
        t0 = time.time()
        df = pd.read_parquet(cache_path)
        print(f"[加载因子宽表缓存] {len(df):,} 行 ({time.time()-t0:.1f}s)", flush=True)
        return df
    raw_panel, _ = build_or_load_7yr_research_panel()
    df_fac = compute_all_factors(raw_panel)
    df_fac.to_parquet(cache_path, index=False)
    print(f"[落盘因子宽表缓存] -> {cache_path}", flush=True)
    return df_fac


if __name__ == "__main__":
    df = build_or_load_factor_panel(force_rebuild=True)
    print("因子表列数:", len(df.columns), "交易日数:", df["trade_date"].nunique())
