# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 14：高利用率冲刺版 4 级阶梯验真（严锁 2014–2023，绝对封存 2024–2026）。

4 级阶梯（全部严格 T收盘 -> T+1 涨跌停/停牌成交校验 -> T+2 结算，同时输出真实 1x 与严苛 3x 费率）：
- G0_CHAMPION_LOWVOL   ：Step 13 封版低波基准（BASE B1_LIN+Rev20 + L3_STATIC_RP3）
- G1_IDLE_DUALMOM      ：仅把空窗底仓从 RP3 升级为「纳指/黄金/红利(+2020起豆粕) 月频20日双动量 Top-2，无趋势才泊十年国债」
- G2_INDEX_OFFENSE     ：消融中间阶（仅解锁 5Y 滚动主升 70%~100% + 深冰点 60% 仓位，仍买全A指数，拆解仓位解锁 vs 个股Alpha各自贡献）
- G2_FULL_STOCK_OFFENSE：完整进攻版（G1 空窗双动量 + 主升 70%~100% 景气领涨 30 股 + 深冰点 60% 绩优超跌 30 股）
- G3_WITH_8PCT_STOP    ：在 G2 上焊死「整账户单轮局部高点 -8.0% 硬止损 -> 全退十年国债冷却 10 个交易日」熔断锁，打印历次触发清单与连亏统计

费率口径：
- 真实 1x：股票 10bp / 境内 ETF（国债·黄金·红利·豆粕）5bp / 纳指 QDII 10bp
- 严苛 3x：股票 30bp / 境内 ETF 15bp / 纳指 QDII 30bp
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step10_anti_overfit_benchmark_2014_2023 import (  # noqa: E402
    OUT_DIR,
    VAULT_CUTOFF,
    EVAL_START,
    EVAL_END,
    ERAS,
    build_left_panic_leg,
)
from step12_5_leg3_allweather_2014_2023 import (  # noqa: E402
    ASSETS_4,
    build_internal_leg3_weights,
    apply_deadband_and_cap,
    prepare_leg3_data,
)
from step12_idle_alpha_dual_track_2014_2023 import calc_metrics  # noqa: E402

AR50_DATA = Path(r"F:\Aistock\storage\artifacts\ar50_research\data")
AR50_CACHE = Path(r"F:\Aistock\storage\artifacts\ar50_research\cache")

IDLE_RISKY = ("ndx", "gold", "div", "meal")
IDLE_ALL = ("ndx", "gold", "div", "meal", "bond")
COST_ETF_1X = {"ndx": 0.0010, "gold": 0.0005, "div": 0.0005, "meal": 0.0005, "bond": 0.0005}
COST_ETF_3X = {"ndx": 0.0030, "gold": 0.0015, "div": 0.0015, "meal": 0.0015, "bond": 0.0015}


# ==============================================================================
# 1. 加载封存市场底座 + 注入豆粕 ETF (159985.SZ) + 5 年滚动进攻信号
# ==============================================================================
def load_locked_step14_market() -> pd.DataFrame:
    day = prepare_leg3_data()
    assert day.index.max() <= VAULT_CUTOFF, "黑箱违规！"

    # 补充豆粕 ETF (159985.SZ，2019-12-05 上市，严格截断 <= 2023-12-31)
    etf_raw = pd.read_parquet(AR50_DATA / "etf_daily_2013_2026.parquet", columns=["code", "trade_date", "close"])
    etf_raw["trade_date"] = etf_raw["trade_date"].astype(str)
    etf_raw = etf_raw.loc[(etf_raw["code"] == "159985.SZ") & (etf_raw["trade_date"] <= VAULT_CUTOFF)].copy()
    meal_c = etf_raw.drop_duplicates("trade_date", keep="last").set_index("trade_date")["close"].sort_index()
    day["etf_meal"] = meal_c.pct_change().reindex(day.index)
    day["nav_meal"] = (1.0 + day["etf_meal"].fillna(0.0)).cumprod().where(day["etf_meal"].notna())
    day["r_meal_t2"] = day["etf_meal"].shift(-2)

    # 预计算双动量多窗口收益与波动率（40/60/80/120/160日，严格因果）
    for k in IDLE_ALL:
        col = f"etf_{k}"
        r = day[col]
        nav = (1.0 + r.fillna(0.0)).cumprod().where(r.notna())
        for w in (40, 60, 80, 120, 160):
            day[f"dm_ret{w}_{k}"] = nav / nav.shift(w) - 1.0
            day[f"dm_vol{w}_{k}"] = (r.rolling(w, min_periods=w).std() * np.sqrt(242.0)).clip(lower=0.01)

    # 5 年滚动标准化（rolling 1210d, min_periods=500）自动甩掉 2015 疯牛历史大方差
    raw_x1 = day["ew_mom20"] / day["dvol_ewma_8"]
    raw_x3 = day["breadth20"]
    for nm, s in [("x1_r5y", raw_x1), ("x3_r5y", raw_x3)]:
        mu = s.rolling(1210, min_periods=500).mean()
        sd = s.rolling(1210, min_periods=500).std().clip(lower=1e-6)
        day[nm] = ((s - mu) / sd).clip(-3.0, 3.0)

    # 5 年滚动下行波动率目标缩放（只惩罚下行恐慌波，绝不惩罚上涨波动！）
    sig_5y = day["dvol_ewma_8"].rolling(1210, min_periods=500).median()
    day["vol_scale_5y"] = (sig_5y / day["dvol_ewma_8"]).clip(0.0, 1.0)

    # 进攻主升腿仓位：去掉 0.7 上限，z_r5y >= 1.0 且下行波温和时直推 70%~100%
    z_5y = 0.5 * (day["x1_r5y"] + day["x3_r5y"])
    day["w_bull_off"] = (z_5y.clip(0.0, 1.0) * day["vol_scale_5y"]).ewm(span=10, adjust=False).mean().clip(0.0, 1.0)
    # 深冰点重装腿：breadth20 <= 15% 触发直上 60%，固定持 20 日
    day["w_panic_off"] = 0.60 * build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")
    return day


