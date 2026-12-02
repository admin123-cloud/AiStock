# -*- coding: utf-8 -*-
"""AiStock 市场风格显微镜 + AR4.7 策略生命体征心电图 + 模拟替补席实时追踪引擎。

核心职责（只读 ClickHouse 与本地回测/实盘台账，绝不干扰现役 AR4.7 实盘决策）：
1. A. 市场风格显微镜（Market Style Microscope）：
   严格 T-1 截面分组 -> T 日等权收益，每日计算 5 条客观市场风格多空/超额曲线：
   - 动量追强 vs 低吸反转（mom_vs_rev）
   - 大盘蓝筹 vs 小微盘（large_vs_small）
   - 高景气成长 vs 低波稳健（growth_vs_lowvol）
   - 短线情绪接力 vs 机构多头趋势（spec_vs_trend）
   - A股全市场等权 vs B0跨资产低波防御底座（equity_vs_b0）
2. B. AR4.7 策略生命体征心电图（4 大硬量化早筛与熔断指标）：
   - 指标 1：选股打分滚动 40 日 / 20 日横截面 RankIC（最早衰变预警：>0.02 绿 / 0~0.02 黄 / <=0 红）
   - 指标 2：AR4.7 相对 B0 跨资产防御底座滚动 60 日 / 120 日超额收益（跑输 B0 熔断切逃生舱）
   - 指标 3：近 15 笔闭环交易滚动获利因子 PF、胜率、单笔期望、CUSUM 累积曲线与冰点 30m 溢价监控
   - 指标 4：实盘成交相对计划价单边滑点摩擦审计（对接 Shadow Ledger）
3. C. 模拟替补席实时考场（Live Shadow Bench）：
   基于最新真实行情零成本同步记账 5 条正交净值（B0 防守底座 / AR4.7 剔港科防守ETF / AR4.7 现役 / 替补1 大中盘质量低波 / 替补2 中小盘缩量锁筹反转），
   评估真实样本外接棒资格。
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_CACHE_LOCK = threading.Lock()
_MEM_CACHE: dict[str, Any] = {"expires_at": 0.0, "payload": None}
CACHE_TTL_SEC = 900.0

B0_SAFE_BONDS = ("511260.SH", "511010.SH")
B0_EXCLUDED_HK = frozenset({"513180.SH", "513050.SH", "159920.SZ"})

DEFENSE_ETF_TIMING_SHADOW_LAUNCH_DATE = "2026-12-02"
DEFENSE_ETF_TIMING_SHADOW_SPECS: list[dict[str, Any]] = [
    {
        "id": "ar48_etf_b0",
        "curve_key": "ar48_b0",
        "name": "AR4.8 现役防守基线（AllVol_18% · 5日锁）",
        "role": "baseline",
        "color": "#f59e0b",
        "exec_model": "RAM Top2 逆波 + AllVol_18% + 5日轮动锁",
        "desc": "现役 15 只核心 ETF（含豆粕/南向港科过滤）按风险调整动量 Top2 逆波配权，超 18% 年化波动配国债",
        "defer_z": 0.0,
        "trim_z": 0.0,
        "n_tranches": 1,
        "stagger_offset": 2,
        "min_drift": 0.10,
    },
    {
        "id": "ar48_etf_i1_z50",
        "curve_key": "i1_z50",
        "name": "影子① · I1_z50（动态乖离 z>5.0 暂泊现金）",
        "role": "shadow",
        "color": "#38bdf8",
        "exec_model": "新买/加仓 z>5.0 暂泊现金 -> <=MA5 或 <=2.5 切入",
        "desc": "极简 1 参动态乖离防追高：保留 5 日卖出锁，仅拦截脉冲追高并在站稳 MA20 回踩后再买",
        "defer_z": 5.0,
        "trim_z": 0.0,
        "n_tranches": 1,
        "stagger_offset": 2,
        "min_drift": 0.10,
    },
    {
        "id": "ar48_etf_c_z50_trimz75",
        "curve_key": "z50_trim75",
        "name": "影子② · C_z50_trimz75（z>5.0 暂泊 + z>7.5 老仓减半）",
        "role": "shadow",
        "color": "#a855f7",
        "exec_model": "买侧 z>5.0 暂泊 + 老仓极端 z>7.5 减半锁利",
        "desc": "买侧防追高 + 极端抛物线冲顶(>7.5σ)右侧减半回现金，绝不做破 MA20 止损",
        "defer_z": 5.0,
        "trim_z": 7.5,
        "n_tranches": 1,
        "stagger_offset": 2,
        "min_drift": 0.10,
    },
    {
        "id": "ar48_etf_c_z50_s2",
        "curve_key": "z50_s2",
        "name": "影子③ · C_z50_s2（z>5.0 暂泊 + 2份错峰）",
        "role": "shadow",
        "color": "#10b981",
        "exec_model": "2份50%切片(间隔2日错峰) + z>5.0 暂泊 · drift>=5%",
        "desc": "2 份错峰把换仓锚点方差压半 + 动态乖离防追高，10万+大资金抗滑点最佳",
        "defer_z": 5.0,
        "trim_z": 0.0,
        "n_tranches": 2,
        "stagger_offset": 2,
        "min_drift": 0.05,
    },
]

SHADOW_CATEGORY_META: list[dict[str, str]] = [
    {"key": "fundamental", "label": "基本面与价值"},
    {"key": "momentum", "label": "趋势与动量"},
    {"key": "reversal", "label": "反转与微盘弹性"},
    {"key": "short_term", "label": "短线情绪与博弈"},
]

REGIME_ORDER: tuple[str, ...] = ("offensive", "balanced", "defensive", "extreme_panic")
REGIME_LABELS: dict[str, str] = {
    "offensive": "进攻期",
    "balanced": "平衡震荡期",
    "defensive": "防守急跌期",
    "extreme_panic": "极端冰点期",
}
SHIELD_STOP_LOSS_PCT = -0.08

SHADOW_STRATEGY_SPECS: list[dict[str, Any]] = [
    {
        "id": "bench_core_lowvol",
        "curve_key": "core",
        "name": "替补 1 · 大中盘质量红利低波",
        "category": "fundamental",
        "category_label": "基本面与价值",
        "rebal_every": 10,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#38bdf8",
        "exec_model": "10日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "PIT高ROE前35% + 近20日温和涨跌[-8%,+18%] + 站稳MA60 + 低波动Top8",
    },
    {
        "id": "bench_garp_growth",
        "curve_key": "garp",
        "name": "替补 2 · 业绩高增趋势(GARP)",
        "category": "fundamental",
        "category_label": "基本面与价值",
        "rebal_every": 5,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#10b981",
        "exec_model": "5日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "净利YoY>=25% + 营收YoY>=15% + MA20>MA60多头 + 高ROE/增速复合Top8",
    },
    {
        "id": "bench_value_turnaround",
        "curve_key": "value_turn",
        "name": "替补 3 · 低估值困境反转",
        "category": "fundamental",
        "category_label": "基本面与价值",
        "rebal_every": 10,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#14b8a6",
        "exec_model": "10日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "盈利正且PE代理最低35% + 单季净利环比改善>0 + 60日滞涨低吸Top8",
    },
    {
        "id": "bench_pead_gap",
        "curve_key": "pead",
        "name": "替补 4 · 财报超预期跳空(PEAD)",
        "category": "fundamental",
        "category_label": "基本面与价值",
        "rebal_every": 3,
        "top_k": 6,
        "buy_cost": 0.0015,
        "sell_cost": 0.0020,
        "fill_cash_on_shortage": True,
        "color": "#84cc16",
        "exec_model": "3日调仓 · 缺信号留现金 · 双边0.35%",
        "desc": "公告后5日内 + 净利YoY或QoQ>=25% + 放量高开承接不破(反应不足效应)",
    },
    {
        "id": "bench_inst_trend",
        "curve_key": "inst_trend",
        "name": "替补 5 · 机构均线多头趋势",
        "category": "momentum",
        "category_label": "趋势与动量",
        "rebal_every": 5,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#6366f1",
        "exec_model": "5日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "流通市值中位数以上 + MA20>MA60 + 20日稳步上涨[2%,25%] + 换手平稳",
    },
    {
        "id": "bench_high_breakout",
        "curve_key": "breakout",
        "name": "替补 6 · 60日新高放量突破",
        "category": "momentum",
        "category_label": "趋势与动量",
        "rebal_every": 5,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#ec4899",
        "exec_model": "5日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "收盘贴近/突破60日新高 + 5日/20日量比>=1.2 + 剔除一字板与短期暴涨透支",
    },
    {
        "id": "bench_sector_leader",
        "curve_key": "sector_lead",
        "name": "替补 7 · 强行业轮动龙头跟随",
        "category": "momentum",
        "category_label": "趋势与动量",
        "rebal_every": 5,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#f97316",
        "exec_model": "5日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "近20日全市场最强Top5行业内，取站上MA20且成交额前50%的行业领涨龙",
    },
    {
        "id": "bench_rev_smart",
        "curve_key": "rev",
        "name": "替补 8 · 中小盘缩量锁筹反转",
        "category": "reversal",
        "category_label": "反转与微盘弹性",
        "rebal_every": 5,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#a855f7",
        "exec_model": "5日调仓 · T+1开盘撮合 · 双边0.25%",
        "desc": "SmartMoney隔夜吸筹/日内洗盘 + 5日缩量背离 + 低换手波动",
    },
    {
        "id": "bench_micro_cap",
        "curve_key": "micro_cap",
        "name": "替补 9 · 小微盘纯弹性轮动",
        "category": "reversal",
        "category_label": "反转与微盘弹性",
        "rebal_every": 5,
        "top_k": 12,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": False,
        "color": "#eab308",
        "exec_model": "5日调仓 · 12只分散 · 双边0.25%",
        "desc": "盈利为正 + 流通市值最小20%分位 + 剔除僵尸流动性与短期暴涨 + 12股分散",
    },
    {
        "id": "bench_oversold_bounce",
        "curve_key": "oversold",
        "name": "替补 10 · 超跌急杀乖离反弹",
        "category": "reversal",
        "category_label": "反转与微盘弹性",
        "rebal_every": 3,
        "top_k": 8,
        "buy_cost": 0.0010,
        "sell_cost": 0.0015,
        "fill_cash_on_shortage": True,
        "color": "#06b6d4",
        "exec_model": "3日调仓 · 缺信号留现金 · 双边0.25%",
        "desc": "盈利为正 + 跌破MA20>=10% + 5日急跌>=7% + 缩量止跌(恐慌过度均值回归)",
    },
    {
        "id": "bench_first_board_relay",
        "curve_key": "first_board",
        "name": "替补 11 · 首板换手弱转强",
        "category": "short_term",
        "category_label": "短线情绪与博弈",
        "rebal_every": 1,
        "top_k": 5,
        "buy_cost": 0.0020,
        "sell_cost": 0.0025,
        "fill_cash_on_shortage": True,
        "color": "#fb7185",
        "exec_model": "日频 · 剔次日一字 · 开盘买 · 双边0.45%",
        "desc": "非一字首板(换手4%~28%/成交>=8千万) + 严格跳过次日一字涨停按T+1开盘买入",
    },
    {
        "id": "bench_leader_pullback",
        "curve_key": "leader_pb",
        "name": "替补 12 · 强势高标断板低吸",
        "category": "short_term",
        "category_label": "短线情绪与博弈",
        "rebal_every": 2,
        "top_k": 6,
        "buy_cost": 0.0020,
        "sell_cost": 0.0025,
        "fill_cash_on_shortage": True,
        "color": "#f43f5e",
        "exec_model": "2日调仓 · 缺信号留现金 · 双边0.45%",
        "desc": "近10日>=2次涨停龙头 + 当日断板缩量分歧[-8%,+1.5%] + 站稳MA20博二波",
    },
]

# 2026-11-28 14 年东财后复权(fqt=2)同口径 13 年实算静态对照档案（永久供页面参考）
DEFENSE_ETF_13Y_BENCHMARK: list[dict[str, Any]] = [
    {
        "id": "ar47_live_defense",
        "name": "AR4.7 非进攻期防守 ETF（升级前原版）",
        "rules": "全非A股宽基(含港科/中概) · 单MA20 · 5日轮动 · 20d逆波Top2 · F3国债/现金兜底",
        "p14_21_cum_pct": 106.1,
        "p14_21_ann_pct": 9.4,
        "p14_21_dd_pct": 16.5,
        "p22_26_cum_pct": 66.0,
        "p22_26_ann_pct": 10.9,
        "p22_26_dd_pct": 21.6,
        "p14_26_cum_pct": 242.2,
        "p14_26_ann_pct": 10.0,
        "p14_26_dd_pct": 24.6,
        "p14_26_calmar": 0.41,
        "note": "跨越13年稳健正收益，验证非过拟合；主要回撤来自港科/中概高波动段",
    },
    {
        "id": "ar47_no_hk_defense",
        "name": "AR4.7 防守 ETF（剔除港科/中概优化版）",
        "rules": "剔除港科/中概，保留国债/黄金/红利/豆粕/美股 · 单MA20 · 5日轮动 · F3兜底",
        "p14_21_cum_pct": 110.8,
        "p14_21_ann_pct": 9.7,
        "p14_21_dd_pct": 14.6,
        "p22_26_cum_pct": 102.3,
        "p22_26_ann_pct": 15.5,
        "p22_26_dd_pct": 18.9,
        "p14_26_cum_pct": 326.2,
        "p14_26_ann_pct": 11.9,
        "p14_26_dd_pct": 18.9,
        "p14_26_calmar": 0.63,
        "note": "13年12盈1微负(2022 -2.9%)，收益最高且回撤显著低于含港科版",
    },
    {
        "id": "b0_lowvol_escape",
        "name": "B0 跨资产低波防御逃生舱（AR5.0 基准）",
        "rules": "剔港科 · 双均线MA20&MA60 · 年化波动<=32% · 日频破MA20急切国债 · 单只<=65%",
        "p14_21_cum_pct": 102.3,
        "p14_21_ann_pct": 9.2,
        "p14_21_dd_pct": 20.0,
        "p22_26_cum_pct": 51.8,
        "p22_26_ann_pct": 8.9,
        "p22_26_dd_pct": 11.9,
        "p14_26_cum_pct": 207.2,
        "p14_26_ann_pct": 9.1,
        "p14_26_dd_pct": 20.0,
        "p14_26_calmar": 0.45,
        "note": "近5年(2022~2026)最大回撤仅11.9%，2024.1微盘股灾逆势+4.9%，最稳健逃生舱基准",
    },
    {
        "id": "ar48_etf_13y_b0_5ph",
        "name": "AR4.8 现役防守腿 (17ETF · 5相位均值)",
        "rules": "AllVol_18% + RAM Top2 逆波 + 5日轮动锁 + 60日自然入池（2026-12 复审）",
        "p14_21_cum_pct": 145.9,
        "p14_21_ann_pct": 12.1,
        "p14_21_dd_pct": 14.4,
        "p22_26_cum_pct": 88.4,
        "p22_26_ann_pct": 13.8,
        "p22_26_dd_pct": 15.4,
        "p14_26_cum_pct": 364.0,
        "p14_26_ann_pct": 12.7,
        "p14_26_dd_pct": 19.1,
        "p14_26_calmar": 0.69,
        "note": "13年全段纯ETF表现最强(13年5相位均值+364%)；前8年低波慢牛显著领跑防追高变体",
    },
    {
        "id": "ar48_etf_13y_i1_z50",
        "name": "影子① I1_z50 纯ETF腿 (13年5相位均值)",
        "rules": "AR4.8 防守腿 + 新买 bias_z>5.0 暂泊现金等回踩 (影子观察，不进实盘)",
        "p14_21_cum_pct": 119.9,
        "p14_21_ann_pct": 10.5,
        "p14_21_dd_pct": 13.9,
        "p22_26_cum_pct": 86.0,
        "p22_26_ann_pct": 13.5,
        "p22_26_dd_pct": 15.2,
        "p14_26_cum_pct": 310.1,
        "p14_26_ann_pct": 11.7,
        "p14_26_dd_pct": 18.4,
        "p14_26_calmar": 0.67,
        "note": "全账户(含股票)22~26跑赢基线+45pp，但前8年低波期错杀慢牛，纯ETF腿13年跑输-53.9pp，留影子观测",
    },
    {
        "id": "ar48_etf_13y_z50_trim75",
        "name": "影子② C_z50_trimz75 纯ETF腿 (13年5相位均值)",
        "rules": "I1_z50 + 已持老仓 bias_z>7.5 右侧减半锁利 (影子观察，不进实盘)",
        "p14_21_cum_pct": 115.3,
        "p14_21_ann_pct": 10.2,
        "p14_21_dd_pct": 13.8,
        "p22_26_cum_pct": 89.8,
        "p22_26_ann_pct": 14.0,
        "p22_26_dd_pct": 15.2,
        "p14_26_cum_pct": 308.7,
        "p14_26_ann_pct": 11.6,
        "p14_26_dd_pct": 18.0,
        "p14_26_calmar": 0.68,
        "note": "22~26纯ETF及全账户均为3组最高，但14~21落后-30.6pp，先放影子观察验证",
    },
    {
        "id": "ar48_etf_13y_z50_s2",
        "name": "影子③ C_z50_s2 纯ETF腿 (13年5相位均值)",
        "rules": "I1_z50 + 非进攻期2份错峰平滑轮动 (10万+影子观察，不进实盘)",
        "p14_21_cum_pct": 122.3,
        "p14_21_ann_pct": 10.7,
        "p14_21_dd_pct": 12.5,
        "p22_26_cum_pct": 87.2,
        "p22_26_ann_pct": 13.7,
        "p22_26_dd_pct": 14.5,
        "p14_26_cum_pct": 316.4,
        "p14_26_ann_pct": 11.8,
        "p14_26_dd_pct": 17.3,
        "p14_26_calmar": 0.71,
        "note": "13年全期Calmar 0.71(超B0)且将相位离散度腰斩，适合大资金留影子观测",
    },
]


def _snapshot_path() -> Path:
    d = runtime_path("mining_runs")
    d.mkdir(parents=True, exist_ok=True)
    return d / "strategy_health_latest.json"


def _ch_query_df(sql: str, timeout: int = 40) -> pd.DataFrame:
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    req = urllib.request.Request(
        f"http://{host}:{port}/",
        data=(sql.strip() + "\nFORMAT Parquet").encode("utf-8"),
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return pq.read_table(io.BytesIO(raw)).to_pandas() if raw else pd.DataFrame()


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return default if (x != x or np.isinf(x)) else x
    except Exception:
        return default


def _nav_period_ret(s: pd.Series, lookback: int) -> float | None:
    s = s.dropna()
    if len(s) <= lookback:
        return None
    p0 = float(s.iloc[-1 - lookback])
    p1 = float(s.iloc[-1])
    if p0 <= 0:
        return None
    return round((p1 / p0 - 1.0) * 100.0, 2)


def _nav_max_dd(s: pd.Series) -> float:
    s = s.dropna()
    if len(s) < 2:
        return 0.0
    pk = s.cummax()
    dd = float((s / pk - 1.0).min())
    return round(abs(dd) * 100.0, 2)


def _simulate_etf_defense_series(
    etf_raw: pd.DataFrame,
    dates: list[str],
    *,
    mode: str = "b0_lowvol",
    cost: float = 0.0006,
) -> tuple[pd.Series, list[dict[str, Any]]]:
    """在真实 stock.etf_kline_daily 上精准运行 B0 低波防御池或 AR4.7 剔港科防守 ETF。"""
    if etf_raw.empty or len(dates) < 5:
        return pd.Series(1.0, index=dates, dtype=np.float64), []

    piv_o = etf_raw.pivot(index="trade_date", columns="code", values="open").sort_index()
    piv_c = etf_raw.pivot(index="trade_date", columns="code", values="close").sort_index()
    piv_c_ff = piv_c.ffill()
    cls_map = dict(zip(etf_raw["code"].astype(str), etf_raw["asset_class"].astype(str)))
    nm_map = dict(zip(etf_raw["code"].astype(str), etf_raw["name"].astype(str)))

    r20 = piv_c_ff.pct_change(20, fill_method=None)
    r60 = piv_c_ff.pct_change(60, fill_method=None)
    m20 = piv_c_ff.rolling(20).mean()
    m60 = piv_c_ff.rolling(60).mean()
    v20 = (piv_c_ff.pct_change(1, fill_method=None).rolling(20).std() * np.sqrt(242.0)).clip(lower=0.04)

    safe_pool = [
        str(c) for c in piv_c_ff.columns
        if cls_map.get(str(c)) in ("bond", "gold", "commodity", "cn_dividend")
        or (cls_map.get(str(c)) == "overseas" and str(c) not in B0_EXCLUDED_HK)
    ]

    def _safe_bond(dt: str) -> str:
        for bc in B0_SAFE_BONDS:
            if bc in piv_c_ff.columns and dt in piv_c_ff.index and pd.notna(piv_c_ff.loc[dt, bc]):
                return bc
        bonds = [c for c in safe_pool if cls_map.get(c) == "bond"]
        return bonds[0] if bonds else (safe_pool[0] if safe_pool else "")

    cash = 1.0
    shares: dict[str, float] = {}
    tgt: dict[str, float] = {}
    navs = [1.0]
    days_rebal = 5

    for i in range(1, len(dates)):
        prev_dt, dt = dates[i - 1], dates[i]
        days_rebal += 1
        if prev_dt not in piv_c_ff.index or dt not in piv_c_ff.index:
            navs.append(navs[-1])
            continue

        daily_break = False
        if mode == "b0_lowvol" and shares:
            for ec, sh in shares.items():
                if sh > 1e-12 and cls_map.get(ec) != "bond":
                    cv = piv_c_ff.loc[prev_dt].get(ec)
                    mv = m20.loc[prev_dt].get(ec)
                    vv = v20.loc[prev_dt].get(ec)
                    if pd.notna(cv) and pd.notna(mv) and (float(cv) < float(mv) or (pd.notna(vv) and float(vv) > 0.32)):
                        daily_break = True
                        break

        need = daily_break or days_rebal >= 5 or not tgt
        if need:
            bond_c = _safe_bond(prev_dt)
            out: list[tuple[str, float, float]] = []
            for c in safe_pool:
                px = piv_c_ff.loc[prev_dt].get(c)
                ma2 = m20.loc[prev_dt].get(c)
                ret2 = r20.loc[prev_dt].get(c)
                vol = v20.loc[prev_dt].get(c)
                if any(pd.isna(x) for x in (px, ma2, ret2, vol)) or float(px) <= 0:
                    continue
                if mode == "b0_lowvol":
                    ma6 = m60.loc[prev_dt].get(c)
                    ret6 = r60.loc[prev_dt].get(c)
                    if pd.isna(ma6) or pd.isna(ret6):
                        continue
                    if float(vol) > 0.32 or float(px) <= float(ma2) or float(px) <= float(ma6) or float(ret2) <= 0 or float(ret6) <= 0:
                        continue
                    sc = (0.5 * float(ret2) + 0.5 * float(ret6)) / max(0.04, float(vol))
                else:
                    if float(px) <= float(ma2) or float(ret2) <= 0:
                        continue
                    sc = float(ret2) / (float(vol) + 0.05)
                out.append((c, sc, max(0.04, float(vol))))
            out.sort(key=lambda x: x[1], reverse=True)
            top = out[:2]
            if not top:
                if mode == "b0_lowvol":
                    tgt = {bond_c: 1.0} if bond_c else {}
                else:
                    br = r20.loc[prev_dt].get(bond_c) if bond_c else None
                    tgt = {bond_c: 1.0} if (bond_c and pd.notna(br) and float(br) > 0) else {}
            elif len(top) == 1:
                if mode == "b0_lowvol" and cls_map.get(top[0][0]) != "bond" and bond_c:
                    tgt = {top[0][0]: 0.55, bond_c: 0.45}
                else:
                    tgt = {top[0][0]: 1.0}
            else:
                ivs = [1.0 / v for _, _, v in top]
                siv = sum(ivs)
                if mode == "b0_lowvol":
                    tgt = {c: min(0.65, iv / siv) for (c, _, _), iv in zip(top, ivs)}
                    rem = max(0.0, 1.0 - sum(tgt.values()))
                    if rem > 1e-4 and bond_c:
                        tgt[bond_c] = tgt.get(bond_c, 0.0) + rem
                else:
                    tgt = {c: iv / siv for (c, _, _), iv in zip(top, ivs)}
            days_rebal = 0

        def _topen(c: str) -> float:
            v = piv_o.loc[dt].get(c) if (dt in piv_o.index and c in piv_o.columns) else np.nan
            return float(v) if pd.notna(v) and float(v) > 0 else 0.0

        def _vopen(c: str) -> float:
            v = _topen(c)
            if v > 0:
                return v
            vc = piv_c_ff.loc[dt].get(c)
            return float(vc) if pd.notna(vc) and float(vc) > 0 else 0.0

        eq_o = cash + sum(sh * _vopen(c) for c, sh in shares.items() if sh > 1e-12)
        if need:
            for c in list(shares.keys()):
                op = _topen(c)
                if op <= 0:
                    continue
                cur_v = shares[c] * op
                tgt_v = eq_o * tgt.get(c, 0.0)
                if cur_v > tgt_v + 1e-6:
                    s_sh = min(shares[c], (cur_v - tgt_v) / op)
                    shares[c] -= s_sh
                    cash += s_sh * op * (1.0 - cost)
                    if shares[c] <= 1e-12:
                        del shares[c]
            needs: dict[str, float] = {}
            tot_n = 0.0
            for c, w in tgt.items():
                op = _topen(c)
                if op <= 0 or w <= 0:
                    continue
                cur_v = shares.get(c, 0.0) * op
                tgt_v = eq_o * w
                if tgt_v > cur_v + 1e-6:
                    needs[c] = tgt_v - cur_v
                    tot_n += tgt_v - cur_v
            if tot_n > 1e-6 and cash > 1e-6:
                sc_f = min(1.0, cash / tot_n)
                for c, bn in needs.items():
                    op = _topen(c)
                    sp = min(cash, bn * sc_f)
                    if sp > 1e-9 and op > 0:
                        shares[c] = shares.get(c, 0.0) + (sp * (1.0 - cost)) / op
                        cash -= sp

        eq_c = cash + sum(sh * _safe_float(piv_c_ff.loc[dt].get(c)) for c, sh in shares.items() if sh > 1e-12)
        navs.append(eq_c)

    cur_holdings = [
        {"code": c.split(".")[0], "ts_code": c, "name": nm_map.get(c, c), "weight_pct": round(w * 100.0, 1)}
        for c, w in sorted(tgt.items(), key=lambda x: x[1], reverse=True)
        if w > 0.005
    ]
    return pd.Series(navs, index=dates, dtype=np.float64), cur_holdings


def simulate_ar48_defense_timing_shadow(
    etf_raw: pd.DataFrame,
    eval_dates: list[str],
    *,
    spec: dict[str, Any],
    sb20_map: dict[str, float] | None = None,
    cost: float = 0.0006,
    launch_date: str = DEFENSE_ETF_TIMING_SHADOW_LAUNCH_DATE,
) -> dict[str, Any]:
    """在真实 stock.etf_kline_daily 上纯只读撮合 AR4.8 防守 ETF 买入/持仓时机影子策略（T-1 收盘 -> T 开盘）。"""
    if etf_raw.empty or len(eval_dates) < 2:
        empty_nav = pd.Series(1.0, index=eval_dates, dtype=np.float64)
        return {
            "nav": empty_nav,
            "daily_rets": pd.Series(0.0, index=eval_dates, dtype=np.float64),
            "current_holdings": [],
            "pending_deferred": [],
            "cash_park_pct": 0.0,
            "stats": {
                "defer_count": 0,
                "reentry_count": 0,
                "trim_count": 0,
                "order_count": 0,
                "turnover_oneway": 0.0,
                "since_launch_ret_pct": None,
            },
        }

    piv_o = etf_raw.pivot(index="trade_date", columns="code", values="open").sort_index().ffill()
    piv_c = etf_raw.pivot(index="trade_date", columns="code", values="close").sort_index().ffill()
    cls_map = dict(zip(etf_raw["code"].astype(str), etf_raw["asset_class"].astype(str)))
    nm_map = dict(zip(etf_raw["code"].astype(str), etf_raw["name"].astype(str)))

    r20 = piv_c.pct_change(20, fill_method=None)
    ma5 = piv_c.rolling(5).mean()
    ma20 = piv_c.rolling(20).mean()
    daily_ret = piv_c.pct_change(1, fill_method=None)
    vol20 = daily_ret.rolling(20).std() * np.sqrt(242.0)
    daily_std20 = daily_ret.rolling(20).std().clip(lower=0.003)
    bias_z = (piv_c / ma20 - 1.0) / daily_std20

    all_etfs = [str(c) for c in piv_c.columns]
    non_cn_broad = [c for c in all_etfs if cls_map.get(c) != "cn_broad"]
    bond_codes = set(B0_SAFE_BONDS) | {"511090.SH"}
    hk_codes = {"513180.SH", "513050.SH"}

    def _safe_bond(dt: str) -> str:
        for bc in B0_SAFE_BONDS:
            if bc in piv_c.columns and dt in piv_c.index and pd.notna(piv_c.loc[dt, bc]):
                return bc
        bonds = [c for c in non_cn_broad if cls_map.get(c) == "bond"]
        return bonds[0] if bonds else "511260.SH"

    def _pick_ar48_def(prev_dt: str) -> dict[str, float]:
        bond_c = _safe_bond(prev_dt)
        if prev_dt not in piv_c.index:
            return {bond_c: 1.0}
        c_row = piv_c.loc[prev_dt]
        m_row = ma20.loc[prev_dt]
        r_row = r20.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
        sb20 = _safe_float((sb20_map or {}).get(prev_dt), 0.0)

        out: list[tuple[str, float, float]] = []
        for c in non_cn_broad:
            px, mv, rv, vv = c_row.get(c), m_row.get(c), r_row.get(c), v_row.get(c)
            if any(pd.isna(x) for x in (px, mv, rv, vv)) or float(px) <= 0 or float(mv) <= 0:
                continue
            if float(px) <= float(mv) or float(rv) <= 0.0:
                continue
            if c in hk_codes and sb20 < 0.0:
                continue
            sc = float(rv) / (float(vv) + 0.05)
            if c in hk_codes and sb20 >= 600.0:
                sc *= 1.25
            out.append((c, sc, max(0.04, float(vv))))
        out.sort(key=lambda x: x[1], reverse=True)
        top = out[:2]
        if not top:
            return {bond_c: 1.0}
        if len(top) >= 2:
            ivs = [1.0 / v for _, _, v in top]
            siv = sum(ivs)
            weights = {c: iv / siv for (c, _, _), iv in zip(top, ivs)}
        else:
            weights = {top[0][0]: 1.0}

        # AllVol_18%：非利率债年化波动超过 18% 按比例减配，差额归 511260 国债
        scaled: dict[str, float] = {}
        bond_add = 0.0
        for c, w in weights.items():
            if c in bond_codes:
                scaled[c] = scaled.get(c, 0.0) + w
            else:
                vv = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                mult = min(1.0, 0.18 / max(0.05, vv))
                scaled[c] = scaled.get(c, 0.0) + w * mult
                bond_add += w * (1.0 - mult)
        if bond_add > 0.01:
            scaled[bond_c] = scaled.get(bond_c, 0.0) + bond_add
        return scaled

    defer_z = float(spec.get("defer_z") or 0.0)
    trim_z = float(spec.get("trim_z") or 0.0)
    n_tranches = int(spec.get("n_tranches") or 1)
    stagger_offset = int(spec.get("stagger_offset") or 2)
    min_drift = float(spec.get("min_drift") or 0.10)

    def _val_at(panel: pd.DataFrame, dt: str, ec: str) -> float | None:
        if dt in panel.index and ec in panel.columns:
            v = panel.loc[dt, ec]
            if pd.notna(v):
                return float(v)
        return None

    def _px_open(dt: str, ec: str) -> float:
        v = _val_at(piv_o, dt, ec)
        if v is not None and v > 0:
            return v
        vc = _val_at(piv_c, dt, ec)
        return float(vc) if (vc is not None and vc > 0) else 0.0

    def _px_close(dt: str, ec: str) -> float:
        v = _val_at(piv_c, dt, ec)
        if v is not None and v > 0:
            return v
        return _px_open(dt, ec)

    def _recalc_slice(sl: dict[str, Any]) -> None:
        eff: dict[str, float] = {}
        cw = 0.0
        for ec, rw in sl["raw"].items():
            dw = float(sl["pending"].get(ec, 0.0))
            rem = max(0.0, rw - dw)
            tw = float(sl["trimmed"].get(ec, 0.0))
            rem2 = max(0.0, rem - tw)
            if rem2 > 1e-9:
                eff[ec] = eff.get(ec, 0.0) + rem2
            cw += dw + (rem - rem2)
        sl["eff"] = eff
        sl["cash_w"] = cw

    def _build_slice(prev_dt: str, raw_t: dict[str, float], cur_w_map: dict[str, float]) -> dict[str, Any]:
        nonlocal defer_count
        eff: dict[str, float] = {}
        pending: dict[str, float] = {}
        cw = 0.0
        for ec, rw in raw_t.items():
            if rw <= 1e-9:
                continue
            if defer_z <= 0.0 or ec in bond_codes:
                eff[ec] = eff.get(ec, 0.0) + rw
                continue
            new_buy_w = max(0.0, rw - float(cur_w_map.get(ec, 0.0)))
            bz = _val_at(bias_z, prev_dt, ec)
            if new_buy_w > 0.02 and bz is not None and bz > defer_z:
                imm_w = rw - new_buy_w
                if imm_w > 1e-9:
                    eff[ec] = eff.get(ec, 0.0) + imm_w
                pending[ec] = new_buy_w
                cw += new_buy_w
                defer_count += 1
            else:
                eff[ec] = eff.get(ec, 0.0) + rw
        return {"raw": dict(raw_t), "pending": pending, "trimmed": {}, "eff": eff, "cash_w": cw}

    def _pullback_hit(prev_dt: str, ec: str) -> bool:
        cp = _val_at(piv_c, prev_dt, ec)
        m20p = _val_at(ma20, prev_dt, ec)
        if cp is None or m20p is None or m20p <= 0 or cp <= m20p:
            return False
        bz = _val_at(bias_z, prev_dt, ec)
        if bz is not None and bz <= defer_z * 0.5:
            return True
        m5p = _val_at(ma5, prev_dt, ec)
        return bool(m5p is not None and cp <= m5p)

    cash = 1.0
    shares: dict[str, float] = {}
    tgt: dict[str, float] = {}
    intended_cash_w = 0.0
    slices: list[dict[str, Any]] = []
    days_rebal = 5
    s2_counter = 0
    navs = [1.0]

    defer_count = 0
    reentry_count = 0
    trim_count = 0
    order_count = 0
    turnover_oneway = 0.0

    for i in range(1, len(eval_dates)):
        prev_dt, dt = eval_dates[i - 1], eval_dates[i]
        eq_o = cash + sum(sh * _px_open(dt, c) for c, sh in shares.items() if sh > 1e-12)
        cur_w = {c: (sh * _px_open(dt, c)) / eq_o for c, sh in shares.items() if eq_o > 1e-9 and sh > 1e-12}

        reentry_fired = False
        trim_fired = False
        need_eval = False
        refresh_idxs: list[int] = []

        if n_tranches == 1:
            days_rebal += 1
            if days_rebal >= 5 or not slices:
                raw_now = _pick_ar48_def(prev_dt)
                slices = [_build_slice(prev_dt, raw_now, cur_w)]
                days_rebal = 0
                need_eval = True
        else:
            if len(slices) != 2:
                raw_now = _pick_ar48_def(prev_dt)
                slices = [_build_slice(prev_dt, raw_now, cur_w), _build_slice(prev_dt, raw_now, cur_w)]
                s2_counter = 0
                need_eval = True
                refresh_idxs = [0, 1]
            else:
                s2_counter += 1
                cyc = s2_counter % 5
                if cyc == 0:
                    refresh_idxs.append(0)
                if cyc == stagger_offset:
                    refresh_idxs.append(1)
                if refresh_idxs:
                    raw_now = _pick_ar48_def(prev_dt)
                    for idx in refresh_idxs:
                        slices[idx] = _build_slice(prev_dt, raw_now, cur_w)
                    need_eval = True

        for sl_idx, sl in enumerate(slices):
            if need_eval and (n_tranches == 1 or sl_idx in refresh_idxs):
                continue
            changed = False
            if sl["pending"]:
                hits = [ec for ec in list(sl["pending"].keys()) if _pullback_hit(prev_dt, ec)]
                for ec in hits:
                    sl["pending"].pop(ec, None)
                    reentry_count += 1
                    reentry_fired = True
                    changed = True
            if trim_z > 0.0:
                for ec, ew in list(sl["eff"].items()):
                    if ew > 0.05 and ec not in bond_codes and ec not in sl["trimmed"]:
                        bz = _val_at(bias_z, prev_dt, ec)
                        if bz is not None and bz > trim_z:
                            sl["trimmed"][ec] = ew * 0.50
                            trim_count += 1
                            trim_fired = True
                            changed = True
            if changed:
                _recalc_slice(sl)

        if len(slices) == 1:
            tgt = dict(slices[0]["eff"])
            intended_cash_w = float(slices[0]["cash_w"])
        elif len(slices) == 2:
            agg_w: dict[str, float] = {}
            agg_c = 0.0
            for sl in slices:
                for ec, wv in sl["eff"].items():
                    agg_w[ec] = agg_w.get(ec, 0.0) + wv * 0.5
                agg_c += float(sl["cash_w"]) * 0.5
            tgt = agg_w
            intended_cash_w = agg_c

        cur_cash_w = (cash / eq_o) if eq_o > 1e-9 else 0.0
        drift = sum(abs(cur_w.get(c, 0.0) - tgt.get(c, 0.0)) for c in set(cur_w) | set(tgt)) + (
            abs(cur_cash_w - intended_cash_w) if intended_cash_w > 0.0 else 0.0
        )
        unintended_cash = max(0.0, cash - eq_o * intended_cash_w)
        need_trade = need_eval or reentry_fired or trim_fired or (unintended_cash > eq_o * 0.03) or (drift >= min_drift)

        if need_trade and eq_o > 1e-6 and (tgt or intended_cash_w > 0.0):
            for c in list(shares.keys()):
                op = _px_open(dt, c)
                if op <= 0:
                    continue
                cur_v = shares[c] * op
                tgt_v = eq_o * tgt.get(c, 0.0)
                if reentry_fired and (not trim_fired) and tgt_v > 1e-6 and abs(cur_v - tgt_v) < 0.01 * eq_o:
                    continue
                if cur_v - tgt_v > 1e-6:
                    s_sh = min(shares[c], (cur_v - tgt_v) / op)
                    gross = s_sh * op
                    shares[c] -= s_sh
                    cash += gross * (1.0 - cost)
                    turnover_oneway += gross
                    order_count += 1
                    if shares[c] <= 1e-12:
                        del shares[c]

            buy_needs: dict[str, float] = {}
            tot_n = 0.0
            for c, w in tgt.items():
                op = _px_open(dt, c)
                if op <= 0 or w <= 0:
                    continue
                cur_v = shares.get(c, 0.0) * op
                tgt_v = eq_o * w
                if reentry_fired and (not trim_fired) and abs(tgt_v - cur_v) < 0.01 * eq_o:
                    continue
                gap = tgt_v - cur_v
                if gap > 1e-6:
                    buy_needs[c] = gap
                    tot_n += gap

            avail_buy = max(0.0, cash - eq_o * intended_cash_w)
            if tot_n > 1e-6 and avail_buy > 1e-6:
                sc_f = min(1.0, avail_buy / tot_n)
                for c, bn in buy_needs.items():
                    op = _px_open(dt, c)
                    sp = min(avail_buy, bn * sc_f)
                    if sp > 1e-9 and op > 0:
                        shares[c] = shares.get(c, 0.0) + (sp * (1.0 - cost)) / op
                        cash -= sp
                        avail_buy = max(0.0, avail_buy - sp)
                        turnover_oneway += sp
                        order_count += 1

        eq_c = cash + sum(sh * _px_close(dt, c) for c, sh in shares.items() if sh > 1e-12)
        navs.append(eq_c)

    nav_s = pd.Series(navs, index=eval_dates, dtype=np.float64)
    daily_rets = nav_s.pct_change().fillna(0.0)

    # 严格从 launch_date 起算纯前瞻纸面累计收益
    launch_ret_pct: float | None = None
    launch_dates = [d for d in eval_dates if d >= launch_date]
    if launch_dates and float(nav_s.loc[launch_dates[0]]) > 0:
        launch_ret_pct = round((float(nav_s.iloc[-1]) / float(nav_s.loc[launch_dates[0]]) - 1.0) * 100.0, 2)

    cur_holdings = [
        {"code": c.split(".")[0], "ts_code": c, "name": nm_map.get(c, c), "weight_pct": round(w * 100.0, 1)}
        for c, w in sorted(tgt.items(), key=lambda x: x[1], reverse=True)
        if w > 0.005
    ]

    last_dt = eval_dates[-1]
    sl_weight = 1.0 / max(1, len(slices))
    pending_agg: dict[str, float] = {}
    for sl in slices:
        for ec, dw in sl.get("pending", {}).items():
            pending_agg[ec] = pending_agg.get(ec, 0.0) + float(dw) * sl_weight
    pending_deferred = [
        {
            "code": ec.split(".")[0],
            "ts_code": ec,
            "name": nm_map.get(ec, ec),
            "deferred_weight_pct": round(dw * 100.0, 1),
            "latest_bias_z": round(_safe_float(_val_at(bias_z, last_dt, ec)), 2),
            "latest_close": round(_safe_float(_val_at(piv_c, last_dt, ec)), 3),
            "ma5": round(_safe_float(_val_at(ma5, last_dt, ec)), 3),
            "ma20": round(_safe_float(_val_at(ma20, last_dt, ec)), 3),
        }
        for ec, dw in sorted(pending_agg.items(), key=lambda x: x[1], reverse=True)
        if dw > 0.005
    ]

    return {
        "nav": nav_s,
        "daily_rets": daily_rets,
        "current_holdings": cur_holdings,
        "pending_deferred": pending_deferred,
        "cash_park_pct": round(intended_cash_w * 100.0, 1),
        "stats": {
            "defer_count": int(defer_count),
            "reentry_count": int(reentry_count),
            "trim_count": int(trim_count),
            "order_count": int(order_count),
            "turnover_oneway": round(turnover_oneway, 2),
            "since_launch_ret_pct": launch_ret_pct,
        },
    }


def build_defense_etf_timing_shadow_section(
    etf_raw: pd.DataFrame,
    eval_dates: list[str],
    *,
    sb20_map: dict[str, float] | None = None,
    launch_date: str = DEFENSE_ETF_TIMING_SHADOW_LAUNCH_DATE,
) -> dict[str, Any]:
    """构建 AR4.8 防守 ETF 买入时机 4 路影子赛马数据包（供 /g3/strategy-health 展示）。"""
    sim_by_id: dict[str, dict[str, Any]] = {}
    for sp in DEFENSE_ETF_TIMING_SHADOW_SPECS:
        sim_by_id[sp["id"]] = simulate_ar48_defense_timing_shadow(
            etf_raw, eval_dates, spec=sp, sb20_map=sb20_map, launch_date=launch_date
        )

    b0_nav = sim_by_id["ar48_etf_b0"]["nav"]
    b0_r60 = _nav_period_ret(b0_nav, 60) or 0.0

    rows: list[dict[str, Any]] = []
    for sp in DEFENSE_ETF_TIMING_SHADOW_SPECS:
        res = sim_by_id[sp["id"]]
        s_nav: pd.Series = res["nav"]
        r5 = _nav_period_ret(s_nav, 5)
        r20 = _nav_period_ret(s_nav, 20)
        r60 = _nav_period_ret(s_nav, 60)
        r120 = _nav_period_ret(s_nav, 120)
        r_1y = round((float(s_nav.iloc[-1] / s_nav.iloc[0]) - 1.0) * 100.0, 2) if len(s_nav) >= 2 and float(s_nav.iloc[0]) > 0 else 0.0
        dd_1y = _nav_max_dd(s_nav)
        calmar_1y = round(r_1y / max(0.5, dd_1y), 2) if dd_1y > 0 else (round(r_1y, 2) if r_1y > 0 else 0.0)
        exc_60 = round(float(r60 - b0_r60), 2) if r60 is not None else None
        st = res["stats"]
        rows.append({
            "id": sp["id"],
            "curve_key": sp["curve_key"],
            "name": sp["name"],
            "role": sp["role"],
            "color": sp["color"],
            "exec_model": sp["exec_model"],
            "desc": sp["desc"],
            "ret_5d_pct": r5,
            "ret_20d_pct": r20,
            "ret_60d_pct": r60,
            "ret_120d_pct": r120,
            "ret_1y_pct": r_1y,
            "max_dd_1y_pct": dd_1y,
            "calmar_1y": calmar_1y,
            "excess_vs_ar48_b0_60d_pct": exc_60,
            "since_launch_ret_pct": st["since_launch_ret_pct"],
            "cash_park_pct": res["cash_park_pct"],
            "current_holdings": res["current_holdings"],
            "pending_deferred": res["pending_deferred"],
            "defer_count": st["defer_count"],
            "reentry_count": st["reentry_count"],
            "trim_count": st["trim_count"],
            "order_count": st["order_count"],
            "turnover_oneway": st["turnover_oneway"],
        })

    tail_dts = eval_dates[-120:] if len(eval_dates) > 120 else eval_dates
    curve_120d: list[dict[str, Any]] = []
    if tail_dts:
        base_vals = {
            sp["curve_key"]: max(1e-6, float(sim_by_id[sp["id"]]["nav"].loc[tail_dts[0]]))
            for sp in DEFENSE_ETF_TIMING_SHADOW_SPECS
        }
        for d in tail_dts:
            pt: dict[str, Any] = {"date": d}
            for sp in DEFENSE_ETF_TIMING_SHADOW_SPECS:
                ck = sp["curve_key"]
                pt[ck] = round(float(sim_by_id[sp["id"]]["nav"].loc[d]) / base_vals[ck], 4)
            curve_120d.append(pt)

    return {
        "launch_date": launch_date,
        "note": (
            f"纯前瞻纸面影子观察（起点 {launch_date} · 零实盘干扰）：13年跨牛熊暂未通过普适门槛，"
            "现役 AR4.8 严格冻结不动，仅观察 I1_z50 / C_z50_trimz75 / C_z50_s2 在未来真行情中的实时防追高效果。"
        ),
        "rows": rows,
        "curve_120d": curve_120d,
    }


def compute_rolling_pf_stats(trades: list[dict[str, Any]], window: int = 15) -> dict[str, Any]:
    """计算近 N 笔闭环交易的滚动获利因子 PF、胜率、单笔期望及逐笔 CUSUM 累积超额曲线。"""
    closed = [t for t in trades if str(t.get("status") or "closed") != "holding"]
    stock_closed = [t for t in closed if str(t.get("leg") or "") in ("offensive_stock", "panic_30m_stock")]
    stock_closed.sort(key=lambda x: (str(x.get("exit_date") or ""), str(x.get("entry_date") or "")))

    if not stock_closed:
        return {
            "sample_count": 0,
            "window": window,
            "latest_pf": None,
            "latest_win_rate_pct": None,
            "latest_avg_ret_pct": None,
            "panic_recent_count": 0,
            "panic_recent_win_rate_pct": None,
            "panic_recent_avg_ret_pct": None,
            "light": "unknown",
            "series": [],
        }

    recent = stock_closed[-window:]
    rets_r = [_safe_float(t.get("ret_pct")) for t in recent]
    g_sum = sum(r for r in rets_r if r > 0)
    l_sum = abs(sum(r for r in rets_r if r < 0))
    pf = round(g_sum / l_sum, 2) if l_sum > 1e-6 else (9.99 if g_sum > 0 else 0.0)
    win_rate = round(sum(1 for r in rets_r if r > 0) / len(rets_r) * 100.0, 1)
    avg_ret = round(float(np.mean(rets_r)), 2)

    panic_closed = [t for t in stock_closed if str(t.get("leg") or "") == "panic_30m_stock"][-12:]
    p_rets = [_safe_float(t.get("ret_pct")) for t in panic_closed]

    # 逐笔滚动 PF & CUSUM（最近 40 笔展示）
    series: list[dict[str, Any]] = []
    cusum = 0.0
    all_rets = [_safe_float(t.get("ret_pct")) for t in stock_closed]
    start_idx = max(0, len(stock_closed) - 45)
    for idx in range(start_idx, len(stock_closed)):
        t = stock_closed[idx]
        r = all_rets[idx]
        cusum += r
        w_slice = all_rets[max(0, idx - window + 1): idx + 1]
        wg = sum(x for x in w_slice if x > 0)
        wl = abs(sum(x for x in w_slice if x < 0))
        w_pf = round(min(6.0, wg / wl), 2) if wl > 1e-6 else (6.0 if wg > 0 else 0.0)
        series.append({
            "idx": idx + 1,
            "exit_date": str(t.get("exit_date") or ""),
            "code": str(t.get("code") or ""),
            "name": str(t.get("name") or ""),
            "leg": str(t.get("leg") or ""),
            "ret_pct": round(r, 2),
            "rolling_pf": w_pf,
            "cusum_ret_pct": round(cusum, 2),
        })

    if len(rets_r) < 5:
        light = "unknown"
    elif pf >= 1.30:
        light = "green"
    elif pf >= 1.00:
        light = "yellow"
    else:
        light = "red"

    return {
        "sample_count": len(rets_r),
        "total_stock_trades": len(stock_closed),
        "window": window,
        "latest_pf": pf,
        "latest_win_rate_pct": win_rate,
        "latest_avg_ret_pct": avg_ret,
        "panic_recent_count": len(p_rets),
        "panic_recent_win_rate_pct": round(sum(1 for r in p_rets if r > 0) / len(p_rets) * 100.0, 1) if p_rets else None,
        "panic_recent_avg_ret_pct": round(float(np.mean(p_rets)), 2) if p_rets else None,
        "light": light,
        "series": series,
    }


def evaluate_overall_health_verdict(
    *,
    ic_light: str,
    excess_light: str,
    pf_light: str,
    slip_light: str,
) -> dict[str, Any]:
    """按严格多维红黄绿灯规则输出综合策略生命体征裁决（绝不主观拍脑袋）。"""
    lights = [ic_light, excess_light, pf_light, slip_light]
    red_cnt = sum(1 for x in lights if x == "red")
    yellow_cnt = sum(1 for x in lights if x == "yellow")

    if red_cnt >= 2 or (ic_light == "red" and excess_light == "red"):
        return {
            "status": "FUSE_TO_B0",
            "tone": "red",
            "label": "红灯 · 策略衰减熔断（建议切回 B0 防守逃生舱）",
            "action": "多项核心生命体征亮红灯（选股预测力消失且持续跑输 B0 防守底座），建议暂停 AR4.8 个股新开仓，将仓位切换至 13 年零衰变的 B0 跨资产低波防御池保本生息，并观察替补席实盘表现。",
            "red_count": red_cnt,
            "yellow_count": yellow_cnt,
        }
    if red_cnt == 1 or yellow_cnt >= 2:
        return {
            "status": "CAUTION",
            "tone": "yellow",
            "label": "黄灯 · 策略边际衰减预警（建议个股预算降半仓）",
            "action": "检测到策略预测力或相对 B0 超额进入警戒区间，建议将个股进攻上限主动降档（如 50%→25%），剩余资金保留在跨资产低波防御池，严盯未来 20 个交易日滚动 RankIC 修复情况。",
            "red_count": red_cnt,
            "yellow_count": yellow_cnt,
        }
    return {
        "status": "HEALTHY",
        "tone": "green",
        "label": "绿灯 · AR4.8 生命体征健康（严守纪律正常执行）",
        "action": "选股因子预测力、相对 B0 防守底座超额及近期闭环获利因子均处健康区间，当前策略仍与市场赚钱方式兼容，严守 AR4.8 纪律执行、切忌因短期震荡随意换招。",
        "red_count": red_cnt,
        "yellow_count": yellow_cnt,
    }


def select_shadow_candidates_with_count(strategy_id: str, pool: pd.DataFrame) -> tuple[list[str], int]:
    """按战法规则对当日可交易截面排序，返回 (候选股票 code 列表, 当日全市场命中总家数)。"""
    if pool.empty:
        return [], 0

    def _top_codes(sub: pd.DataFrame, score: pd.Series, limit: int = 30) -> tuple[list[str], int]:
        total_cnt = len(sub)
        if total_cnt == 0:
            return [], 0
        sc = pd.to_numeric(score, errors="coerce").fillna(-1e9)
        top_idx = sc.nlargest(min(limit, total_cnt)).index
        return sub.loc[top_idx, "code"].astype(str).tolist(), int(total_cnt)

    liq = pool[pool["amt_20d"] >= 30_000_000.0] if strategy_id != "bench_micro_cap" else pool[pool["amt_20d"] >= 20_000_000.0]
    if liq.empty:
        return [], 0

    if strategy_id == "bench_core_lowvol":
        roe_rk = liq["roe_pct"].rank(pct=True)
        sub = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (roe_rk >= 0.65)
            & (liq["ret_20d"].between(-0.08, 0.18))
            & (liq["adj_c"] > liq["ma60"])
        ]
        sc = (
            0.45 * (-sub["vol_20d"]).rank(pct=True)
            + 0.35 * sub["roe_pct"].rank(pct=True)
            + 0.20 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_garp_growth":
        sub = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["net_profit_yoy_pct"].fillna(-999) >= 25.0)
            & (liq["revenue_yoy_pct"].fillna(-999) >= 15.0)
            & (liq["adj_c"] > liq["ma20"])
            & (liq["ma20"] > liq["ma60"])
        ]
        sc = (
            0.40 * sub["net_profit_yoy_pct"].rank(pct=True)
            + 0.30 * sub["roe_pct"].rank(pct=True).fillna(0.5)
            + 0.30 * sub["ret_20d"].rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_value_turnaround":
        pe_ok = liq["pe_proxy"].notna() & (liq["pe_proxy"] > 0) & (liq["pe_proxy"] <= 80.0)
        if pe_ok.sum() < 30:
            return [], 0
        pe_cut = liq.loc[pe_ok, "pe_proxy"].quantile(0.35)
        sub = liq[
            pe_ok
            & (liq["net_profit"].fillna(0) > 0)
            & (liq["pe_proxy"] <= pe_cut)
            & (liq["net_profit_qoq_pct"].fillna(-999) > 0.0)
            & (liq["ret_60d"].fillna(999) <= 0.10)
            & (liq["ret_5d"].fillna(-999) >= -0.06)
        ]
        sc = (
            0.40 * (-sub["pe_proxy"]).rank(pct=True)
            + 0.35 * sub["net_profit_qoq_pct"].rank(pct=True)
            + 0.25 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_pead_gap":
        sub = liq[
            (liq["days_since_notice"].fillna(999).between(0, 5))
            & ((liq["net_profit_yoy_pct"].fillna(-999) >= 25.0) | (liq["net_profit_qoq_pct"].fillna(-999) >= 25.0))
            & (liq["ov_1d"].fillna(-999) >= 0.01)
            & (liq["close"] >= liq["open"] * 0.985)
            & (liq["vol_ratio_5_20"].fillna(0) >= 1.1)
        ]
        sc = (
            0.45 * sub["ov_1d"].rank(pct=True)
            + 0.35 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
            + 0.20 * sub["vol_ratio_5_20"].rank(pct=True)
        )
        return _top_codes(sub, sc, 18)

    if strategy_id == "bench_inst_trend":
        mv_med = liq["circ_mv"].median()
        turn_cut = liq["turn_std_20d"].quantile(0.70)
        sub = liq[
            (liq["circ_mv"].fillna(0) >= mv_med)
            & (liq["net_profit"].fillna(0) > 0)
            & (liq["adj_c"] > liq["ma20"])
            & (liq["ma20"] > liq["ma60"])
            & (liq["ret_20d"].between(0.02, 0.25))
            & (liq["turn_std_20d"].fillna(999) <= turn_cut)
        ]
        sc = (
            0.40 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
            + 0.35 * sub["ret_20d"].rank(pct=True)
            + 0.25 * sub["roe_pct"].rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_high_breakout":
        sub = liq[
            (liq["high_60d"].notna())
            & (liq["adj_c"] >= liq["high_60d"] * 0.985)
            & (liq["vol_ratio_5_20"].fillna(0) >= 1.2)
            & (liq["ret_5d"].fillna(999) <= 0.20)
            & (liq["is_one_word_up"] == 0)
        ]
        sc = (
            0.45 * sub["vol_ratio_5_20"].rank(pct=True)
            + 0.35 * sub["ret_20d"].rank(pct=True).fillna(0.5)
            + 0.20 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_sector_leader":
        sub_ind = liq[
            (liq["ind_rank_20d"].fillna(999) <= 5)
            & (liq["adj_c"] > liq["ma20"])
            & (liq["ret_5d"].fillna(999) <= 0.20)
        ].copy()
        if sub_ind.empty:
            return [], 0
        ind_amt_med = sub_ind.groupby("industry")["amt_20d"].transform("median")
        sub = sub_ind[sub_ind["amt_20d"] >= ind_amt_med]
        sc = (
            0.45 * sub["ret_20d"].rank(pct=True).fillna(0.5)
            + 0.35 * sub["amt_20d"].rank(pct=True)
            + 0.20 * (-sub["ind_rank_20d"]).rank(pct=True)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_rev_smart":
        turn_cut = liq["turn_std_20d"].quantile(0.65)
        sub = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["turn_std_20d"].fillna(999) <= turn_cut)
            & (liq["ret_20d"].between(-0.18, 0.10))
        ]
        sc = (
            0.40 * (sub["ov_20d"].fillna(0) - sub["id_20d"].fillna(0)).rank(pct=True)
            + 0.35 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
            + 0.25 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_micro_cap":
        mv_s = liq["circ_mv"].dropna()
        if len(mv_s) < 50:
            return [], 0
        mv_cut = mv_s.quantile(0.20)
        sub = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["circ_mv"].fillna(1e18) <= mv_cut)
            & (liq["close"] <= 30.0)
            & (liq["ret_20d"].fillna(999) <= 0.25)
        ]
        sc = (
            0.60 * (-sub["circ_mv"]).rank(pct=True)
            + 0.40 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 36)

    if strategy_id == "bench_oversold_bounce":
        sub = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["ma20_bias"].fillna(999) <= -0.10)
            & (liq["ret_5d"].fillna(999) <= -0.07)
            & (liq["vol_ratio_5_20"].fillna(999) <= 1.05)
            & (liq["r1"] >= -0.05)
        ]
        sc = (
            0.50 * (-sub["ma20_bias"]).rank(pct=True)
            + 0.30 * (-sub["vol_ratio_5_20"]).rank(pct=True)
            + 0.20 * sub["roe_pct"].rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 24)

    if strategy_id == "bench_first_board_relay":
        tr_col = "eff_turnover_rate" if "eff_turnover_rate" in liq.columns else "turnover_rate"
        sub = liq[
            (liq["is_board_limit_up"] == 1)
            & (liq["prev_limit_up"] == 0)
            & (liq["is_one_word_up"] == 0)
            & (liq[tr_col].between(4.0, 28.0))
            & (liq["amount"] >= 80_000_000.0)
        ]
        sc = (
            0.50 * sub["amount"].rank(pct=True)
            + 0.30 * sub["ov_1d"].rank(pct=True).fillna(0.5)
            + 0.20 * (-sub["circ_mv"]).rank(pct=True).fillna(0.5)
        )
        return _top_codes(sub, sc, 18)

    if strategy_id == "bench_leader_pullback":
        sub = liq[
            (liq["lu_cnt_10d"].fillna(0) >= 2)
            & (liq["is_board_limit_up"] == 0)
            & (liq["r1"].between(-0.08, 0.015))
            & (liq["adj_c"] >= liq["ma20"])
            & (liq["volume"] < liq["prev_vol"].fillna(1e18) * 0.95)
        ]
        sc = (
            0.45 * sub["lu_cnt_10d"].rank(pct=True)
            + 0.35 * sub["amount"].rank(pct=True)
            + 0.20 * (-sub["r1"]).rank(pct=True)
        )
        return _top_codes(sub, sc, 18)

    return [], 0


def select_shadow_candidates(strategy_id: str, pool: pd.DataFrame) -> list[str]:
    """兼容旧调用签名：仅返回排序后的候选股票 code 列表。"""
    codes, _ = select_shadow_candidates_with_count(strategy_id, pool)
    return codes


def simulate_shadow_strategy_series(
    by_dt: dict[str, pd.DataFrame],
    eval_dates: list[str],
    spec: dict[str, Any],
    *,
    nm_map: dict[str, str] | None = None,
    stop_loss_pct: float | None = None,
    idle_daily_rets: dict[str, float] | None = None,
    row_map_cache: dict[str, dict[str, tuple[float, float, bool, bool]]] | None = None,
    cands_cache: dict[str, tuple[list[str], int]] | None = None,
) -> dict[str, Any]:
    """按统一公平物理尺子模拟单条替补战法的净值、换手、信号拥挤度与在仓天数。

    规则：
    - prev_dt 收盘选股，dt 日开盘按 T+1 可成交性撮合（跳过次日一字涨停/开盘封板，跌停卖不出顺延）；
    - 老仓继续持有吃 Close-to-Close (`fwd_1d`)，新买入部分吃 Open-to-Close (`fwd_o2c_1d`)；
    - 可选风控外壳：当开启 `stop_loss_pct`（如 -0.08）时逐票触发开盘硬止损；当开启 `idle_daily_rets` 时闲置资金泊入 B0。
    """
    n = len(eval_dates)
    if n < 2:
        s_one = pd.Series(1.0, index=eval_dates, dtype=np.float64)
        s_zero = pd.Series(0.0, index=eval_dates, dtype=np.float64)
        return {
            "nav": s_one,
            "daily_rets": s_zero,
            "avg_turnover_daily_pct": 0.0,
            "active_days_pct": 0.0,
            "latest_holdings": [],
            "latest_codes": [],
            "signal_counts": [],
        }

    top_k = max(1, int(spec["top_k"]))
    rebal_every = max(1, int(spec["rebal_every"]))
    buy_cost = float(spec["buy_cost"])
    sell_cost = float(spec["sell_cost"])
    fill_cash = bool(spec.get("fill_cash_on_shortage", False))

    held_w: dict[str, float] = {}
    pos_cum_factor: dict[str, float] = {}
    days_since_rebal = rebal_every
    daily_rets = [0.0]
    turnovers: list[float] = []
    signal_counts: list[dict[str, Any]] = []
    active_days = 0
    latest_picks_codes: list[str] = []
    latest_names: dict[str, str] = dict(nm_map or {})

    for i in range(1, n):
        prev_dt = eval_dates[i - 1]
        dt = eval_dates[i]
        row_map = row_map_cache.get(prev_dt) if row_map_cache is not None else None
        g_prev = by_dt.get(prev_dt)
        if row_map is None:
            if g_prev is None or g_prev.empty:
                idle_r = float(idle_daily_rets.get(dt, 0.0)) if idle_daily_rets else 0.0
                idle_w = max(0.0, 1.0 - sum(held_w.values()))
                daily_rets.append(idle_w * idle_r)
                turnovers.append(0.0)
                signal_counts.append({"date": prev_dt, "count": 0})
                days_since_rebal += 1
                if sum(held_w.values()) > 1e-6:
                    active_days += 1
                continue

            codes_arr = g_prev["code"].astype(str).tolist()
            fwd1_arr = g_prev["fwd_1d"].fillna(0.0).tolist()
            o2c_arr = g_prev["fwd_o2c_1d"].fillna(0.0).tolist()
            cnb_arr = g_prev["cannot_buy_next"].fillna(0).tolist()
            cns_arr = g_prev["cannot_sell_next"].fillna(0).tolist()
            if "name" in g_prev.columns:
                for c_s, nm_s in zip(codes_arr, g_prev["name"].astype(str).tolist()):
                    latest_names.setdefault(c_s, nm_s)
            row_map = {
                c_s: (float(f1), float(o2c), int(nb) == 1, int(ns) == 1)
                for c_s, f1, o2c, nb, ns in zip(codes_arr, fwd1_arr, o2c_arr, cnb_arr, cns_arr)
            }

        if cands_cache is not None and prev_dt in cands_cache:
            cands_prev, total_sig_cnt = cands_cache[prev_dt]
        elif g_prev is not None and not g_prev.empty:
            cands_prev, total_sig_cnt = select_shadow_candidates_with_count(str(spec["id"]), g_prev)
        else:
            cands_prev, total_sig_cnt = [], 0
        signal_counts.append({"date": prev_dt, "count": int(total_sig_cnt)})

        if days_since_rebal >= rebal_every:
            locked_w: dict[str, float] = {}
            for hc, hw in held_w.items():
                info = row_map.get(hc)
                if info is not None and info[3] and hw > 1e-9:
                    locked_w[hc] = hw

            cand_set = set(cands_prev[:top_k])
            picked_new: list[str] = []
            for hc in held_w:
                if hc in cand_set and hc not in locked_w and len(locked_w) + len(picked_new) < top_k:
                    picked_new.append(hc)
            for cc in cands_prev:
                if len(locked_w) + len(picked_new) >= top_k:
                    break
                if cc in locked_w or cc in picked_new:
                    continue
                info = row_map.get(cc)
                if info is None or info[2]:
                    continue
                picked_new.append(cc)

            target_w: dict[str, float] = dict(locked_w)
            rem_cap = max(0.0, 1.0 - sum(locked_w.values()))
            if picked_new and rem_cap > 1e-6:
                total_cnt = len(locked_w) + len(picked_new)
                if fill_cash or total_cnt < min(3, top_k):
                    each_w = min(1.0 / top_k, rem_cap / len(picked_new))
                else:
                    each_w = rem_cap / len(picked_new)
                for pc in picked_new:
                    target_w[pc] = each_w

            gross_ret = 0.0
            buy_to = 0.0
            sell_to = 0.0
            new_factors: dict[str, float] = {}
            for c_all in set(held_w) | set(target_w):
                old_w = held_w.get(c_all, 0.0)
                new_w = target_w.get(c_all, 0.0)
                f1, o2c, _, _ = row_map.get(c_all, (0.0, 0.0, False, False))
                if new_w > old_w:
                    gross_ret += old_w * f1 + (new_w - old_w) * o2c
                    buy_to += new_w - old_w
                    old_f = pos_cum_factor.get(c_all, 1.0) * (1.0 + f1)
                    new_f = 1.0 + o2c
                    new_factors[c_all] = (old_w * old_f + (new_w - old_w) * new_f) / max(1e-9, new_w)
                else:
                    gross_ret += new_w * f1
                    sell_to += old_w - new_w
                    if new_w > 1e-9:
                        new_factors[c_all] = pos_cum_factor.get(c_all, 1.0) * (1.0 + f1)

            idle_w = max(0.0, 1.0 - sum(target_w.values()))
            idle_ret = idle_w * float(idle_daily_rets.get(dt, 0.0)) if idle_daily_rets else 0.0
            net_ret = gross_ret + idle_ret - (buy_to * buy_cost + sell_to * sell_cost)
            held_w = target_w
            pos_cum_factor = new_factors
            days_since_rebal = 1
            turnovers.append(0.5 * (buy_to + sell_to))
            if target_w:
                latest_picks_codes = list(target_w.keys())
        else:
            gross_ret = 0.0
            sell_to = 0.0
            kept_w: dict[str, float] = {}
            kept_factors: dict[str, float] = {}
            for hc, hw in held_w.items():
                f1, _, _, cannot_sell = row_map.get(hc, (0.0, 0.0, False, False))
                cur_pnl = pos_cum_factor.get(hc, 1.0) - 1.0
                if stop_loss_pct is not None and cur_pnl <= stop_loss_pct and not cannot_sell:
                    sell_to += hw
                else:
                    gross_ret += hw * f1
                    kept_w[hc] = hw
                    kept_factors[hc] = pos_cum_factor.get(hc, 1.0) * (1.0 + f1)

            idle_w = max(0.0, 1.0 - sum(kept_w.values()))
            idle_ret = idle_w * float(idle_daily_rets.get(dt, 0.0)) if idle_daily_rets else 0.0
            net_ret = gross_ret + idle_ret - (sell_to * sell_cost)
            held_w = kept_w
            pos_cum_factor = kept_factors
            days_since_rebal += 1
            turnovers.append(0.5 * sell_to)

        if sum(held_w.values()) > 1e-6:
            active_days += 1
        daily_rets.append(float(max(-0.50, min(0.50, net_ret))))

    last_dt = eval_dates[-1]
    if cands_cache is not None and last_dt in cands_cache:
        cands_last, last_sig_cnt = cands_cache[last_dt]
    else:
        g_last = by_dt.get(last_dt)
        if g_last is not None and not g_last.empty:
            if "name" in g_last.columns:
                for c_s, nm_s in zip(g_last["code"].astype(str).tolist(), g_last["name"].astype(str).tolist()):
                    latest_names.setdefault(c_s, nm_s)
            cands_last, last_sig_cnt = select_shadow_candidates_with_count(str(spec["id"]), g_last)
        else:
            cands_last, last_sig_cnt = [], 0
    signal_counts.append({"date": last_dt, "count": int(last_sig_cnt)})

    latest_codes = cands_last[: max(8, top_k)]
    display_codes = cands_last[: min(5, top_k)] if cands_last else (list(held_w.keys())[:5] or latest_picks_codes[:5])
    latest_holdings = [
        {
            "code": c.split(".")[0],
            "ts_code": c,
            "name": latest_names.get(c, c),
            "weight_pct": round((1.0 / max(1, top_k)) * 100.0 if fill_cash else (100.0 / max(1, min(top_k, len(display_codes)))), 1),
        }
        for c in display_codes
    ]

    r_ser = pd.Series(daily_rets, index=eval_dates, dtype=np.float64)
    nav_ser = (1.0 + r_ser).cumprod()
    return {
        "nav": nav_ser,
        "daily_rets": r_ser,
        "avg_turnover_daily_pct": round(float(np.mean(turnovers) * 100.0), 2) if turnovers else 0.0,
        "active_days_pct": round(active_days / max(1, n - 1) * 100.0, 1),
        "latest_holdings": latest_holdings,
        "latest_codes": latest_codes,
        "signal_counts": signal_counts,
    }


def _compute_regime_matrix(
    eval_dates: list[str],
    regime_seq: list[str],
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """统计各策略在 4 大市场体制（进攻/平衡/防守/极端冰点）下的累计收益、胜率与回撤。"""
    regime_days = {r: int(sum(1 for x in regime_seq if x == r)) for r in REGIME_ORDER}
    idx_by_reg = {r: [idx for idx, x in enumerate(regime_seq) if x == r] for r in REGIME_ORDER}

    def _slice_metrics(r_ser: pd.Series | None, idxs: list[int]) -> tuple[float | None, float | None, float | None]:
        if r_ser is None or not idxs:
            return None, None, None
        vals = r_ser.iloc[idxs].to_numpy(dtype=np.float64)
        if len(vals) == 0:
            return None, None, None
        cum = round(float((np.prod(1.0 + vals) - 1.0) * 100.0), 2)
        win = round(float(np.mean(vals > 0.0) * 100.0), 1)
        dd = _nav_max_dd(pd.Series(np.cumprod(1.0 + vals)))
        return cum, win, dd

    rows: list[dict[str, Any]] = []
    for e in entries:
        r_raw: pd.Series = e["daily_rets"]
        r_sh: pd.Series | None = e.get("shielded_daily_rets")
        cells: dict[str, Any] = {}
        best_reg = "balanced"
        best_val = -1e9
        for reg in REGIME_ORDER:
            idxs = idx_by_reg[reg]
            c_raw, w_raw, dd_raw = _slice_metrics(r_raw, idxs)
            c_sh, w_sh, dd_sh = _slice_metrics(r_sh, idxs)
            cells[reg] = {
                "days": regime_days[reg],
                "cum_ret_pct": c_raw,
                "win_rate_pct": w_raw,
                "max_dd_pct": dd_raw,
                "shielded_cum_ret_pct": c_sh,
                "shielded_win_rate_pct": w_sh,
                "shielded_max_dd_pct": dd_sh,
            }
            if c_raw is not None and c_raw > best_val:
                best_val = c_raw
                best_reg = reg
        rows.append({
            "id": e["id"],
            "curve_key": e["curve_key"],
            "name": e["name"],
            "role": e["role"],
            "category": e["category"],
            "category_label": e["category_label"],
            "color": e["color"],
            "best_regime": best_reg,
            "best_regime_label": REGIME_LABELS.get(best_reg, best_reg),
            "cells": cells,
        })

    return {
        "regimes": [{"key": r, "label": REGIME_LABELS[r], "days": regime_days[r]} for r in REGIME_ORDER],
        "rows": rows,
        "window_days": len(eval_dates),
    }


def _compute_ar48_blend_stats(
    ar48_rets: pd.Series,
    cand_rets: pd.Series,
    *,
    weight: float = 0.20,
) -> dict[str, Any]:
    """计算 80% AR4.8 + 20% 候选战法混搭的 1 年收益、最大回撤与卡玛边际变化。"""
    aligned = pd.DataFrame({"a": ar48_rets, "c": cand_rets}).dropna()
    if len(aligned) < 20:
        return {}
    base_nav = (1.0 + aligned["a"]).cumprod()
    blend_r = (1.0 - weight) * aligned["a"] + weight * aligned["c"]
    blend_nav = (1.0 + blend_r).cumprod()

    b_ret = round((float(base_nav.iloc[-1] / base_nav.iloc[0]) - 1.0) * 100.0, 2)
    b_dd = _nav_max_dd(base_nav)
    b_cal = round(b_ret / max(0.5, b_dd), 2) if b_dd > 0 else round(b_ret, 2)

    m_ret = round((float(blend_nav.iloc[-1] / blend_nav.iloc[0]) - 1.0) * 100.0, 2)
    m_dd = _nav_max_dd(blend_nav)
    m_cal = round(m_ret / max(0.5, m_dd), 2) if m_dd > 0 else round(m_ret, 2)

    return {
        "weight_pct": int(round(weight * 100)),
        "base_ret_1y_pct": b_ret,
        "base_max_dd_1y_pct": b_dd,
        "base_calmar_1y": b_cal,
        "blend_ret_1y_pct": m_ret,
        "blend_max_dd_1y_pct": m_dd,
        "blend_calmar_1y": m_cal,
        "delta_ret_pct": round(m_ret - b_ret, 2),
        "delta_dd_pct": round(m_dd - b_dd, 2),
        "delta_calmar": round(m_cal - b_cal, 2),
    }


def build_strategy_health_report(*, force_refresh: bool = False) -> dict[str, Any]:
    """构建并返回 AiStock 市场风格显微镜 + AR4.7 策略生命体征心电图 + 模拟替补席完整报告。"""
    now = time.time()
    snap_p = _snapshot_path()
    if not force_refresh:
        with _CACHE_LOCK:
            if _MEM_CACHE["payload"] is not None and now < float(_MEM_CACHE["expires_at"]):
                return _MEM_CACHE["payload"]
        if snap_p.is_file():
            try:
                age = now - snap_p.stat().st_mtime
                if age < 3600.0 * 4:
                    cached = json.loads(snap_p.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and cached.get("schema") == "strategy_health_monitor/3":
                        with _CACHE_LOCK:
                            _MEM_CACHE["payload"] = cached
                            _MEM_CACHE["expires_at"] = now + CACHE_TTL_SEC
                        return cached
            except Exception:
                pass

    t0 = time.time()
    since_dt = (datetime.now(BJ_TZ) - timedelta(days=520)).strftime("%Y-%m-%d")
    fin_since = (datetime.now(BJ_TZ) - timedelta(days=820)).strftime("%Y-%m-%d")

    # 1. 拉取近 1.5 年全市场 A 股日线（严格过滤 A 股代码段）与跨资产 ETF 日线
    kd = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat32(open) AS open, toFloat32(high) AS high, toFloat32(low) AS low, toFloat32(close) AS close,
               toFloat32(change_pct) AS change_pct,
               toFloat32(turnover_rate) AS turnover_rate,
               toFloat32(amplitude) AS amplitude,
               toFloat64(volume) AS volume, toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '{since_dt}'
          AND close > 0 AND open > 0 AND volume > 0
          AND (
            (endsWith(code, '.SH') AND (startsWith(code, '60') OR startsWith(code, '68')))
            OR (endsWith(code, '.SZ') AND (startsWith(code, '00') OR startsWith(code, '30')))
          )
        ORDER BY code, trade_date
        """,
        timeout=60,
    )
    if kd.empty:
        raise RuntimeError("ClickHouse stock.kline_daily 无近期数据，无法生成策略体检报告")

    stk_names = _ch_query_df("SELECT code, any(name) AS name FROM stock.stocks GROUP BY code", timeout=20)
    nm_map = dict(zip(stk_names["code"].astype(str), stk_names["name"].astype(str)))

    try:
        ind_df = _ch_query_df(
            """
            SELECT ss.stock_code AS code, any(s.name) AS industry
            FROM stock.sector_stocks ss
            INNER JOIN stock.sectors s ON ss.sector_code = s.code
            WHERE s.type = 'industry' AND length(s.name) > 0
            GROUP BY ss.stock_code
            """,
            timeout=20,
        )
        ind_map = dict(zip(ind_df["code"].astype(str), ind_df["industry"].astype(str))) if not ind_df.empty else {}
    except Exception:
        ind_map = {}

    etf_raw = _ch_query_df(
        f"""
        SELECT code, name, asset_class, toString(trade_date) AS trade_date, open, close
        FROM stock.etf_kline_daily FINAL
        WHERE trade_date >= '{since_dt}'
          AND asset_class IN ('cn_broad','cn_dividend','gold','commodity','overseas','bond')
        ORDER BY code, trade_date
        """,
        timeout=30,
    )

    try:
        div_df = _ch_query_df(
            f"""
            SELECT code, toString(ex_dividend_date) AS ex_date,
                   sum(bonus_per_10) AS bonus_per_10, sum(cash_per_10) AS cash_per_10
            FROM stock.stock_dividend_events FINAL
            WHERE ex_dividend_date >= '{since_dt}'
            GROUP BY code, ex_date
            """,
            timeout=20,
        )
    except Exception:
        div_df = pd.DataFrame()

    fin_raw = _ch_query_df(
        f"""
        SELECT code, toString(notice_date) AS notice_date, toString(report_date) AS report_date,
               roe_pct, net_profit_yoy_pct, net_profit_qoq_pct, revenue_yoy_pct, gross_margin_pct, basic_eps, net_profit
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date >= '{fin_since}' AND notice_date > report_date
        ORDER BY code, notice_date, report_date
        """,
        timeout=30,
    )

    try:
        sb_raw = _ch_query_df(
            f"""
            SELECT toString(trade_date) AS trade_date, sb_net_20d_yi
            FROM stock.ar4_southbound_daily FINAL
            WHERE trade_date >= '{since_dt}'
            ORDER BY trade_date
            """,
            timeout=20,
        )
        sb20_map = dict(zip(sb_raw["trade_date"].astype(str), pd.to_numeric(sb_raw["sb_net_20d_yi"], errors="coerce").fillna(0.0))) if not sb_raw.empty else {}
    except Exception:
        sb20_map = {}

    # 2. 向量化计算全市场因果特征（利用 stock_dividend_events 因果除权，避免历史 change_pct 字段污染）
    kd["code"] = kd["code"].astype(str)
    kd["name"] = kd["code"].map(nm_map).fillna(kd["code"])
    kd["industry"] = kd["code"].map(ind_map).fillna("未分类")
    kd = kd[~kd["name"].str.contains("ST|退", case=False, regex=True)].copy()
    kd = kd.sort_values(["code", "trade_date"]).reset_index(drop=True)

    g_pre = kd.groupby("code", sort=False)
    kd["prev_c"] = g_pre["close"].shift(1)
    kd["listed_days"] = g_pre.cumcount() + 1

    if not div_df.empty:
        div_agg = div_df.groupby(["code", "ex_date"], as_index=False).agg(
            bonus_per_10=("bonus_per_10", "sum"),
            cash_per_10=("cash_per_10", "sum"),
        )
        tmp_div = kd[["code", "trade_date", "prev_c"]].merge(
            div_agg, left_on=["code", "trade_date"], right_on=["code", "ex_date"], how="left"
        )
        b10 = tmp_div["bonus_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
        c10 = tmp_div["cash_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
        pc_arr = tmp_div["prev_c"].fillna(0.0).to_numpy(dtype=np.float64)
        valid_div = ((b10 > 0.0) | (c10 > 0.0)) & (pc_arr > 0.0)
        d_mult = np.ones(len(kd), dtype=np.float64)
        p_ex = np.maximum((pc_arr[valid_div] - c10[valid_div] / 10.0) / (1.0 + b10[valid_div] / 10.0), pc_arr[valid_div] * 0.15)
        d_mult[valid_div] = np.clip(pc_arr[valid_div] / p_ex, 0.5, 5.0)
        kd["_dmult"] = d_mult
        kd["adj_factor"] = kd.groupby("code", sort=False)["_dmult"].cumprod()
        kd.drop(columns=["_dmult"], inplace=True)
    else:
        kd["adj_factor"] = 1.0

    kd["adj_c"] = kd["close"].astype(np.float64) * kd["adj_factor"]
    g_code = kd.groupby("code", sort=False)
    adj_prev_c = g_code["adj_c"].shift(1)
    raw_r1 = np.where(adj_prev_c > 0, kd["adj_c"] / adj_prev_c - 1.0, 0.0)
    kd["r1"] = pd.Series(raw_r1, index=kd.index).fillna(0.0).clip(-0.22, 0.22)
    kd["_cl"] = np.log1p(kd["r1"]).groupby(kd["code"], sort=False).cumsum()
    g_code = kd.groupby("code", sort=False)

    kd["ret_5d"] = np.expm1(kd["_cl"] - g_code["_cl"].shift(5))
    kd["ret_20d"] = np.expm1(kd["_cl"] - g_code["_cl"].shift(20))
    kd["ret_60d"] = np.expm1(kd["_cl"] - g_code["_cl"].shift(60))
    kd["fwd_5d"] = np.expm1(g_code["_cl"].shift(-5) - kd["_cl"]).clip(-0.45, 0.85)
    kd["fwd_1d"] = g_code["r1"].shift(-1)

    kd["ma20"] = g_code["adj_c"].rolling(20, min_periods=15).mean().reset_index(level=0, drop=True)
    kd["ma60"] = g_code["adj_c"].rolling(60, min_periods=40).mean().reset_index(level=0, drop=True)
    kd["high_60d"] = g_code["adj_c"].rolling(60, min_periods=30).max().reset_index(level=0, drop=True)
    kd["ma20_bias"] = np.where(kd["ma20"] > 0, kd["adj_c"] / kd["ma20"] - 1.0, np.nan)
    kd["vol_20d"] = g_code["r1"].rolling(20, min_periods=15).std().reset_index(level=0, drop=True)
    kd["amt_20d"] = g_code["amount"].rolling(20, min_periods=10).mean().reset_index(level=0, drop=True)
    kd["vol_ma5"] = g_code["volume"].rolling(5, min_periods=3).mean().reset_index(level=0, drop=True)
    kd["vol_ma20"] = g_code["volume"].rolling(20, min_periods=10).mean().reset_index(level=0, drop=True)
    kd["vol_ratio_5_20"] = kd["vol_ma5"] / kd["vol_ma20"].clip(lower=1.0)
    kd["prev_vol"] = g_code["volume"].shift(1)

    kd["ov_1d"] = (kd["open"] / kd["prev_c"] - 1.0).clip(-0.15, 0.15)
    kd["id_1d"] = (kd["close"] / kd["open"] - 1.0).clip(-0.15, 0.15)
    kd["ov_20d"] = g_code["ov_1d"].rolling(20, min_periods=12).sum().reset_index(level=0, drop=True)
    kd["id_20d"] = g_code["id_1d"].rolling(20, min_periods=12).sum().reset_index(level=0, drop=True)

    # 极速向量化 5 日量价相关性
    kd["_xy"] = kd["adj_c"] * kd["volume"].astype(np.float64)
    kd["_xx"] = kd["adj_c"] * kd["adj_c"]
    kd["_yy"] = kd["volume"].astype(np.float64) ** 2
    g_pv = kd.groupby("code", sort=False)
    mx = g_pv["adj_c"].rolling(5, min_periods=4).mean().reset_index(level=0, drop=True)
    my = g_pv["volume"].rolling(5, min_periods=4).mean().reset_index(level=0, drop=True)
    mxy = g_pv["_xy"].rolling(5, min_periods=4).mean().reset_index(level=0, drop=True)
    mxx = g_pv["_xx"].rolling(5, min_periods=4).mean().reset_index(level=0, drop=True)
    myy = g_pv["_yy"].rolling(5, min_periods=4).mean().reset_index(level=0, drop=True)
    cov_pv = mxy - mx * my
    den_pv = np.sqrt((mxx - mx * mx).clip(lower=0.0) * (myy - my * my).clip(lower=0.0))
    kd["corr_pv_5d"] = np.where(den_pv > 1e-12, (cov_pv / den_pv).clip(-1.0, 1.0), np.nan)
    kd.drop(columns=["_xy", "_xx", "_yy"], inplace=True)

    # 流通市值与有效换手率（当近期 turnover_rate 未同步为 0 时，利用因果复权股本 ffill 精确补齐）
    raw_circ_mv = np.where(kd["turnover_rate"] > 0.01, kd["amount"] / (kd["turnover_rate"] / 100.0), np.nan)
    kd["_adj_sh"] = np.where(kd["adj_c"] > 0, raw_circ_mv / kd["adj_c"], np.nan)
    adj_sh_ff = kd.groupby("code", sort=False)["_adj_sh"].ffill()
    kd["circ_mv"] = np.where(np.isfinite(raw_circ_mv), raw_circ_mv, adj_sh_ff * kd["adj_c"])
    kd.drop(columns=["_adj_sh"], inplace=True)
    kd["eff_turnover_rate"] = np.where(
        kd["turnover_rate"] > 0.01,
        kd["turnover_rate"].astype(np.float64),
        np.where(kd["circ_mv"] > 0, kd["amount"] / kd["circ_mv"] * 100.0, np.nan),
    )
    kd["turn_std_20d"] = kd.groupby("code", sort=False)["eff_turnover_rate"].rolling(20, min_periods=15).std().reset_index(level=0, drop=True)

    is_20pct = kd["code"].str.startswith("30") | kd["code"].str.startswith("68")
    kd["limit_pct"] = np.where(is_20pct, 0.195, 0.095)
    kd["is_limit_up"] = (kd["r1"] >= 0.095).astype(np.int8)
    kd["is_board_limit_up"] = (kd["r1"] >= kd["limit_pct"]).astype(np.int8)
    kd["is_one_word_up"] = ((kd["r1"] >= kd["limit_pct"]) & (kd["open"] >= kd["high"] * 0.999)).astype(np.int8)
    g_code = kd.groupby("code", sort=False)
    kd["prev_limit_up"] = g_code["is_board_limit_up"].shift(1).fillna(0).astype(np.int8)
    kd["lu_cnt_10d"] = g_code["is_board_limit_up"].rolling(10, min_periods=1).sum().reset_index(level=0, drop=True)
    kd["is_ma_bull"] = ((kd["adj_c"] > kd["ma20"]) & (kd["ma20"] > kd["ma60"])).astype(np.int8)

    # T+1 真实可成交与开盘买点收益（彻底杜绝收盘涨停高开幻觉）
    next_open = g_code["open"].shift(-1)
    next_high = g_code["high"].shift(-1)
    next_low = g_code["low"].shift(-1)
    next_close = g_code["close"].shift(-1)
    next_adj_f = g_code["adj_factor"].shift(-1)
    next_r1 = g_code["r1"].shift(-1)
    next_open_adj = next_open.astype(np.float64) * next_adj_f
    next_open_ret = np.where(kd["adj_c"] > 0, next_open_adj / kd["adj_c"] - 1.0, 0.0)
    kd["cannot_buy_next"] = (
        next_open.isna()
        | (next_open <= 0)
        | (next_open_ret >= (kd["limit_pct"] - 0.005))
        | ((next_high <= next_low * 1.0005) & (next_r1 >= kd["limit_pct"]))
    ).astype(np.int8)
    kd["cannot_sell_next"] = ((next_high <= next_low * 1.0005) & (next_r1 <= -kd["limit_pct"])).astype(np.int8)
    raw_o2c = np.where(next_open > 0, next_close / next_open - 1.0, 0.0)
    kd["fwd_o2c_1d"] = pd.Series(raw_o2c, index=kd.index).fillna(0.0).clip(-0.22, 0.22)

    # PIT 财报严格按 notice_date <= trade_date 向后对齐（零未来泄露）
    if not fin_raw.empty:
        fin_clean = (
            fin_raw.sort_values(["code", "notice_date", "report_date"])
            .drop_duplicates(subset=["code", "notice_date"], keep="last")
            .copy()
        )
        fin_clean["td_dt"] = pd.to_datetime(fin_clean["notice_date"])
        fin_clean["notice_dt"] = fin_clean["td_dt"]
        kd["td_dt"] = pd.to_datetime(kd["trade_date"])
        kd = pd.merge_asof(
            kd.sort_values("td_dt"),
            fin_clean[
                [
                    "code",
                    "td_dt",
                    "notice_dt",
                    "roe_pct",
                    "net_profit_yoy_pct",
                    "net_profit_qoq_pct",
                    "revenue_yoy_pct",
                    "gross_margin_pct",
                    "basic_eps",
                    "net_profit",
                ]
            ].sort_values("td_dt"),
            on="td_dt",
            by="code",
            direction="backward",
        )
        kd["days_since_notice"] = (kd["td_dt"] - kd["notice_dt"]).dt.days
    else:
        kd["roe_pct"] = np.nan
        kd["net_profit_yoy_pct"] = np.nan
        kd["net_profit_qoq_pct"] = np.nan
        kd["revenue_yoy_pct"] = np.nan
        kd["gross_margin_pct"] = np.nan
        kd["basic_eps"] = np.nan
        kd["net_profit"] = np.nan
        kd["days_since_notice"] = np.nan

    kd["pe_proxy"] = np.where((kd["basic_eps"].fillna(0) > 0) & (kd["close"] > 0), kd["close"] / kd["basic_eps"], np.nan)

    all_dates = sorted(kd["trade_date"].astype(str).unique().tolist())
    eval_dates = all_dates[-250:] if len(all_dates) > 250 else all_dates
    latest_date = eval_dates[-1]

    # 3. 计算 B0 低波防御底座 & AR4.7 剔港科防守 ETF 同期日净值
    b0_nav, b0_holdings = _simulate_etf_defense_series(etf_raw, eval_dates, mode="b0_lowvol")
    ar47_nohk_nav, ar47_nohk_holdings = _simulate_etf_defense_series(etf_raw, eval_dates, mode="ar47_no_hk")
    b0_daily_r = b0_nav.pct_change().fillna(0.0).to_dict()

    # 4. 逐日计算 A(市场风格显微镜) + B1(滚动RankIC)，并向量化注入行业 20 日动量排名
    kd_eval = kd[(kd["trade_date"].isin(eval_dates)) & (kd["listed_days"] >= 20)].copy()
    ind_base = kd_eval[(kd_eval["industry"] != "未分类") & (kd_eval["amt_20d"] >= 30_000_000.0)]
    if not ind_base.empty:
        ind_stats = (
            ind_base.groupby(["trade_date", "industry"], sort=False)
            .agg(ind_ret_20d=("ret_20d", "mean"), ind_cnt=("code", "count"))
            .reset_index()
        )
        ind_stats = ind_stats[ind_stats["ind_cnt"] >= 5].copy()
        ind_stats["ind_rank_20d"] = ind_stats.groupby("trade_date")["ind_ret_20d"].rank(ascending=False, method="min")
        kd_eval = kd_eval.merge(ind_stats[["trade_date", "industry", "ind_rank_20d"]], on=["trade_date", "industry"], how="left")
    else:
        kd_eval["ind_rank_20d"] = np.nan

    by_dt = {str(d): g for d, g in kd_eval.groupby("trade_date", sort=False)}
    style_rows: list[dict[str, Any]] = []
    ic_rows: list[dict[str, Any]] = []
    eq_mkt_rets: list[float] = []
    breadth_by_dt: dict[str, float] = {}

    for dt in eval_dates:
        g = by_dt.get(dt)
        if g is None or len(g) < 200:
            eq_mkt_rets.append(0.0)
            continue

        # 过滤活跃可交易池（成交额 >= 3000 万）
        liq = g[(g["amt_20d"] >= 30_000_000.0) & (g["fwd_1d"].notna())].copy()
        if len(liq) < 150:
            # 最新一天 fwd_1d 为 NaN，仍可计算当日宽度供体制兜底
            liq_b = g[(g["amt_20d"] >= 30_000_000.0) & (g["ma20"].notna())]
            if len(liq_b) >= 150:
                breadth_by_dt[dt] = round(float((liq_b["adj_c"] > liq_b["ma20"]).mean() * 100.0), 1)
            eq_mkt_rets.append(0.0)
            continue

        ma_ok = liq["ma20"].notna()
        if ma_ok.sum() >= 100:
            breadth_by_dt[dt] = round(float((liq.loc[ma_ok, "adj_c"] > liq.loc[ma_ok, "ma20"]).mean() * 100.0), 1)

        mkt_r = float(liq["fwd_1d"].mean())
        eq_mkt_rets.append(mkt_r)

        # (A) 5 条市场风格多空日收益（T 日截面分组 -> T+1 日收益，严格无未来泄露）
        q80_m, q20_m = liq["ret_20d"].quantile(0.80), liq["ret_20d"].quantile(0.20)
        r_mom_vs_rev = float(liq.loc[liq["ret_20d"] >= q80_m, "fwd_1d"].mean() - liq.loc[liq["ret_20d"] <= q20_m, "fwd_1d"].mean())

        mv_s = liq.dropna(subset=["circ_mv"])
        if len(mv_s) >= 100:
            q80_s, q20_s = mv_s["circ_mv"].quantile(0.80), mv_s["circ_mv"].quantile(0.20)
            r_large_vs_small = float(mv_s.loc[mv_s["circ_mv"] >= q80_s, "fwd_1d"].mean() - mv_s.loc[mv_s["circ_mv"] <= q20_s, "fwd_1d"].mean())
        else:
            r_large_vs_small = 0.0

        gr_pool = liq[liq["net_profit_yoy_pct"] >= 20.0]
        lv_cut = liq["vol_20d"].quantile(0.20)
        lv_pool = liq[liq["vol_20d"] <= lv_cut]
        r_growth_vs_lowvol = float(gr_pool["fwd_1d"].mean() - lv_pool["fwd_1d"].mean()) if (len(gr_pool) >= 20 and len(lv_pool) >= 20) else 0.0

        lu_pool = liq[liq["is_limit_up"] == 1]
        bull_pool = liq[liq["is_ma_bull"] == 1]
        r_spec_vs_trend = float(lu_pool["fwd_1d"].mean() - bull_pool["fwd_1d"].mean()) if (len(lu_pool) >= 5 and len(bull_pool) >= 30) else 0.0

        r_eq_vs_b0 = mkt_r - float(b0_daily_r.get(dt, 0.0))

        style_rows.append({
            "date": dt,
            "mom_vs_rev": r_mom_vs_rev,
            "large_vs_small": r_large_vs_small,
            "growth_vs_lowvol": r_growth_vs_lowvol,
            "spec_vs_trend": r_spec_vs_trend,
            "equity_vs_b0": r_eq_vs_b0,
        })

        # (B1) AR4.7 核心选股综合分（PIT ROE + 业绩增速 + 趋势动量 + 缩量背离）对未来 5 日收益的横截面 RankIC
        liq["ar47_proxy_score"] = (
            0.30 * liq["roe_pct"].rank(pct=True).fillna(0.5)
            + 0.25 * (-liq["corr_pv_5d"]).rank(pct=True).fillna(0.5)
            + 0.25 * liq["ret_20d"].rank(pct=True).fillna(0.5)
            + 0.20 * liq["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
        )
        valid_ic = liq[["ar47_proxy_score", "fwd_5d"]].dropna()
        if len(valid_ic) >= 100:
            # 用 rank().corr() 计算 Spearman RankIC（纯 NumPy 零 scipy 依赖，适配生产容器精简镜像）
            ic_val = _safe_float(valid_ic["ar47_proxy_score"].rank().corr(valid_ic["fwd_5d"].rank()), 0.0)
            ic_rows.append({"date": dt, "ic_5d": ic_val})

    # 汇总 A. 市场风格显微镜
    st_df = pd.DataFrame(style_rows)
    style_meta = [
        ("mom_vs_rev", "动量追强 vs 低吸反转", "正值代表趋势追强赚钱(利好AR4.8)；负值代表追高即死、反转低吸占优", "#f59e0b"),
        ("large_vs_small", "大盘蓝筹 vs 小微盘", "正值代表大盘权重领跑；负值代表中小盘高弹性占优", "#38bdf8"),
        ("growth_vs_lowvol", "高景气成长 vs 低波红利", "正值代表业绩高增成长占优；负值代表红利低波防守占优", "#10b981"),
        ("spec_vs_trend", "短线接力 vs 机构趋势", "正值代表打板连板情绪亢奋；负值代表机构均线趋势稳健领跑", "#a855f7"),
        ("equity_vs_b0", "A股整体 vs B0跨资产防守", "正值代表买A股跑赢防守ETF；负值代表黄金/国债/海外等跨资产压制A股", "#ef4444"),
    ]
    style_cards: list[dict[str, Any]] = []
    style_curve: list[dict[str, Any]] = []
    if not st_df.empty:
        # 构造近 120 日累计风格演化曲线（起点归零 %）
        st_120 = st_df.tail(120).reset_index(drop=True)
        cum_cols = {}
        for k, _, _, _ in style_meta:
            cum_cols[k] = ((1.0 + st_120[k].fillna(0.0)).cumprod() - 1.0) * 100.0
        for i in range(len(st_120)):
            pt: dict[str, Any] = {"date": str(st_120.loc[i, "date"])}
            for k, _, _, _ in style_meta:
                pt[k] = round(float(cum_cols[k].iloc[i]), 2)
            style_curve.append(pt)

        for k, label, desc, color in style_meta:
            r20 = round(float((1.0 + st_df[k].tail(20)).prod() - 1.0) * 100.0, 2) if len(st_df) >= 20 else 0.0
            r60 = round(float((1.0 + st_df[k].tail(60)).prod() - 1.0) * 100.0, 2) if len(st_df) >= 60 else r20
            r120 = round(float((1.0 + st_df[k].tail(120)).prod() - 1.0) * 100.0, 2) if len(st_df) >= 120 else r60
            style_cards.append({
                "key": k,
                "label": label,
                "desc": desc,
                "color": color,
                "ret_20d_pct": r20,
                "ret_60d_pct": r60,
                "ret_120d_pct": r120,
                "winner_60d": label.split(" vs ")[0] if r60 >= 0 else label.split(" vs ")[-1],
            })

    # 计算 AR4.7 风格契合度评分（0~100）：偏好 动量>=0、成长>=0、A股vsB0>=0、机构趋势占优
    sc_map = {x["key"]: x["ret_60d_pct"] for x in style_cards}
    fit_raw = 50.0
    fit_raw += max(-18.0, min(18.0, sc_map.get("mom_vs_rev", 0.0) * 1.2))
    fit_raw += max(-15.0, min(15.0, sc_map.get("growth_vs_lowvol", 0.0) * 1.2))
    fit_raw += max(-17.0, min(17.0, sc_map.get("equity_vs_b0", 0.0) * 0.8))
    ar47_style_fit = int(round(max(0.0, min(100.0, fit_raw))))
    dominant_tags = [c["winner_60d"] for c in style_cards if abs(c["ret_60d_pct"]) >= 2.0][:3]
    style_summary = (
        f"近 60 个交易日市场主导赚钱方式：【{' · '.join(dominant_tags) if dominant_tags else '风格均衡拉锯'}】；"
        f"与现役 AR4.8（AllVol_18% + CleanDual + 冰点反抽）契合度 {ar47_style_fit}/100。"
    )

    # 汇总 B1. 滚动 40 日 / 20 日 RankIC
    ic_df = pd.DataFrame(ic_rows)
    if not ic_df.empty:
        ic_df["ic_20d_ma"] = ic_df["ic_5d"].rolling(20, min_periods=10).mean()
        ic_df["ic_40d_ma"] = ic_df["ic_5d"].rolling(40, min_periods=20).mean()
        latest_ic40 = round(_safe_float(ic_df["ic_40d_ma"].iloc[-1]), 4)
        latest_ic20 = round(_safe_float(ic_df["ic_20d_ma"].iloc[-1]), 4)
        ic_pos_ratio_40 = round(float((ic_df["ic_5d"].tail(40) > 0).mean() * 100.0), 1)
        ic_series = [
            {
                "date": str(r.date),
                "ic_5d": round(_safe_float(r.ic_5d), 4),
                "ic_20d_ma": round(_safe_float(r.ic_20d_ma), 4) if pd.notna(r.ic_20d_ma) else None,
                "ic_40d_ma": round(_safe_float(r.ic_40d_ma), 4) if pd.notna(r.ic_40d_ma) else None,
            }
            for r in ic_df.tail(120).itertuples(index=False)
        ]
        ic_light = "green" if latest_ic40 > 0.02 else ("yellow" if latest_ic40 > 0.0 else "red")
    else:
        latest_ic40, latest_ic20, ic_pos_ratio_40, ic_series, ic_light = 0.0, 0.0, 0.0, [], "unknown"

    # 汇总 B2. AR4.8 现役净值 vs B0 防守底座滚动 60日 / 120日超额 + 体制序列
    bt_path = runtime_path("mining_runs") / "ar1_historical_backtest_latest.json"
    ar47_nav = pd.Series(dtype=np.float64)
    bt_regime_map: dict[str, str] = {}
    if bt_path.is_file():
        try:
            bt_doc = json.loads(bt_path.read_text(encoding="utf-8"))
            pts = bt_doc.get("curve_points") or []
            ar47_map = {
                str(p["date"]): float(p["ar48"] if p.get("ar48") is not None else p["ar47"])
                for p in pts
                if isinstance(p, dict) and p.get("date") and (p.get("ar48") is not None or p.get("ar47") is not None)
            }
            for p in pts:
                if isinstance(p, dict) and p.get("date") and p.get("regime"):
                    rg = str(p["regime"])
                    bt_regime_map[str(p["date"])] = "offensive" if rg == "extreme_offensive" else rg
            ar47_nav = pd.Series({d: ar47_map[d] for d in eval_dates if d in ar47_map}, dtype=np.float64)
        except Exception:
            ar47_nav = pd.Series(dtype=np.float64)

    excess_series: list[dict[str, Any]] = []
    exc_60: float | None = None
    exc_120: float | None = None
    if len(ar47_nav) >= 25:
        ar47_full = ar47_nav.reindex(eval_dates).ffill().bfill()
        aligned = pd.DataFrame({"ar47": ar47_full, "b0": b0_nav}).dropna()
        aligned["ar47_r60"] = aligned["ar47"].pct_change(60) * 100.0
        aligned["b0_r60"] = aligned["b0"].pct_change(60) * 100.0
        aligned["exc_60"] = aligned["ar47_r60"] - aligned["b0_r60"]
        aligned["ar47_r120"] = aligned["ar47"].pct_change(120) * 100.0
        aligned["b0_r120"] = aligned["b0"].pct_change(120) * 100.0
        aligned["exc_120"] = aligned["ar47_r120"] - aligned["b0_r120"]
        if len(aligned) > 60 and pd.notna(aligned["exc_60"].iloc[-1]):
            exc_60 = round(float(aligned["exc_60"].iloc[-1]), 2)
        if len(aligned) > 120 and pd.notna(aligned["exc_120"].iloc[-1]):
            exc_120 = round(float(aligned["exc_120"].iloc[-1]), 2)
        tail_al = aligned.tail(120)
        for dt_k, r in tail_al.iterrows():
            excess_series.append({
                "date": str(dt_k),
                "ar47_norm": round(float(r["ar47"] / max(1e-6, float(tail_al["ar47"].iloc[0]))), 4),
                "b0_norm": round(float(r["b0"] / max(1e-6, float(tail_al["b0"].iloc[0]))), 4),
                "exc_60_pct": round(float(r["exc_60"]), 2) if pd.notna(r["exc_60"]) else None,
                "exc_120_pct": round(float(r["exc_120"]), 2) if pd.notna(r["exc_120"]) else None,
            })

    if exc_60 is None and exc_120 is None:
        excess_light = "unknown"
    elif (exc_120 is not None and exc_120 <= -10.0) or (exc_60 is not None and exc_60 <= -10.0):
        excess_light = "red"
    elif (exc_60 is not None and exc_60 <= -5.0) or (exc_120 is not None and exc_120 <= -5.0):
        excess_light = "yellow"
    else:
        excess_light = "green"

    # 汇总 B3. 近 15 笔闭环交易滚动 PF & CUSUM
    ledger_path = runtime_path("mining_runs") / "ar47_ar46_trade_ledger_latest.json"
    ar47_trades: list[dict[str, Any]] = []
    if ledger_path.is_file():
        try:
            ld_doc = json.loads(ledger_path.read_text(encoding="utf-8"))
            strats_d = ld_doc.get("strategies") or {}
            ar47_trades = list(((strats_d.get("ar48") or strats_d.get("ar47")) or {}).get("trades") or [])
        except Exception:
            ar47_trades = []
    pf_stats = compute_rolling_pf_stats(ar47_trades, window=15)

    # 汇总 B4. 实盘执行摩擦与滑点偏差审计（接入 Shadow Ledger）
    slip_stats: dict[str, Any] = {
        "live_matched_orders": 0,
        "avg_slippage_pct": None,
        "light": "unknown",
        "note": "尚无近期实盘计划单与成交回执匹配样本（待实盘累计 >=3 笔后自动激活红黄绿灯审计；门禁：<=0.25% 绿 / <=0.45% 黄 / >0.50% 红）",
    }
    try:
        from services.mining.ar3_rebalance_compiler import reconcile_ar3_shadow_ledger

        rec = reconcile_ar3_shadow_ledger(days=60)
        summary_r = rec.get("summary") if isinstance(rec.get("summary"), Mapping) else {}
        matched_raw = summary_r.get("matched_count")
        if matched_raw is None:
            matched_raw = rec.get("total_executed_orders")
        matched_n = int(matched_raw or 0)
        avg_slip = summary_r.get("avg_abs_slippage_pct")
        if avg_slip is None and rec.get("avg_slippage_bps") is not None:
            avg_slip = abs(float(rec["avg_slippage_bps"])) / 100.0
        if matched_n >= 1 and avg_slip is not None:
            sl_val = round(abs(float(avg_slip)), 3)
            sl_light = "green" if sl_val <= 0.25 else ("yellow" if sl_val <= 0.45 else "red")
            slip_stats = {
                "live_matched_orders": matched_n,
                "avg_slippage_pct": sl_val,
                "light": sl_light,
                "note": f"近 60 日实盘匹配 {matched_n} 笔，平均单边滑点 {sl_val:.3f}%（门禁 <=0.25% 健康）",
            }
    except Exception:
        pass

    # 综合红黄绿灯总裁决
    verdict = evaluate_overall_health_verdict(
        ic_light=ic_light,
        excess_light=excess_light,
        pf_light=str(pf_stats.get("light") or "unknown"),
        slip_light=str(slip_stats.get("light") or "unknown"),
    )

    # 汇总 C. 模拟替补席实时考场（裸跑 vs -8%止损+B0泊车风控外壳 + 体制矩阵 + 80/20混搭解剖）
    eq_aligned_rets = [0.0] + eq_mkt_rets[:-1] if len(eq_mkt_rets) >= 2 else [0.0] * len(eval_dates)
    eq_nav = pd.Series((1.0 + pd.Series(eq_aligned_rets)).cumprod().values, index=eval_dates)
    ar47_aligned = ar47_nav.reindex(eval_dates).ffill().bfill() if not ar47_nav.empty else b0_nav.copy()
    ar48_daily_r = ar47_aligned.pct_change().fillna(0.0)

    def _breadth_to_regime(bp: float | None) -> str:
        if bp is None:
            return "balanced"
        if bp <= 18.0:
            return "extreme_panic"
        if bp < 38.0:
            return "defensive"
        if bp < 60.0:
            return "balanced"
        return "offensive"

    regime_by_date: dict[str, str] = {}
    for d in eval_dates:
        if d in bt_regime_map and bt_regime_map[d] in REGIME_LABELS:
            regime_by_date[d] = bt_regime_map[d]
        else:
            regime_by_date[d] = _breadth_to_regime(breadth_by_dt.get(d))
    regime_seq_eval = [regime_by_date[d] for d in eval_dates]
    current_regime = regime_by_date.get(latest_date, "balanced")
    latest_breadth_pct = breadth_by_dt.get(latest_date)

    # 预构建一次行映射与 12 路选股缓存，使双模式（裸跑 + 风控外壳）模拟零冗余选股开销
    row_map_cache: dict[str, dict[str, tuple[float, float, bool, bool]]] = {}
    for dt_k, g_dt in by_dt.items():
        if g_dt is None or g_dt.empty:
            continue
        row_map_cache[dt_k] = {
            str(c_s): (float(f1), float(o2c), int(nb) == 1, int(ns) == 1)
            for c_s, f1, o2c, nb, ns in zip(
                g_dt["code"].astype(str).tolist(),
                g_dt["fwd_1d"].fillna(0.0).tolist(),
                g_dt["fwd_o2c_1d"].fillna(0.0).tolist(),
                g_dt["cannot_buy_next"].fillna(0).tolist(),
                g_dt["cannot_sell_next"].fillna(0).tolist(),
            )
        }

    cands_cache_all: dict[str, dict[str, tuple[list[str], int]]] = {s["id"]: {} for s in SHADOW_STRATEGY_SPECS}
    for dt_k in eval_dates:
        g_dt = by_dt.get(dt_k)
        if g_dt is None or g_dt.empty:
            continue
        for s in SHADOW_STRATEGY_SPECS:
            cands_cache_all[s["id"]][dt_k] = select_shadow_candidates_with_count(str(s["id"]), g_dt)

    # 将全部曲线统一归一化起点为 1.0（近 120 交易日对比曲线）
    base_entries: list[dict[str, Any]] = [
        {
            "id": "ar47_live",
            "curve_key": "ar47",
            "name": "★ AR4.8 现役主力（AllVol_18%+CleanDual+冰点白盒）",
            "desc": "AllVol_18% 防守波动控仓 + CleanDual 成长趋势 + 极端冰点30m白盒",
            "role": "active",
            "category": "active",
            "category_label": "现役主力",
            "rebal_every": 5,
            "color": "#f59e0b",
            "exec_model": "现役物理实盘口径",
            "nav": ar47_aligned,
            "daily_rets": ar48_daily_r,
            "shielded_nav": ar47_aligned,
            "shielded_daily_rets": ar48_daily_r,
            "avg_turnover_daily_pct": None,
            "active_days_pct": 100.0,
            "current_holdings": [],
            "latest_codes": [],
            "signal_counts": [],
        },
        {
            "id": "b0_defense",
            "curve_key": "b0",
            "name": "B0 跨资产低波防御池（逃生舱基准）",
            "desc": "0%个股 · 国债/黄金/红利/美股双均线 + 32%波动护栏",
            "role": "baseline",
            "category": "baseline",
            "category_label": "永恒防御标尺",
            "rebal_every": 5,
            "color": "#10b981",
            "exec_model": "双均线+破线日频切国债",
            "nav": b0_nav,
            "daily_rets": b0_nav.pct_change().fillna(0.0),
            "shielded_nav": b0_nav,
            "shielded_daily_rets": b0_nav.pct_change().fillna(0.0),
            "avg_turnover_daily_pct": None,
            "active_days_pct": 100.0,
            "current_holdings": b0_holdings,
            "latest_codes": [],
            "signal_counts": [],
        },
        {
            "id": "ar47_nohk_etf",
            "curve_key": "ar47_nohk",
            "name": "AR4.7 剔港科防守ETF（对照版）",
            "desc": "0%个股 · 剔港科/中概 + 单MA20 + 5日轮动 + F3兜底",
            "role": "defense_alt",
            "category": "defense_alt",
            "category_label": "防御对照",
            "rebal_every": 5,
            "color": "#22d3ee",
            "exec_model": "5日轮动 · 单边0.06%",
            "nav": ar47_nohk_nav,
            "daily_rets": ar47_nohk_nav.pct_change().fillna(0.0),
            "shielded_nav": ar47_nohk_nav,
            "shielded_daily_rets": ar47_nohk_nav.pct_change().fillna(0.0),
            "avg_turnover_daily_pct": None,
            "active_days_pct": 100.0,
            "current_holdings": ar47_nohk_holdings,
            "latest_codes": [],
            "signal_counts": [],
        },
        {
            "id": "mkt_equal_weight",
            "curve_key": "eq",
            "name": "全市场 A 股等权参照",
            "desc": "活跃可交易全市场等权平均表现",
            "role": "market",
            "category": "market",
            "category_label": "大盘参照",
            "rebal_every": 1,
            "color": "#71717a",
            "exec_model": "全市场日频等权",
            "nav": eq_nav,
            "daily_rets": eq_nav.pct_change().fillna(0.0),
            "shielded_nav": eq_nav,
            "shielded_daily_rets": eq_nav.pct_change().fillna(0.0),
            "avg_turnover_daily_pct": None,
            "active_days_pct": 100.0,
            "current_holdings": [],
            "latest_codes": [],
            "signal_counts": [],
        },
    ]

    sim_entries: list[dict[str, Any]] = []
    for spec in SHADOW_STRATEGY_SPECS:
        sc_cache = cands_cache_all[spec["id"]]
        raw_res = simulate_shadow_strategy_series(
            by_dt,
            eval_dates,
            spec,
            nm_map=nm_map,
            row_map_cache=row_map_cache,
            cands_cache=sc_cache,
        )
        sh_res = simulate_shadow_strategy_series(
            by_dt,
            eval_dates,
            spec,
            nm_map=nm_map,
            stop_loss_pct=SHIELD_STOP_LOSS_PCT,
            idle_daily_rets=b0_daily_r,
            row_map_cache=row_map_cache,
            cands_cache=sc_cache,
        )
        sim_entries.append({
            "id": spec["id"],
            "curve_key": spec["curve_key"],
            "name": spec["name"],
            "desc": spec["desc"],
            "role": "bench",
            "category": spec["category"],
            "category_label": spec["category_label"],
            "rebal_every": spec["rebal_every"],
            "color": spec["color"],
            "exec_model": spec["exec_model"],
            "nav": raw_res["nav"],
            "daily_rets": raw_res["daily_rets"],
            "avg_turnover_daily_pct": raw_res["avg_turnover_daily_pct"],
            "active_days_pct": raw_res["active_days_pct"],
            "current_holdings": raw_res["latest_holdings"],
            "latest_codes": raw_res["latest_codes"],
            "signal_counts": raw_res["signal_counts"],
            "shielded_nav": sh_res["nav"],
            "shielded_daily_rets": sh_res["daily_rets"],
        })

    # 体制热力矩阵（AR4.8 + 12 路战法）
    regime_matrix = _compute_regime_matrix(eval_dates, regime_seq_eval, [base_entries[0]] + sim_entries)
    best_regime_by_id = {
        r["id"]: (r["best_regime"], r["best_regime_label"])
        for r in regime_matrix["rows"]
    }

    b0_r60 = _nav_period_ret(b0_nav, 60) or 0.0

    def _build_bench_row(entry: dict[str, Any]) -> dict[str, Any]:
        s_nav: pd.Series = entry["nav"]
        d_ret: pd.Series = entry["daily_rets"]
        sh_nav: pd.Series = entry["shielded_nav"]
        r5 = _nav_period_ret(s_nav, 5)
        r20 = _nav_period_ret(s_nav, 20)
        r60 = _nav_period_ret(s_nav, 60)
        r120 = _nav_period_ret(s_nav, 120)
        r_all = round((float(s_nav.iloc[-1] / s_nav.iloc[0]) - 1.0) * 100.0, 2) if len(s_nav) >= 2 and float(s_nav.iloc[0]) > 0 else 0.0
        dd_all = _nav_max_dd(s_nav)
        calmar_1y = round(r_all / max(0.5, dd_all), 2) if dd_all > 0 else (round(r_all, 2) if r_all > 0 else 0.0)
        exc_b0_60 = round(float(r60 - b0_r60), 2) if r60 is not None else None
        corr_ar48 = round(_safe_float(d_ret.tail(120).corr(ar48_daily_r.tail(120)), 0.0), 2) if len(d_ret) >= 20 else None

        sh_r20 = _nav_period_ret(sh_nav, 20)
        sh_r60 = _nav_period_ret(sh_nav, 60)
        sh_r120 = _nav_period_ret(sh_nav, 120)
        sh_r_all = round((float(sh_nav.iloc[-1] / sh_nav.iloc[0]) - 1.0) * 100.0, 2) if len(sh_nav) >= 2 and float(sh_nav.iloc[0]) > 0 else 0.0
        sh_dd = _nav_max_dd(sh_nav)
        sh_calmar = round(sh_r_all / max(0.5, sh_dd), 2) if sh_dd > 0 else (round(sh_r_all, 2) if sh_r_all > 0 else 0.0)
        sh_exc_b0_60 = round(float(sh_r60 - b0_r60), 2) if sh_r60 is not None else None

        sig_list = entry.get("signal_counts") or []
        sig_latest = int(sig_list[-1]["count"]) if sig_list else None
        b_reg, b_reg_lbl = best_regime_by_id.get(entry["id"], ("balanced", "平衡震荡期"))

        # 替补接棒资格：近 60 日跑赢 B0 >= +3% 且近 20 日为正
        ready = bool(entry["role"] == "bench" and exc_b0_60 is not None and exc_b0_60 >= 3.0 and (r20 or 0.0) > 0.0)
        return {
            "id": entry["id"],
            "curve_key": entry["curve_key"],
            "name": entry["name"],
            "desc": entry["desc"],
            "role": entry["role"],
            "category": entry["category"],
            "category_label": entry["category_label"],
            "rebal_every": entry["rebal_every"],
            "color": entry["color"],
            "exec_model": entry["exec_model"],
            "ret_5d_pct": r5,
            "ret_20d_pct": r20,
            "ret_60d_pct": r60,
            "ret_120d_pct": r120,
            "ret_1y_pct": r_all,
            "max_dd_1y_pct": dd_all,
            "calmar_1y": calmar_1y,
            "excess_vs_b0_60d_pct": exc_b0_60,
            "shielded_ret_20d_pct": sh_r20,
            "shielded_ret_60d_pct": sh_r60,
            "shielded_ret_120d_pct": sh_r120,
            "shielded_ret_1y_pct": sh_r_all,
            "shielded_max_dd_1y_pct": sh_dd,
            "shielded_calmar_1y": sh_calmar,
            "shielded_excess_vs_b0_60d_pct": sh_exc_b0_60,
            "corr_with_ar48": corr_ar48,
            "avg_turnover_daily_pct": entry["avg_turnover_daily_pct"],
            "active_days_pct": entry["active_days_pct"],
            "signal_count_latest": sig_latest,
            "best_regime": b_reg,
            "best_regime_label": b_reg_lbl,
            "ready_to_promote": ready,
            "current_holdings": entry["current_holdings"],
        }

    base_rows = [_build_bench_row(e) for e in base_entries]
    sim_rows = [_build_bench_row(e) for e in sim_entries]
    sim_rows.sort(key=lambda x: float(x["ret_60d_pct"] if x["ret_60d_pct"] is not None else -999.0), reverse=True)
    bench_rows = base_rows + sim_rows

    ready_rows = [r for r in sim_rows if r["ready_to_promote"]]
    top_sim = sim_rows[0] if sim_rows else None
    low_corr_cands = [
        r for r in sim_rows
        if (r["excess_vs_b0_60d_pct"] or -999.0) > 0.0 and (r["corr_with_ar48"] if r["corr_with_ar48"] is not None else 1.0) < 0.35
    ]
    low_corr_winner = low_corr_cands[0] if low_corr_cands else None
    bench_summary = {
        "total_bench_count": len(sim_rows),
        "ready_count": len(ready_rows),
        "top_60d_name": top_sim["name"] if top_sim else None,
        "top_60d_ret_pct": top_sim["ret_60d_pct"] if top_sim else None,
        "low_corr_winner_name": low_corr_winner["name"] if low_corr_winner else None,
        "low_corr_winner_corr": low_corr_winner["corr_with_ar48"] if low_corr_winner else None,
        "low_corr_winner_exc_pct": low_corr_winner["excess_vs_b0_60d_pct"] if low_corr_winner else None,
    }

    # 为 12 路替补构建深度解剖数据包（80/20 混搭 AR4.8 + 信号家数拥挤度 + 逐月收益 + 带 AI 排雷灯今日信号）
    try:
        from services.g3.ai_screening import (
            evaluate_buy_risk_gate,
            load_recent_st_alias_map,
            load_saved_screening,
        )

        _saved_sc_doc = load_saved_screening()
        _recent_st_map = load_recent_st_alias_map()
    except Exception:
        evaluate_buy_risk_gate = None  # type: ignore[assignment]
        _saved_sc_doc = None
        _recent_st_map = None

    diagnostics: dict[str, Any] = {}
    for entry in sim_entries:
        sid = entry["id"]
        sig_pts = entry["signal_counts"]
        last_cnt = int(sig_pts[-1]["count"]) if sig_pts else 0
        tail20_cnts = [int(p["count"]) for p in sig_pts[-20:]]
        tail5_cnts = [int(p["count"]) for p in sig_pts[-5:]]
        avg20 = round(float(np.mean(tail20_cnts)), 1) if tail20_cnts else 0.0
        avg5 = round(float(np.mean(tail5_cnts)), 1) if tail5_cnts else 0.0
        max20 = max(tail20_cnts) if tail20_cnts else 0
        if avg20 >= 1.0 and last_cnt >= avg20 * 1.4:
            crowd_trend = "expanding"
            crowd_note = f"信号家数升温（今日 {last_cnt} 只 vs 20日均 {avg20:.1f} 只），风格正在聚集"
        elif avg20 >= 2.0 and last_cnt <= avg20 * 0.5:
            crowd_trend = "cooling"
            crowd_note = f"信号家数回落（今日 {last_cnt} 只 vs 20日均 {avg20:.1f} 只），前期脉冲接近尾声，切忌追高"
        else:
            crowd_trend = "normal"
            crowd_note = f"信号家数平稳（今日 {last_cnt} 只 · 近20日均值 {avg20:.1f} 只 · 峰值 {max20} 只）"

        df_m = pd.DataFrame({
            "month": [d[:7] for d in eval_dates],
            "raw": entry["daily_rets"].to_numpy(dtype=np.float64),
            "sh": entry["shielded_daily_rets"].to_numpy(dtype=np.float64),
        })
        monthly_returns = []
        for m_k, grp_m in df_m.groupby("month", sort=True):
            monthly_returns.append({
                "month": str(m_k),
                "ret_pct": round(float((np.prod(1.0 + grp_m["raw"].to_numpy()) - 1.0) * 100.0), 2),
                "shielded_ret_pct": round(float((np.prod(1.0 + grp_m["sh"].to_numpy()) - 1.0) * 100.0), 2),
            })

        screened_signals = []
        for ts_c in (entry.get("latest_codes") or [])[:8]:
            c6 = str(ts_c).split(".")[0].zfill(6)
            nm_s = nm_map.get(str(ts_c), str(ts_c))
            if evaluate_buy_risk_gate is not None:
                try:
                    ag = evaluate_buy_risk_gate(
                        c6,
                        name=nm_s,
                        is_etf=False,
                        saved_doc=_saved_sc_doc,
                        recent_st_map=_recent_st_map,
                    )
                    light = str(ag.get("risk_light") or "unknown")
                    blocked = bool(ag.get("hard_blocked"))
                    reason = str(ag.get("reason") or "")
                except Exception:
                    light, blocked, reason = "unknown", False, "排雷服务不可用"
            else:
                light, blocked, reason = "unknown", False, "尚未执行排雷"
            screened_signals.append({
                "code": c6,
                "ts_code": str(ts_c),
                "name": nm_s,
                "ai_risk_light": light,
                "ai_hard_blocked": blocked,
                "ai_reason": reason,
            })

        diagnostics[sid] = {
            "blend_with_ar48_raw": _compute_ar48_blend_stats(ar48_daily_r, entry["daily_rets"], weight=0.20),
            "blend_with_ar48_shielded": _compute_ar48_blend_stats(ar48_daily_r, entry["shielded_daily_rets"], weight=0.20),
            "crowding": {
                "latest_count": last_cnt,
                "avg_5d": avg5,
                "avg_20d": avg20,
                "max_20d": max20,
                "trend": crowd_trend,
                "note": crowd_note,
                "series_60d": sig_pts[-60:],
            },
            "monthly_returns": monthly_returns[-12:],
            "latest_signals_screened": screened_signals,
        }

    # 汇总模块 1：今日战场天气与短期方向导航卡（action_brief）
    sim_by_id = {r["id"]: r for r in sim_rows}
    short_leaders_raw = sorted(
        [r for r in sim_rows if (r["ret_20d_pct"] or -999.0) > 0.0],
        key=lambda x: ((x["ret_5d_pct"] or 0.0) * 0.5 + (x["ret_20d_pct"] or 0.0) * 0.5),
        reverse=True,
    )
    if not short_leaders_raw:
        short_leaders_raw = sim_rows[:2]
    short_term_leaders = []
    for lr in short_leaders_raw[:2]:
        d_info = diagnostics.get(lr["id"], {})
        c_note = ((d_info.get("crowding") or {}).get("note")) or ""
        short_term_leaders.append({
            "id": lr["id"],
            "name": lr["name"],
            "category_label": lr["category_label"],
            "ret_5d_pct": lr["ret_5d_pct"],
            "ret_20d_pct": lr["ret_20d_pct"],
            "ret_60d_pct": lr["ret_60d_pct"],
            "crowding_note": c_note,
        })

    brk_pts = (diagnostics.get("bench_high_breakout") or {}).get("crowding") or {}
    sec_pts = (diagnostics.get("bench_sector_leader") or {}).get("crowding") or {}
    brk_avg5 = float(brk_pts.get("avg_5d") or 0.0) + float(sec_pts.get("avg_5d") or 0.0)
    brk_avg20 = float(brk_pts.get("avg_20d") or 0.0) + float(sec_pts.get("avg_20d") or 0.0)
    if brk_avg20 > 0 and brk_avg5 >= brk_avg20 * 1.25 and brk_avg5 >= 15.0:
        brk_status = "warming"
        brk_note = f"新高突破+强行业龙头近5日信号均值升至 {brk_avg5:.0f} 家（20日均 {brk_avg20:.0f}），主升进攻动量正在回暖"
    elif brk_avg5 <= max(8.0, brk_avg20 * 0.75):
        brk_status = "cold"
        brk_note = f"新高突破+强行业龙头近5日均值仅 {brk_avg5:.0f} 家（20日均 {brk_avg20:.0f}），追涨主升窗口尚未打开"
    else:
        brk_status = "neutral"
        brk_note = f"新高突破+强行业龙头近5日均值 {brk_avg5:.0f} 家（20日均 {brk_avg20:.0f}），维持局部结构轮动"

    spec_card = next((c for c in style_cards if c["key"] == "spec_vs_trend"), None)
    fb_row = sim_by_id.get("bench_first_board_relay")
    theo_60 = float(spec_card["ret_60d_pct"]) if spec_card else 0.0
    real_60 = float(fb_row["ret_60d_pct"]) if (fb_row and fb_row["ret_60d_pct"] is not None) else 0.0
    relay_reality_check = {
        "theoretical_60d_pct": theo_60,
        "executable_60d_pct": real_60,
        "executable_1y_pct": fb_row["ret_1y_pct"] if fb_row else None,
        "daily_turnover_pct": fb_row["avg_turnover_daily_pct"] if fb_row else None,
        "note": (
            f"理论涨停情绪60日 {theo_60:+.1f}%（含买不到的一字板），"
            f"剔除一字并按T+1开盘与真实摩擦后实算仅 {real_60:+.1f}%，切忌被纸面情绪曲线误导追板。"
        ),
    }

    current_regime_label = REGIME_LABELS.get(current_regime, "平衡震荡期")
    market_script = (
        f"当前处于【{current_regime_label}】"
        + (f"（全市场站上MA20宽度 {latest_breadth_pct:.1f}%）" if latest_breadth_pct is not None else "")
        + f"：近60日主导风格为【{' · '.join(dominant_tags) if dominant_tags else '结构拉锯'}】。"
    )
    if verdict["status"] == "FUSE_TO_B0":
        ar48_guidance = "AR4.8 核心体征触发熔断预警：暂停个股新开仓，严格退守 B0 跨资产低波防御池，等待因子 RankIC 修复。"
    elif verdict["status"] == "CAUTION":
        ar48_guidance = "AR4.8 进入边际衰减警戒：建议主动压缩个股进攻预算，剩余资金留存低波防守 ETF。"
    elif current_regime == "offensive":
        ar48_guidance = "当前处于主升进攻窗口且 AR4.8 体征健康，按 CleanDual + 宽基 ETF 纪律顺风执行。"
    elif current_regime == "extreme_panic":
        ar48_guidance = "当前处于极端冰点区：严守 30m 确认与 i+6 冷却锁纪律，半仓白盒真龙 + 半仓 AllVol_18% 避险。"
    else:
        ar48_guidance = "当前属非进攻休眠期且 AR4.8 生命体征健康（绿灯）：守住 AllVol_18% 跨资产防守即为正确动作，切忌因局部反弹手痒乱切招。"

    action_brief = {
        "current_regime": current_regime,
        "current_regime_label": current_regime_label,
        "latest_breadth_pct": latest_breadth_pct,
        "market_script": market_script,
        "ar48_guidance": ar48_guidance,
        "short_term_leaders": short_term_leaders,
        "breakout_precursor": {
            "status": brk_status,
            "recent_5d_avg": round(brk_avg5, 1),
            "avg_20d": round(brk_avg20, 1),
            "note": brk_note,
        },
        "relay_reality_check": relay_reality_check,
    }

    # 近 120 交易日替补席对比净值曲线（裸跑版 + 风控外壳版）
    all_entries = base_entries + sim_entries
    tail_dts = eval_dates[-120:] if len(eval_dates) > 120 else eval_dates
    bench_curve: list[dict[str, Any]] = []
    bench_curve_shielded: list[dict[str, Any]] = []
    base_vals = {
        e["curve_key"]: max(1e-6, float(e["nav"].loc[tail_dts[0]]))
        for e in all_entries
    }
    sh_base_vals = {
        e["curve_key"]: max(1e-6, float(e["shielded_nav"].loc[tail_dts[0]]))
        for e in all_entries
    }
    for d in tail_dts:
        pt_c: dict[str, Any] = {"date": d}
        pt_s: dict[str, Any] = {"date": d}
        for e in all_entries:
            ck = e["curve_key"]
            pt_c[ck] = round(float(e["nav"].loc[d]) / base_vals[ck], 4)
            pt_s[ck] = round(float(e["shielded_nav"].loc[d]) / sh_base_vals[ck], 4)
        bench_curve.append(pt_c)
        bench_curve_shielded.append(pt_s)

    payload: dict[str, Any] = {
        "schema": "strategy_health_monitor/3",
        "generated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "latest_trade_date": latest_date,
        "window_days": len(eval_dates),
        "elapsed_sec": round(time.time() - t0, 2),
        "verdict": verdict,
        "action_brief": action_brief,
        "regime_matrix": regime_matrix,
        "market_style": {
            "summary": style_summary,
            "ar47_style_fit_score": ar47_style_fit,
            "cards": style_cards,
            "curve_120d": style_curve,
        },
        "vital_signs": {
            "rank_ic": {
                "latest_ic_40d": latest_ic40,
                "latest_ic_20d": latest_ic20,
                "pos_days_ratio_40d_pct": ic_pos_ratio_40,
                "light": ic_light,
                "thresholds": "绿灯 > +0.02 · 黄灯 (0.00, +0.02] · 红灯 <= 0.00",
                "series_120d": ic_series,
            },
            "excess_vs_b0": {
                "excess_60d_pct": exc_60,
                "excess_120d_pct": exc_120,
                "light": excess_light,
                "thresholds": "绿灯 60日>0% · 黄灯 跑输<=-5% · 红灯 120日跑输<=-10%",
                "b0_current_holdings": b0_holdings,
                "series_120d": excess_series,
            },
            "rolling_pf": pf_stats,
            "live_slippage": slip_stats,
        },
        "shadow_bench": {
            "rows": bench_rows,
            "curve_120d": bench_curve,
            "curve_120d_shielded": bench_curve_shielded,
            "categories": SHADOW_CATEGORY_META,
            "summary": bench_summary,
            "diagnostics": diagnostics,
        },
        "defense_etf_timing_shadow": build_defense_etf_timing_shadow_section(etf_raw, eval_dates, sb20_map=sb20_map),
        "defense_etf_13y_benchmark": DEFENSE_ETF_13Y_BENCHMARK,
    }

    try:
        snap_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    with _CACHE_LOCK:
        _MEM_CACHE["payload"] = payload
        _MEM_CACHE["expires_at"] = time.time() + CACHE_TTL_SEC
    return payload
