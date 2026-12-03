# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 12：空窗期主动超额双赛道同台对决（严格锁死 2014–2023，绝对封存 2024–2026）。

三条防坑底线：
1. 读取市场与个股/ETF 缓存后首行即物理截断 trade_date <= '2023-12-31'，绝不触碰 2024–2026。
2. 恐慌退避门控 CalmGate：复用主地基现成因果 vol_scale = min(1, σ_target / dvol_ewma_8)，
   且当 log(dvol_ewma_8) 的因果 expZ >= +1.0 时自动退避（CalmGate = 0），零新增参数防接飞刀。
3. 单列“真·空窗日（w_beta < 20%）”独立体检 + 拼装总组合对决 + ±30% 参数平原校验。

双赛道 5 组模型（全部 T 收盘信号 -> T+2 收益结算，个股严滤 ST / 上市<60日 / 流动性后50% / T+1 涨跌停与停牌）：
- 赛道 A（股票 3x = 单边 30bp）：
  * M1_QUAL_RES_REV ：PIT(ROE+EP) 前30% 绩优池，15日行业+市值中性残差 Z <= -1.2 选最超跌前30只；每5日检查，持满15日或残差>=0换出
  * M2_RES_FUND_MOM ：120日(跳近10日)行业+市值中性标准化残差动量 + PIT盈余改善(ΔROE/净利同比) 50/50；每20日调仓，前30进/跌出60退
  * M3_STOCK_50_50  ：0.5 × M1 + 0.5 × M2
- 赛道 B（同时打印 ETF 真实 3x = 单边 15bp 与股票同口径 30bp）：
  * E1_SEESAW_LVS20 ：STYLE_LVS20 因果 expZ >= +0.75 切中小盘(中证500 ETF 510500，附全A对照)，其余持红利 ETF(510880)，EMA(5) 防抖
  * E2_DIV_CARRY    ：红利 ETF 站上 200 日线按自身因果波动缩放慢拿，破线退现金（赛道 B 奥卡姆剃刀标尺）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step10_anti_overfit_benchmark_2014_2023 import (  # noqa: E402
    CACHE_V3,
    OUT_DIR,
    VAULT_CUTOFF,
    EVAL_START,
    EVAL_END,
    ERAS,
    build_left_panic_leg,
)
from step10_5_expz_fair_showdown_2014_2023 import (  # noqa: E402
    load_locked_expz_data,
    build_b1_expz,
)

AR50_CACHE = Path(r"F:\Aistock\storage\artifacts\ar50_research\cache")


# ==============================================================================
# 1. 加载封存市场底座 + 构造已封版主地基 w_beta 与 CalmGate
# ==============================================================================
def build_sealed_foundation() -> pd.DataFrame:
    day = load_locked_expz_data()
    assert day.index.max() <= VAULT_CUTOFF, "黑箱违规！"

    # 已封版主地基：B3_B1_LIN1.5_E10 + Rev20（参数彻底冻结，零改动）
    w_trend = build_b1_expz(day, mode="lin", param=1.5, ema_span=10)
    w_rev20 = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")
    day["w_beta"] = (0.7 * w_trend + 0.3 * w_rev20).clip(0.0, 1.0)

    # 恐慌退避门控 CalmGate（零新增参数：高压区 x2_exp >= +1.0 退避至 0，其余按 vol_scale 缩放）
    day["calm_gate"] = day["vol_scale"] * (day["x2_exp"] < 1.0).astype(float)
    day["calm_gate_soft"] = day["vol_scale"]  # 仅作消融对照

    # 空窗主动预算：w_active_idle = min(0.40, 1 - w_beta) * CalmGate
    day["w_idle_budget"] = np.minimum(0.40, 1.0 - day["w_beta"]) * day["calm_gate"]
    day["w_idle_budget_soft"] = np.minimum(0.40, 1.0 - day["w_beta"]) * day["calm_gate_soft"]

    # 风格差 STYLE_LVS20 的因果 expZ（>=500日）
    lvs = day["style_lvs20"]
    day["lvs20_expZ"] = (
        (lvs - lvs.expanding(min_periods=500).mean())
        / lvs.expanding(min_periods=500).std().clip(lower=1e-6)
    ).clip(-3.0, 3.0)

    # 红利 ETF 净值、200日线及因果波动缩放
    div_r = day["etf_div"].fillna(0.0)
    div_nav = (1.0 + div_r).cumprod()
    day["div_nav"] = div_nav.where(day["etf_div"].notna())
    div_vol20 = (day["etf_div"].rolling(20, min_periods=15).std() * np.sqrt(242.0) * 100.0).clip(lower=3.0)
    div_vol_med = div_vol20.expanding(min_periods=200).median()
    day["div_vol_scale"] = (div_vol_med / div_vol20).clip(0.0, 1.0).fillna(1.0)

    # T -> T+2 资产收益（严格截断后计算）
    day["r_div_t2"] = day["etf_div"].shift(-2)
    day["r_zz500_t2"] = day["etf_zz500"].shift(-2)
    return day


# ==============================================================================
# 2. 赛道 B：ETF 品种腿（E1 大小盘/红利跷跷板 + E2 红利慢收息标尺）
# ==============================================================================
def build_track_b_weights(
    day: pd.DataFrame,
    lvs_th: float = 0.75,
    ema_span: int = 5,
    ma_win: int = 200,
    small_asset: str = "zz500",
) -> dict[str, dict[str, pd.Series]]:
    """返回各赛道 B 策略在底层资产上的内部权重字典（总权重 <= 1.0，其余现金）。"""
    # E1：expZ >= +lvs_th 切中小盘，其余持红利，EMA(ema_span) 防抖
    raw_small = (day["lvs20_expZ"] >= lvs_th).astype(float)
    raw_small[day["lvs20_expZ"].isna()] = np.nan
    u_small = raw_small.ewm(span=ema_span, adjust=False).mean().clip(0.0, 1.0)
    u_div = (1.0 - u_small).clip(0.0, 1.0)
    # 若某日 etf_zz500 尚未上市，退回红利
    if small_asset == "zz500":
        no_500 = day["etf_zz500"].isna()
        u_small = u_small.where(~no_500, 0.0)
        u_div = (1.0 - u_small).where(day["etf_div"].notna(), 0.0)

    # E2：红利 ETF 站上自身 ma_win 日线时按自身因果波动缩放慢拿，破线退现金
    div_ma = day["div_nav"].rolling(ma_win, min_periods=ma_win).mean()
    u_e2_div = ((day["div_nav"] > div_ma).astype(float) * day["div_vol_scale"]).where(div_ma.notna(), np.nan)

    return {
        "E1_small": u_small,
        "E1_div": u_div,
        "E2_div": u_e2_div,
    }