# ==============================================================================
# 2. 引擎 1：跨资产双动量（Dual Momentum Top-2，月频 20 日调仓，无趋势才泊国债）
# ==============================================================================
def build_idle_dualmom_weights(
    day: pd.DataFrame,
    w_short: int = 60,
    w_long: int = 120,
    reb_every: int = 20,
    top_k: int = 2,
) -> pd.DataFrame:
    """在 纳指/黄金/红利(+豆粕 2020起满w_long日自动入池) 中，每 reb_every 日选风险调整动量 Top-2，
    且绝对收益 > 国债才配置(各50%)，不达标槽位泊入十年国债。
    """
    dates = day.index
    n = len(dates)
    u = np.zeros((n, len(IDLE_ALL)), dtype=np.float64)
    col_i = {k: j for j, k in enumerate(IDLE_ALL)}
    cur = np.zeros(len(IDLE_ALL), dtype=np.float64)
    cur[col_i["bond"]] = 1.0

    # 从 2013-11 起开始运行双动量，确保 2014-01 已稳态
    start_i = next((i for i, d in enumerate(dates) if d >= "2013-11-01"), 120)
    for i in range(start_i, n):
        if (i - start_i) % reb_every == 0:
            rb_s = day[f"dm_ret{w_short}_bond"].iat[i]
            rb_l = day[f"dm_ret{w_long}_bond"].iat[i]
            if not (np.isfinite(rb_s) and np.isfinite(rb_l)):
                rb_s = rb_s if np.isfinite(rb_s) else 0.0
                rb_l = rb_l if np.isfinite(rb_l) else 0.0
            bond_avg = 0.5 * (rb_s + rb_l)

            cands = []
            for k in IDLE_RISKY:
                rs = day[f"dm_ret{w_short}_{k}"].iat[i]
                rl = day[f"dm_ret{w_long}_{k}"].iat[i]
                vs = day[f"dm_vol{w_short}_{k}"].iat[i]
                vl = day[f"dm_vol{w_long}_{k}"].iat[i]
                if not (np.isfinite(rs) and np.isfinite(rl) and np.isfinite(vs) and np.isfinite(vl)):
                    continue
                score = 0.5 * (rs / vs) + 0.5 * (rl / vl)
                avg_ret = 0.5 * (rs + rl)
                abs_ok = (avg_ret > bond_avg) and (avg_ret > 0.0)
                cands.append((score, k, abs_ok))

            nxt = np.zeros(len(IDLE_ALL), dtype=np.float64)
            if not cands:
                nxt[col_i["bond"]] = 1.0
            else:
                cands.sort(key=lambda x: -x[0])
                picks = cands[:top_k]
                slot_w = 1.0 / top_k
                for _, k, abs_ok in picks:
                    if abs_ok:
                        nxt[col_i[k]] += slot_w
                    else:
                        nxt[col_i["bond"]] += slot_w
                # 若候选不足 top_k 个，余量归国债
                if len(picks) < top_k:
                    nxt[col_i["bond"]] += (top_k - len(picks)) * slot_w
            cur = nxt
        u[i] = cur
    return pd.DataFrame(u, index=dates, columns=list(IDLE_ALL))


def scale_idle_with_deadband(w_eq: pd.Series, u_idle: pd.DataFrame, deadband: float = 0.05) -> pd.DataFrame:
    """将双动量内部权重乘以 (1 - w_eq)，应用 5% 死区 + 零杠杆封顶。"""
    dates = w_eq.index
    we = w_eq.fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)
    ua = u_idle[list(IDLE_ALL)].fillna(0.0).to_numpy(dtype=np.float64)
    n, m = ua.shape
    out = np.zeros((n, m), dtype=np.float64)
    cur = np.zeros(m, dtype=np.float64)
    prev_u = np.zeros(m, dtype=np.float64)

    for i in range(n):
        cap = max(0.0, 1.0 - we[i])
        tgt = cap * ua[i]
        # 若双动量本身在今日换仓（ua 变化）或单品种偏离 >= deadband 或归零，则执行
        u_changed = np.max(np.abs(ua[i] - prev_u)) > 1e-6
        nxt = cur.copy()
        for j in range(m):
            if u_changed or (tgt[j] <= 1e-6 and cur[j] > 1e-6) or (abs(tgt[j] - cur[j]) >= deadband):
                nxt[j] = tgt[j]
        s = nxt.sum()
        if s > cap + 1e-9:
            nxt = nxt * (cap / s) if s > 0 else np.zeros(m)
        cur = nxt
        prev_u = ua[i]
        out[i] = cur
    return pd.DataFrame(out, index=dates, columns=list(IDLE_ALL))


