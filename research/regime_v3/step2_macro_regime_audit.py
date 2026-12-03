# -*- coding: utf-8 -*-
"""Regime V3 · Step 2：候选主周期地基（A1/A2/B/C_HMM/D vs R0/S5）六维策略无关大考。

严格约束：
- 纯只读缓存，零修改生产代码，零接入任何老 AR4.8/4.9 选股或交易腿；
- 所有周期状态严格仅使用 T 日收盘可知信息；
- 收益归因严格采用 T 收盘状态 -> T+2 日收益（保守跳过 T->T+1 隔夜）或 T+1 开盘 -> T+20 收盘。
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
OUT_DIR.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import ar1_regime, s5_labels  # noqa: E402


# ===================== 确认期/非对称滞回通用工具 =====================
def apply_confirm(raw: list[str | None], confirm: int = 3, fast_states: set[str] | None = None, fast_confirm: int = 1) -> list[str | None]:
    """严格因果状态确认器：普通状态需连续 confirm 天切换；fast_states（如急跌下行）仅需 fast_confirm 天。"""
    fast_states = fast_states or set()
    out, cur, cand, cnt = [], None, None, 0
    for v in raw:
        if v is None:
            out.append(None)
            continue
        if cur is None:
            cur = v
            out.append(cur)
            continue
        if v == cur:
            cand, cnt = None, 0
            out.append(cur)
            continue
        req = fast_confirm if v in fast_states else confirm
        if req <= 1:
            cur, cand, cnt = v, None, 0
        else:
            if v == cand:
                cnt += 1
            else:
                cand, cnt = v, 1
            if cnt >= req:
                cur, cand, cnt = v, None, 0
        out.append(cur)
    return out


# ===================== 候选主周期家族定义（全部 T 收盘可知） =====================
def family_a1_quad4(day: pd.DataFrame, ma_long: int = 60, ma_short: int = 20, b_mid: float = 50.0, b_rec: float = 45.0, confirm: int = 3) -> pd.Series:
    """A1：极简双尺度 4 态（中期位置 × 短期趋势与广度，零波动率、零效率比）。"""
    c = day["ew_close"]
    ml = c.rolling(ma_long).mean()
    ms = c.rolling(ma_short).mean()
    b = day["breadth20"]
    ok = (ml.notna() & ms.notna() & b.notna()).to_numpy()
    raw = []
    for k, cv, mlv, msv, bv in zip(ok, c.to_numpy(), ml.to_numpy(), ms.to_numpy(), b.to_numpy()):
        if not k:
            raw.append(None)
        elif cv >= mlv:
            raw.append("EXPANSION" if (cv > msv and bv >= b_mid) else "STAGNATION")
        else:
            raw.append("RECOVERY" if (cv > msv and bv >= b_rec) else "CONTRACTION")
    return pd.Series(apply_confirm(raw, confirm=confirm), index=day.index)


def family_a2_asym4(day: pd.DataFrame, ma_long: int = 60, ma_short: int = 20, b_mid: float = 50.0, b_rec: float = 45.0,
                    dd_th: float = -10.0, dvol_hi: float = 0.75, confirm: int = 3, fast_down: int = 1) -> pd.Series:
    """A2：非对称下行压力 4 态（在 A1 上增加下行半方差/急撤覆盖，且进入 CONTRACTION 支持非对称快切）。"""
    c = day["ew_close"]
    ml = c.rolling(ma_long).mean()
    ms = c.rolling(ma_short).mean()
    b = day["breadth20"]
    dd = day["ew_dd60"]
    dvp = day["dvol20_pct"]
    vas = day["vol_asym"]
    ok = (ml.notna() & ms.notna() & b.notna() & dvp.notna()).to_numpy()
    raw = []
    for k, cv, mlv, msv, bv, ddv, dvpv, vasv in zip(
        ok, c.to_numpy(), ml.to_numpy(), ms.to_numpy(), b.to_numpy(),
        dd.to_numpy(), dvp.to_numpy(), vas.to_numpy()
    ):
        if not k:
            raw.append(None)
            continue
        # 非对称下行压力覆盖：即使价格尚未破 MA60，只要从60日高点急撤或下行半方差显著高于上行波动且破 MA20，立即判下行
        crash_down = ((ddv <= dd_th) and (cv < msv) and (dvpv >= dvol_hi - 0.10)) or (
            (dvpv >= dvol_hi) and (vasv > 0.15) and (cv < msv)
        )
        if crash_down:
            raw.append("CONTRACTION")
        elif cv >= mlv:
            raw.append("EXPANSION" if (cv > msv and bv >= b_mid) else "STAGNATION")
        else:
            raw.append("RECOVERY" if (cv > msv and bv >= b_rec) else "CONTRACTION")
    return pd.Series(apply_confirm(raw, confirm=confirm, fast_states={"CONTRACTION"}, fast_confirm=fast_down), index=day.index)


def family_b_clock4(day: pd.DataFrame, span: int = 10, slope_win: int = 20, b_mid: float = 50.0, confirm: int = 3) -> pd.Series:
    """B：平滑广度四象限时钟（仅靠全市场参与度水平 × 斜率，不依赖指数价格均线）。"""
    bl = day["breadth20"].ewm(span=span, adjust=False).mean()
    slp = bl - bl.shift(slope_win)
    ok = (bl.notna() & slp.notna()).to_numpy()
    raw = []
    for k, bv, sv in zip(ok, bl.to_numpy(), slp.to_numpy()):
        if not k:
            raw.append(None)
        elif bv >= b_mid and sv >= 0:
            raw.append("EXPANSION")
        elif bv >= b_mid and sv < 0:
            raw.append("STAGNATION")
        elif bv < b_mid and sv < 0:
            raw.append("CONTRACTION")
        else:
            raw.append("RECOVERY")
    return pd.Series(apply_confirm(raw, confirm=confirm), index=day.index)


def family_d_dual4(day: pd.DataFrame, ma_long: int = 60, ma_short: int = 20, b_mid: float = 50.0, b_rec: float = 45.0, confirm: int = 3) -> pd.Series:
    """D：双锚复合 4 态（50% 全A等权 + 50% 沪深300 合成价格锚，检验纳入大盘锚的效果）。"""
    c = day["mix_close"]
    ml = c.rolling(ma_long).mean()
    ms = c.rolling(ma_short).mean()
    b = day["breadth20"]
    dd = (c / c.rolling(60).max() - 1.0) * 100.0
    dvp = day["dvol20_pct"]
    vas = day["vol_asym"]
    ok = (ml.notna() & ms.notna() & b.notna() & dvp.notna()).to_numpy()
    raw = []
    for k, cv, mlv, msv, bv, ddv, dvpv, vasv in zip(
        ok, c.to_numpy(), ml.to_numpy(), ms.to_numpy(), b.to_numpy(),
        dd.to_numpy(), dvp.to_numpy(), vas.to_numpy()
    ):
        if not k:
            raw.append(None)
            continue
        crash_down = ((ddv <= -10.0) and (cv < msv) and (dvpv >= 0.65)) or (
            (dvpv >= 0.75) and (vasv > 0.15) and (cv < msv)
        )
        if crash_down:
            raw.append("CONTRACTION")
        elif cv >= mlv:
            raw.append("EXPANSION" if (cv > msv and bv >= b_mid) else "STAGNATION")
        else:
            raw.append("RECOVERY" if (cv > msv and bv >= b_rec) else "CONTRACTION")
    return pd.Series(apply_confirm(raw, confirm=confirm, fast_states={"CONTRACTION"}, fast_confirm=1), index=day.index)


# ===================== 纯 NumPy 严格因果 4 态对角高斯 HMM =====================
def _fit_diag_hmm(X: np.ndarray, K: int = 4, n_iter: int = 40, seed: int = 42) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """在训练矩阵 X (T, D) 上拟合对角高斯 HMM（无 sklearn 依赖，完全确定性）。"""
    T, D = X.shape
    rng = np.random.default_rng(seed)
    # 确定性按第一主分量（动量-下行波动复合）分位初始化质心，避免随机漂移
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

    def _log_emit(Xm: np.ndarray) -> np.ndarray:
        # (T, K)
        diff = Xm[:, None, :] - means[None, :, :]
        return -0.5 * np.sum(np.log(2.0 * np.pi * vars_[None, :, :]) + (diff ** 2) / vars_[None, :, :], axis=2)

    for _ in range(n_iter):
        logB = _log_emit(X)
        # Forward (scaled in log space)
        log_alpha = np.zeros((T, K))
        log_alpha[0] = np.log(pi + 1e-12) + logB[0]
        logA = np.log(A + 1e-12)
        for t in range(1, T):
            m = log_alpha[t - 1][:, None] + logA
            mx = m.max(axis=0)
            log_alpha[t] = mx + np.log(np.sum(np.exp(m - mx), axis=0)) + logB[t]
        # Backward
        log_beta = np.zeros((T, K))
        for t in range(T - 2, -1, -1):
            m = logA + (logB[t + 1] + log_beta[t + 1])[None, :]
            mx = m.max(axis=1)
            log_beta[t] = mx + np.log(np.sum(np.exp(m - mx[:, None]), axis=1))
        # Gamma
        lg = log_alpha + log_beta
        lg -= lg.max(axis=1, keepdims=True)
        gamma = np.exp(lg)
        gamma /= gamma.sum(axis=1, keepdims=True) + 1e-12
        # Xi sum
        xi_sum = np.zeros((K, K))
        for t in range(T - 1):
            m = log_alpha[t][:, None] + logA + (logB[t + 1] + log_beta[t + 1])[None, :]
            m -= m.max()
            e = np.exp(m)
            xi_sum += e / (e.sum() + 1e-12)
        # M-step (带轻度正则防奇异与坍缩)
        pi = np.maximum(gamma[0], 1e-4); pi /= pi.sum()
        A = xi_sum + 0.5
        A /= A.sum(axis=1, keepdims=True)
        nk = gamma.sum(axis=0) + 1e-6
        means = (gamma.T @ X) / nk[:, None]
        for k in range(K):
            diff = X - means[k]
            vars_[k] = np.maximum((gamma[:, k][:, None] * (diff ** 2)).sum(axis=0) / nk[k], 0.10)
    return pi, A, means, vars_


def _hmm_forward_filter(X: np.ndarray, pi: np.ndarray, A: np.ndarray, means: np.ndarray, vars_: np.ndarray) -> np.ndarray:
    """严格纯前向滤波：t 日只用 0..t 观测，绝不用 t+1 之后信息。"""
    T = len(X)
    K = len(pi)
    diff = X[:, None, :] - means[None, :, :]
    logB = -0.5 * np.sum(np.log(2.0 * np.pi * vars_[None, :, :]) + (diff ** 2) / vars_[None, :, :], axis=2)
    logA = np.log(A + 1e-12)
    log_a = np.zeros((T, K))
    log_a[0] = np.log(pi + 1e-12) + logB[0]
    log_a[0] -= log_a[0].max()
    for t in range(1, T):
        m = log_a[t - 1][:, None] + logA
        mx = m.max(axis=0)
        v = mx + np.log(np.sum(np.exp(m - mx), axis=0)) + logB[t]
        log_a[t] = v - v.max()
    return np.argmax(log_a, axis=1)


def family_c_hmm4_causal(day: pd.DataFrame, confirm: int = 2) -> pd.Series:
    """C：严格因果扩展窗口 4 态高斯 HMM（每年仅用 <Y 年数据拟合，Y 年纯前向滤波，零未来函数）。"""
    feat_cols = ["ew_mom20", "dvol20", "breadth20", "b20_chg10"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    out = pd.Series(None, index=day.index, dtype=object)

    # 每年扩展训练（2013年起有完整 3 年训练数据；2011~2012留空以防冷启动污染）
    for y in range(2013, 2027):
        tr_mask = valid_mask & (day.index < f"{y}-01-01")
        te_mask = valid_mask & (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01")
        if tr_mask.sum() < 400 or te_mask.sum() == 0:
            continue
        Xtr_raw = df.loc[tr_mask].to_numpy(dtype=np.float64)
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)
        pi, A, means, vars_ = _fit_diag_hmm(Xtr, K=4, n_iter=35)

        # 按训练期质心语义对齐（零人工阈值，仅按相对大小排序）：
        # dim0=ew_mom20, dim1=dvol20, dim2=breadth20, dim3=b20_chg10
        # 1) 最高下行波动且负动量 -> CONTRACTION (按 dvol20 - ew_mom20 最高)
        c_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != c_idx]
        # 2) 余下中最高广度+动量 -> EXPANSION
        e_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != e_idx]
        # 3) 余下两个按广度变化/动量分：广度斜率更高/低位回升 -> RECOVERY，另一为 STAGNATION
        # 更稳健语义：按 breadth20 水平区分：breadth 较高 -> STAGNATION（高位滞涨），breadth 较低 -> RECOVERY（低位修复）
        rem_sorted = sorted(rem, key=lambda k: means[k, 2])
        r_idx, s_idx = rem_sorted[0], rem_sorted[1]
        name_map = {e_idx: "EXPANSION", s_idx: "STAGNATION", c_idx: "CONTRACTION", r_idx: "RECOVERY"}

        # 用截至 Y 年末的因果序列跑纯前向滤波（仅截取 Y 年）
        up_to_y = valid_mask & (day.index < f"{y+1}-01-01")
        Xall = np.clip((df.loc[up_to_y].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        states_all = _hmm_forward_filter(Xall, pi, A, means, vars_)
        idx_all = day.index[up_to_y]
        te_pos = (idx_all >= f"{y}-01-01") & (idx_all < f"{y+1}-01-01")
        out.loc[idx_all[te_pos]] = [name_map[int(k)] for k in states_all[te_pos]]

    if confirm > 1:
        vals = out.tolist()
        out = pd.Series(apply_confirm(vals, confirm=confirm), index=day.index)
    return out


# ===================== 统计评估指标库 =====================
def eta2(y: pd.Series, lab: pd.Series) -> float:
    df = pd.DataFrame({"y": y, "lab": lab}).dropna()
    if len(df) < 50:
        return np.nan
    m = df["y"].mean()
    sst = ((df["y"] - m) ** 2).sum()
    if sst <= 0:
        return np.nan
    ssb = sum(len(g) * (g["y"].mean() - m) ** 2 for _, g in df.groupby("lab"))
    return float(ssb / sst)


def regime_health(day: pd.DataFrame, lab: pd.Series, lo: str = "2011-01-01", hi: str = "2026-12-01") -> dict:
    m = (day.index >= lo) & (day.index < hi) & lab.notna()
    s = lab[m]
    d = day[m]
    sp = (s != s.shift()).cumsum()
    lens = s.groupby(sp).size()
    vc = s.value_counts(normalize=True) * 100.0
    yrs = len(s) / 242.0
    return {
        "n_states": int(s.nunique()),
        "min_pct": float(vc.min()),
        "max_pct": float(vc.max()),
        "sw_yr": float((len(lens) - 1) / yrs),
        "frag_le2%": float((lens <= 2).mean() * 100.0),
        "avg_len": float(lens.mean()),
        "eta2_rv20": eta2(d["fwd_rv20"], s),
        "eta2_dvol20": eta2(d["fwd_dvol20"], s),
        "eta2_mdd20": eta2(d["fwd_mdd20_ew"], s),
        "eta2_ret20": eta2(d["fwd_ew_20"], s),
    }


def state_profile(day: pd.DataFrame, lab: pd.Series, lo: str, hi: str) -> pd.DataFrame:
    m = (day.index >= lo) & (day.index < hi) & lab.notna()
    d = day.loc[m].copy()
    d["lab"] = lab.loc[m]
    sp = (d["lab"] != d["lab"].shift()).cumsum()
    sp_df = d.groupby(sp)["lab"].agg(["first", "size"])
    rows = []
    for k, g in d.groupby("lab"):
        r20 = g["fwd_ew_20"].dropna()
        r5 = g["fwd_ew_5"].dropna()
        mdd = g["fwd_mdd20_ew"].dropna()
        q05 = r20.quantile(0.05) if len(r20) >= 20 else np.nan
        cvar05 = r20[r20 <= q05].mean() if np.isfinite(q05) else np.nan
        # 日收益次日收益自相关（在状态内部：当 T 日处于状态 k 时，ew_r1[T] 与 ew_r1[T+1] 的相关）
        ac1 = g["ew_r1"].corr(day["ew_r1"].shift(-1).reindex(g.index))
        rows.append({
            "state": k,
            "days": len(g),
            "pct%": 100.0 * len(g) / len(d),
            "avg_len": float(sp_df.loc[sp_df["first"] == k, "size"].mean()),
            "ew_f5%": r5.mean(),
            "ew_f20%": r20.mean(),
            "hit20%": (r20 > 0).mean() * 100.0,
            "cvar05_20%": cvar05,
            "mdd20%": mdd.mean(),
            "fwd_rv20": g["fwd_rv20"].mean(),
            "fwd_dvol20": g["fwd_dvol20"].mean(),
            "hs300_f20%": g["fwd_hs300_20"].mean(),
            "ac1_next": ac1,
        })
    return pd.DataFrame(rows).set_index("state")


def cross_asset_portrait(day: pd.DataFrame, lab: pd.Series, lo: str = "2014-01-01", hi: str = "2026-11-27") -> pd.DataFrame:
    """严格 T 收盘状态 -> T+2 日跨资产年化收益 & 夏普（零未来函数）。"""
    m = (day.index >= lo) & (day.index < hi) & lab.notna()
    s = lab.loc[m]
    assets = {
        "EW": day["ew_r1"].shift(-2).reindex(s.index),
        "HS300": day["hs300_r1"].shift(-2).reindex(s.index),
        "CSI1000": day["csi1000_r1"].shift(-2).reindex(s.index),
        "DIV": day["etf_div"].shift(-2).reindex(s.index),
        "BOND": day["etf_bond"].shift(-2).reindex(s.index),
        "GOLD": day["etf_gold"].shift(-2).reindex(s.index),
        "NDX": day["etf_ndx"].shift(-2).reindex(s.index),
    }
    rows = []
    for k in sorted(s.unique()):
        mk = (s == k)
        row = {"state": k, "days": int(mk.sum()), "pct%": 100.0 * mk.mean()}
        for an, ser in assets.items():
            r = ser[mk].dropna()
            if len(r) >= 20:
                ann = r.mean() * 242 * 100.0
                sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0
                row[f"{an}_ann"] = ann
                row[f"{an}_sh"] = sh
        rows.append(row)
    return pd.DataFrame(rows).set_index("state")


def neutral_multi_asset_wf(day: pd.DataFrame, lab: pd.Series, cost: float = 0.001, start_year: int = 2016) -> dict:
    """策略无关多资产 Walk-Forward（2016~2026 样本外）：
    每年只用过去数据（2013-08 ~ Y-1），给每个状态挑夏普最高的 1 个大类资产（从 EW/HS300/DIV/BOND/GOLD/NDX 六选一），
    并在 Y 年按 T->T+2 持有，同时测仅权益 vs 国债（EW vs BOND）二选一。
    """
    pool_all = {
        "EW": day["ew_r1"], "HS300": day["hs300_r1"], "DIV": day["etf_div"],
        "BOND": day["etf_bond"], "GOLD": day["etf_gold"], "NDX": day["etf_ndx"],
    }
    pool_eqb = {"EW": day["ew_r1"], "BOND": day["etf_bond"]}

    def _run(pool: dict[str, pd.Series], c_rate: float) -> tuple[float, float, float, float]:
        fwd = {k: v.shift(-2) for k, v in pool.items()}
        chosen = pd.Series(None, index=day.index, dtype=object)
        for y in range(start_year, 2027):
            tr = (day.index >= "2013-08-01") & (day.index < f"{y}-01-01") & lab.notna()
            te = (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01") & lab.notna()
            if tr.sum() < 200 or te.sum() == 0:
                continue
            mapping = {}
            for st in lab[tr].unique():
                ms = tr & (lab == st)
                if ms.sum() < 25:
                    mapping[st] = "BOND"
                    continue
                best_a, best_sh = "BOND", -1e9
                for an, ser in fwd.items():
                    r = ser[ms].dropna()
                    if len(r) < 25 or r.std() == 0:
                        continue
                    sh = r.mean() / r.std() * np.sqrt(242)
                    if sh > best_sh:
                        best_sh, best_a = sh, an
                mapping[st] = best_a
            chosen.loc[te] = lab.loc[te].map(lambda z: mapping.get(z, "BOND"))
        chosen = chosen.dropna()
        rets = pd.Series([fwd[a].loc[dt] for dt, a in chosen.items()], index=chosen.index).fillna(0.0)
        sw = (chosen != chosen.shift()).astype(float)
        sw.iloc[0] = 0.0
        net = rets - sw * c_rate * 2.0  # 双边切换成本
        nav = (1.0 + net).cumprod()
        yrs = len(net) / 242.0
        ann = (nav.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
        dd = -(nav / nav.cummax() - 1.0).min() * 100.0
        sh = net.mean() / net.std() * np.sqrt(242) if net.std() > 0 else 0.0
        sw_yr = sw.sum() / yrs
        return ann, dd, sh, sw_yr

    a1, d1, s1, sw1 = _run(pool_eqb, cost)
    _, _, s1_3x, _ = _run(pool_eqb, cost * 3)
    a2, d2, s2, sw2 = _run(pool_all, cost)
    _, _, s2_3x, _ = _run(pool_all, cost * 3)
    return {
        "eqb_ann": a1, "eqb_dd": d1, "eqb_sh": s1, "eqb_sh3x": s1_3x, "eqb_sw": sw1,
        "all6_ann": a2, "all6_dd": d2, "all6_sh": s2, "all6_sh3x": s2_3x, "all6_sw": sw2,
    }


def factor_portrait(day: pd.DataFrame, fund_fac: pd.DataFrame, lab: pd.Series, lo: str, hi: str) -> pd.DataFrame:
    j = fund_fac.join(lab.rename("lab"), how="inner")
    j = j[(j.index >= lo) & (j.index < hi) & j["lab"].notna()]
    fnames = ["quality_roe", "value_ep", "growth_np", "large_cap", "small_cap", "lowvol", "mom60", "rev20"]
    rows = []
    for k, g in j.groupby("lab"):
        r = {"state": k, "days": len(g), "univ20%": g["univ20"].mean()}
        for f in fnames:
            r[f"EX_{f}"] = g[f"ex_{f}"].mean()
        rows.append(r)
    return pd.DataFrame(rows).set_index("state")


def historical_mirror(day: pd.DataFrame, schemes: dict[str, pd.Series]) -> str:
    windows = [
        ("14H2-15H1杠杆牛", "2014-07-01", "2015-06-12"),
        ("15股灾三波暴跌", "2015-06-15", "2016-01-28"),
        ("16-17大盘慢牛/小盘熊", "2016-02-01", "2017-12-31"),
        ("18单边熊", "2018-01-01", "2018-12-31"),
        ("19-21结构牛", "2019-01-01", "2021-02-18"),
        ("22-23存量熊震荡", "2022-01-01", "2023-12-31"),
        ("24.1微盘股灾", "2024-01-01", "2024-02-05"),
        ("24.9脉冲启动", "2024-09-24", "2024-11-15"),
        ("25科技牛", "2025-01-01", "2025-12-31"),
        ("26回调熊", "2026-01-01", "2026-11-27"),
    ]
    lines = ["== 历史大考 10 窗口照妖镜（各态天数占比 %）=="]
    for wname, lo, hi in windows:
        sub = day[(day.index >= lo) & (day.index <= hi)]
        ew_r = (sub["ew_close"].iloc[-1] / sub["ew_close"].iloc[0] - 1.0) * 100.0
        hs_r = (sub["idx_000300"].iloc[-1] / sub["idx_000300"].iloc[0] - 1.0) * 100.0
        lines.append(f"\n[{wname}] ({lo}~{hi}, n={len(sub)}, EW={ew_r:+.1f}%, HS300={hs_r:+.1f}%)")
        for sname, lab in schemes.items():
            s = lab.reindex(sub.index).dropna()
            if len(s) == 0:
                lines.append(f"  {sname:10s}: (no data)")
                continue
            vc = (s.value_counts(normalize=True) * 100.0).round(0).to_dict()
            fmt = ", ".join(f"{k}:{int(v)}%" for k, v in vc.items() if v >= 5)
            lines.append(f"  {sname:10s}: {fmt}")
    return "\n".join(lines)


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    fund_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_fund_2013_2026.parquet")

    schemes = {
        "R0_AR1": ar1_regime(day, "idx_000001"),
        "S5_v2": s5_labels(day, 0.25, 0.70, 60, 2),
        "A1_QUAD4": family_a1_quad4(day, 60, 20, 50.0, 45.0, confirm=3),
        "A2_ASYM4": family_a2_asym4(day, 60, 20, 50.0, 45.0, -10.0, 0.75, confirm=3, fast_down=1),
        "B_CLOCK4": family_b_clock4(day, span=10, slope_win=20, b_mid=50.0, confirm=3),
        "C_HMM4": family_c_hmm4_causal(day, confirm=2),
        "D_DUAL4": family_d_dual4(day, 60, 20, 50.0, 45.0, confirm=3),
    }

    # 保存各方案标签供 Step 3（战术层与风格轴正交审计）复用
    pd.DataFrame(schemes).to_parquet(CACHE_V3 / "macro_regime_labels_2010_2026.parquet")

    report = []
    report.append("=== 1. 地基健康度与三维区分度总表（统一口径：2013-01 ~ 2026-11，保证 C_HMM4 公平同窗） ===")
    h_rows = []
    for k, lab in schemes.items():
        r = regime_health(day, lab, "2013-01-01", "2026-11-27")
        r["scheme"] = k
        h_rows.append(r)
    H = pd.DataFrame(h_rows).set_index("scheme")
    report.append(H.round(3).to_string())

    report.append("\n=== 2. 策略无关多资产 Walk-Forward（2016~2026 OOS，严禁老 AR 腿） ===")
    wf_rows = []
    for k, lab in schemes.items():
        r = neutral_multi_asset_wf(day, lab, cost=0.001, start_year=2016)
        r["scheme"] = k
        wf_rows.append(r)
    WF = pd.DataFrame(wf_rows).set_index("scheme")
    report.append(WF.round(3).to_string())

    report.append("\n=== 3. 逐方案各状态三维画像（分时代：2010-2018 vs 2019-2026 vs 2022-2026） ===")
    for k in ["A1_QUAD4", "A2_ASYM4", "B_CLOCK4", "C_HMM4", "D_DUAL4"]:
        report.append(f"\n>>> {k} <<<")
        lo_a = "2013-01-01" if k == "C_HMM4" else "2010-01-01"
        for tag, lo, hi in [(f"EraA({lo_a[:4]}-18)", lo_a, "2019-01-01"),
                            ("EraB(19-26)", "2019-01-01", "2026-11-27"),
                            ("Modern(22-26)", "2022-01-01", "2026-11-27")]:
            report.append(f"  -- {tag}")
            report.append(state_profile(day, schemes[k], lo, hi).round(2).to_string())

    report.append("\n=== 4. 跨资产地皮画像（2014-01 ~ 2026-11，T 收盘状态 -> T+2 日年化% / 夏普） ===")
    for k in ["A1_QUAD4", "A2_ASYM4", "B_CLOCK4", "C_HMM4", "D_DUAL4", "R0_AR1", "S5_v2"]:
        report.append(f"\n-- {k}")
        report.append(cross_asset_portrait(day, schemes[k]).round(2).to_string())

    report.append("\n=== 5. 中性基本面+价量横截面因子画像（剔除后50%微盘，2013-18 vs 2019-26，20日超额%） ===")
    for k in ["A1_QUAD4", "A2_ASYM4", "B_CLOCK4", "C_HMM4"]:
        report.append(f"\n-- {k} [2013-2018]")
        report.append(factor_portrait(day, fund_fac, schemes[k], "2013-01-01", "2019-01-01").round(2).to_string())
        report.append(f"-- {k} [2019-2026]")
        report.append(factor_portrait(day, fund_fac, schemes[k], "2019-01-01", "2026-11-27").round(2).to_string())

    report.append("\n" + historical_mirror(day, schemes))

    # 参数高原稳健性（重点检验 A1/A2/B 在 confirm={1,2,3,4} 与邻域网格上是否出现断崖）
    report.append("\n=== 6. 参数高原与确认期抗脆弱检验（2016~2026 WF 夏普 & 区分度） ===")
    pr = []
    for ml, ms, bm, cf in itertools.product([40, 60, 90], [15, 20, 30], [45.0, 50.0, 55.0], [1, 2, 3, 4]):
        if ms >= ml:
            continue
        lab = family_a2_asym4(day, ml, ms, bm, bm - 5.0, -10.0, 0.75, confirm=cf, fast_down=1)
        h = regime_health(day, lab, "2013-01-01", "2026-11-27")
        w = neutral_multi_asset_wf(day, lab, cost=0.001, start_year=2016)
        pr.append({"fam": "A2_ASYM4", "cf": cf, "ml": ml, "ms": ms, "bm": bm,
                   "sw_yr": h["sw_yr"], "frag": h["frag_le2%"], "eta_rv": h["eta2_rv20"], "eta_mdd": h["eta2_mdd20"],
                   "eqb_sh": w["eqb_sh"], "eqb_sh3x": w["eqb_sh3x"], "all6_sh": w["all6_sh"], "all6_sh3x": w["all6_sh3x"]})
    for spn, swin, bm, cf in itertools.product([5, 10, 15], [15, 20, 30], [45.0, 50.0, 55.0], [1, 2, 3, 4]):
        lab = family_b_clock4(day, spn, swin, bm, confirm=cf)
        h = regime_health(day, lab, "2013-01-01", "2026-11-27")
        w = neutral_multi_asset_wf(day, lab, cost=0.001, start_year=2016)
        pr.append({"fam": "B_CLOCK4", "cf": cf, "ml": spn, "ms": swin, "bm": bm,
                   "sw_yr": h["sw_yr"], "frag": h["frag_le2%"], "eta_rv": h["eta2_rv20"], "eta_mdd": h["eta2_mdd20"],
                   "eqb_sh": w["eqb_sh"], "eqb_sh3x": w["eqb_sh3x"], "all6_sh": w["all6_sh"], "all6_sh3x": w["all6_sh3x"]})
    P = pd.DataFrame(pr)
    P.to_parquet(OUT_DIR / "step2_plateau.parquet")
    report.append(P.groupby(["fam", "cf"])[["sw_yr", "frag", "eta_rv", "eta_mdd", "eqb_sh", "eqb_sh3x", "all6_sh", "all6_sh3x"]].median().round(3).to_string())
    report.append("\n全网格分位（10% / 50% / 90%）：")
    report.append(P.groupby("fam")[["eqb_sh", "eqb_sh3x", "all6_sh", "all6_sh3x", "eta_rv", "eta_mdd"]].quantile([0.1, 0.5, 0.9]).round(3).to_string())

    txt = "\n".join(report)
    out_fp = OUT_DIR / "step2_macro_regime_audit.txt"
    out_fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {out_fp} ({len(txt)} chars)")
    print(H.round(3).to_string())
    print("\nWF:")
    print(WF.round(3).to_string())


if __name__ == "__main__":
    main()