def eval_etf_leg_daily(
    day: pd.DataFrame,
    asset_weights: dict[str, pd.Series],
    asset_ret_t2: dict[str, pd.Series],
    outer_scale: pd.Series,
    cost_rate: float,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """计算 ETF 腿在外部预算 outer_scale 下的逐日净收益、换手、总仓位。"""
    gross = pd.Series(0.0, index=day.index)
    turn = pd.Series(0.0, index=day.index)
    tot_w = pd.Series(0.0, index=day.index)
    for k, u in asset_weights.items():
        w_eff = (u.fillna(0.0) * outer_scale.fillna(0.0)).clip(0.0, 1.0)
        gross += w_eff * asset_ret_t2[k].fillna(0.0)
        turn += w_eff.diff().abs().fillna(0.0)
        tot_w += w_eff
    net = gross - turn * cost_rate
    return net, turn, tot_w


# ==============================================================================
# 3. 赛道 A：个股横截面面板加载、FWL 行业+市值中性残差与严苛交易仿真
# ==============================================================================
def load_and_prepare_stock_panel() -> tuple[pd.DataFrame, list[str]]:
    """加载 2013–2023 个股 PIT 面板（物理锁死 <= 2023-12-31），预计算全部横截面信号与可交易标志。"""
    t0 = time.time()
    cols = [
        "code", "name", "industry", "trade_date",
        "open", "high", "low", "close", "prev_close_raw", "volume",
        "listed_days", "circ_mv", "amt_20d_pctile",
        "ret_1d", "ret_10d", "ret_120d",
        "pit_roe_pctile", "pit_ep_pctile", "roe_pct", "net_profit_yoy_pct",
    ]
    df = pd.read_parquet(AR50_CACHE / "ar50_stock_panel_2013_2026_FULL.parquet", columns=cols)
    df["trade_date"] = df["trade_date"].astype(str)
    # 物理黑箱锁死
    df = df.loc[df["trade_date"] <= VAULT_CUTOFF].copy()
    assert df["trade_date"].max() <= VAULT_CUTOFF, "个股面板黑箱违规！"

    df = df.sort_values(["code", "trade_date"]).reset_index(drop=True)
    # 有效池过滤基础字段
    df["is_st"] = df["name"].astype(str).str.contains("ST", case=False, na=False)
    df["r1"] = df["ret_1d"].astype(np.float64).fillna(0.0).clip(-0.22, 0.22)

    # 板别涨跌停阈值（创业板/科创板 2020-08-24 起 20%，其余 10%）
    is_20pct = df["code"].str.slice(0, 3).isin(["300", "301", "688"]) & (df["trade_date"] >= "2020-08-24")
    lim_th = np.where(is_20pct, 0.193, 0.095)
    # 涨停不可买、跌停不可卖（含一字板检查）
    one_word = (df["high"] == df["low"]) & df["high"].notna() & (df["high"] > 0)
    df["hit_up"] = (df["r1"] >= lim_th) | (one_word & (df["r1"] > 0.01))
    df["hit_dn"] = (df["r1"] <= -lim_th) | (one_word & (df["r1"] < -0.01))
    df["suspended"] = df["volume"].fillna(0.0) <= 0.0

    # 按个股计算复权净值、10/15/20日收益、90/120/150日跳近10日动量、60日波动率、PIT ΔROE（全 Cython 向量化）
    df["log_r1"] = np.log1p(df["r1"])
    g = df.groupby("code", sort=False)
    df["log_nav"] = g["log_r1"].cumsum()
    for win in (10, 15, 20):
        df[f"ret_{win}d"] = np.expm1(df["log_nav"] - g["log_nav"].shift(win))
    for win in (90, 120, 150):
        df[f"ret_{win}_skip10"] = np.expm1(g["log_nav"].shift(10) - g["log_nav"].shift(win))
    df["vol_60d"] = g["r1"].rolling(60, min_periods=30).std().reset_index(level=0, drop=True).clip(lower=0.005)
    df["delta_roe_1y"] = df["roe_pct"] - g["roe_pct"].shift(242)

    # 基础可投资池（流动性前50%、非ST、上市>=60日）
    df["in_univ"] = (~df["is_st"]) & (df["listed_days"] >= 60) & (df["amt_20d_pctile"] >= 0.50) & (df["circ_mv"] > 0)
    df["log_mv"] = np.log(df["circ_mv"].clip(lower=1.0))

    # 仅在 in_univ 内部执行精确 FWL（行业固定效应 + log_mv 回归残差）
    def _fwl_neutral_z(col_y: str, div_vol: bool = False) -> pd.Series:
        m = df["in_univ"] & df[col_y].notna() & df["log_mv"].notna()
        sub = df.loc[m, ["trade_date", "industry", col_y, "log_mv", "vol_60d"]].copy()
        y = sub[col_y].astype(np.float64)
        # 缩尾防极端异常值扭曲 OLS（用 Cython quantile + map）
        q_lo = sub["trade_date"].map(y.groupby(sub["trade_date"]).quantile(0.01))
        q_hi = sub["trade_date"].map(y.groupby(sub["trade_date"]).quantile(0.99))
        y = y.clip(q_lo, q_hi)
        sub["y"] = y
        # 1) 行业内去均值（精确等价于行业哑变量投影）
        ind_grp = sub.groupby(["trade_date", "industry"], sort=False)
        yt = sub["y"] - ind_grp["y"].transform("mean")
        xt = sub["log_mv"] - ind_grp["log_mv"].transform("mean")
        # 2) 按日单变量无截距 OLS 去市值
        dt_grp = pd.DataFrame({"td": sub["trade_date"], "xy": yt * xt, "xx": xt * xt})
        beta = dt_grp.groupby("td")["xy"].transform("sum") / dt_grp.groupby("td")["xx"].transform("sum").clip(lower=1e-9)
        resid = yt - beta * xt
        if div_vol:
            resid = resid / sub["vol_60d"].fillna(0.025)
        # 3) 按日横截面 Z-score
        r_mu = resid.groupby(sub["trade_date"]).transform("mean")
        r_sd = resid.groupby(sub["trade_date"]).transform("std").clip(lower=1e-6)
        z = ((resid - r_mu) / r_sd).clip(-4.0, 4.0)
        out = pd.Series(np.nan, index=df.index, dtype=np.float64)
        out.loc[m] = z.to_numpy()
        return out

    for win in (10, 15, 20):
        df[f"z_res{win}"] = _fwl_neutral_z(f"ret_{win}d", div_vol=False)
    for win in (90, 120, 150):
        df[f"z_resmom_{win}"] = _fwl_neutral_z(f"ret_{win}_skip10", div_vol=True)

    # 质量+估值分位（M1 绩优池前30%）
    m_u = df["in_univ"]
    qv_raw = 0.5 * df["pit_roe_pctile"] + 0.5 * df["pit_ep_pctile"]
    df["qv_pct"] = np.nan
    df.loc[m_u, "qv_pct"] = qv_raw.loc[m_u].groupby(df.loc[m_u, "trade_date"]).rank(pct=True)

    # M2 盈余改善分位（PIT ΔROE 1y + 净利同比 50/50；若某项缺则用另一项兜底）
    rk_droe = pd.Series(np.nan, index=df.index)
    rk_npy = pd.Series(np.nan, index=df.index)
    rk_droe.loc[m_u] = df.loc[m_u, "delta_roe_1y"].groupby(df.loc[m_u, "trade_date"]).rank(pct=True)
    rk_npy.loc[m_u] = df.loc[m_u, "net_profit_yoy_pct"].clip(-200, 500).groupby(df.loc[m_u, "trade_date"]).rank(pct=True)
    df["rk_earn_imp"] = pd.concat([rk_droe, rk_npy], axis=1).mean(axis=1)

    for win in (90, 120, 150):
        rk_rm = pd.Series(np.nan, index=df.index)
        rk_rm.loc[m_u] = df.loc[m_u, f"z_resmom_{win}"].groupby(df.loc[m_u, "trade_date"]).rank(pct=True)
        df[f"score_m2_{win}"] = 0.5 * rk_rm + 0.5 * df["rk_earn_imp"]

    all_dates = sorted(df["trade_date"].unique().tolist())
    print(f"[stock_panel] prepared {len(df):,} rows ({all_dates[0]}~{all_dates[-1]}, {len(all_dates)} days) in {time.time()-t0:.1f}s", flush=True)
    return df, all_dates


def build_daily_lookup(df: pd.DataFrame, all_dates: list[str]) -> dict[str, dict]:
    """把面板按日期切成轻量化 dict，供回测引擎高速逐日仿真（严格 T 信号 -> T+1 成交限制 -> T+2 收益）。"""
    t0 = time.time()
    keep = [
        "trade_date", "code", "r1", "hit_up", "hit_dn", "suspended", "in_univ", "qv_pct",
        "z_res10", "z_res15", "z_res20",
        "score_m2_90", "score_m2_120", "score_m2_150",
    ]
    sub = df[keep]
    by_date = {}
    for dt, grp in sub.groupby("trade_date", sort=False):
        codes = grp["code"].to_numpy()
        by_date[dt] = {
            "codes": codes,
            "code_idx": {c: i for i, c in enumerate(codes)},
            "r1": grp["r1"].to_numpy(dtype=np.float64),
            "hit_up": grp["hit_up"].to_numpy(dtype=bool),
            "hit_dn": grp["hit_dn"].to_numpy(dtype=bool),
            "susp": grp["suspended"].to_numpy(dtype=bool),
            "in_univ": grp["in_univ"].to_numpy(dtype=bool),
            "qv_pct": grp["qv_pct"].to_numpy(dtype=np.float64),
            "z_res10": grp["z_res10"].to_numpy(dtype=np.float64),
            "z_res15": grp["z_res15"].to_numpy(dtype=np.float64),
            "z_res20": grp["z_res20"].to_numpy(dtype=np.float64),
            "score_m2_90": grp["score_m2_90"].to_numpy(dtype=np.float64),
            "score_m2_120": grp["score_m2_120"].to_numpy(dtype=np.float64),
            "score_m2_150": grp["score_m2_150"].to_numpy(dtype=np.float64),
        }
    print(f"[lookup] built {len(by_date)} daily slices in {time.time()-t0:.1f}s", flush=True)
    return by_date


def simulate_stock_strategy(
    by_date: dict[str, dict],
    all_dates: list[str],
    outer_scale: pd.Series,
    strategy: str,
    win: int,
    reb_every: int,
    top_n: int = 30,
    exit_rank: int = 60,
    z_thresh: float = -1.2,
    cost_rate: float = 0.003,
) -> dict:
    """严格 T 收盘信号 -> T+1 成交(含涨跌停/停牌拦截) -> T+2 收益结算。
    返回：
    - standalone_net: 腿自身独立（满额 1.0 预算，含涨跌停/停牌）逐日净收益
    - scaled_net: 乘以 outer_scale（如 w_idle_budget）且含内外联动真实换手成本的逐日净收益
    - scaled_turn / standalone_turn / avg_n_held / holdings_by_date（供 M3 精确合并换手）
    """
    n_days = len(all_dates)
    scale_arr = outer_scale.reindex(all_dates).fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)

    # 持仓状态：code -> entry_day_index
    held: dict[str, int] = {}
    # 内部等权目标权重（sum <= 1.0）
    prev_u: dict[str, float] = {}
    prev_w_scaled: dict[str, float] = {}

    st_net = np.zeros(n_days, dtype=np.float64)
    st_turn = np.zeros(n_days, dtype=np.float64)
    sc_net = np.zeros(n_days, dtype=np.float64)
    sc_turn = np.zeros(n_days, dtype=np.float64)
    sc_tot_w = np.zeros(n_days, dtype=np.float64)
    n_held_arr = np.zeros(n_days, dtype=np.float64)
    u_history: list[dict[str, float]] = [{} for _ in range(n_days)]

    # 从 2013-07-01 开始预热建仓，2014-01-01 起已是稳态组合
    start_i = next((i for i, d in enumerate(all_dates) if d >= "2013-07-01"), 120)

    for i in range(start_i, n_days - 2):
        dt_sig = all_dates[i]
        dt_exe = all_dates[i + 1]
        dt_ret = all_dates[i + 2]
        d_sig = by_date[dt_sig]
        d_exe = by_date[dt_exe]
        d_ret = by_date[dt_ret]

        do_reb = ((i - start_i) % reb_every == 0)
        if do_reb:
            if strategy == "M1":
                z_col = f"z_res{win}"
                z_arr = d_sig[z_col]
                # 1) 检查现有持仓是否满 win 天或残差回到 >= 0
                to_drop = []
                for c, ent_i in held.items():
                    days_h = i - ent_i
                    idx_s = d_sig["code_idx"].get(c)
                    z_v = z_arr[idx_s] if idx_s is not None else np.nan
                    want_exit = (days_h >= win) or (np.isfinite(z_v) and z_v >= 0.0)
                    if want_exit:
                        # 检查 T+1 是否停牌或跌停（跌停/停牌则卖不出，被迫留仓）
                        idx_e = d_exe["code_idx"].get(c)
                        if idx_e is not None and (not d_exe["susp"][idx_e]) and (not d_exe["hit_dn"][idx_e]):
                            to_drop.append(c)
                for c in to_drop:
                    del held[c]

                # 2) 补仓至最多 top_n 只：绩优池前30% + z <= z_thresh，按最超跌排序，跳过 T+1 涨停/停牌
                slots = top_n - len(held)
                if slots > 0:
                    cand_m = d_sig["in_univ"] & (d_sig["qv_pct"] >= 0.70) & np.isfinite(z_arr) & (z_arr <= z_thresh)
                    cand_idx = np.flatnonzero(cand_m)
                    if cand_idx.size > 0:
                        order = cand_idx[np.argsort(z_arr[cand_idx])]
                        for ci in order:
                            c = d_sig["codes"][ci]
                            if c in held:
                                continue
                            idx_e = d_exe["code_idx"].get(c)
                            if idx_e is None or d_exe["susp"][idx_e] or d_exe["hit_up"][idx_e]:
                                continue
                            held[c] = i
                            slots -= 1
                            if slots <= 0:
                                break
            elif strategy == "M2":
                sc_col = f"score_m2_{win}"
                sc_arr = d_sig[sc_col]
                valid_m = d_sig["in_univ"] & np.isfinite(sc_arr)
                v_idx = np.flatnonzero(valid_m)
                if v_idx.size >= top_n:
                    order = v_idx[np.argsort(-sc_arr[v_idx])]
                    rank_map = {d_sig["codes"][ci]: rk + 1 for rk, ci in enumerate(order)}
                    # 1) 缓冲带卖出：仅当跌出 exit_rank（或跌出有效池）且 T+1 可卖时换出
                    to_drop = []
                    for c in held:
                        rk = rank_map.get(c, 999999)
                        if rk > exit_rank:
                            idx_e = d_exe["code_idx"].get(c)
                            if idx_e is not None and (not d_exe["susp"][idx_e]) and (not d_exe["hit_dn"][idx_e]):
                                to_drop.append(c)
                    for c in to_drop:
                        del held[c]

                    # 2) 补仓：从前 top_n（若不足则顺延至 exit_rank 内高分股）补满 top_n 只
                    slots = top_n - len(held)
                    if slots > 0:
                        for ci in order[: max(top_n * 2, exit_rank)]:
                            c = d_sig["codes"][ci]
                            if c in held:
                                continue
                            idx_e = d_exe["code_idx"].get(c)
                            if idx_e is None or d_exe["susp"][idx_e] or d_exe["hit_up"][idx_e]:
                                continue
                            held[c] = i
                            slots -= 1
                            if slots <= 0:
                                break
            else:
                raise ValueError(strategy)

        # 构造当日内部等权 u（若 M1 某日超跌股不足 15 只，按 1/15 封顶单票仓位防过度集中）
        n_h = len(held)
        n_held_arr[i] = n_h
        if n_h > 0:
            denom = max(n_h, 15) if strategy == "M1" else n_h
            w_each = 1.0 / denom
            cur_u = {c: w_each for c in held}
        else:
            cur_u = {}
        u_history[i] = cur_u

        # 计算换手与 T+2 收益（独立腿 vs 乘以 outer_scale 的组合腿）
        sc_i = scale_arr[i]
        cur_w_scaled = {c: w * sc_i for c, w in cur_u.items()} if sc_i > 0 else {}

        all_keys_u = set(prev_u.keys()) | set(cur_u.keys())
        t_u = sum(abs(cur_u.get(c, 0.0) - prev_u.get(c, 0.0)) for c in all_keys_u)
        all_keys_s = set(prev_w_scaled.keys()) | set(cur_w_scaled.keys())
        t_s = sum(abs(cur_w_scaled.get(c, 0.0) - prev_w_scaled.get(c, 0.0)) for c in all_keys_s)

        g_u = 0.0
        for c, w in cur_u.items():
            idx_r = d_ret["code_idx"].get(c)
            if idx_r is not None:
                g_u += w * d_ret["r1"][idx_r]

        st_turn[i] = t_u
        st_net[i] = g_u - t_u * cost_rate
        sc_turn[i] = t_s
        sc_net[i] = g_u * sc_i - t_s * cost_rate
        sc_tot_w[i] = sum(cur_w_scaled.values())

        prev_u = cur_u
        prev_w_scaled = cur_w_scaled

    idx = pd.Index(all_dates, name="trade_date")
    return {
        "st_net": pd.Series(st_net, index=idx),
        "st_turn": pd.Series(st_turn, index=idx),
        "sc_net": pd.Series(sc_net, index=idx),
        "sc_turn": pd.Series(sc_turn, index=idx),
        "sc_tot_w": pd.Series(sc_tot_w, index=idx),
        "n_held": pd.Series(n_held_arr, index=idx),
        "u_history": u_history,
    }


