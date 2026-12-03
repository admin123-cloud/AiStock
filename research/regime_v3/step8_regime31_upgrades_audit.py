# -*- coding: utf-8 -*-
"""Regime V3.1 · Step 8：针对问题 2 / 3 / 5 / 6 的四大定向升级单项消融验真（纯离线只读，零接入老 AR 腿）。

四项独立消融（全部严格 T 日收盘可知 -> T+2 执行，零未来函数）：
- Upgrade A（问题 5）：月度/季度滚动热启动拟合（MONTHLY_WARM / QUARTERLY_WARM） vs 年度拟合（ANNUAL）
- Upgrade B（问题 3）：顶部右侧滞后治理对比：
    B0 原版(enter=2, exit=2) vs B1 非对称快退(enter_bull=2, exit_bull=1) vs B2 连续后验概率软控仓 vs B3 仅主升高位失速预警
- Upgrade C（问题 2）：大盘蓝筹/红利独立趋势通道（LARGE_CLIMATE），检验非全A主升期能否精准接住 16-17 与 19-21 大盘牛
- Upgrade D（问题 6）：外部跨资产气候雷达（4 盏独立交通灯：大盘红利 / 利率债 / 黄金 / 纳指 + 现金兜底），检验 2014~2026 零拟合防守路由增益
"""
from __future__ import annotations

import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
OUT_DIR.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step2_macro_regime_audit import apply_confirm, regime_health  # noqa: E402
from step4_verify_revised_foundation import semantic_prior_backtest  # noqa: E402
from export_timeline_data import STATE_ORDER, _hmm_forward_probs  # noqa: E402