# ==============================================================================
# 3. 引擎 2 & 3：主升浪景气领涨 30 股 + 深冰点绩优超跌 30 股（严滤涨跌停/停牌/ST）
# ==============================================================================
def load_stock_lookup_step14() -> tuple[dict[str, dict], list[str]]:
    """加载 2013–2023 个股 PIT 面板（物理锁死 <= 2023-12-31），预计算主升打分与深冰点打分。"""
    t0 = time.time()
    cols = [
        "code", "name", "trade_date", "high", "low", "volume",
        "listed_days", "amt_20d_pctile", "ret_1d", "ret_20d",
        "pit_roe_pctile", "net_profit_yoy_pct",
    ]
    df = pd.read_parquet(AR50_CACHE / "ar50_stock_panel_2013_2026_FULL.parquet", columns=cols)
    df["trade_date"] = df["trade_date"].astype(str)
    df = df.loc[df["trade_date"] <= VAULT_CUTOFF].copy()
    assert df["trade_date"].max() <= VAULT_CUTOFF, "个股面板黑箱违规！"

    df["is_st"] = df["name"].astype(str).str.contains("ST", case=False, na=False)
    df["r1"] = df["ret_1d"].astype(np.float64).fillna(0.0).clip(-0.22, 0.22)

    is_20pct = df["code"].str.slice(0, 3).isin(["300", "301", "688"]) & (df["trade_date"] >= "2020-08-24")
    lim_th = np.where(is_20pct, 0.193, 0.095)
    one_word = (df["high"] == df["low"]) & df["high"].notna() & (df["high"] > 0)
    df["hit_up"] = (df["r1"] >= lim_th) | (one_word & (df["r1"] > 0.01))
    df["hit_dn"] = (df["r1"] <= -lim_th) | (one_word & (df["r1"] < -0.01))
    df["susp"] = df["volume"].fillna(0.0) <= 0.0

    # 前 50% 流动性、非 ST、上市 >= 60 日
    df["in_univ"] = (~df["is_st"]) & (df["listed_days"] >= 60) & (df["amt_20d_pctile"] >= 0.50)

    # 主升打分：50% 20日强动量分位 + 50% PIT 景气分位(50% ROE分位 + 50% 净利同比分位)
    m_u = df["in_univ"]
    rk_mom20 = pd.Series(np.nan, index=df.index)
    rk_npy = pd.Series(np.nan, index=df.index)
    rk_mom20.loc[m_u] = df.loc[m_u, "ret_20d"].groupby(df.loc[m_u, "trade_date"]).rank(pct=True)
    rk_npy.loc[m_u] = df.loc[m_u, "net_profit_yoy_pct"].clip(-200, 500).groupby(df.loc[m_u, "trade_date"]).rank(pct=True)
    fund_sc = pd.concat([df["pit_roe_pctile"], rk_npy], axis=1).mean(axis=1)
    df["bull_score"] = 0.5 * rk_mom20 + 0.5 * fund_sc

    all_dates = sorted(df["trade_date"].unique().tolist())
    keep = ["trade_date", "code", "r1", "hit_up", "hit_dn", "susp", "in_univ", "ret_20d", "pit_roe_pctile", "bull_score"]
    by_date = {}
    for dt, grp in df[keep].groupby("trade_date", sort=False):
        codes = grp["code"].to_numpy()
        by_date[dt] = {
            "codes": codes,
            "code_idx": {c: i for i, c in enumerate(codes)},
            "r1": grp["r1"].to_numpy(dtype=np.float64),
            "hit_up": grp["hit_up"].to_numpy(dtype=bool),
            "hit_dn": grp["hit_dn"].to_numpy(dtype=bool),
            "susp": grp["susp"].to_numpy(dtype=bool),
            "in_univ": grp["in_univ"].to_numpy(dtype=bool),
            "ret_20d": grp["ret_20d"].to_numpy(dtype=np.float64),
            "roe_pct": grp["pit_roe_pctile"].to_numpy(dtype=np.float64),
            "bull_score": grp["bull_score"].to_numpy(dtype=np.float64),
        }
    print(f"[stock_s14] loaded {len(df):,} rows ({all_dates[0]}~{all_dates[-1]}) in {time.time()-t0:.1f}s", flush=True)
    return by_date, all_dates