def simulate_m3_blend(
    by_date: dict[str, dict],
    all_dates: list[str],
    u_m1: list[dict[str, float]],
    u_m2: list[dict[str, float]],
    outer_scale: pd.Series,
    cost_rate: float = 0.003,
) -> dict:
    """精确合并 0.5*M1 + 0.5*M2 底层个股权重（享受内部买卖对冲省下的真实换手）。"""
    n_days = len(all_dates)
    scale_arr = outer_scale.reindex(all_dates).fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)
    prev_u: dict[str, float] = {}
    prev_s: dict[str, float] = {}
    st_net = np.zeros(n_days)
    st_turn = np.zeros(n_days)
    sc_net = np.zeros(n_days)
    sc_turn = np.zeros(n_days)
    sc_tot_w = np.zeros(n_days)

    for i in range(n_days - 2):
        d_ret = by_date[all_dates[i + 2]]
        u1, u2 = u_m1[i], u_m2[i]
        cur_u: dict[str, float] = {}
        for c, w in u1.items():
            cur_u[c] = cur_u.get(c, 0.0) + 0.5 * w
        for c, w in u2.items():
            cur_u[c] = cur_u.get(c, 0.0) + 0.5 * w
        sc_i = scale_arr[i]
        cur_s = {c: w * sc_i for c, w in cur_u.items()} if sc_i > 0 else {}

        t_u = sum(abs(cur_u.get(c, 0.0) - prev_u.get(c, 0.0)) for c in (set(prev_u) | set(cur_u)))
        t_s = sum(abs(cur_s.get(c, 0.0) - prev_s.get(c, 0.0)) for c in (set(prev_s) | set(cur_s)))
        g_u = 0.0
        for c, w in cur_u.items():
            idx_r = d_ret["code_idx"].get(c)
            if idx_r is not None:
                g_u += w * d_ret["r1"][idx_r]

        st_turn[i] = t_u
        st_net[i] = g_u - t_u * cost_rate
        sc_turn[i] = t_s
        sc_net[i] = g_u * sc_i - t_s * cost_rate
        sc_tot_w[i] = sum(cur_s.values())
        prev_u, prev_s = cur_u, cur_s

    idx = pd.Index(all_dates, name="trade_date")
    return {
        "st_net": pd.Series(st_net, index=idx),
        "st_turn": pd.Series(st_turn, index=idx),
        "sc_net": pd.Series(sc_net, index=idx),
        "sc_turn": pd.Series(sc_turn, index=idx),
        "sc_tot_w": pd.Series(sc_tot_w, index=idx),
    }