def fit_diag_hmm_warm(
    X: np.ndarray,
    K: int = 4,
    n_iter: int = 35,
    init_params: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """支持热启动的确定性对角高斯 HMM。"""
    T, D = X.shape
    if init_params is not None:
        pi, A, means, vars_ = [p.copy() for p in init_params]
        vars_ = np.maximum(vars_, 0.10)
    else:
        score = X[:, 0] - X[:, 1] + 0.5 * X[:, 2]
        qs = np.quantile(score, np.linspace(0.12, 0.88, K))
        means = np.zeros((K, D))
        vars_ = np.ones((K, D))
        for k in range(K):
            idx = np.argsort(np.abs(score - qs[k]))[: max(20, T // (K * 2))]
            means[k] = X[idx].mean(axis=0)
            vars_[k] = np.maximum(X[idx].var(axis=0), 0.15)
        pi = np.full(K, 1.0 / K)
        A = np.full((K, K), 0.05 / (K - 1))
        np.fill_diagonal(A, 0.95)

    def _emit_prob(Xm: np.ndarray) -> np.ndarray:
        diff = Xm[:, None, :] - means[None, :, :]
        logB = -0.5 * np.sum(np.log(2.0 * np.pi * vars_[None, :, :]) + (diff ** 2) / vars_[None, :, :], axis=2)
        logB -= logB.max(axis=1, keepdims=True)
        return np.maximum(np.exp(logB), 1e-300)

    for _ in range(n_iter):
        B = _emit_prob(X)
        # Scaled Forward-Backward（与对数空间完全等价，且 xi_sum 全向量化，提速 20x）
        alpha = np.zeros((T, K))
        scales = np.zeros(T)
        a = pi * B[0]
        s = a.sum() + 1e-300
        alpha[0] = a / s
        scales[0] = s
        for t in range(1, T):
            a = (alpha[t - 1] @ A) * B[t]
            s = a.sum() + 1e-300
            alpha[t] = a / s
            scales[t] = s
        beta = np.ones((T, K))
        for t in range(T - 2, -1, -1):
            b = A @ (B[t + 1] * beta[t + 1])
            beta[t] = b / (scales[t + 1] + 1e-300)
        gamma = alpha * beta
        gamma /= gamma.sum(axis=1, keepdims=True) + 1e-300
        # 向量化 xi_sum：等价于逐日累加 alpha[t,i]*A[i,j]*B[t+1,j]*beta[t+1,j]/scales[t+1]
        xi_sum = A * (alpha[:-1].T @ ((B[1:] * beta[1:]) / (scales[1:, None] + 1e-300)))
        pi = np.maximum(gamma[0], 1e-4); pi /= pi.sum()
        A = xi_sum + 0.5
        A /= A.sum(axis=1, keepdims=True)
        nk = gamma.sum(axis=0) + 1e-6
        means = (gamma.T @ X) / nk[:, None]
        for k in range(K):
            diff = X - means[k]
            vars_[k] = np.maximum((gamma[:, k][:, None] * (diff ** 2)).sum(axis=0) / nk[k], 0.10)
    return pi, A, means, vars_


def _map_centroids(means: np.ndarray, mu: np.ndarray, sd: np.ndarray) -> tuple[dict[int, str], bool]:
    p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
    rem = [k for k in range(4) if k != p_idx]
    b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
    rem = [k for k in rem if k != b_idx]
    rem_sorted = sorted(rem, key=lambda k: means[k, 3])
    g_idx, c_idx = rem_sorted[0], rem_sorted[1]
    nmap = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}
    raw_m = means * sd + mu
    ok = (raw_m[b_idx, 0] > 0.0) and (raw_m[b_idx, 2] > 55.0) and (raw_m[p_idx, 0] < 0.0) and (raw_m[p_idx, 1] > 18.0)
    return nmap, ok


def run_hmm_refit(day: pd.DataFrame, freq: str = "Y", window_days: int = 1210, warm: bool = True) -> tuple[pd.DataFrame, dict]:
    """严格因果滚动重拟合 HMM：freq='Y'(年度) / 'Q'(季度) / 'M'(月度)，支持热启动与质心门禁。"""
    feat_cols = ["ew_mom20", "dvol_ewma_8", "breadth20", "breadth60"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    all_dates = day.index[valid_mask]
    X_all_raw = df.loc[all_dates].to_numpy(dtype=np.float64)
    date_to_pos = {dt: i for i, dt in enumerate(all_dates)}

    # 按周期分桶（仅从 2013-01 起输出测试期）
    test_dates = [dt for dt in all_dates if dt >= "2013-01-01"]
    if freq == "Y":
        keys = [dt[:4] for dt in test_dates]
    elif freq == "Q":
        keys = [f"{dt[:4]}Q{(int(dt[5:7])-1)//3 + 1}" for dt in test_dates]
    elif freq == "M":
        keys = [dt[:7] for dt in test_dates]
    else:
        raise ValueError(freq)

    # 收集每个周期的首末位置
    blocks = []
    cur_k, start_i = keys[0], 0
    for i, k in enumerate(keys):
        if k != cur_k:
            blocks.append((cur_k, test_dates[start_i], test_dates[i - 1]))
            cur_k, start_i = k, i
    blocks.append((cur_k, test_dates[start_i], test_dates[-1]))

    prob_df = pd.DataFrame(np.nan, index=day.index, columns=[f"p_{s}" for s in STATE_ORDER])
    raw_state = pd.Series(None, index=day.index, dtype=object)

    prev_params = None  # 标准化前的真实空间参数，用于热启动映射与平滑度量
    prev_raw_means_by_name = None
    centroid_drifts = []
    boundary_jumps = 0
    sanity_fails = 0
    last_prob_vec = None  # 跨期连续传递前一日后验概率（消除跨月/跨年冷重置跳变！）

    for bk, d_start, d_end in blocks:
        pos_s = date_to_pos[d_start]
        pos_e = date_to_pos[d_end]
        tr_lo = max(0, pos_s - window_days)
        if pos_s - tr_lo < 400:
            continue
        Xtr_raw = X_all_raw[tr_lo:pos_s]
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)

        # 热启动：把上一期按状态名排好的真实质心重新标准化到本期坐标系
        init_p = None
        if warm and prev_params is not None:
            p_pi, p_A, p_rm, p_rv = prev_params
            m_std = np.clip((p_rm - mu) / sd, -4.0, 4.0)
            v_std = np.maximum(p_rv / (sd ** 2), 0.12)
            init_p = (p_pi, p_A, m_std, v_std)

        pi, A, means, vars_ = fit_diag_hmm_warm(Xtr, K=4, n_iter=(12 if init_p is not None else 35), init_params=init_p)
        nmap, ok = _map_centroids(means, mu, sd)
        if not ok:
            sanity_fails += 1
            if prev_params is not None:
                # 门禁不通过：冻结沿用上期参数！
                p_pi, p_A, p_rm, p_rv = prev_params
                means = np.clip((p_rm - mu) / sd, -4.0, 4.0)
                vars_ = np.maximum(p_rv / (sd ** 2), 0.10)
                pi, A = p_pi.copy(), p_A.copy()
                nmap, _ = _map_centroids(means, mu, sd)

        # 按固定 STATE_ORDER 重排参数，方便跨月连续传递 last_prob_vec 与热启动
        inv_map = {nm: k_id for k_id, nm in nmap.items()}
        perm = [inv_map[nm] for nm in STATE_ORDER]
        pi_ord = pi[perm]
        A_ord = A[np.ix_(perm, perm)]
        m_ord = means[perm]
        v_ord = vars_[perm]
        raw_m_ord = m_ord * sd + mu
        raw_v_ord = v_ord * (sd ** 2)

        if prev_raw_means_by_name is not None:
            # 衡量重拟合瞬间 4 态质心平均相对漂移（%）
            drift = float(np.mean(np.abs(raw_m_ord - prev_raw_means_by_name) / (sd[None, :] + 1e-6)))
            centroid_drifts.append(drift)
        prev_raw_means_by_name = raw_m_ord.copy()
        prev_params = (pi_ord.copy(), A_ord.copy(), raw_m_ord.copy(), raw_v_ord.copy())

        # 测试块严格前向滤波：若已有上期最后一天后验概率，直接作为先验无缝衔接（消除重置跳变！）
        Xte = np.clip((X_all_raw[pos_s : pos_e + 1] - mu) / sd, -4.0, 4.0)
        if last_prob_vec is not None:
            # 用前一日概率经转移矩阵推一步作为本期首日先验
            prior0 = last_prob_vec @ A_ord
            prior0 = np.maximum(prior0, 1e-6); prior0 /= prior0.sum()
            probs_te = _hmm_forward_probs(Xte, prior0, A_ord, m_ord, v_ord)
            if int(np.argmax(probs_te[0])) != int(np.argmax(last_prob_vec)):
                boundary_jumps += 1
        else:
            warm_lo = max(tr_lo, pos_s - 242)
            Xev = np.clip((X_all_raw[warm_lo : pos_e + 1] - mu) / sd, -4.0, 4.0)
            probs_ev = _hmm_forward_probs(Xev, pi_ord, A_ord, m_ord, v_ord)
            probs_te = probs_ev[pos_s - warm_lo :]

        last_prob_vec = probs_te[-1].copy()
        te_idx = all_dates[pos_s : pos_e + 1]
        for j, nm in enumerate(STATE_ORDER):
            prob_df.loc[te_idx, f"p_{nm}"] = probs_te[:, j]
        raw_state.loc[te_idx] = [STATE_ORDER[int(k)] for k in np.argmax(probs_te, axis=1)]

    prob_df["raw_state"] = raw_state
    prob_df["conf2"] = pd.Series(apply_confirm(raw_state.tolist(), confirm=2), index=day.index)
    # B1：非对称确认（进 THRUST_BULL 需连续 2 天，退出 THRUST_BULL 仅需 1 天，其余 confirm=2）
    asym = []
    cur, cand, cnt = None, None, 0
    for v in raw_state.tolist():
        if v is None:
            asym.append(None); continue
        if cur is None:
            cur = v; asym.append(cur); continue
        if v == cur:
            cand, cnt = None, 0; asym.append(cur); continue
        req = 1 if (cur == "THRUST_BULL" and v != "THRUST_BULL") else 2
        if req <= 1:
            cur, cand, cnt = v, None, 0
        else:
            if v == cand:
                cnt += 1
            else:
                cand, cnt = v, 1
            if cnt >= req:
                cur, cand, cnt = v, None, 0
        asym.append(cur)
    prob_df["asym_exit1"] = pd.Series(asym, index=day.index)

    meta = {
        "n_refits": len(blocks),
        "sanity_fails": sanity_fails,
        "boundary_jumps": boundary_jumps,
        "boundary_jump_rate%": 100.0 * boundary_jumps / max(1, len(blocks) - 1),
        "med_centroid_drift_sd": float(np.median(centroid_drifts)) if centroid_drifts else 0.0,
        "max_centroid_drift_sd": float(np.max(centroid_drifts)) if centroid_drifts else 0.0,
    }
    return prob_df, meta


def eval_weight_curve(day: pd.DataFrame, w_eq: pd.Series, def_ret: pd.Series, lo: str = "2014-01-01", hi: str = "2026-11-27", cost: float = 0.001) -> dict:
    """给定每日 T 收盘权益权重 w_eq ∈ [0,1]（其余配 def_ret），按 T->T+2 结算净值与换手。"""
    m = (day.index >= lo) & (day.index < hi) & w_eq.notna()
    w = w_eq.loc[m].clip(0.0, 1.0)
    r_eq = day["ew_r1"].shift(-2).reindex(w.index).fillna(0.0)
    r_def = def_ret.shift(-2).reindex(w.index).fillna(0.0)
    gross = w * r_eq + (1.0 - w) * r_def
    turn = w.diff().abs().fillna(0.0)

    def _calc(c_rate: float, sub: pd.Series | None = None):
        r = gross - turn * c_rate * 2.0
        if sub is not None:
            r = r[sub]
        nav = (1.0 + r).cumprod()
        yrs = len(r) / 242.0
        ann = (nav.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
        dd = -(nav / nav.cummax() - 1.0).min() * 100.0
        sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0
        return ann, dd, sh

    a1, d1, s1 = _calc(cost)
    _, _, s3 = _calc(cost * 3)
    _, _, s14 = _calc(cost, w.index < "2020-01-01")
    _, _, s20 = _calc(cost, w.index >= "2020-01-01")
    _, _, s22 = _calc(cost, w.index >= "2022-01-01")
    _, _, sex = _calc(cost, ~w.index.str.startswith("2025"))
    return {
        "ann%": a1, "dd%": d1, "sh": s1, "sh3x": s3,
        "sh14-19": s14, "sh20-26": s20, "sh22-26": s22, "sh_ex25": sex,
        "turn/yr": float(turn.sum() / (len(w) / 242.0)),
        "avg_w": float(w.mean()),
    }


def eval_multi_asset_climate(day: pd.DataFrame, macro: pd.Series, mode: str = "ma60", weight_scheme: str = "inv_vol", cost: float = 0.001) -> tuple[dict, pd.DataFrame]:
    """Upgrade C + D：检验外部 4 支柱气候雷达（大盘红利 / 利率债 / 黄金 / 纳指 + 现金）在非主升期的零拟合路由效果。"""
    # 构造 4 个外部支柱的净值与严格 T 收盘气候灯
    rf_daily = (1.02) ** (1.0 / 242.0) - 1.0
    cols = {
        "LARGE": day["etf_hs300"],   # 沪深300 ETF (510300)
        "DIV": day["etf_div"],       # 红利 ETF (510880)
        "BOND": day["etf_bond"],     # 国债 (511010->511260)
        "GOLD": day["etf_gold"],     # 黄金 (518880)
        "NDX": day["etf_ndx"],       # 纳指 (513100)
    }
    green = {}
    vol = {}
    asset_stats = []
    for nm, ret in cols.items():
        nav = (1.0 + ret.fillna(0.0)).cumprod()
        valid = ret.notna()
        ma20 = nav.rolling(20).mean()
        ma60 = nav.rolling(60).mean()
        mom60 = nav.pct_change(60)
        v20 = (ret.rolling(20).std() * np.sqrt(242)).clip(lower=0.03)
        if mode == "ma60":
            g = valid & (nav > ma60) & (mom60 > 0)
        elif mode == "dual_ma":
            g = valid & (nav > ma20) & (nav > ma60)
        elif mode == "ma20":
            g = valid & (nav > ma20) & (nav.pct_change(20) > 0)
        else:
            raise ValueError(mode)
        green[nm] = g
        vol[nm] = v20

        # 单资产气候灯区分度审计（2014~2026，T->T+2）
        m_ev = (day.index >= "2014-01-01") & (day.index < "2026-11-27") & valid
        fwd = ret.shift(-2)
        r_on = fwd[m_ev & g].dropna()
        r_off = fwd[m_ev & (~g)].dropna()
        asset_stats.append({
            "asset": nm,
            "green%": 100.0 * g[m_ev].mean(),
            "ann_GREEN%": r_on.mean() * 242 * 100.0 if len(r_on) else np.nan,
            "sh_GREEN": r_on.mean() / r_on.std() * np.sqrt(242) if len(r_on) and r_on.std() > 0 else np.nan,
            "ann_RED%": r_off.mean() * 242 * 100.0 if len(r_off) else np.nan,
            "sh_RED": r_off.mean() / r_off.std() * np.sqrt(242) if len(r_off) and r_off.std() > 0 else np.nan,
        })

    # 构建每日目标权重（T 收盘决策 -> T+2 收益）
    # 4 支柱防守候选：LARGE_DIV(=DIV 或 HS300), BOND, GOLD, NDX + CASH
    lo, hi = "2014-01-01", "2026-11-27"
    idx = day.index[(day.index >= lo) & (day.index < hi) & macro.notna()]
    assets_all = ["EW", "LARGE", "DIV", "BOND", "GOLD", "NDX", "CASH"]
    fwd_map = {
        "EW": day["ew_r1"].shift(-2),
        "LARGE": day["etf_hs300"].shift(-2),
        "DIV": day["etf_div"].shift(-2),
        "BOND": day["etf_bond"].shift(-2),
        "GOLD": day["etf_gold"].shift(-2),
        "NDX": day["etf_ndx"].shift(-2),
        "CASH": pd.Series(rf_daily, index=day.index),
    }

    W = pd.DataFrame(0.0, index=idx, columns=assets_all)
    for dt in idx:
        reg = macro.loc[dt]
        if reg == "THRUST_BULL":
            W.at[dt, "EW"] = 1.0
        else:
            # 非全A主升：外部气候雷达指路！
            # STRESS_PANIC 期不碰 A 股大盘/红利，只看 BOND / GOLD / NDX；CALM_CHOP / BEAR_GRIND 允许大盘红利接棒（解决 Problem 2！）
            cands = ["BOND", "GOLD", "NDX"] if reg == "STRESS_PANIC" else ["LARGE", "DIV", "BOND", "GOLD", "NDX"]
            on_cands = [c for c in cands if bool(green[c].loc[dt])]
            if not on_cands:
                W.at[dt, "CASH"] = 1.0
            elif weight_scheme == "eq":
                for c in on_cands:
                    W.at[dt, c] = 1.0 / len(on_cands)
            elif weight_scheme == "inv_vol":
                # 逆波动率风险平价（BOND 波动低权重高、NDX/LARGE 波动高权重受控，避免高波单一资产主导回撤）
                invs = {c: 1.0 / max(0.03, float(vol[c].loc[dt])) for c in on_cands}
                tot = sum(invs.values())
                for c in on_cands:
                    W.at[dt, c] = invs[c] / tot
            elif weight_scheme == "cap_eq":
                # 均分，但给 BOND 固定防洪底仓或按最多 30% 单权益封顶，其余泊 BOND/CASH
                w_each = min(0.30, 1.0 / len(on_cands))
                used = 0.0
                for c in on_cands:
                    W.at[dt, c] = w_each; used += w_each
                rem = max(0.0, 1.0 - used)
                if rem > 1e-6:
                    if bool(green["BOND"].loc[dt]):
                        W.at[dt, "BOND"] += rem
                    else:
                        W.at[dt, "CASH"] += rem

    fwd_df = pd.DataFrame({k: v.reindex(idx).fillna(0.0) for k, v in fwd_map.items()})
    gross = (W * fwd_df).sum(axis=1)
    turn = W.diff().abs().sum(axis=1).fillna(0.0) / 2.0  # 单边换手（全仓换一次 = 1.0）

    def _calc(c_rate: float, sub: pd.Series | None = None):
        r = gross - turn * c_rate * 2.0
        if sub is not None:
            r = r[sub]
        nav = (1.0 + r).cumprod()
        yrs = len(r) / 242.0
        ann = (nav.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
        dd = -(nav / nav.cummax() - 1.0).min() * 100.0
        sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0
        return ann, dd, sh

    a1, d1, s1 = _calc(cost)
    _, _, s3 = _calc(cost * 3)
    _, _, s14 = _calc(cost, idx < "2020-01-01")
    _, _, s20 = _calc(cost, idx >= "2020-01-01")
    _, _, s22 = _calc(cost, idx >= "2022-01-01")
    _, _, sex = _calc(cost, ~idx.str.startswith("2025"))
    # 分关键年份收益（检查 16-17、19-21、22、24-26）
    r_net = gross - turn * cost * 2.0
    yr_rets = {}
    for y in ["2015", "2016", "2017", "2018", "2019", "2020", "2021", "2022", "2023", "2024", "2025", "2026"]:
        ry = r_net[r_net.index.str.startswith(y)]
        yr_rets[y] = round(float(((1 + ry).prod() - 1) * 100.0), 1) if len(ry) else np.nan

    res = {
        "ann%": a1, "dd%": d1, "sh": s1, "sh3x": s3,
        "sh14-19": s14, "sh20-26": s20, "sh22-26": s22, "sh_ex25": sex,
        "turn/yr": float(turn.sum() / (len(idx) / 242.0)),
        "yr_rets": yr_rets,
    }
    return res, pd.DataFrame(asset_stats).set_index("asset")


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    neg_r2 = np.minimum(day["ew_r1"], 0.0) ** 2
    day["dvol_ewma_8"] = np.sqrt(neg_r2.ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242) * 100.0
    def_mix = (day["etf_bond"].fillna(0) + day["etf_gold"].fillna(0) + day["etf_ndx"].fillna(0)) / 3.0

    rep = []
    # ===================== UPGRADE A: 月度 vs 季度 vs 年度重拟合 =====================
    rep.append("=== UPGRADE A（问题 5）：月度/季度滚动热启动拟合 vs 年度拟合（5年窗 EWMA8） ===")
    models = {}
    meta_rows = []
    sem_rows = []
    for name, freq, warm in [
        ("ANNUAL_COLD", "Y", False),
        ("ANNUAL_WARM", "Y", True),
        ("QUARTERLY_WARM", "Q", True),
        ("MONTHLY_WARM", "M", True),
        ("MONTHLY_COLD", "M", False),
    ]:
        pdf, meta = run_hmm_refit(day, freq=freq, window_days=1210, warm=warm)
        models[name] = pdf
        h = regime_health(day, pdf["conf2"], "2013-01-01", "2026-11-27")
        meta_rows.append({"model": name, **meta, "sw_yr": h["sw_yr"], "frag%": h["frag_le2%"], "eta_rv": h["eta2_rv20"], "eta_ret": h["eta2_ret20"]})
        w_bull = (pdf["conf2"] == "THRUST_BULL").astype(float)
        r_b = eval_weight_curve(day, w_bull, day["etf_bond"])
        r_d = eval_weight_curve(day, w_bull, def_mix)
        sem_rows.append({"tag": f"{name}_Bond", **r_b})
        sem_rows.append({"tag": f"{name}_DefMix", **r_d})
    rep.append(pd.DataFrame(meta_rows).set_index("model").round(3).to_string())
    rep.append("\n零拟合语义配置对比（2014~2026）：")
    rep.append(pd.DataFrame(sem_rows).set_index("tag").round(3).to_string())

    # 选月度热启动作为后续 Upgrade B/C/D 主底座（并同时对比年度版确保一致）
    m_pdf = models["MONTHLY_WARM"]
    a_pdf = models["ANNUAL_COLD"]

    # ===================== UPGRADE B: 顶部滞后治理 =====================
    rep.append("\n=== UPGRADE B（问题 3）：顶部右侧滞后治理对比（在 MONTHLY_WARM 与 ANNUAL_COLD 上同测） ===")
    b_rows = []
    for base_nm, pdf in [("ANNUAL", a_pdf), ("MONTHLY", m_pdf)]:
        # B0: 对称 confirm=2
        w0 = (pdf["conf2"] == "THRUST_BULL").astype(float)
        # B1: 非对称快退（进=2，退=1）
        w1 = (pdf["asym_exit1"] == "THRUST_BULL").astype(float)
        # B2: 连续后验概率软控仓 p_THRUST_BULL（天然平滑减仓！）
        w2 = pdf["p_THRUST_BULL"].clip(0.0, 1.0)
        # B2b: 截断噪声后的软控仓（p<0.2 -> 0, p>0.8 -> 1, 中间线性平滑）
        w2b = ((pdf["p_THRUST_BULL"] - 0.2) / 0.6).clip(0.0, 1.0)
        # B3: 仅在 THRUST_BULL 内部生效的高位失速快警（破 MA10 且 5日跌<=-2% 或 3日宽度骤降>=15pp -> 当日仓位砍半/清零）
        top_shock = (day["ew_close"] < day["ew_ma10"]) & ((day["ew_mom5"] <= -2.0) | ((day["breadth20"] - day["breadth20"].shift(3)) <= -15.0))
        w3_cut50 = np.where((w0 > 0) & top_shock, 0.5, w0)
        w3_cut0 = np.where((w0 > 0) & top_shock, 0.0, w0)
        w3_cut50 = pd.Series(w3_cut50, index=day.index)
        w3_cut0 = pd.Series(w3_cut0, index=day.index)

        for tag, w in [
            ("B0_SymConf2", w0),
            ("B1_AsymExit1", w1),
            ("B2_SoftProb", w2),
            ("B2b_SoftClip", w2b),
            ("B3a_TopCut50", w3_cut50),
            ("B3b_TopCut0", w3_cut0),
        ]:
            b_rows.append({"tag": f"{base_nm}_{tag}_Bond", **eval_weight_curve(day, w, day["etf_bond"])})
            b_rows.append({"tag": f"{base_nm}_{tag}_DefMix", **eval_weight_curve(day, w, def_mix)})
    rep.append(pd.DataFrame(b_rows).set_index("tag").round(3).to_string())

    # ===================== UPGRADE C: 大盘独立趋势通道（Problem 2） =====================
    rep.append("\n=== UPGRADE C（问题 2）：非全A主升期叠加「大盘核心资产独立趋势通道」验真 ===")
    macro = m_pdf["conf2"]
    hs_nav = (1.0 + day["etf_hs300"].fillna(0)).cumprod()
    div_nav = (1.0 + day["etf_div"].fillna(0)).cumprod()
    large_on = (hs_nav > hs_nav.rolling(60).mean()) & (hs_nav.pct_change(60) > 0)
    div_on = (div_nav > div_nav.rolling(60).mean()) & (div_nav.pct_change(60) > 0)

    c_rows = []
    for era, lo, hi in [("All(14-26)", "2014-01-01", "2026-11-27"),
                        ("16-17大盘牛", "2016-01-01", "2018-01-01"),
                        ("19-21核心牛", "2019-01-01", "2021-03-01"),
                        ("22-26现代", "2022-01-01", "2026-11-27")]:
        m_non = (day.index >= lo) & (day.index < hi) & macro.isin(["CALM_CHOP", "BEAR_GRIND"])
        for flag_nm, flag, r_col in [("HS300_ch", large_on, "etf_hs300"), ("DIV_ch", div_on, "etf_div")]:
            fwd = day[r_col].shift(-2)
            r1 = fwd[m_non & flag].dropna()
            r0 = fwd[m_non & (~flag)].dropna()
            c_rows.append({
                "era": era, "ch": flag_nm,
                "days_ON": len(r1), "ann_ON%": r1.mean() * 242 * 100 if len(r1) else np.nan,
                "sh_ON": r1.mean() / r1.std() * np.sqrt(242) if len(r1) and r1.std() > 0 else np.nan,
                "days_OFF": len(r0), "ann_OFF%": r0.mean() * 242 * 100 if len(r0) else np.nan,
                "sh_OFF": r0.mean() / r0.std() * np.sqrt(242) if len(r0) and r0.std() > 0 else np.nan,
            })
    rep.append(pd.DataFrame(c_rows).set_index(["era", "ch"]).round(2).to_string())

    # ===================== UPGRADE D: 外部跨资产气候雷达（Problem 2 + 6） =====================
    rep.append("\n=== UPGRADE D（问题 2 + 6）：外部 5 支柱气候雷达单资产区分度 & 全路由零拟合验证 ===")
    d_rows = []
    yr_table = {}
    asset_stat_printed = False
    for mode in ["ma60", "dual_ma", "ma20"]:
        for ws in ["eq", "inv_vol", "cap_eq"]:
            res, astats = eval_multi_asset_climate(day, macro, mode=mode, weight_scheme=ws)
            if not asset_stat_printed and mode == "ma60":
                rep.append("-- 单资产气候灯区分度（ma60 & mom60>0，2014~2026 T->T+2）：")
                rep.append(astats.round(2).to_string())
                asset_stat_printed = True
            yr_table[f"L4_{mode}_{ws}"] = res.pop("yr_rets")
            d_rows.append({"scheme": f"L4_{mode}_{ws}", **res})
    # 对照：纯无雷达的盲配 DefMix 与 Bond
    w_m = (macro == "THRUST_BULL").astype(float)
    d_rows.append({"scheme": "BASE_NoRadar_Bond", **eval_weight_curve(day, w_m, day["etf_bond"])})
    d_rows.append({"scheme": "BASE_NoRadar_DefMix", **eval_weight_curve(day, w_m, def_mix)})
    rep.append("\n-- 零拟合多资产气候路由总对比（2014~2026，无老 AR 腿）：")
    D_DF = pd.DataFrame(d_rows).set_index("scheme")
    rep.append(D_DF.drop(columns=["avg_w"], errors="ignore").round(3).to_string())

    rep.append("\n-- 逐年收益对照（%）：")
    rep.append(pd.DataFrame(yr_table).T.round(1).to_string())

    txt = "\n".join(rep)
    fp = OUT_DIR / "step8_regime31_upgrades_audit.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp}")
    print("\n--- UPGRADE A ---")
    print(pd.DataFrame(meta_rows).set_index("model").round(3).to_string())
    print(pd.DataFrame(sem_rows).set_index("tag").round(3).to_string())
    print("\n--- UPGRADE B (MONTHLY) ---")
    print(pd.DataFrame([r for r in b_rows if r["tag"].startswith("MONTHLY")]).set_index("tag").round(3).to_string())
    print("\n--- UPGRADE D ---")
    print(D_DF.drop(columns=["avg_w"], errors="ignore").round(3).to_string())


if __name__ == "__main__":
    main()