def build_bull_and_panic_baskets(
    day: pd.DataFrame,
    by_date: dict[str, dict],
    all_dates: list[str],
    bull_reb: int = 10,
    top_n: int = 30,
    bull_buf: int = 45,
) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
    """预先生成每日主升 30 股篮子 u_bull[i]（每 bull_reb 日去弱留强，严滤 T+1 涨跌停/停牌）
    与深冰点 30 股篮子 u_panic[i]（breadth20 <= 15% 触发日锁定 PIT ROE>=40% 且 20日超跌最深前 30 只，固定持 20 日）。
    """
    n = len(all_dates)
    u_bull: list[dict[str, float]] = [{} for _ in range(n)]
    u_panic: list[dict[str, float]] = [{} for _ in range(n)]

    b20_arr = day["breadth20"].reindex(all_dates).to_numpy(dtype=np.float64)
    start_i = next((i for i, d in enumerate(all_dates) if d >= "2013-07-01"), 100)

    held_bull: set[str] = set()
    held_panic: set[str] = set()
    panic_rem = 0

    for i in range(start_i, n - 2):
        d_sig = by_date[all_dates[i]]
        d_exe = by_date[all_dates[i + 1]]

        # --- 主升 30 股篮子（每 bull_reb 日去弱留强）---
        if (i - start_i) % bull_reb == 0:
            sc = d_sig["bull_score"]
            vm = d_sig["in_univ"] & np.isfinite(sc)
            vidx = np.flatnonzero(vm)
            if vidx.size >= top_n:
                order = vidx[np.argsort(-sc[vidx])]
                rk_map = {d_sig["codes"][ci]: rk + 1 for rk, ci in enumerate(order)}
                # 卖出跌出缓冲带且 T+1 未跌停/未停牌的股票
                for c in list(held_bull):
                    if rk_map.get(c, 999999) > bull_buf:
                        ie = d_exe["code_idx"].get(c)
                        if ie is not None and (not d_exe["susp"][ie]) and (not d_exe["hit_dn"][ie]):
                            held_bull.remove(c)
                # 补仓至 top_n 只（跳过 T+1 涨停/停牌）
                if len(held_bull) < top_n:
                    for ci in order[: max(top_n * 3, 90)]:
                        c = d_sig["codes"][ci]
                        if c in held_bull:
                            continue
                        ie = d_exe["code_idx"].get(c)
                        if ie is None or d_exe["susp"][ie] or d_exe["hit_up"][ie]:
                            continue
                        held_bull.add(c)
                        if len(held_bull) >= top_n:
                            break
        if held_bull:
            w1 = 1.0 / len(held_bull)
            u_bull[i] = {c: w1 for c in held_bull}

        # --- 深冰点 30 股篮子（breadth20 <= 15% 触发锁定 20 日，PIT ROE >= 40% 分位 + 20日超跌最深）---
        trig = np.isfinite(b20_arr[i]) and (b20_arr[i] <= 15.0)
        if panic_rem > 0:
            panic_rem -= 1
            if panic_rem == 0:
                # 20 日期满退出（若某股 T+1 跌停/停牌留 1 天顺延，否则清空）
                stuck = set()
                for c in held_panic:
                    ie = d_exe["code_idx"].get(c)
                    if ie is None or d_exe["susp"][ie] or d_exe["hit_dn"][ie]:
                        stuck.add(c)
                held_panic = stuck
        elif trig:
            # 新一轮深冰点建仓：锁定 20 个交易日（含今日）
            r20 = d_sig["ret_20d"]
            roe = d_sig["roe_pct"]
            cm = d_sig["in_univ"] & np.isfinite(r20) & np.isfinite(roe) & (roe >= 0.40)
            cidx = np.flatnonzero(cm)
            if cidx.size > 0:
                order = cidx[np.argsort(r20[cidx])]  # 最超跌排前面
                new_h = set(held_panic)
                for ci in order:
                    c = d_sig["codes"][ci]
                    if c in new_h:
                        continue
                    ie = d_exe["code_idx"].get(c)
                    if ie is None or d_exe["susp"][ie] or d_exe["hit_up"][ie]:
                        continue
                    new_h.add(c)
                    if len(new_h) >= top_n:
                        break
                held_panic = new_h
                panic_rem = 20
        elif held_panic:
            # 清理前一日因跌停未能卖出的滞留票
            stuck = set()
            for c in held_panic:
                ie = d_exe["code_idx"].get(c)
                if ie is None or d_exe["susp"][ie] or d_exe["hit_dn"][ie]:
                    stuck.add(c)
            held_panic = stuck

        if held_panic:
            w2 = 1.0 / len(held_panic)
            u_panic[i] = {c: w2 for c in held_panic}

    return u_bull, u_panic