# ==============================================================================
# 4. 统一评估器：真·空窗日体检 + 总组合拼装评估
# ==============================================================================
def calc_metrics(r: pd.Series, turn: pd.Series | None = None, avg_w: pd.Series | None = None) -> dict:
    r = r.dropna()
    if len(r) < 20:
        return {"n": len(r), "ann%": 0.0, "dd%": 0.0, "sh": 0.0, "calmar": 0.0, "turn_yr": 0.0, "avg_w%": 0.0, "era_ann": {}, "era_sh": {}}
    nav = (1.0 + r).cumprod()
    yrs = len(r) / 242.0
    ann = (float(nav.iloc[-1]) ** (1.0 / yrs) - 1.0) * 100.0
    dd = -float((nav / nav.cummax() - 1.0).min()) * 100.0
    sd = float(r.std())
    sh = float(r.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else 0.0
    calmar = ann / dd if dd > 1e-6 else 0.0
    t_yr = float(turn.reindex(r.index).fillna(0.0).sum() / yrs) if turn is not None else 0.0
    aw = float(avg_w.reindex(r.index).fillna(0.0).mean() * 100.0) if avg_w is not None else 0.0

    era_ann, era_sh = {}, {}
    for en, elo, ehi in ERAS:
        sub = r.loc[(r.index >= elo) & (r.index <= ehi)]
        if len(sub) < 10:
            era_ann[en], era_sh[en] = 0.0, 0.0
        else:
            nv = (1.0 + sub).cumprod()
            ey = len(sub) / 242.0
            era_ann[en] = (float(nv.iloc[-1]) ** (1.0 / ey) - 1.0) * 100.0
            esd = float(sub.std())
            era_sh[en] = float(sub.mean()) / esd * np.sqrt(242.0) if esd > 1e-12 else 0.0
    return {
        "n": int(len(r)), "ann%": ann, "dd%": dd, "sh": sh, "calmar": calmar,
        "turn_yr": t_yr, "avg_w%": aw, "era_ann": era_ann, "era_sh": era_sh,
    }


def main() -> None:
    t0 = time.time()
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    day = build_sealed_foundation()
    df_st, all_dates = load_and_prepare_stock_panel()
    by_date = build_daily_lookup(df_st, all_dates)

    # 统一有效评估日期索引（2014-01-01 ~ 2023-12-27，末 2 日无 T+2 收益自然剔除）
    eval_mask = (day.index >= EVAL_START) & (day.index <= EVAL_END) & day["w_beta"].notna() & day["r_eq_t2"].notna()
    eval_idx = day.index[eval_mask]
    assert eval_idx.max() <= VAULT_CUTOFF

    # 真·空窗日掩码：w_beta < 20%
    idle_mask = day.loc[eval_idx, "w_beta"] < 0.20
    idle_idx = eval_idx[idle_mask]

    log("=" * 126)
    log("Regime V3.2 · Step 12：空窗期主动超额双赛道同台对决（严格锁死 2014–2023，2024–2026 物理封存）")
    log("=" * 126)
    log(f"评估区间: {eval_idx[0]} ~ {eval_idx[-1]} (N={len(eval_idx)}日) | 真·空窗日(w_beta<20%): {len(idle_idx)}日 ({len(idle_idx)/len(eval_idx)*100:.1f}%)")
    log(f"CalmGate 高压退避占比(x2_exp>=1.0): {(day.loc[eval_idx, 'x2_exp']>=1.0).mean()*100:.1f}% | 封版主地基: B3_B1_LIN1.5_E10+Rev20 (零改动)")
    log("")

    # 主地基纯现金 3x 收益序列
    wb = day["w_beta"].clip(0.0, 1.0)
    wb_turn = wb.diff().abs().fillna(0.0)
    r_base_3x = wb * day["r_eq_t2"] - wb_turn * 0.003

    # ------------------------------------------------------------------
    # 1. 赛道 A：个股横截面 Alpha 腿（M1 / M2 / M3，股票单边 30bp）
    # ------------------------------------------------------------------
    # 满额 CalmGate 尺度（供独立空窗日体检）vs 预算尺度 w_idle_budget（供总组合拼装）
    cg = day["calm_gate"]
    bud = day["w_idle_budget"]

    m1_cg = simulate_stock_strategy(by_date, all_dates, cg, "M1", win=15, reb_every=5, cost_rate=0.003)
    m2_cg = simulate_stock_strategy(by_date, all_dates, cg, "M2", win=120, reb_every=20, cost_rate=0.003)
    m3_cg = simulate_m3_blend(by_date, all_dates, m1_cg["u_history"], m2_cg["u_history"], cg, cost_rate=0.003)

    m1_bud = simulate_stock_strategy(by_date, all_dates, bud, "M1", win=15, reb_every=5, cost_rate=0.003)
    m2_bud = simulate_stock_strategy(by_date, all_dates, bud, "M2", win=120, reb_every=20, cost_rate=0.003)
    m3_bud = simulate_m3_blend(by_date, all_dates, m1_bud["u_history"], m2_bud["u_history"], bud, cost_rate=0.003)

    # 消融备查：不加 CalmGate 高压退避（仅 w_idle_budget_soft）对 M3 回撤的影响
    m3_nogate = simulate_m3_blend(by_date, all_dates, m1_bud["u_history"], m2_bud["u_history"], day["w_idle_budget_soft"], cost_rate=0.003)

    log(f"[info] 个股平均持股数(2014–2023): M1={m1_cg['n_held'].reindex(eval_idx).mean():.1f}只, M2={m2_cg['n_held'].reindex(eval_idx).mean():.1f}只")

    # ------------------------------------------------------------------
    # 2. 赛道 B：ETF 品种腿（E1 跷跷板 / E2 红利慢收息，同时测 15bp & 30bp）
    # ------------------------------------------------------------------
    tb_zz = build_track_b_weights(day, lvs_th=0.75, ema_span=5, ma_win=200, small_asset="zz500")
    tb_ew = build_track_b_weights(day, lvs_th=0.75, ema_span=5, ma_win=200, small_asset="ew")

    ret_map_zz = {"small": day["r_zz500_t2"], "div": day["r_div_t2"]}
    ret_map_ew = {"small": day["r_eq_t2"], "div": day["r_div_t2"]}

    def _run_etf(w_dict, r_map, scale_s, cost):
        return eval_etf_leg_daily(day, w_dict, r_map, scale_s, cost)

    # CalmGate 独立体检版
    e1_zz_15_cg = _run_etf({"small": tb_zz["E1_small"], "div": tb_zz["E1_div"]}, ret_map_zz, cg, 0.0015)
    e1_zz_30_cg = _run_etf({"small": tb_zz["E1_small"], "div": tb_zz["E1_div"]}, ret_map_zz, cg, 0.0030)
    e1_ew_15_cg = _run_etf({"small": tb_ew["E1_small"], "div": tb_ew["E1_div"]}, ret_map_ew, cg, 0.0015)
    e2_15_cg = _run_etf({"div": tb_zz["E2_div"]}, {"div": day["r_div_t2"]}, cg, 0.0015)
    e2_30_cg = _run_etf({"div": tb_zz["E2_div"]}, {"div": day["r_div_t2"]}, cg, 0.0030)

    # 总组合预算版（w_idle_budget <= 40%）
    e1_zz_15_bud = _run_etf({"small": tb_zz["E1_small"], "div": tb_zz["E1_div"]}, ret_map_zz, bud, 0.0015)
    e1_zz_30_bud = _run_etf({"small": tb_zz["E1_small"], "div": tb_zz["E1_div"]}, ret_map_zz, bud, 0.0030)
    e1_ew_15_bud = _run_etf({"small": tb_ew["E1_small"], "div": tb_ew["E1_div"]}, ret_map_ew, bud, 0.0015)
    e2_15_bud = _run_etf({"div": tb_zz["E2_div"]}, {"div": day["r_div_t2"]}, bud, 0.0015)
    e2_30_bud = _run_etf({"div": tb_zz["E2_div"]}, {"div": day["r_div_t2"]}, bud, 0.0030)
    e2_15_nogate = _run_etf({"div": tb_zz["E2_div"]}, {"div": day["r_div_t2"]}, day["w_idle_budget_soft"], 0.0015)

    # ------------------------------------------------------------------
    # 3. 表 1：真·空窗日（w_beta < 20%）独立体检（红线：Sh3x >= 0.55，3个非疯牛时代 >=2/3 正收益）
    # ------------------------------------------------------------------
    idle_rows = [
        ("A·M1_QUAL_RES_REV (30bp)", m1_cg["sc_net"], m1_cg["sc_turn"], m1_cg["sc_tot_w"]),
        ("A·M2_RES_FUND_MOM (30bp)", m2_cg["sc_net"], m2_cg["sc_turn"], m2_cg["sc_tot_w"]),
        ("A·M3_STOCK_50_50  (30bp)", m3_cg["sc_net"], m3_cg["sc_turn"], m3_cg["sc_tot_w"]),
        ("B·E1_SEESAW_500   (15bp)", e1_zz_15_cg[0], e1_zz_15_cg[1], e1_zz_15_cg[2]),
        ("B·E1_SEESAW_500   (30bp)", e1_zz_30_cg[0], e1_zz_30_cg[1], e1_zz_30_cg[2]),
        ("B·E1_SEESAW_EW    (15bp)", e1_ew_15_cg[0], e1_ew_15_cg[1], e1_ew_15_cg[2]),
        ("B·E2_DIV_CARRY    (15bp)", e2_15_cg[0], e2_15_cg[1], e2_15_cg[2]),
        ("B·E2_DIV_CARRY    (30bp)", e2_30_cg[0], e2_30_cg[1], e2_30_cg[2]),
        ("AB·50%M3 + 50%E2  (真费)", 0.5 * m3_cg["sc_net"] + 0.5 * e2_15_cg[0], 0.5 * m3_cg["sc_turn"] + 0.5 * e2_15_cg[1], 0.5 * m3_cg["sc_tot_w"] + 0.5 * e2_15_cg[2]),
        ("AB·50%M3 + 50%E1  (真费)", 0.5 * m3_cg["sc_net"] + 0.5 * e1_zz_15_cg[0], 0.5 * m3_cg["sc_turn"] + 0.5 * e1_zz_15_cg[1], 0.5 * m3_cg["sc_tot_w"] + 0.5 * e1_zz_15_cg[2]),
        ("对照·全A等权(空窗日不动)", day["r_eq_t2"], pd.Series(0.0, index=day.index), pd.Series(1.0, index=day.index)),
    ]

    log("")
    log("【表 1 · 真·空窗日（w_beta < 20%）独立体检表（含 CalmGate 门控，2014–2023）】")
    log("红线：空窗日 Sh3x >= 0.55，且 16–18 / 19–21 / 22–23 三个非疯牛时代至少 2/3 正年化收益")
    hdr1 = f"{'策略名称':<26s} | {'空窗Sh':>6s} | {'空窗年化':>7s} | {'空窗DD':>6s} | {'年换手':>6s} | {'均仓':>5s} | {'14-15':>6s} {'16-18':>6s} {'19-21':>6s} {'22-23':>6s} | 3时代正 | 门禁"
    sep1 = "-" * len(hdr1)
    log(sep1); log(hdr1); log(sep1)
    idle_stats = {}
    for nm, r_s, t_s, w_s in idle_rows:
        st = calc_metrics(r_s.reindex(idle_idx), t_s.reindex(idle_idx), w_s.reindex(idle_idx))
        idle_stats[nm] = st
        pos3 = sum(1 for e in ("16-18", "19-21", "22-23") if st["era_ann"][e] > 0.0)
        ok = "PASS" if (st["sh"] >= 0.55 and pos3 >= 2) else "FAIL"
        log(
            f"{nm:<26s} | {st['sh']:6.3f} | {st['ann%']:6.2f}% | {st['dd%']:5.2f}% | "
            f"{st['turn_yr']:5.1f}x | {st['avg_w%']:4.1f}% | "
            f"{st['era_ann']['14-15']:+5.1f}% {st['era_ann']['16-18']:+5.1f}% "
            f"{st['era_ann']['19-21']:+5.1f}% {st['era_ann']['22-23']:+5.1f}% |  {pos3}/3    | {ok}"
        )
    log(sep1)
    log("")

    # ------------------------------------------------------------------
    # 4. 表 2：拼入已封版主地基（w_beta + min(0.40, 1-w_beta)*CalmGate*Leg）总组合对决
    # ------------------------------------------------------------------
    base_st = calc_metrics(r_base_3x.reindex(eval_idx), wb_turn.reindex(eval_idx), wb.reindex(eval_idx))
    combo_rows = [
        ("BASE 主地基单跑(零空窗腿)", r_base_3x, wb_turn, wb),
        ("BASE + A·M1 错杀回归(30bp)", r_base_3x + m1_bud["sc_net"], wb_turn + m1_bud["sc_turn"], wb + m1_bud["sc_tot_w"]),
        ("BASE + A·M2 残差盈余(30bp)", r_base_3x + m2_bud["sc_net"], wb_turn + m2_bud["sc_turn"], wb + m2_bud["sc_tot_w"]),
        ("BASE + A·M3 个股双剑(30bp)", r_base_3x + m3_bud["sc_net"], wb_turn + m3_bud["sc_turn"], wb + m3_bud["sc_tot_w"]),
        ("BASE + B·E1 跷跷板500(15bp)", r_base_3x + e1_zz_15_bud[0], wb_turn + e1_zz_15_bud[1], wb + e1_zz_15_bud[2]),
        ("BASE + B·E1 跷跷板500(30bp)", r_base_3x + e1_zz_30_bud[0], wb_turn + e1_zz_30_bud[1], wb + e1_zz_30_bud[2]),
        ("BASE + B·E1 跷跷板EW (15bp)", r_base_3x + e1_ew_15_bud[0], wb_turn + e1_ew_15_bud[1], wb + e1_ew_15_bud[2]),
        ("BASE + B·E2 红利慢收(15bp)", r_base_3x + e2_15_bud[0], wb_turn + e2_15_bud[1], wb + e2_15_bud[2]),
        ("BASE + B·E2 红利慢收(30bp)", r_base_3x + e2_30_bud[0], wb_turn + e2_30_bud[1], wb + e2_30_bud[2]),
        ("BASE + AB混搭(50%M3+50%E2)", r_base_3x + 0.5 * m3_bud["sc_net"] + 0.5 * e2_15_bud[0], wb_turn + 0.5 * m3_bud["sc_turn"] + 0.5 * e2_15_bud[1], wb + 0.5 * m3_bud["sc_tot_w"] + 0.5 * e2_15_bud[2]),
        ("BASE + AB混搭(50%M3+50%E1)", r_base_3x + 0.5 * m3_bud["sc_net"] + 0.5 * e1_zz_15_bud[0], wb_turn + 0.5 * m3_bud["sc_turn"] + 0.5 * e1_zz_15_bud[1], wb + 0.5 * m3_bud["sc_tot_w"] + 0.5 * e1_zz_15_bud[2]),
        ("消融·BASE+M3(无高压退避)", r_base_3x + m3_nogate["sc_net"], wb_turn + m3_nogate["sc_turn"], wb + m3_nogate["sc_tot_w"]),
        ("消融·BASE+E2(无高压退避)", r_base_3x + e2_15_nogate[0], wb_turn + e2_15_nogate[1], wb + e2_15_nogate[2]),
    ]

    log("【表 2 · 拼装已封版主地基总组合对决表（2014–2023，空窗预算上限 40%，纯现金兜底）】")
    log("红线：总回撤放大 ΔDD <= +3.0%，同时显著抬升总组合 Sh3x 与年化净收益")
    hdr2 = f"{'组合名称':<26s} | {'Sh3x':>6s} | {'ΔSh':>6s} | {'年化3x':>7s} | {'ΔAnn':>6s} | {'DD3x':>6s} | {'ΔDD':>6s} | {'Calm':>4s} | {'换手':>5s} | {'均仓':>5s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} | 回撤门"
    sep2 = "-" * len(hdr2)
    log(sep2); log(hdr2); log(sep2)
    combo_stats = {}
    for nm, r_s, t_s, w_s in combo_rows:
        st = calc_metrics(r_s.reindex(eval_idx), t_s.reindex(eval_idx), w_s.reindex(eval_idx))
        combo_stats[nm] = st
        dsh = st["sh"] - base_st["sh"]
        dan = st["ann%"] - base_st["ann%"]
        ddd = st["dd%"] - base_st["dd%"]
        dd_ok = "PASS" if ddd <= 3.0 else "FAIL"
        log(
            f"{nm:<26s} | {st['sh']:6.3f} | {dsh:+6.3f} | {st['ann%']:6.2f}% | {dan:+5.2f}% | "
            f"{st['dd%']:5.2f}% | {ddd:+5.2f}% | {st['calmar']:4.2f} | {st['turn_yr']:4.1f}x | {st['avg_w%']:4.1f}% | "
            f"{st['era_sh']['14-15']:5.2f} {st['era_sh']['16-18']:5.2f} {st['era_sh']['19-21']:5.2f} {st['era_sh']['22-23']:5.2f} | {dd_ok}"
        )
    log(sep2)
    log("")

    # ------------------------------------------------------------------
    # 5. 表 3：参数平原检验（窗口 ±30%，红线：夏普波动 < 15%）
    # ------------------------------------------------------------------
    log("【表 3 · 参数平原检验（空窗日 Sh3x，窗口 ±30%，红线：相对中心点最大波动 < 15%）】")
    log("-" * 96)

    def _check_pl(name: str, items: list[tuple[str, float, float, float]]) -> None:
        # items: [(label, sh, ann, dd), ...] 中间项为基准
        mid_sh = items[len(items) // 2][1]
        diffs = [abs(x[1] - mid_sh) / max(abs(mid_sh), 1e-6) * 100.0 for x in items]
        mx = max(diffs)
        verd = "PASS" if mx < 15.0 else "FAIL(>15%)"
        s_str = " | ".join(f"{lb}: Sh={sh:.3f} (Ann={an:+.1f}%, DD={dd:.1f}%)" for lb, sh, an, dd in items)
        log(f"  {name:<16s} | {s_str}")
        log(f"    -> 相对中心最大偏离: {mx:.1f}% | 平原门禁(<15%): {verd}")

    # M1 窗口 10 / 15 / 20 日（±33%）
    m1_10 = simulate_stock_strategy(by_date, all_dates, cg, "M1", win=10, reb_every=5, cost_rate=0.003)
    m1_20 = simulate_stock_strategy(by_date, all_dates, cg, "M1", win=20, reb_every=5, cost_rate=0.003)
    _check_pl("M1 残差回看/持有", [
        ("10d", calc_metrics(m1_10["sc_net"].reindex(idle_idx))["sh"], calc_metrics(m1_10["sc_net"].reindex(idle_idx))["ann%"], calc_metrics(m1_10["sc_net"].reindex(idle_idx))["dd%"]),
        ("15d*", idle_stats["A·M1_QUAL_RES_REV (30bp)"]["sh"], idle_stats["A·M1_QUAL_RES_REV (30bp)"]["ann%"], idle_stats["A·M1_QUAL_RES_REV (30bp)"]["dd%"]),
        ("20d", calc_metrics(m1_20["sc_net"].reindex(idle_idx))["sh"], calc_metrics(m1_20["sc_net"].reindex(idle_idx))["ann%"], calc_metrics(m1_20["sc_net"].reindex(idle_idx))["dd%"]),
    ])

    # M2 窗口 (90d, reb15) / (120d, reb20) / (150d, reb25)（±25%）
    m2_90 = simulate_stock_strategy(by_date, all_dates, cg, "M2", win=90, reb_every=15, cost_rate=0.003)
    m2_150 = simulate_stock_strategy(by_date, all_dates, cg, "M2", win=150, reb_every=25, cost_rate=0.003)
    _check_pl("M2 动量窗/调仓", [
        ("90d/15d", calc_metrics(m2_90["sc_net"].reindex(idle_idx))["sh"], calc_metrics(m2_90["sc_net"].reindex(idle_idx))["ann%"], calc_metrics(m2_90["sc_net"].reindex(idle_idx))["dd%"]),
        ("120d/20d*", idle_stats["A·M2_RES_FUND_MOM (30bp)"]["sh"], idle_stats["A·M2_RES_FUND_MOM (30bp)"]["ann%"], idle_stats["A·M2_RES_FUND_MOM (30bp)"]["dd%"]),
        ("150d/25d", calc_metrics(m2_150["sc_net"].reindex(idle_idx))["sh"], calc_metrics(m2_150["sc_net"].reindex(idle_idx))["ann%"], calc_metrics(m2_150["sc_net"].reindex(idle_idx))["dd%"]),
    ])

    # E1 阈值 0.50 / 0.75 / 1.00（±33%）
    e1_pl = []
    for th in (0.50, 0.75, 1.00):
        tb_t = build_track_b_weights(day, lvs_th=th, ema_span=5, ma_win=200, small_asset="zz500")
        net_t, _, _ = _run_etf({"small": tb_t["E1_small"], "div": tb_t["E1_div"]}, ret_map_zz, cg, 0.0015)
        st_t = calc_metrics(net_t.reindex(idle_idx))
        e1_pl.append((f"th={th:.2f}" + ("*" if th == 0.75 else ""), st_t["sh"], st_t["ann%"], st_t["dd%"]))
    _check_pl("E1 跷跷板阈值", e1_pl)

    # E2 均线 140 / 200 / 260（±30%）
    e2_pl = []
    for mw in (140, 200, 260):
        tb_t = build_track_b_weights(day, lvs_th=0.75, ema_span=5, ma_win=mw, small_asset="zz500")
        net_t, _, _ = _run_etf({"div": tb_t["E2_div"]}, {"div": day["r_div_t2"]}, cg, 0.0015)
        st_t = calc_metrics(net_t.reindex(idle_idx))
        e2_pl.append((f"MA{mw}" + ("*" if mw == 200 else ""), st_t["sh"], st_t["ann%"], st_t["dd%"]))
    _check_pl("E2 红利均线窗", e2_pl)
    log("")

    # ------------------------------------------------------------------
    # 6. 表 4：真·空窗日日收益相关性矩阵（检验赛道 A 与赛道 B 互补性）
    # ------------------------------------------------------------------
    corr_df = pd.DataFrame({
        "M1_Rev": m1_cg["sc_net"].reindex(idle_idx),
        "M2_Mom": m2_cg["sc_net"].reindex(idle_idx),
        "M3_Stk": m3_cg["sc_net"].reindex(idle_idx),
        "E1_500": e1_zz_15_cg[0].reindex(idle_idx),
        "E2_Div": e2_15_cg[0].reindex(idle_idx),
    }).corr()
    log("【表 4 · 真·空窗日收益相关性矩阵（检验赛道 A 内部与 AB 跨赛道互补性）】")
    log(corr_df.round(3).to_string())
    log("")
    log(f"总耗时: {time.time() - t0:.1f}s | 2024–2026 黑箱状态: 严密封存（0 触碰）")

    rep_path = OUT_DIR / "step12_idle_alpha_dual_track_2014_2023.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[SAVED] {rep_path}")


if __name__ == "__main__":
    main()
