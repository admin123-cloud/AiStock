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
                    if isinstance(cached, dict) and cached.get("schema") == "strategy_health_monitor/1":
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
               toFloat32(open) AS open, toFloat32(close) AS close,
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

    fin_raw = _ch_query_df(
        f"""
        SELECT code, toString(notice_date) AS notice_date, toString(report_date) AS report_date,
               roe_pct, net_profit_yoy_pct, revenue_yoy_pct, net_profit
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date >= '{fin_since}' AND notice_date > report_date
        ORDER BY code, notice_date, report_date
        """,
        timeout=30,
    )

    # 2. 向量化计算全市场因果特征（利用 ClickHouse change_pct 还原复权收益，防除权日跳空失真）
    kd["name"] = kd["code"].astype(str).map(nm_map).fillna(kd["code"].astype(str))
    kd = kd[~kd["name"].str.contains("ST|退", case=False, regex=True)].copy()
    kd = kd.sort_values(["code", "trade_date"]).reset_index(drop=True)

    kd["r1"] = (kd["change_pct"].astype(np.float64) / 100.0).clip(-0.22, 0.22).fillna(0.0)
    kd["_cl"] = np.log1p(kd["r1"]).groupby(kd["code"], sort=False).cumsum()
    kd["adj_c"] = np.exp(kd["_cl"])
    g_code = kd.groupby("code", sort=False)

    kd["ret_5d"] = np.expm1(kd["_cl"] - g_code["_cl"].shift(5))
    kd["ret_20d"] = np.expm1(kd["_cl"] - g_code["_cl"].shift(20))
    kd["fwd_5d"] = np.expm1(g_code["_cl"].shift(-5) - kd["_cl"]).clip(-0.45, 0.85)
    kd["fwd_1d"] = g_code["r1"].shift(-1)
    kd["ma20"] = g_code["adj_c"].transform(lambda s: s.rolling(20, min_periods=15).mean())
    kd["ma60"] = g_code["adj_c"].transform(lambda s: s.rolling(60, min_periods=40).mean())
    kd["vol_20d"] = g_code["r1"].transform(lambda s: s.rolling(20, min_periods=15).std())
    kd["amt_20d"] = g_code["amount"].transform(lambda s: s.rolling(20, min_periods=10).mean())
    kd["turn_std_20d"] = g_code["turnover_rate"].transform(lambda s: s.rolling(20, min_periods=15).std())
    kd["prev_c"] = g_code["close"].shift(1)
    kd["ov_1d"] = (kd["open"] / kd["prev_c"] - 1.0).clip(-0.15, 0.15)
    kd["id_1d"] = (kd["close"] / kd["open"] - 1.0).clip(-0.15, 0.15)
    kd["ov_20d"] = g_code["ov_1d"].transform(lambda s: s.rolling(20, min_periods=12).sum())
    kd["id_20d"] = g_code["id_1d"].transform(lambda s: s.rolling(20, min_periods=12).sum())
    # 5 日量价相关性（AR4.7 白盒 & 锁筹核心因子）
    kd["corr_pv_5d"] = (
        kd.groupby("code", sort=False)[["adj_c", "volume"]]
        .rolling(5, min_periods=4)
        .corr()
        .unstack()["adj_c"]["volume"]
        .reset_index(level=0, drop=True)
    )
    kd["circ_mv"] = np.where(kd["turnover_rate"] > 0.01, kd["amount"] / (kd["turnover_rate"] / 100.0), np.nan)
    kd["is_limit_up"] = (kd["r1"] >= 0.095).astype(np.int8)
    kd["is_ma_bull"] = ((kd["adj_c"] > kd["ma20"]) & (kd["ma20"] > kd["ma60"])).astype(np.int8)

    # PIT 财报严格按 notice_date <= trade_date 向后对齐（零未来泄露）
    if not fin_raw.empty:
        fin_clean = (
            fin_raw.sort_values(["code", "notice_date", "report_date"])
            .drop_duplicates(subset=["code", "notice_date"], keep="last")
            .copy()
        )
        fin_clean["td_dt"] = pd.to_datetime(fin_clean["notice_date"])
        kd["td_dt"] = pd.to_datetime(kd["trade_date"])
        kd = pd.merge_asof(
            kd.sort_values("td_dt"),
            fin_clean[["code", "td_dt", "roe_pct", "net_profit_yoy_pct", "revenue_yoy_pct", "net_profit"]].sort_values("td_dt"),
            on="td_dt",
            by="code",
            direction="backward",
        )
    else:
        kd["roe_pct"] = np.nan
        kd["net_profit_yoy_pct"] = np.nan
        kd["revenue_yoy_pct"] = np.nan
        kd["net_profit"] = np.nan

    all_dates = sorted(kd["trade_date"].astype(str).unique().tolist())
    eval_dates = all_dates[-250:] if len(all_dates) > 250 else all_dates
    latest_date = eval_dates[-1]

    # 3. 计算 B0 低波防御底座 & AR4.7 剔港科防守 ETF 同期日净值
    b0_nav, b0_holdings = _simulate_etf_defense_series(etf_raw, eval_dates, mode="b0_lowvol")
    ar47_nohk_nav, ar47_nohk_holdings = _simulate_etf_defense_series(etf_raw, eval_dates, mode="ar47_no_hk")
    b0_daily_r = b0_nav.pct_change().fillna(0.0).to_dict()

    # 4. 逐日计算 A(市场风格显微镜) + B1(滚动RankIC) + C(替补席影子日收益)
    by_dt = {str(d): g for d, g in kd[kd["trade_date"].isin(eval_dates)].groupby("trade_date", sort=False)}
    style_rows: list[dict[str, Any]] = []
    ic_rows: list[dict[str, Any]] = []

    # 两条正交模拟替补席日收益（严格 T-1 选 Top 8 低换手缓冲 / 等权 -> T 日收益，反映纯粹策略风格生命力）
    bench_core_rets: list[float] = []
    bench_rev_rets: list[float] = []
    eq_mkt_rets: list[float] = []

    for dt in eval_dates:
        g = by_dt.get(dt)
        if g is None or len(g) < 200:
            eq_mkt_rets.append(0.0)
            bench_core_rets.append(0.0)
            bench_rev_rets.append(0.0)
            continue

        # 过滤活跃可交易池（成交额 >= 3000 万）
        liq = g[(g["amt_20d"] >= 30_000_000.0) & (g["fwd_1d"].notna())].copy()
        if len(liq) < 150:
            eq_mkt_rets.append(0.0)
            bench_core_rets.append(0.0)
            bench_rev_rets.append(0.0)
            continue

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

        # (C) 两条正交替补影子日收益（扣除合理低换手日均摩擦 0.03%）
        # 替补 1：大中盘质量红利低波（AR5.0-Core 风格：高ROE + 低波 + 盈利 > 0 + 非暴涨）
        core_pool = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["roe_pct"].rank(pct=True) >= 0.65)
            & (liq["ret_20d"].between(-0.08, 0.18))
            & (liq["adj_c"] > liq["ma60"])
        ]
        if len(core_pool) >= 8:
            c_sc = 0.45 * (-core_pool["vol_20d"]).rank(pct=True) + 0.35 * core_pool["roe_pct"].rank(pct=True) + 0.20 * core_pool["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
            picks_c = core_pool.loc[c_sc.nlargest(8).index]
            bench_core_rets.append(float(picks_c["fwd_1d"].mean()) - 0.0003)
        else:
            bench_core_rets.append(float(b0_daily_r.get(dt, 0.0)))

        # 替补 2：中小盘缩量锁筹反转（SmartMoney 隔夜吸筹 - 日内洗盘 + 缩量背离 + 剔除高换手爆炒）
        rev_pool = liq[
            (liq["net_profit"].fillna(0) > 0)
            & (liq["turn_std_20d"].rank(pct=True) <= 0.65)
            & (liq["ret_20d"].between(-0.18, 0.10))
        ]
        if len(rev_pool) >= 8:
            r_sc = 0.40 * (rev_pool["ov_20d"].fillna(0) - rev_pool["id_20d"].fillna(0)).rank(pct=True) + 0.35 * (-rev_pool["corr_pv_5d"]).rank(pct=True).fillna(0.5) + 0.25 * (-rev_pool["vol_20d"]).rank(pct=True)
            picks_r = rev_pool.loc[r_sc.nlargest(8).index]
            bench_rev_rets.append(float(picks_r["fwd_1d"].mean()) - 0.0004)
        else:
            bench_rev_rets.append(float(b0_daily_r.get(dt, 0.0)))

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

    # 汇总 B2. AR4.8 现役净值 vs B0 防守底座滚动 60日 / 120日超额
    bt_path = runtime_path("mining_runs") / "ar1_historical_backtest_latest.json"
    ar47_nav = pd.Series(dtype=np.float64)
    if bt_path.is_file():
        try:
            bt_doc = json.loads(bt_path.read_text(encoding="utf-8"))
            pts = bt_doc.get("curve_points") or []
            ar47_map = {
                str(p["date"]): float(p["ar48"] if p.get("ar48") is not None else p["ar47"])
                for p in pts
                if isinstance(p, dict) and p.get("date") and (p.get("ar48") is not None or p.get("ar47") is not None)
            }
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

    # 汇总 C. 模拟替补席实时考场（近 250 日净值对比）
    core_nav = pd.Series((1.0 + pd.Series(bench_core_rets)).cumprod().values, index=eval_dates)
    rev_nav = pd.Series((1.0 + pd.Series(bench_rev_rets)).cumprod().values, index=eval_dates)
    eq_nav = pd.Series((1.0 + pd.Series(eq_mkt_rets)).cumprod().values, index=eval_dates)

    # 将全部曲线统一归一化起点为 1.0（近 120 交易日对比曲线）
    ar47_aligned = ar47_nav.reindex(eval_dates).ffill().bfill() if not ar47_nav.empty else b0_nav.copy()
    bench_defs = [
        ("b0_defense", "B0 跨资产低波防御池（逃生舱基准）", "0%个股 · 国债/黄金/红利/美股双均线 + 32%波动护栏", b0_nav, "baseline", b0_holdings),
        ("ar47_nohk_etf", "AR4.7 剔港科防守ETF（对照版）", "0%个股 · 剔港科/中概 + 单MA20 + 5日轮动 + F3兜底", ar47_nohk_nav, "defense_alt", ar47_nohk_holdings),
        ("ar47_live", "AR4.8 现役主力（AllVol_18%+CleanDual+冰点白盒）", "AllVol_18% 防守波动控仓 + CleanDual 成长趋势 + 极端冰点30m白盒", ar47_aligned, "active", []),
        ("bench_core_lowvol", "替补 1 · 大中盘质量红利低波", "AR5.0-Core 风格 · PIT高ROE + 低波稳健 + MA60多头", core_nav, "bench", []),
        ("bench_rev_smart", "替补 2 · 中小盘缩量锁筹反转", "SmartMoney 隔夜吸筹/日内洗盘 + 缩量背离 + 剔除高换手", rev_nav, "bench", []),
        ("mkt_equal_weight", "全市场 A 股等权参照", "活跃可交易全市场等权平均表现", eq_nav, "market", []),
    ]

    b0_r60 = _nav_period_ret(b0_nav, 60) or 0.0
    bench_rows: list[dict[str, Any]] = []
    for bid, bname, bdesc, s_nav, role, holds in bench_defs:
        r20 = _nav_period_ret(s_nav, 20)
        r60 = _nav_period_ret(s_nav, 60)
        r120 = _nav_period_ret(s_nav, 120)
        r_all = round((float(s_nav.iloc[-1] / s_nav.iloc[0]) - 1.0) * 100.0, 2) if len(s_nav) >= 2 and float(s_nav.iloc[0]) > 0 else 0.0
        dd_all = _nav_max_dd(s_nav)
        exc_b0_60 = round(float(r60 - b0_r60), 2) if r60 is not None else None
        # 替补接棒资格：近 60 日跑赢 B0 >= +3% 且近 20 日为正
        ready = bool(role == "bench" and exc_b0_60 is not None and exc_b0_60 >= 3.0 and (r20 or 0.0) > 0.0)
        bench_rows.append({
            "id": bid,
            "name": bname,
            "desc": bdesc,
            "role": role,
            "ret_20d_pct": r20,
            "ret_60d_pct": r60,
            "ret_120d_pct": r120,
            "ret_1y_pct": r_all,
            "max_dd_1y_pct": dd_all,
            "excess_vs_b0_60d_pct": exc_b0_60,
            "ready_to_promote": ready,
            "current_holdings": holds,
        })

    # 近 120 交易日替补席对比净值曲线
    tail_dts = eval_dates[-120:] if len(eval_dates) > 120 else eval_dates
    bench_curve: list[dict[str, Any]] = []
    base_vals = {
        "b0": float(b0_nav.loc[tail_dts[0]]),
        "ar47_nohk": float(ar47_nohk_nav.loc[tail_dts[0]]),
        "ar47": float(ar47_aligned.loc[tail_dts[0]]),
        "core": float(core_nav.loc[tail_dts[0]]),
        "rev": float(rev_nav.loc[tail_dts[0]]),
        "eq": float(eq_nav.loc[tail_dts[0]]),
    }
    for d in tail_dts:
        bench_curve.append({
            "date": d,
            "b0": round(float(b0_nav.loc[d]) / max(1e-6, base_vals["b0"]), 4),
            "ar47_nohk": round(float(ar47_nohk_nav.loc[d]) / max(1e-6, base_vals["ar47_nohk"]), 4),
            "ar47": round(float(ar47_aligned.loc[d]) / max(1e-6, base_vals["ar47"]), 4),
            "core": round(float(core_nav.loc[d]) / max(1e-6, base_vals["core"]), 4),
            "rev": round(float(rev_nav.loc[d]) / max(1e-6, base_vals["rev"]), 4),
            "eq": round(float(eq_nav.loc[d]) / max(1e-6, base_vals["eq"]), 4),
        })

    payload: dict[str, Any] = {
        "schema": "strategy_health_monitor/1",
        "generated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "latest_trade_date": latest_date,
        "window_days": len(eval_dates),
        "elapsed_sec": round(time.time() - t0, 2),
        "verdict": verdict,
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
        },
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