# ==============================================================================
# 4. 统一组合仿真器（支持指数模式、真实个股篮子模式、以及账户级 -8% 熔断锁！）
# ==============================================================================
def simulate_full_portfolio(
    day: pd.DataFrame,
    by_date: dict[str, dict],
    all_dates: list[str],
    w_bull_s: pd.Series,
    w_panic_s: pd.Series,
    u_idle_df: pd.DataFrame,
    u_bull_baskets: list[dict[str, float]] | None,
    u_panic_baskets: list[dict[str, float]] | None,
    use_stocks: bool,
    stop_dd: float | None = None,
    cooldown_days: int = 10,
    stock_cost: float = 0.0030,
    etf_costs: dict[str, float] = COST_ETF_3X,
    deadband: float = 0.05,
) -> dict:
    """严格因果逐日仿真（T 收盘决策 -> T+2 结算），真实计算每一只个股与每一个 ETF 的精确换手成本；
    若开启 stop_dd（如 0.08），则实时追踪已实现账户净值相对本轮局部高点的回撤，触及 -stop_dd 时强制全退十年国债冷却 cooldown_days 天！
    """
    n = len(all_dates)
    wb_arr = w_bull_s.reindex(all_dates).fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)
    wp_arr = w_panic_s.reindex(all_dates).fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)
    ui_arr = u_idle_df.reindex(all_dates)[list(IDLE_ALL)].fillna(0.0).to_numpy(dtype=np.float64)

    r_eq_t2 = day["r_eq_t2"].reindex(all_dates).fillna(0.0).to_numpy(dtype=np.float64)
    r_etf_t2 = np.column_stack([day[f"r_{k}_t2"].reindex(all_dates).fillna(0.0).to_numpy(dtype=np.float64) for k in IDLE_ALL])
    c_etf = np.array([etf_costs[k] for k in IDLE_ALL], dtype=np.float64)
    bond_idx = IDLE_ALL.index("bond")

    prev_stk: dict[str, float] = {}
    prev_eq_idx = 0.0
    prev_etf = np.zeros(len(IDLE_ALL), dtype=np.float64)
    prev_wb_exec = 0.0
    prev_wp_exec = 0.0
    prev_ui = np.zeros(len(IDLE_ALL), dtype=np.float64)

    net_r = np.zeros(n, dtype=np.float64)
    turn_arr = np.zeros(n, dtype=np.float64)
    w_eq_arr = np.zeros(n, dtype=np.float64)
    w_etf_arr = np.zeros((n, len(IDLE_ALL)), dtype=np.float64)

    # 账户级熔断状态（严格仅用截至 T 日已结算净值 nav_realized[t]，零未来函数！）
    # 注意：第 i 日信号对应的收益 r[i] 在第 i+2 日收盘结算，因此第 i 日收盘真实可见净值是累乘到 i-2 为止！
    nav_hist = np.ones(n, dtype=np.float64)
    local_peak = 1.0
    local_peak_date = all_dates[0]
    cooldown_rem = 0
    in_eval_started = False
    stop_events: list[dict] = []
    cur_consec_stops = 0
    max_consec_stops = 0
    last_wave_nav = 1.0

    start_i = next((i for i, d in enumerate(all_dates) if d >= "2013-07-01"), 100)

    for i in range(start_i, n - 2):
        dt = all_dates[i]
        # 更新截至当日收盘真实已结算净值（来自 i-2 日决策的收益）
        if i >= start_i + 2:
            nav_hist[i] = nav_hist[i - 1] * (1.0 + net_r[i - 2])
        else:
            nav_hist[i] = nav_hist[i - 1]

        # 进入 2014-01-01 评估期时重置局部高点基准
        if (not in_eval_started) and (dt >= EVAL_START):
            in_eval_started = True
            local_peak = nav_hist[i]
            local_peak_date = dt
            last_wave_nav = nav_hist[i]

        # 检查账户级 -stop_dd 熔断锁
        stopped_now = False
        if stop_dd is not None and in_eval_started:
            if cooldown_rem > 0:
                cooldown_rem -= 1
                stopped_now = True
                if cooldown_rem == 0:
                    # 冷却结束，重置本轮局部高点为当前净值
                    local_peak = nav_hist[i]
                    local_peak_date = dt
            else:
                if nav_hist[i] > local_peak:
                    local_peak = nav_hist[i]
                    local_peak_date = dt
                    # 创新高则打断连亏止损计数
                    if nav_hist[i] > last_wave_nav * 1.001:
                        cur_consec_stops = 0
                        last_wave_nav = nav_hist[i]
                dd_now = nav_hist[i] / local_peak - 1.0
                if dd_now <= -stop_dd:
                    stopped_now = True
                    cooldown_rem = cooldown_days - 1
                    cur_consec_stops += 1
                    max_consec_stops = max(max_consec_stops, cur_consec_stops)
                    stop_events.append({
                        "date": dt,
                        "peak_date": local_peak_date,
                        "dd%": round(dd_now * 100.0, 2),
                        "nav": round(nav_hist[i], 4),
                        "consec": cur_consec_stops,
                    })

        # 决定当日目标权益仓位与空窗 ETF 仓位
        if stopped_now:
            wb_t, wp_t = 0.0, 0.0
            cur_etf = np.zeros(len(IDLE_ALL), dtype=np.float64)
            cur_etf[bond_idx] = 1.0
        else:
            # 主升腿使用 5% 死区避免 30 股每日微调磨损；深冰点腿为 0/0.60 阶跃直接执行
            if abs(wb_arr[i] - prev_wb_exec) >= deadband or (wb_arr[i] <= 1e-6 and prev_wb_exec > 1e-6):
                wb_t = wb_arr[i]
            else:
                wb_t = prev_wb_exec
            wp_t = wp_arr[i]
            s_eq = wb_t + wp_t
            if s_eq > 1.0:
                wb_t /= s_eq
                wp_t /= s_eq
            cap_idle = max(0.0, 1.0 - (wb_t + wp_t))
            tgt_etf = cap_idle * ui_arr[i]
            u_chg = np.max(np.abs(ui_arr[i] - prev_ui)) > 1e-6
            cur_etf = prev_etf.copy()
            for j in range(len(IDLE_ALL)):
                if u_chg or (tgt_etf[j] <= 1e-6 and prev_etf[j] > 1e-6) or (abs(tgt_etf[j] - prev_etf[j]) >= deadband):
                    cur_etf[j] = tgt_etf[j]
            s_etf = cur_etf.sum()
            if s_etf > cap_idle + 1e-9:
                cur_etf = cur_etf * (cap_idle / s_etf) if s_etf > 0 else np.zeros(len(IDLE_ALL))

        # 结算权益端收益与换手
        if use_stocks:
            cur_stk: dict[str, float] = {}
            if wb_t > 1e-6 and u_bull_baskets is not None:
                for c, u_c in u_bull_baskets[i].items():
                    cur_stk[c] = cur_stk.get(c, 0.0) + wb_t * u_c
            if wp_t > 1e-6 and u_panic_baskets is not None:
                for c, u_c in u_panic_baskets[i].items():
                    cur_stk[c] = cur_stk.get(c, 0.0) + wp_t * u_c

            t_stk = sum(abs(cur_stk.get(c, 0.0) - prev_stk.get(c, 0.0)) for c in (set(prev_stk) | set(cur_stk)))
            d_ret = by_date[all_dates[i + 2]]
            g_stk = 0.0
            for c, w_c in cur_stk.items():
                ir = d_ret["code_idx"].get(c)
                if ir is not None:
                    g_stk += w_c * d_ret["r1"][ir]
            c_stk_tot = t_stk * stock_cost
            w_eq_tot = sum(cur_stk.values())
            prev_stk = cur_stk
        else:
            w_eq_tot = wb_t + wp_t
            t_stk = abs(w_eq_tot - prev_eq_idx)
            g_stk = w_eq_tot * r_eq_t2[i]
            c_stk_tot = t_stk * stock_cost
            prev_eq_idx = w_eq_tot

        # 结算 ETF 端收益与换手
        t_etf_vec = np.abs(cur_etf - prev_etf)
        g_etf = float(np.dot(cur_etf, r_etf_t2[i]))
        c_etf_tot = float(np.dot(t_etf_vec, c_etf))

        net_r[i] = g_stk + g_etf - c_stk_tot - c_etf_tot
        turn_arr[i] = t_stk + float(t_etf_vec.sum())
        w_eq_arr[i] = w_eq_tot
        w_etf_arr[i] = cur_etf

        prev_wb_exec = wb_t
        prev_wp_exec = wp_t
        prev_etf = cur_etf
        prev_ui = ui_arr[i]

    idx = pd.Index(all_dates, name="trade_date")
    return {
        "r": pd.Series(net_r, index=idx),
        "turn": pd.Series(turn_arr, index=idx),
        "w_eq": pd.Series(w_eq_arr, index=idx),
        "w_etf": pd.DataFrame(w_etf_arr, index=idx, columns=list(IDLE_ALL)),
        "stop_events": stop_events,
        "max_consec_stops": max_consec_stops,
    }


