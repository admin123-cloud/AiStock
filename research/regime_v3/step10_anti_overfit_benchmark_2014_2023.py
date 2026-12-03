# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 10：防过拟合重构 3 组对照实验（严格锁死 2010-2023，绝对封存 2024-2026）。

硬纪律：
1. 读取缓存后第一行即截断 trade_date <= '2023-12-31'，2024-2026 物理隔离、绝不参与任何统计/打印/画图。
2. 纯现金验真（r_cash = 0.0），严禁接入国债/黄金/纳指掩护，严禁接入老 AR 交易腿。
3. 统一交易口径：T 日收盘可知信号 -> T+2 收益结算（ew_r1.shift(-2)）；
   1x 成本 = 单边 10bp（0.001 * |Δw|，完整一买一卖 20bp）；
   3x 成本 = 单边 30bp（0.003 * |Δw|，完整一买一卖 60bp）。
4. 3 组极简基线 + 3 个傻瓜对照组：
   - B0 对照组：Buy & Hold 全A等权 / 纯 VolTarget / MA60 × VolTarget
   - 基线 1：波动率目标 + CFM 平滑饱和动量（主先验 c=1.5，平原检验 c ∈ {0.75, 1.0, 1.5, 2.0, 2.5, 3.0}）
   - 基线 2：2 态 / 3 态连续统计跳跃模型 CJM（+ 离散 JM 对照），λ ∈ {5, 10, 20, 50, 100} 平原 + 半年扩展窗 Walk-Forward 自动选 λ
   - 基线 3：慢趋势 + 快回归解耦双腿 w = min(1, 0.7 * w_trend + 0.3 * w_rev)，w_rev 为 breadth20 <= 15% 固定持有 15/20 日