def main() -> None:
    t0 = time.time()
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    day = load_locked_step14_market()
    by_date, all_dates = load_stock_lookup_step14()
    u_bull_b, u_panic_b = build_bull_and_panic_baskets(day, by_date, all_dates, bull_reb=10, top_n=30, bull_buf=45)

    eval_mask = (day.index >= EVAL_START) & (day.index <= EVAL_END) & day["w_beta"].notna() & day["r_eq_t2"].notna()
    eval_idx = day.index[eval_mask].intersection(pd.Index(all_dates))
    assert eval_idx.max() <= VAULT_CUTOFF, "黑箱违规！"

    # 准备各层权重
    w_g0_eq = day["w_beta"]
    u_g0_rp3 = build_internal_leg3_weights(day, "STATIC_RP3", vol_win=90, ma_win=200)
    u_g0_rp3_5 = pd.DataFrame(0.0, index=day.index, columns=list(IDLE_ALL))
    for k in ("bond", "gold", "div"):
        u_g0_rp3_5[k] = u_g0_rp3[k]

    u_dm_60_120 = build_idle_dualmom_weights(day, w_short=60, w_long=120, reb_every=20, top_k=2)

    # 核对进攻主升腿仓位水平
    z_5y = 0.5 * (day["x1_r5y"] + day["x3_r5y"])
    bull_days = eval_idx[z_5y.reindex(eval_idx) >= 1.0]
    bull_avg_w = float(day["w_bull_off"].reindex(bull_days).mean() * 100.0)

    log("=" * 130)
    log("Regime V3.2 · Step 14：高利用率冲刺版 4 级阶梯对决（严锁 2014–2023，2024–2026 物理封存）")
    log("=" * 130)
    log(f"评估区间: {eval_idx[0]} ~ {eval_idx[-1]} (N={len(eval_idx)}日) | 豆粕ETF起点: {day['etf_meal'].first_valid_index()} | 2024–2026封存: PASS")
    log(f"主升信号确认日(z_5y>=1.0, N={len(bull_days)}日) 进攻主升腿平均仓位: {bull_avg_w:.1f}% (旧版仅 ~35% -> 解锁至重仓!)")
    log("费率对照: 1x=(股10bp/境ETF 5bp/纳指10bp) | 3x=(股30bp/境ETF 15bp/纳指30bp) | 严滤ST/后50%流动性/T+1涨跌停与停牌")
    log("")

    # ------------------------------------------------------------------
    # 运行 4 级阶梯（同时跑 1x 与 3x 费率）
    # ------------------------------------------------------------------
    zero_s = pd.Series(0.0, index=day.index)
    stage_configs = [
        ("G0_CHAMPION_LOWVOL", "低波封版标尺", w_g0_eq, zero_s, u_g0_rp3_5, False, None),
        ("G1_IDLE_DUALMOM", "仅空窗改双动量", w_g0_eq, zero_s, u_dm_60_120, False, None),
        ("G2_INDEX_OFFENSE", "消融·重仓买指数", day["w_bull_off"], day["w_panic_off"], u_dm_60_120, False, None),
        ("G2_FULL_STOCK_OFFENSE", "★重仓双个股腿", day["w_bull_off"], day["w_panic_off"], u_dm_60_120, True, None),
        ("G3_WITH_8PCT_STOP", "★重仓+8%硬熔断", day["w_bull_off"], day["w_panic_off"], u_dm_60_120, True, 0.08),
    ]

    out_1x, out_3x = {}, {}
    for nm, _, wbl, wpn, uidl, use_st, stp in stage_configs:
        out_1x[nm] = simulate_full_portfolio(
            day, by_date, all_dates, wbl, wpn, uidl,
            u_bull_b if use_st else None, u_panic_b if use_st else None,
            use_stocks=use_st, stop_dd=stp, cooldown_days=10,
            stock_cost=0.0010, etf_costs=COST_ETF_1X, deadband=0.05,
        )
        out_3x[nm] = simulate_full_portfolio(
            day, by_date, all_dates, wbl, wpn, uidl,
            u_bull_b if use_st else None, u_panic_b if use_st else None,
            use_stocks=use_st, stop_dd=stp, cooldown_days=10,
            stock_cost=0.0030, etf_costs=COST_ETF_3X, deadband=0.05,
        )

    # ------------------------------------------------------------------
    # 表 1：2014–2023 4 级阶梯总对照表（1x 与 3x 同列展示）
    # ------------------------------------------------------------------
    log("【表 1 · Step 14 四级阶梯 2014–2023 总对照表（真实 1x vs 严苛 3x）】")
    hdr = (
        f"{'阶梯名称':<22s} | {'Ann1x':>6s} {'Sh1x':>5s} {'DD1x':>5s} | "
        f"{'Ann3x':>6s} {'Sh3x':>5s} {'DD3x':>5s} {'Calm3':>5s} | "
        f"{'换手':>5s} | {'股/纳/金/红/豆/债 均仓%':<26s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s}"
    )
    sep = "-" * len(hdr)
    log(sep); log(hdr); log(sep)
    m3_cache = {}
    for nm, _, _, _, _, _, _ in stage_configs:
        r1 = out_1x[nm]
        r3 = out_3x[nm]
        m1 = calc_metrics(r1["r"].reindex(eval_idx), r1["turn"].reindex(eval_idx), r1["w_eq"].reindex(eval_idx))
        m3 = calc_metrics(r3["r"].reindex(eval_idx), r3["turn"].reindex(eval_idx), r3["w_eq"].reindex(eval_idx))
        m3_cache[nm] = m3
        weq = float(r3["w_eq"].reindex(eval_idx).mean() * 100.0)
        wetf = {k: float(r3["w_etf"][k].reindex(eval_idx).mean() * 100.0) for k in IDLE_ALL}
        wstr = f"{weq:4.1f}/{wetf['ndx']:4.1f}/{wetf['gold']:4.1f}/{wetf['div']:4.1f}/{wetf['meal']:3.1f}/{wetf['bond']:4.1f}"
        log(
            f"{nm:<22s} | {m1['ann%']:5.2f}% {m1['sh']:5.2f} {m1['dd%']:4.1f}% | "
            f"{m3['ann%']:5.2f}% {m3['sh']:5.2f} {m3['dd%']:4.1f}% {m3['calmar']:5.2f} | "
            f"{m3['turn_yr']:4.1f}x | {wstr:<26s} | "
            f"{m3['era_sh']['14-15']:5.2f} {m3['era_sh']['16-18']:5.2f} {m3['era_sh']['19-21']:5.2f} {m3['era_sh']['22-23']:5.2f}"
        )
    log(sep)
    log("")

    # ------------------------------------------------------------------
    # 表 2：2016–2023 近 8 年（剔除 2015 股灾 1.0）全景
    # ------------------------------------------------------------------
    idx_16 = eval_idx[eval_idx >= "2016-01-01"]
    log("【表 2 · 2016–2023 后股灾 8 年稳态对比（真实 1x vs 严苛 3x）】")
    hdr2 = f"{'阶梯名称':<22s} | {'16-23 Ann1x':>11s} {'Sh1x':>5s} {'DD1x':>5s} | {'16-23 Ann3x':>11s} {'Sh3x':>5s} {'DD3x':>5s} {'Calm3':>5s}"
    log("-" * len(hdr2)); log(hdr2); log("-" * len(hdr2))
    for nm, _, _, _, _, _, _ in stage_configs:
        m1 = calc_metrics(out_1x[nm]["r"].reindex(idx_16))
        m3 = calc_metrics(out_3x[nm]["r"].reindex(idx_16))
        log(f"{nm:<22s} | {m1['ann%']:10.2f}% {m1['sh']:5.2f} {m1['dd%']:4.1f}% | {m3['ann%']:10.2f}% {m3['sh']:5.2f} {m3['dd%']:4.1f}% {m3['calmar']:5.2f}")
    log("-" * len(hdr2))
    log("")

    # ------------------------------------------------------------------
    # 表 3：G3 账户级 -8.0% 硬熔断触发清单与连亏统计（3x 成本下）
    # ------------------------------------------------------------------
    ev3 = out_3x["G3_WITH_8PCT_STOP"]["stop_events"]
    ev1 = out_1x["G3_WITH_8PCT_STOP"]["stop_events"]
    log(f"【表 3 · G3 账户级 -8.0% 熔断锁触发审计（2014–2023）】")
    log(f"  3x 成本下共触发: {len(ev3)} 次 | 最大连续止损次数: {out_3x['G3_WITH_8PCT_STOP']['max_consec_stops']} 次")
    log(f"  1x 成本下共触发: {len(ev1)} 次 | 最大连续止损次数: {out_1x['G3_WITH_8PCT_STOP']['max_consec_stops']} 次")
    if ev3:
        log(f"  {'#':>3s} | {'触发日期':<10s} | {'本轮高点日':<10s} | {'触发时波段回撤':>12s} | {'当时净值':>8s} | {'连续止损次':>8s}")
        log("  " + "-" * 66)
        for idx_e, e in enumerate(ev3, 1):
            log(f"  {idx_e:3d} | {e['date']:<10s} | {e['peak_date']:<10s} | {e['dd%']:+11.2f}% | {e['nav']:8.4f} | {e['consec']:8d}")
    log("")

    # ------------------------------------------------------------------
    # 表 4：参数平原防过拟合检验（3x 成本，2014–2023，±30% 波动）
    # ------------------------------------------------------------------
    log("【表 4 · 参数平原防过拟合检验（2014–2023 3x 成本，相对中心偏离 < 15% 为 PASS）】")
    log("-" * 108)

    def _pl_line(title: str, items: list[tuple[str, float, float, float]]) -> None:
        mid = items[len(items) // 2][1]
        mx = max(abs(x[1] - mid) / max(abs(mid), 1e-6) * 100.0 for x in items)
        s = " | ".join(f"{lb}: Sh={sh:.3f} (Ann={an:.1f}%, DD={dd:.1f}%)" for lb, sh, an, dd in items)
        log(f"  {title:<20s} | {s}")
        log(f"    -> 最大相对偏离: {mx:4.1f}% | 门禁(<15%): {'PASS' if mx < 15.0 else 'FAIL'}")

    # 4A: G1 双动量回看窗 (40/80 vs 60/120* vs 80/160)
    pl_dm_win = []
    for ws, wl in ((40, 80), (60, 120), (80, 160)):
        u_t = build_idle_dualmom_weights(day, w_short=ws, w_long=wl, reb_every=20, top_k=2)
        o_t = simulate_full_portfolio(day, by_date, all_dates, w_g0_eq, zero_s, u_t, None, None, False, None, 10, 0.0030, COST_ETF_3X)
        mt = calc_metrics(o_t["r"].reindex(eval_idx))
        pl_dm_win.append((f"{ws}/{wl}d" + ("*" if ws == 60 else ""), mt["sh"], mt["ann%"], mt["dd%"]))
    _pl_line("G1 双动量回看窗", pl_dm_win)

    # 4B: G1 双动量调仓周期 (15d / 20d* / 25d)
    pl_dm_reb = []
    for rb in (15, 20, 25):
        u_t = build_idle_dualmom_weights(day, w_short=60, w_long=120, reb_every=rb, top_k=2)
        o_t = simulate_full_portfolio(day, by_date, all_dates, w_g0_eq, zero_s, u_t, None, None, False, None, 10, 0.0030, COST_ETF_3X)
        mt = calc_metrics(o_t["r"].reindex(eval_idx))
        pl_dm_reb.append((f"reb{rb}d" + ("*" if rb == 20 else ""), mt["sh"], mt["ann%"], mt["dd%"]))
    _pl_line("G1 双动量调仓周期", pl_dm_reb)

    # 4C: G2 主升个股调仓周期 (7d / 10d* / 15d)
    pl_g2_reb = []
    for rb in (7, 10, 15):
        ub_t, up_t = (u_bull_b, u_panic_b) if rb == 10 else build_bull_and_panic_baskets(day, by_date, all_dates, bull_reb=rb, top_n=30, bull_buf=45)
        o_t = simulate_full_portfolio(day, by_date, all_dates, day["w_bull_off"], day["w_panic_off"], u_dm_60_120, ub_t, up_t, True, None, 10, 0.0030, COST_ETF_3X)
        mt = calc_metrics(o_t["r"].reindex(eval_idx))
        pl_g2_reb.append((f"bull{rb}d" + ("*" if rb == 10 else ""), mt["sh"], mt["ann%"], mt["dd%"]))
    _pl_line("G2 个股主升换仓窗", pl_g2_reb)

    # 4D: G3 止损线 (-6% / -8%* / -10%)
    pl_g3_stp = []
    for sd in (0.06, 0.08, 0.10):
        o_t = out_3x["G3_WITH_8PCT_STOP"] if sd == 0.08 else simulate_full_portfolio(day, by_date, all_dates, day["w_bull_off"], day["w_panic_off"], u_dm_60_120, u_bull_b, u_panic_b, True, sd, 10, 0.0030, COST_ETF_3X)
        mt = calc_metrics(o_t["r"].reindex(eval_idx))
        pl_g3_stp.append((f"-{int(sd*100)}%" + ("*" if sd == 0.08 else ""), mt["sh"], mt["ann%"], mt["dd%"]))
    _pl_line("G3 账户熔断阈值", pl_g3_stp)

    # 4E: G3 冷却天数 (5d / 10d* / 15d)
    pl_g3_cd = []
    for cd in (5, 10, 15):
        o_t = out_3x["G3_WITH_8PCT_STOP"] if cd == 10 else simulate_full_portfolio(day, by_date, all_dates, day["w_bull_off"], day["w_panic_off"], u_dm_60_120, u_bull_b, u_panic_b, True, 0.08, cd, 0.0030, COST_ETF_3X)
        mt = calc_metrics(o_t["r"].reindex(eval_idx))
        pl_g3_cd.append((f"cd{cd}d" + ("*" if cd == 10 else ""), mt["sh"], mt["ann%"], mt["dd%"]))
    _pl_line("G3 熔断冷却天数", pl_g3_cd)

    log("")
    # ------------------------------------------------------------------
    # 表 5：2014–2023 逐年日历战绩对比（G0 vs G1 vs G2 vs G3，3x 成本）
    # ------------------------------------------------------------------
    log("【表 5 · 2014–2023 逐年日历收益% / 年内最大回撤%（3x 成本）】")
    hdr5 = f"{'年份':<6s} | {'G0_低波标尺':>14s} | {'G1_双动量空窗':>14s} | {'G2_指数重仓':>14s} | {'G2_个股重仓':>14s} | {'G3_个股+8%锁':>14s}"
    log("-" * len(hdr5)); log(hdr5); log("-" * len(hdr5))
    for yr in range(2014, 2024):
        yi = eval_idx[eval_idx.str.startswith(str(yr))]
        cells = []
        for nm, _, _, _, _, _, _ in stage_configs:
            sub = out_3x[nm]["r"].reindex(yi).fillna(0.0)
            nv = (1.0 + sub).cumprod()
            rt = (float(nv.iloc[-1]) - 1.0) * 100.0
            dd = -float((nv / nv.cummax() - 1.0).min()) * 100.0
            cells.append(f"{rt:+5.1f}%/{dd:4.1f}%")
        log(f"{yr:<6d} | " + " | ".join(f"{c:>14s}" for c in cells))
    log("-" * len(hdr5))
    log(f"总耗时: {time.time() - t0:.1f}s | 2024–2026 黑箱状态: 严密封存（0 触碰）")

    rep_path = OUT_DIR / "step14_high_octane_2014_2023.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[SAVED] {rep_path}")


if __name__ == "__main__":
    main()