"""
from __future__ import annotations

import json
import time
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
OUT_DIR.mkdir(parents=True, exist_ok=True)

VAULT_CUTOFF = "2023-12-31"
EVAL_START = "2014-01-01"
EVAL_END = "2023-12-31"

ERAS = [
    ("14-15", "2014-01-01", "2015-12-31"),
    ("16-18", "2016-01-01", "2018-12-31"),
    ("19-21", "2019-01-01", "2021-12-31"),
    ("22-23", "2022-01-01", "2023-12-31"),
]


# ==============================================================================
# 1. 数据加载与严格黑箱封存（<= 2023-12-31）
# ==============================================================================
def load_locked_data() -> pd.DataFrame:
    raw = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    raw.index = raw.index.astype(str)
    # 物理封存 2024-2026：在任何特征、滚动统计或 shift(-2) 计算之前即彻底裁掉
    day = raw.loc[raw.index <= VAULT_CUTOFF].copy()
    assert day.index.max() <= VAULT_CUTOFF, f"黑箱违规：发现 > {VAULT_CUTOFF} 数据！"
    assert not any(d >= "2024-01-01" for d in day.index), "黑箱违规：发现 2024+ 日期！"

    # 因果 EWMA(halflife=8) 下行年化波动率（%）
    neg_r = np.minimum(day["ew_r1"].fillna(0.0), 0.0)
    dvol = np.sqrt((neg_r ** 2).ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242.0) * 100.0
    day["dvol_ewma_8"] = dvol.clip(lower=1.0)

    # 因果历史中位数目标波动率（严禁使用全样本中位数）
    day["sigma_target_causal"] = day["dvol_ewma_8"].expanding(min_periods=120).median()
    day["vol_scale"] = (day["sigma_target_causal"] / day["dvol_ewma_8"]).clip(0.0, 1.0)

    # 3 维正交特征：滚动 252 日严格因果 Z-score 并缩尾至 [-3, 3]
    raw_x1 = day["ew_mom20"] / day["dvol_ewma_8"]
    raw_x2 = np.log(day["dvol_ewma_8"])
    raw_x3 = day["breadth20"]

    for name, s in [("x1", raw_x1), ("x2", raw_x2), ("x3", raw_x3)]:
        mu = s.rolling(252, min_periods=120).mean()
        sd = s.rolling(252, min_periods=120).std().clip(lower=1e-6)
        day[name] = ((s - mu) / sd).clip(-3.0, 3.0)

        # 备查：扩展窗因果 Z-score（用于检验滚动 252d 标准化本身是否引入伪影）
        mu_e = s.expanding(min_periods=120).mean()
        sd_e = s.expanding(min_periods=120).std().clip(lower=1e-6)
        day[f"{name}_exp"] = ((s - mu_e) / sd_e).clip(-3.0, 3.0)

    # T -> T+2 收益（在截断后计算，确保 2023 年最后 2 日不借用 2024-01 收益）
    day["r_eq_t2"] = day["ew_r1"].shift(-2)
    return day


# ==============================================================================
# 2. 数学求解器：单纯形投影 / 离散 JM / 连续 CJM（纯 NumPy 向量化）
# ==============================================================================
def project_simplex_batch(V: np.ndarray) -> np.ndarray:
    """将形状为 (..., K) 的数组沿最后一维精确欧氏投影到概率单纯形 Δ^{K-1}（K=2,3 全闭式极速版）。"""
    K = V.shape[-1]
    if K == 2:
        p0 = np.clip(0.5 * (1.0 + V[..., 0] - V[..., 1]), 0.0, 1.0)
        return np.stack([p0, 1.0 - p0], axis=-1)
    if K == 3:
        # 3 元素网络排序（无 np.sort/take_along_axis 分配开销，比通用版快 ~8x）
        a = V[..., 0]
        b = V[..., 1]
        c = V[..., 2]
        # 降序排列 u0 >= u1 >= u2
        hi0 = np.maximum(a, b)
        lo0 = np.minimum(a, b)
        u0 = np.maximum(hi0, c)
        mid = np.minimum(hi0, c)
        u1 = np.maximum(lo0, mid)
        u2 = np.minimum(lo0, mid)
        # 精确 Duchi 阈值 θ：rho ∈ {1, 2, 3}
        t3 = (u0 + u1 + u2 - 1.0) / 3.0
        t2 = 0.5 * (u0 + u1 - 1.0)
        t1 = u0 - 1.0
        theta = np.where(u2 > t3, t3, np.where(u1 > t2, t2, t1))
        return np.maximum(V - theta[..., None], 0.0)
    U = np.sort(V, axis=-1)[..., ::-1]
    cssv = np.cumsum(U, axis=-1) - 1.0
    ind = np.arange(1, K + 1, dtype=np.float64)
    cond = U - cssv / ind > 0.0
    rho = cond.sum(axis=-1) - 1
    theta = np.take_along_axis(cssv, rho[..., None], axis=-1) / (rho[..., None] + 1.0)
    return np.maximum(V - theta, 0.0)


def _init_centroids(X: np.ndarray, K: int) -> np.ndarray:
    """确定性分位数初始化质心（零随机种子方差）：按 x1 - x2 + 0.5*x3 从高到低排列（k=0 为 Bull）。"""
    score = X[:, 0] - X[:, 1] + 0.5 * X[:, 2]
    # k=0 最高分（Bull），k=K-1 最低分（Bear/Stress）
    qs = np.quantile(score, np.linspace(0.85, 0.15, K))
    T, D = X.shape
    mu = np.zeros((K, D), dtype=np.float64)
    n_pick = max(25, T // (K * 2))
    for k in range(K):
        idx = np.argsort(np.abs(score - qs[k]))[:n_pick]
        mu[k] = X[idx].mean(axis=0)
    return mu


def _sort_centroids_bull_first(mu: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """按动量主轴 + 波动/宽度辅助排序：k=0 恒为 Bull（最高动量、最低波动）。"""
    # 规范要求：按每个状态质心的平均动量排序，标定 Bull（最高动量、最低波动）与 Bear/Stress 态
    # 若 K=2/3 出现极罕见动量相近，用 -x2 打破平局
    order = np.argsort(-(mu[:, 0] - 0.15 * mu[:, 1]))
    return mu[order], order


def _solve_cjm_probs_1d(L: np.ndarray, lam: float, n_sweeps: int = 80, P_init: np.ndarray | None = None, omega: float = 1.5) -> np.ndarray:
    """在单条长度 T 的损失序列 L (T, K) 上用红黑投影 SOR (ω=1.5) 精确求解二次跳跃惩罚 CJM 概率序列。"""
    T, K = L.shape
    if P_init is not None and P_init.shape == (T, K):
        P = P_init.copy()
    else:
        P = np.full((T, K), 1.0 / K, dtype=np.float64)
    if T <= 1 or lam <= 0.0:
        out = np.zeros((T, K), dtype=np.float64)
        out[np.arange(T), np.argmin(L, axis=1)] = 1.0
        return out

    inv_lam = 1.0 / lam
    inv_2lam = 0.5 / lam
    om1 = 1.0 - omega
    even_mid = np.arange(2, T - 1, 2)
    odd_mid = np.arange(1, T - 1, 2)

    for it in range(n_sweeps):
        chk = (it % 8 == 7)
        prev_max = 0.0
        p0_new = project_simplex_batch(om1 * P[0] + omega * (P[1] - L[0] * inv_lam))
        if even_mid.size > 0:
            pe_new = project_simplex_batch(om1 * P[even_mid] + omega * (0.5 * (P[even_mid - 1] + P[even_mid + 1]) - L[even_mid] * inv_2lam))
        if (T - 1) % 2 == 0:
            pt_new = project_simplex_batch(om1 * P[T - 1] + omega * (P[T - 2] - L[T - 1] * inv_lam))

        if chk:
            prev_max = max(prev_max, float(np.max(np.abs(p0_new - P[0]))))
            if even_mid.size > 0:
                prev_max = max(prev_max, float(np.max(np.abs(pe_new - P[even_mid]))))
        P[0] = p0_new
        if even_mid.size > 0:
            P[even_mid] = pe_new
        if (T - 1) % 2 == 0:
            P[T - 1] = pt_new

        if odd_mid.size > 0:
            po_new = project_simplex_batch(om1 * P[odd_mid] + omega * (0.5 * (P[odd_mid - 1] + P[odd_mid + 1]) - L[odd_mid] * inv_2lam))
            if chk:
                prev_max = max(prev_max, float(np.max(np.abs(po_new - P[odd_mid]))))
            P[odd_mid] = po_new
        if (T - 1) % 2 == 1:
            pt_new = project_simplex_batch(om1 * P[T - 1] + omega * (P[T - 2] - L[T - 1] * inv_lam))
            if chk:
                prev_max = max(prev_max, float(np.max(np.abs(pt_new - P[T - 1]))))
            P[T - 1] = pt_new

        if chk and prev_max < 2e-4:
            break
    return P


def _solve_cjm_probs_batch(L_win: np.ndarray, lam: float, n_sweeps: int = 80, omega: float = 1.5) -> np.ndarray:
    """对批量 (N, W, K) 严格因果尾窗并行求解精确 CJM（红黑投影 SOR），返回每个窗口末日概率 P[:, -1, :] (N, K)。"""
    N, W, K = L_win.shape
    P = np.full((N, W, K), 1.0 / K, dtype=np.float64)
    inv_lam = 1.0 / lam
    inv_2lam = 0.5 / lam
    om1 = 1.0 - omega
    even_mid = np.arange(2, W - 1, 2)
    odd_mid = np.arange(1, W - 1, 2)

    for it in range(n_sweeps):
        chk = (it % 8 == 7)
        p0_new = project_simplex_batch(om1 * P[:, 0, :] + omega * (P[:, 1, :] - L_win[:, 0, :] * inv_lam))
        pe_new = project_simplex_batch(om1 * P[:, even_mid, :] + omega * (0.5 * (P[:, even_mid - 1, :] + P[:, even_mid + 1, :]) - L_win[:, even_mid, :] * inv_2lam))
        if (W - 1) % 2 == 0:
            pt_new = project_simplex_batch(om1 * P[:, W - 1, :] + omega * (P[:, W - 2, :] - L_win[:, W - 1, :] * inv_lam))
        diff = 0.0
        if chk:
            diff = max(diff, float(np.max(np.abs(pe_new - P[:, even_mid, :]))))
        P[:, 0, :] = p0_new
        P[:, even_mid, :] = pe_new
        if (W - 1) % 2 == 0:
            P[:, W - 1, :] = pt_new

        po_new = project_simplex_batch(om1 * P[:, odd_mid, :] + omega * (0.5 * (P[:, odd_mid - 1, :] + P[:, odd_mid + 1, :]) - L_win[:, odd_mid, :] * inv_2lam))
        if (W - 1) % 2 == 1:
            pt_new = project_simplex_batch(om1 * P[:, W - 1, :] + omega * (P[:, W - 2, :] - L_win[:, W - 1, :] * inv_lam))
        if chk:
            diff = max(diff, float(np.max(np.abs(po_new - P[:, odd_mid, :]))))
            if (W - 1) % 2 == 1:
                diff = max(diff, float(np.max(np.abs(pt_new - P[:, W - 1, :]))))
        P[:, odd_mid, :] = po_new
        if (W - 1) % 2 == 1:
            P[:, W - 1, :] = pt_new

        if chk and diff < 2e-4:
            break
    return P[:, -1, :]


def fit_cjm(X: np.ndarray, K: int, lam: float, n_outer: int = 10, init_mu: np.ndarray | None = None) -> np.ndarray:
    """坐标下降拟合连续跳跃模型质心 μ_k (K, D)。"""
    mu = init_mu.copy() if init_mu is not None else _init_centroids(X, K)
    P = None
    for _ in range(n_outer):
        L = 0.5 * np.sum((X[:, None, :] - mu[None, :, :]) ** 2, axis=2)
        P = _solve_cjm_probs_1d(L, lam=lam, n_sweeps=80, P_init=P)
        wsum = P.sum(axis=0)
        mu_new = mu.copy()
        for k in range(K):
            if wsum[k] > 10.0:
                mu_new[k] = (P[:, k][:, None] * X).sum(axis=0) / wsum[k]
        shift = float(np.max(np.abs(mu_new - mu)))
        mu = mu_new
        if shift < 1e-3:
            break
    mu, _ = _sort_centroids_bull_first(mu)
    return mu


def _viterbi_jm(L: np.ndarray, lam: float) -> np.ndarray:
    """离散跳跃模型精确 Viterbi 动态规划（返回全局最优路径 s_t）。"""
    T, K = L.shape
    V = np.zeros((T, K), dtype=np.float64)
    ptr = np.zeros((T, K), dtype=np.int64)
    pen = np.full((K, K), lam, dtype=np.float64)
    np.fill_diagonal(pen, 0.0)
    V[0] = L[0]
    for t in range(1, T):
        cost = V[t - 1][:, None] + pen  # (K_prev, K_cur)
        best_prev = np.argmin(cost, axis=0)
        ptr[t] = best_prev
        V[t] = L[t] + cost[best_prev, np.arange(K)]
    s = np.zeros(T, dtype=np.int64)
    s[-1] = int(np.argmin(V[-1]))
    for t in range(T - 2, -1, -1):
        s[t] = ptr[t + 1, s[t + 1]]
    return s


def fit_discrete_jm(X: np.ndarray, K: int, lam: float, n_outer: int = 12, init_mu: np.ndarray | None = None) -> np.ndarray:
    """坐标下降拟合离散跳跃模型质心 μ_k (K, D)。"""
    mu = init_mu.copy() if init_mu is not None else _init_centroids(X, K)
    prev_s = None
    for _ in range(n_outer):
        L = 0.5 * np.sum((X[:, None, :] - mu[None, :, :]) ** 2, axis=2)
        s = _viterbi_jm(L, lam=lam)
        if prev_s is not None and np.array_equal(s, prev_s):
            break
        prev_s = s
        mu_new = mu.copy()
        for k in range(K):
            m = s == k
            if m.sum() > 10:
                mu_new[k] = X[m].mean(axis=0)
        mu = mu_new
    mu, _ = _sort_centroids_bull_first(mu)
    return mu


def run_causal_jump_model(
    day: pd.DataFrame,
    K: int,
    lam: float,
    mode: str = "cjm",
    refit_freq: str = "M",
    train_days: int = 1210,
    decode_win: int = 64,
    feat_cols: tuple[str, str, str] = ("x1", "x2", "x3"),
    min_train: int = 360,
) -> tuple[pd.Series, dict]:
    """严格因果滚动拟合与在线解码：
    - 拟合期：每月末（或每半年）仅用 [pos_s - train_days, pos_s) 拟合质心，热启动防翻转；
    - 在线解码：
      * CJM：在每个测试日 t 用固定质心对 [t - decode_win + 1, t] 做精确凸求解，仅取末日 p_t；
      * Discrete JM：在每个测试日 t 用固定质心前向递推 Viterbi DP，取当日 argmin V_t（严格因果，等价于截至 t 日全序列的最优终态）。
    """
    valid = day[list(feat_cols)].notna().all(axis=1)
    dates = day.index[valid]
    X_all = day.loc[dates, list(feat_cols)].to_numpy(dtype=np.float64)
    n_all = len(dates)
    pos_map = {d: i for i, d in enumerate(dates)}

    start_dates = [d for i, d in enumerate(dates) if i >= min_train]
    if refit_freq == "M":
        keys = [d[:7] for d in start_dates]
    elif refit_freq == "6M":
        keys = [f"{d[:4]}H{1 if int(d[5:7]) <= 6 else 2}" for d in start_dates]
    else:
        raise ValueError(refit_freq)

    blocks = []
    cur_k, s_i = keys[0], 0
    for i, k in enumerate(keys):
        if k != cur_k:
            blocks.append((cur_k, start_dates[s_i], start_dates[i - 1]))
            cur_k, s_i = k, i
    blocks.append((cur_k, start_dates[s_i], start_dates[-1]))

    w_out = pd.Series(np.nan, index=day.index, dtype=np.float64)
    prev_mu = None
    sanity_ok = 0
    sanity_tot = 0
    viterbi_V = None
    pen = np.full((K, K), lam, dtype=np.float64)
    np.fill_diagonal(pen, 0.0)

    for _, d_s, d_e in blocks:
        ps = pos_map[d_s]
        pe = pos_map[d_e]
        tr_lo = max(0, ps - train_days)
        X_tr = X_all[tr_lo:ps]
        if mode == "cjm":
            mu = fit_cjm(X_tr, K=K, lam=lam, init_mu=prev_mu)
        else:
            mu = fit_discrete_jm(X_tr, K=K, lam=lam, init_mu=prev_mu)
        prev_mu = mu

        # 语义单调性自检：Bull (k=0) 是否动量高于 Bear (k=K-1) 且波动低于 Bear
        sanity_tot += 1
        if (mu[0, 0] > mu[-1, 0]) and (mu[0, 1] < mu[-1, 1]) and (mu[0, 2] > mu[-1, 2]):
            sanity_ok += 1

        # 严格因果在线解码
        if mode == "cjm":
            # 一次性构造该区块内所有交易日的 [t - decode_win + 1, t] 损失窗口
            block_len = pe - ps + 1
            lo_need = max(0, ps - decode_win + 1)
            X_slice = X_all[lo_need : pe + 1]
            L_slice = 0.5 * np.sum((X_slice[:, None, :] - mu[None, :, :]) ** 2, axis=2)  # (M, K)
            L_wins = np.zeros((block_len, decode_win, K), dtype=np.float64)
            for j in range(block_len):
                end_idx = (ps + j) - lo_need + 1
                st_idx = max(0, end_idx - decode_win)
                seg = L_slice[st_idx:end_idx]
                if seg.shape[0] < decode_win:
                    pad = np.repeat(seg[:1], decode_win - seg.shape[0], axis=0)
                    L_wins[j] = np.vstack([pad, seg])
                else:
                    L_wins[j] = seg
            P_last = _solve_cjm_probs_batch(L_wins, lam=lam, n_sweeps=100)
            w_out.loc[dates[ps : pe + 1]] = P_last[:, 0]
        else:
            # 离散 JM 严格因果前向 Viterbi（跨月连续传递 V，减去最小值防数值增长）
            L_te = 0.5 * np.sum((X_all[ps : pe + 1, None, :] - mu[None, :, :]) ** 2, axis=2)
            if viterbi_V is None:
                # 用训练尾段 64 天预热 V
                L_warm = 0.5 * np.sum((X_all[max(0, ps - decode_win) : ps, None, :] - mu[None, :, :]) ** 2, axis=2)
                V = L_warm[0].copy()
                for t in range(1, len(L_warm)):
                    V = L_warm[t] + np.min(V[:, None] + pen, axis=0)
                    V -= V.min()
                viterbi_V = V
            w_blk = np.zeros(pe - ps + 1, dtype=np.float64)
            for j in range(pe - ps + 1):
                viterbi_V = L_te[j] + np.min(viterbi_V[:, None] + pen, axis=0)
                viterbi_V -= viterbi_V.min()
                w_blk[j] = 1.0 if int(np.argmin(viterbi_V)) == 0 else 0.0
            w_out.loc[dates[ps : pe + 1]] = w_blk

    meta = {
        "n_refits": len(blocks),
        "semantic_monotone_rate%": 100.0 * sanity_ok / max(1, sanity_tot),
    }
    return w_out, meta


# ==============================================================================
# 3. 基线 1（饱和动量）与基线 3（左侧冰点腿）
# ==============================================================================
def build_baseline1_saturated(day: pd.DataFrame, c: float = 1.5, use_exp_z: bool = False) -> pd.Series:
    x1 = day["x1_exp"] if use_exp_z else day["x1"]
    x3 = day["x3_exp"] if use_exp_z else day["x3"]
    z = 0.5 * (x1 + x3)
    peak = c * np.exp(-0.5)
    raw_w = (z * np.exp(-(z ** 2) / (2.0 * (c ** 2)))) / peak
    w = raw_w.clip(0.0, 1.0) * day["vol_scale"]
    return w


def build_left_panic_leg(day: pd.DataFrame, thresh: float = 15.0, hold_days: int = 20, mode: str = "non_extend") -> pd.Series:
    """独立左侧深冰点腿：breadth20 <= thresh 触发，固定持有 hold_days 个交易日无条件退出。
    - non_extend：触发后锁定持有 hold_days 天，持仓期内忽略重复触发（严格固定持有期）；
    - reset：若持仓期内再次跌破 thresh，则从最后一次冰点日重新计算 hold_days（滚动窗口 max）。
    """
    b20 = day["breadth20"]
    trig = (b20 <= thresh).fillna(False).to_numpy()
    if mode == "reset":
        out = pd.Series(trig.astype(float), index=day.index).rolling(hold_days, min_periods=1).max()
        out[b20.isna()] = np.nan
        return out

    w = np.zeros(len(day), dtype=np.float64)
    rem = 0
    for i, tr in enumerate(trig):
        if rem > 0:
            w[i] = 1.0
            rem -= 1
        elif tr:
            w[i] = 1.0
            rem = hold_days - 1
    out = pd.Series(w, index=day.index)
    out[b20.isna()] = np.nan
    return out


# ==============================================================================
# 4. 严格纯现金回测评估器（1x=单边10bp / 3x=单边30bp，T->T+2）
# ==============================================================================
def eval_pure_cash(
    day: pd.DataFrame,
    w_raw: pd.Series,
    lo: str = EVAL_START,
    hi: str = EVAL_END,
    cost_1x: float = 0.001,
) -> dict:
    m = (day.index >= lo) & (day.index <= hi) & w_raw.notna() & day["r_eq_t2"].notna()
    w = w_raw.loc[m].clip(0.0, 1.0)
    r_eq = day.loc[w.index, "r_eq_t2"]
    turn = w.diff().abs().fillna(0.0)
    gross = w * r_eq  # 现金端零收益 r_cash = 0.0

    def _stats(r: pd.Series) -> dict:
        if len(r) < 10:
            return {"ann": 0.0, "dd": 0.0, "sh": 0.0, "calmar": 0.0}
        nav = (1.0 + r).cumprod()
        yrs = len(r) / 242.0
        ann = (float(nav.iloc[-1]) ** (1.0 / yrs) - 1.0) * 100.0
        dd = -float((nav / nav.cummax() - 1.0).min()) * 100.0
        sd = float(r.std())
        sh = float(r.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else 0.0
        calmar = ann / dd if dd > 1e-6 else 0.0
        return {"ann": ann, "dd": dd, "sh": sh, "calmar": calmar}

    r1 = gross - turn * cost_1x
    r3 = gross - turn * (cost_1x * 3.0)
    s1 = _stats(r1)
    s3 = _stats(r3)

    era_sh3 = {}
    era_ann3 = {}
    era_dd3 = {}
    for ename, elo, ehi in ERAS:
        em = (w.index >= elo) & (w.index <= ehi)
        es = _stats(r3.loc[em])
        era_sh3[ename] = es["sh"]
        era_ann3[ename] = es["ann"]
        era_dd3[ename] = es["dd"]

    yrs_tot = len(w) / 242.0
    nav3 = (1.0 + r3).cumprod()
    return {
        "n_days": int(len(w)),
        "ann1%": s1["ann"],
        "dd1%": s1["dd"],
        "sh1x": s1["sh"],
        "ann3%": s3["ann"],
        "dd3%": s3["dd"],
        "sh3x": s3["sh"],
        "calmar3x": s3["calmar"],
        "decay": s1["sh"] - s3["sh"],
        "turn_yr": float(turn.sum() / yrs_tot),
        "avg_w%": float(w.mean() * 100.0),
        "era_sh3": era_sh3,
        "era_ann3": era_ann3,
        "era_dd3": era_dd3,
        "nav3_series": nav3,
    }


def build_wf_auto_lambda(
    day: pd.DataFrame,
    cand_weights: dict[float, pd.Series],
    start_eval: str = EVAL_START,
    cost_eval: float = 0.003,
) -> tuple[pd.Series, list[tuple[str, float, float]]]:
    """严格半年扩展窗 Walk-Forward 自动选 λ：
    每个半年初（2014H1 ~ 2023H2）仅用 [最早有效日, 本半年首日前一日] 的 3x 成本夏普选最优 λ。
    """
    idx = day.index
    w_wf = pd.Series(np.nan, index=idx, dtype=np.float64)
    chosen_log = []
    half_bounds = []
    for yr in range(2014, 2024):
        half_bounds.append((f"{yr}H1", f"{yr}-01-01", f"{yr}-06-30"))
        half_bounds.append((f"{yr}H2", f"{yr}-07-01", f"{yr}-12-31"))

    for label, h_lo, h_hi in half_bounds:
        best_lam, best_sh = None, -1e9
        for lam, ws in cand_weights.items():
            # 严格只用 < h_lo 的历史扩展窗（注意 T+2 结算：为防最后两天跨越 h_lo，额外留 3 个交易日缓冲）
            hist_mask = (idx < h_lo) & ws.notna() & day["r_eq_t2"].notna()
            hist_idx = idx[hist_mask]
            if len(hist_idx) < 200:
                continue
            hist_idx = hist_idx[:-3]
            w_h = ws.loc[hist_idx].clip(0.0, 1.0)
            r_h = w_h * day.loc[hist_idx, "r_eq_t2"] - w_h.diff().abs().fillna(0.0) * cost_eval
            sd = float(r_h.std())
            sh = float(r_h.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else -1e9
            if sh > best_sh:
                best_sh = sh
                best_lam = lam
        chosen_log.append((label, float(best_lam), float(best_sh)))
        te_m = (idx >= h_lo) & (idx <= h_hi)
        w_wf.loc[te_m] = cand_weights[best_lam].loc[te_m]
    return w_wf, chosen_log


# ==============================================================================
# 5. 主流程与防过拟合验收审计
# ==============================================================================
def main() -> None:
    t0 = time.time()
    day = load_locked_data()
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s)
        lines.append(s)

    log("=" * 106)
    log("Regime V3.2 · Step 10：防过拟合 3 组对照实验（严格锁死 2010–2023，2024–2026 物理封存）")
    log("=" * 106)
    log(f"数据区间: {day.index.min()} ~ {day.index.max()} (共 {len(day)} 日) | 严禁出现 2024+ 数据: PASS")
    log("回测口径: 全A等权 ew_r1 + 零收益现金 | T收盘信号 -> T+2 结算 | 1x=单边10bp / 3x=单边30bp")
    log(f"有效评估区间: {EVAL_START} ~ {EVAL_END} (末尾 2 日因无 2024 收益自然剔除)")
    log("")

    # ------------------------------------------------------------------
    # 0. 傻瓜对照组 B0
    # ------------------------------------------------------------------
    w_bh = pd.Series(1.0, index=day.index)
    w_voltgt = day["vol_scale"]
    w_ma60_vt = (day["ew_close"] > day["ew_ma60"]).astype(float) * day["vol_scale"]

    res: dict[str, dict] = {}
    weights: dict[str, pd.Series] = {
        "B0_BH_EW": w_bh,
        "B0_VOLTGT": w_voltgt,
        "B0_MA60_VOLTGT": w_ma60_vt,
    }
    for name, w in weights.items():
        res[name] = eval_pure_cash(day, w)

    # ------------------------------------------------------------------
    # 1. 基线 1：平滑饱和动量 + 波动率目标（主先验 c=1.5 + 平原检验）
    # ------------------------------------------------------------------
    c_grid = [0.75, 1.0, 1.5, 2.0, 2.5, 3.0]
    b1_plateau = {}
    for c in c_grid:
        w_c = build_baseline1_saturated(day, c=c, use_exp_z=False)
        b1_plateau[c] = eval_pure_cash(day, w_c)
        if c == 1.5:
            weights["B1_SAT_c1.5"] = w_c
            res["B1_SAT_c1.5"] = b1_plateau[c]
    # 敏感性备查：扩展窗 Z-score 版 c=1.5（仅核对 252d 滚动标准化无异常）
    w_b1_exp = build_baseline1_saturated(day, c=1.5, use_exp_z=True)
    res["B1_SAT_c1.5_expZ"] = eval_pure_cash(day, w_b1_exp)

    # ------------------------------------------------------------------
    # 2. 基线 2：2 态 / 3 态 连续 CJM + 离散 JM 对照 + 半年扩展窗自动选 λ
    # ------------------------------------------------------------------
    lam_grid = [5.0, 10.0, 20.0, 50.0, 100.0]
    cjm2_w, cjm2_res, cjm2_meta = {}, {}, {}
    cjm3_w, cjm3_res, cjm3_meta = {}, {}, {}
    jm2_res, jm3_res = {}, {}

    for lam in lam_grid:
        t_l = time.time()
        w2, m2 = run_causal_jump_model(day, K=2, lam=lam, mode="cjm", refit_freq="M")
        cjm2_w[lam], cjm2_res[lam], cjm2_meta[lam] = w2, eval_pure_cash(day, w2), m2

        w3, m3 = run_causal_jump_model(day, K=3, lam=lam, mode="cjm", refit_freq="M")
        cjm3_w[lam], cjm3_res[lam], cjm3_meta[lam] = w3, eval_pure_cash(day, w3), m3

        wd2, _ = run_causal_jump_model(day, K=2, lam=lam, mode="jm", refit_freq="M")
        jm2_res[lam] = eval_pure_cash(day, wd2)

        wd3, _ = run_causal_jump_model(day, K=3, lam=lam, mode="jm", refit_freq="M")
        jm3_res[lam] = eval_pure_cash(day, wd3)
        print(f"  [progress] lam={lam:5.1f} done in {time.time()-t_l:.1f}s (CJM2 sh3={cjm2_res[lam]['sh3x']:.3f}, CJM3 sh3={cjm3_res[lam]['sh3x']:.3f})", flush=True)

    # 备查：半年重拟合一次质心（验证 refit 频率稳健性，仅查 λ=20）
    w_cjm2_6m, m_cjm2_6m = run_causal_jump_model(day, K=2, lam=20.0, mode="cjm", refit_freq="6M")
    res["B2_CJM2_lam20_refit6M"] = eval_pure_cash(day, w_cjm2_6m)

    # 严格半年扩展窗 Walk-Forward 自动选 λ
    w_cjm2_wf, log_cjm2_wf = build_wf_auto_lambda(day, cjm2_w)
    w_cjm3_wf, log_cjm3_wf = build_wf_auto_lambda(day, cjm3_w)
    weights["B2_CJM2_WF_AUTO"] = w_cjm2_wf
    weights["B2_CJM3_WF_AUTO"] = w_cjm3_wf
    weights["B2_CJM2_lam20"] = cjm2_w[20.0]
    weights["B2_CJM3_lam20"] = cjm3_w[20.0]
    res["B2_CJM2_WF_AUTO"] = eval_pure_cash(day, w_cjm2_wf)
    res["B2_CJM3_WF_AUTO"] = eval_pure_cash(day, w_cjm3_wf)
    res["B2_CJM2_lam20"] = cjm2_res[20.0]
    res["B2_CJM3_lam20"] = cjm3_res[20.0]

    # ------------------------------------------------------------------
    # 3. 基线 3：慢趋势 + 独立左侧深冰点腿（α = 0.7 固定先验，零调参）
    # ------------------------------------------------------------------
    w_rev_15 = build_left_panic_leg(day, thresh=15.0, hold_days=15, mode="non_extend")
    w_rev_20 = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")
    w_rev_20_rst = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="reset")
    res["REV_ONLY_b15_H15"] = eval_pure_cash(day, w_rev_15)
    res["REV_ONLY_b15_H20"] = eval_pure_cash(day, w_rev_20)
    res["REV_ONLY_b15_H20_rst"] = eval_pure_cash(day, w_rev_20_rst)

    combos = [
        ("B3_B1_c1.5 + Rev15", weights["B1_SAT_c1.5"], w_rev_15),
        ("B3_B1_c1.5 + Rev20", weights["B1_SAT_c1.5"], w_rev_20),
        ("B3_B1_c1.5 + Rev20_rst", weights["B1_SAT_c1.5"], w_rev_20_rst),
        ("B3_CJM2_WF + Rev15", weights["B2_CJM2_WF_AUTO"], w_rev_15),
        ("B3_CJM2_WF + Rev20", weights["B2_CJM2_WF_AUTO"], w_rev_20),
        ("B3_CJM3_WF + Rev20", weights["B2_CJM3_WF_AUTO"], w_rev_20),
    ]
    for cname, wt, wr in combos:
        wc = (0.7 * wt + 0.3 * wr).clip(0.0, 1.0)
        weights[cname] = wc
        res[cname] = eval_pure_cash(day, wc)

    # ------------------------------------------------------------------
    # 4. 打印核心对照表（2014–2023 纯现金）
    # ------------------------------------------------------------------
    bh_eras = res["B0_BH_EW"]["era_sh3"]

    def _fmt_row(name: str, r: dict) -> str:
        wins = sum(1 for e, _, _ in ERAS if r["era_sh3"][e] > bh_eras[e])
        return (
            f"{name:<24s} | {r['sh1x']:6.3f} | {r['sh3x']:6.3f} | {r['decay']:5.3f} | "
            f"{r['ann3%']:6.2f}% | {r['dd3%']:5.2f}% | {r['calmar3x']:5.2f} | "
            f"{r['turn_yr']:5.1f}x | {r['avg_w%']:4.1f}% | "
            f"{r['era_sh3']['14-15']:5.2f} {r['era_sh3']['16-18']:5.2f} "
            f"{r['era_sh3']['19-21']:5.2f} {r['era_sh3']['22-23']:5.2f} ({wins}/4)"
        )

    hdr = (
        f"{'模型名称':<24s} | {'Sh1x':>6s} | {'Sh3x':>6s} | {'Decay':>5s} | "
        f"{'Ann3x':>7s} | {'DD3x':>6s} | {'Calm':>5s} | "
        f"{'Turn':>6s} | {'AvgW':>5s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} (胜BH)"
    )
    sep = "-" * len(hdr)

    log("【表 1】2014–2023 纯现金全量主对照表（3x 成本为核心裁判）")
    log(sep)
    log(hdr)
    log(sep)
    order_main = [
        "B0_BH_EW",
        "B0_VOLTGT",
        "B0_MA60_VOLTGT",
        "B1_SAT_c1.5",
        "B1_SAT_c1.5_expZ",
        "B2_CJM2_WF_AUTO",
        "B2_CJM3_WF_AUTO",
        "B2_CJM2_lam20",
        "B2_CJM3_lam20",
        "B2_CJM2_lam20_refit6M",
        "REV_ONLY_b15_H15",
        "REV_ONLY_b15_H20",
        "B3_B1_c1.5 + Rev15",
        "B3_B1_c1.5 + Rev20",
        "B3_B1_c1.5 + Rev20_rst",
        "B3_CJM2_WF + Rev15",
        "B3_CJM2_WF + Rev20",
        "B3_CJM3_WF + Rev20",
    ]
    for nm in order_main:
        log(_fmt_row(nm, res[nm]))
    log(sep)
    log("")

    # ------------------------------------------------------------------
    # 5. 参数平原测试（红线：相邻档位夏普跌幅 > 15% 判尖峰）
    # ------------------------------------------------------------------
    def _audit_plateau(title: str, grid_vals: list[float], res_map: dict[float, dict], meta_map: dict[float, dict] | None = None) -> dict:
        log(f"【{title}】")
        log(f"{'参数值':>8s} | {'Sh1x':>6s} | {'Sh3x':>6s} | {'Decay':>5s} | {'Ann3x':>7s} | {'DD3x':>6s} | {'Turn':>6s} | {'AvgW':>5s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} | {'相邻变化':>10s} | 语义单调")
        log("-" * 116)
        sh_list = [res_map[v]["sh3x"] for v in grid_vals]
        max_drop_pct = 0.0
        for i, v in enumerate(grid_vals):
            r = res_map[v]
            if i == 0:
                chg_str = "   base"
            else:
                prev_s = sh_list[i - 1]
                cur_s = sh_list[i]
                denom = max(abs(prev_s), abs(cur_s), 1e-6)
                rel = (cur_s - prev_s) / denom * 100.0
                drop_pct = abs(cur_s - prev_s) / denom * 100.0
                max_drop_pct = max(max_drop_pct, drop_pct)
                flag = "!" if drop_pct > 15.0 else " "
                chg_str = f"{rel:+6.1f}%{flag}"
            mono = f"{meta_map[v]['semantic_monotone_rate%']:5.1f}%" if meta_map else "   N/A"
            log(
                f"{v:8.2f} | {r['sh1x']:6.3f} | {r['sh3x']:6.3f} | {r['decay']:5.3f} | "
                f"{r['ann3%']:6.2f}% | {r['dd3%']:5.2f}% | {r['turn_yr']:5.1f}x | {r['avg_w%']:4.1f}% | "
                f"{r['era_sh3']['14-15']:5.2f} {r['era_sh3']['16-18']:5.2f} "
                f"{r['era_sh3']['19-21']:5.2f} {r['era_sh3']['22-23']:5.2f} | {chg_str:>10s} | {mono}"
            )
        verdict = "PASS" if max_drop_pct <= 15.0 else "FAIL(>15%)"
        log(f"  -> 最大相邻步幅相对变化: {max_drop_pct:.1f}% | 平原门禁(<=15%): {verdict}")
        log("")
        return {"max_adj_diff_pct": max_drop_pct, "verdict": verdict}

    p_b1 = _audit_plateau("表 2A · 基线 1 饱和尺度 c 参数平原（固定先验 c=1.5）", c_grid, b1_plateau)
    p_cjm2 = _audit_plateau("表 2B · 基线 2A 连续 2 态 CJM 跳跃惩罚 λ 参数平原", lam_grid, cjm2_res, cjm2_meta)
    p_cjm3 = _audit_plateau("表 2C · 基线 2B 连续 3 态 CJM 跳跃惩罚 λ 参数平原", lam_grid, cjm3_res, cjm3_meta)
    p_jm2 = _audit_plateau("表 2D · 离散 2 态 JM（对照）跳跃惩罚 λ 参数平原", lam_grid, jm2_res)
    p_jm3 = _audit_plateau("表 2E · 离散 3 态 JM（对照）跳跃惩罚 λ 参数平原", lam_grid, jm3_res)

    # ------------------------------------------------------------------
    # 6. 半年扩展窗 Walk-Forward λ 选择轨迹
    # ------------------------------------------------------------------
    log("【表 3】半年扩展窗 Walk-Forward 自动选择 λ 轨迹（检验是否稳定、无频繁剧烈漂移）")
    log("  CJM-2 态: " + ", ".join(f"{lb}:{int(lm)}" for lb, lm, _ in log_cjm2_wf))
    log("  CJM-3 态: " + ", ".join(f"{lb}:{int(lm)}" for lb, lm, _ in log_cjm3_wf))
    log("")

    # ------------------------------------------------------------------
    # 7. 基线 3 左侧腿真实增量拆解（震荡熊 vs 牛市）
    # ------------------------------------------------------------------
    log("【表 4】基线 3 左侧深冰点腿（breadth20 <= 15%, α=0.7）分时代真实增量（3x 成本）")
    log(f"{'对比组合':<32s} | {'ΔSh全期':>7s} | {'ΔDD全期':>8s} | {'Δ14-15':>7s} | {'Δ16-18(熊)':>10s} | {'Δ19-21':>7s} | {'Δ22-23(熊)':>10s}")
    log("-" * 96)
    inc_pairs = [
        ("B1_c1.5 + Rev15 vs B1_c1.5", "B3_B1_c1.5 + Rev15", "B1_SAT_c1.5"),
        ("B1_c1.5 + Rev20 vs B1_c1.5", "B3_B1_c1.5 + Rev20", "B1_SAT_c1.5"),
        ("B1_c1.5 + Rev20_rst vs B1", "B3_B1_c1.5 + Rev20_rst", "B1_SAT_c1.5"),
        ("CJM2_WF + Rev15 vs CJM2_WF", "B3_CJM2_WF + Rev15", "B2_CJM2_WF_AUTO"),
        ("CJM2_WF + Rev20 vs CJM2_WF", "B3_CJM2_WF + Rev20", "B2_CJM2_WF_AUTO"),
        ("CJM3_WF + Rev20 vs CJM3_WF", "B3_CJM3_WF + Rev20", "B2_CJM3_WF_AUTO"),
    ]
    for label, nm_new, nm_base in inc_pairs:
        rn, rb = res[nm_new], res[nm_base]
        log(
            f"{label:<32s} | {rn['sh3x']-rb['sh3x']:+7.3f} | {rn['dd3%']-rb['dd3%']:+7.2f}% | "
            f"{rn['era_sh3']['14-15']-rb['era_sh3']['14-15']:+7.3f} | "
            f"{rn['era_sh3']['16-18']-rb['era_sh3']['16-18']:+10.3f} | "
            f"{rn['era_sh3']['19-21']-rb['era_sh3']['19-21']:+7.3f} | "
            f"{rn['era_sh3']['22-23']-rb['era_sh3']['22-23']:+10.3f}"
        )
    log("")

    # ------------------------------------------------------------------
    # 8. 防过拟合验收红线硬裁决总结
    # ------------------------------------------------------------------
    sh_bh = res["B0_BH_EW"]["sh3x"]
    sh_vt = res["B0_VOLTGT"]["sh3x"]
    sh_ma = res["B0_MA60_VOLTGT"]["sh3x"]
    sh_b1 = res["B1_SAT_c1.5"]["sh3x"]
    sh_c2 = res["B2_CJM2_WF_AUTO"]["sh3x"]
    sh_c3 = res["B2_CJM3_WF_AUTO"]["sh3x"]
    best_cjm_name, best_cjm_sh = ("B2_CJM2_WF_AUTO", sh_c2) if sh_c2 >= sh_c3 else ("B2_CJM3_WF_AUTO", sh_c3)

    log("【表 5】防过拟合验收与淘汰红线自动裁决（2014–2023，解封前审稿）")
    log("-" * 96)
    log(f"1. 奥卡姆剃刀 · 傻瓜基准标尺:")
    log(f"   B0_BH_EW={sh_bh:.3f} | B0_VOLTGT={sh_vt:.3f} | B0_MA60_VOLTGT={sh_ma:.3f}")
    log(f"   B1_SAT(c=1.5)={sh_b1:.3f} (vs BH {sh_b1-sh_bh:+.3f} | vs VOLTGT {sh_b1-sh_vt:+.3f} | vs MA60_VT {sh_b1-sh_ma:+.3f})")
    log(f"   {best_cjm_name}={best_cjm_sh:.3f} (vs B1 {best_cjm_sh-sh_b1:+.3f} | vs VOLTGT {best_cjm_sh-sh_vt:+.3f} | vs MA60_VT {best_cjm_sh-sh_ma:+.3f})")
    log(f"   -> 状态机准入门槛(CJM vs B1 >= +0.15): {'PASS (保留状态机)' if (best_cjm_sh - sh_b1) >= 0.15 else 'FAIL (淘汰状态机，留基线1或更简模型)'}")
    log(f"2. 参数平原门禁(相邻跌幅 <= 15%):")
    log(f"   B1(c): {p_b1['verdict']} ({p_b1['max_adj_diff_pct']:.1f}%) | CJM2(λ): {p_cjm2['verdict']} ({p_cjm2['max_adj_diff_pct']:.1f}%) | CJM3(λ): {p_cjm3['verdict']} ({p_cjm3['max_adj_diff_pct']:.1f}%)")
    log(f"3. 换手与摩擦韧性(1x->3x 衰减 < 0.20):")
    for nm in ["B1_SAT_c1.5", "B2_CJM2_WF_AUTO", "B2_CJM3_WF_AUTO", "B3_B1_c1.5 + Rev20", "B3_CJM2_WF + Rev20"]:
        dc = res[nm]["decay"]
        log(f"   {nm:<22s}: decay={dc:.3f}, turn={res[nm]['turn_yr']:.1f}x/yr -> {'PASS' if dc < 0.20 else 'FAIL'}")
    log(f"4. 黑箱盲测状态: 2024–2026 严密封存，尚未触碰！等待审稿拍板后一次性开卷。")
    log(f"总耗时: {time.time() - t0:.1f}s")

    # 保存纯文本报告 + 严格 <= 2023-12-31 的 JSON 数据供可视化
    report_path = OUT_DIR / "step10_anti_overfit_2014_2023.txt"
    report_path.write_text("\n".join(lines), encoding="utf-8")

    # 降采样净值曲线（每周采样一次以减小 HTML 体积，严格 <= 2023-12-31）
    nav_keys = [
        "B0_BH_EW",
        "B0_VOLTGT",
        "B0_MA60_VOLTGT",
        "B1_SAT_c1.5",
        "B2_CJM2_WF_AUTO",
        "B2_CJM3_WF_AUTO",
        "B3_B1_c1.5 + Rev20",
        "B3_CJM2_WF + Rev20",
    ]
    ref_idx = res["B0_BH_EW"]["nav3_series"].index
    assert ref_idx.max() <= VAULT_CUTOFF
    sample_pos = sorted(set(list(range(0, len(ref_idx), 5)) + [len(ref_idx) - 1]))
    sample_dates = [str(ref_idx[i]) for i in sample_pos]
    nav_json = {}
    for k in nav_keys:
        s = res[k]["nav3_series"].reindex(ref_idx).ffill().bfill()
        nav_json[k] = [round(float(s.iloc[i]), 4) for i in sample_pos]

    def _strip_nav(d: dict) -> dict:
        return {k: v for k, v in d.items() if k != "nav3_series"}

    summary_json = {
        "vault_cutoff": VAULT_CUTOFF,
        "eval_range": [EVAL_START, str(ref_idx.max())],
        "main_table": {nm: _strip_nav(res[nm]) for nm in order_main},
        "plateaus": {
            "b1_c": [{"param": c, **_strip_nav(b1_plateau[c])} for c in c_grid],
            "cjm2_lam": [{"param": l, **_strip_nav(cjm2_res[l]), **cjm2_meta[l]} for l in lam_grid],
            "cjm3_lam": [{"param": l, **_strip_nav(cjm3_res[l]), **cjm3_meta[l]} for l in lam_grid],
            "jm2_lam": [{"param": l, **_strip_nav(jm2_res[l])} for l in lam_grid],
            "jm3_lam": [{"param": l, **_strip_nav(jm3_res[l])} for l in lam_grid],
        },
        "wf_lambda_log": {
            "cjm2": log_cjm2_wf,
            "cjm3": log_cjm3_wf,
        },
        "dates": sample_dates,
        "nav3": nav_json,
    }
    json_path = OUT_DIR / "step10_anti_overfit_2014_2023.json"
    json_path.write_text(json.dumps(summary_json, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[SAVED] {report_path}")
    print(f"[SAVED] {json_path}")


if __name__ == "__main__":
    main()
