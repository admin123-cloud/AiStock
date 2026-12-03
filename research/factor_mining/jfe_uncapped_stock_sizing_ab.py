# -*- coding: utf-8 -*-
"""AR4.9 核心探索：移除进攻期国家队死档位（35/50/65%），改用 JFE 波动率直接控制进攻个股仓位（温和满仓/高波减仓）。

严格纯因果、零未来函数、A 股现货无杠杆（w_max = 1.0）、零改动生产代码：
1. 移除国家队分位动态仓位（减少 3 个过拟合硬阈值），进攻期个股总仓位直接由未缩放策略自身 60 日二阶矩已实现波动率决定：
     stock_cap(t) = clip((vol_target / rvol_60d(t))^gamma, w_min, max_cap)
   其中 max_cap ∈ {0.85, 1.00}，温和慢牛时最高可放大至 85%~100% 吃满强势股 Alpha，高波前夜自动缩仓至 20%~40%！
2. 减仓/闲置资金两种泊车方式对照：
   - park="bond"：纯泊十年国债 511260（彻底消灭进攻期宽基高波噪声，最简最稳）；
   - park="jfe_broad"：交由 JFE 缩放后的进攻宽基 + 十年国债。
3. 两条选股内核同台对照：CleanDual 现役选股（CD） vs DualAttack 2+2 双核选股（DA）。
4. 全维度验证：7 年 5 相位均值 / 剔除 2025 后 6 年 / 2020~2021 远古 / 2022~2025H1 现代 / 2025-07~2026-11 金库 / 2026 熊市 / 3x 成本 / 10万整手 / 月度尾部风险。
"""
from __future__ import annotations

import csv
import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3  # noqa: E402
import research.factor_mining.ar48_offensive_strong_buy_3layer as ob3  # noqa: E402
import research.factor_mining.jfe_vol_managed_momentum_ab as jm  # noqa: E402
import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar3_cross_asset_experiment import SAFE_BOND_CODE  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
BJ_TZ = timezone(timedelta(hours=8))

FULL_START = "2020-01-02"
FULL_END = "2026-11-26"
SEG_ANCIENT = ("2020-01-02", "2021-12-31")
SEG_MODERN_L1 = ("2022-01-04", "2025-06-30")
SEG_VAULT_L2 = ("2025-07-01", "2026-11-26")
SEG_2026 = ("2026-01-05", "2026-11-26")


@dataclass(frozen=True)
class UncapJfeSpec:
    spec_id: str
    group: str            # "bench" | "jfe_cd" | "jfe_da"
    pool_key: str         # "cd_base" | "mix_cd_hi60"
    sizing_mode: str      # "nt_cap"(现役国家队35/50/65) | "jfe_uncapped"
    max_stock_cap: float = 1.00
    w_min: float = 0.20
    vol_target: float = 0.28
    convexity: float = 1.3
    max_slots: int = 4
    off_etf_mode: str = "raw_broad"  # "raw_broad" | "jfe_broad" | "bond_only"
    base_trail_pct: float = 0.10


def make_specs() -> list[UncapJfeSpec]:
    return [
        # --- 基准对照 ---
        UncapJfeSpec("AR48_B0", "bench", "cd_base", "nt_cap", off_etf_mode="raw_broad"),
        UncapJfeSpec("AR49_Lite", "bench", "cd_base", "nt_cap", off_etf_mode="jfe_broad"),
        UncapJfeSpec("AR49_DualAttack", "bench", "mix_cd_hi60", "nt_cap", off_etf_mode="jfe_broad"),
        # --- 实验组 A：CleanDual 选股 · 移除国家队上限，改由 JFE 波动率控制个股仓位（6 组） ---
        UncapJfeSpec("JFE_CD_100_vt25_g13_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.25, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt28_g13_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt30_g13_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.30, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt28_g10_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.0, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_85_vt28_g13_5s_bnd", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=0.85, vol_target=0.28, convexity=1.3, max_slots=5, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt28_g13_jfetf", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="jfe_broad"),
        # --- 实验组 B：DualAttack 2+2 双核选股 · 移除国家队上限，改由 JFE 波动率控制个股仓位（5 组） ---
        UncapJfeSpec("JFE_DA_100_vt25_g13_bond", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.25, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_100_vt28_g13_bond", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_100_vt30_g13_bond", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.30, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_85_vt28_g13_5s_bnd", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=0.85, vol_target=0.28, convexity=1.3, max_slots=5, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_100_vt28_g13_jfetf", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="jfe_broad"),
    ]


def simulate_uncapped_jfe(
    env: dict[str, Any],
    off_pools: dict[str, dict[str, list[dict[str, Any]]]],
    ar_rvol60: dict[str, float],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: UncapJfeSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
) -> tuple[pd.Series, dict[str, Any]]:
    all_dates = env["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = env["code_to_class"]

    piv_c_full = env["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 100)])
    piv_o = env["piv_o"].loc[warm_dt:end_date]
    piv_c = piv_c_full.loc[warm_dt:end_date]
    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    etf_cost = float(ar3_mod.ETF_ONE_WAY_COST)
    buy_cost = float(ar1_mod.BUY_COST)
    sell_cost = float(ar1_mod.SELL_COST)

    daily_etf_r = piv_c.pct_change(fill_method=None)
    ret20 = piv_c.pct_change(20, fill_method=None)
    ma20 = piv_c.rolling(20).mean()
    above_ma20 = piv_c > ma20
    vol20 = daily_etf_r.rolling(20).std() * np.sqrt(242.0)
    etf_rvol60 = np.sqrt((daily_etf_r ** 2).rolling(60, min_periods=20).mean() * 252.0)
    risk_adj_mom = ret20 / (vol20 + 0.05)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    def _stock_cap_for_day(dt_k: str, reg_k: str, sig_k: dict[str, float]) -> float:
        if reg_k not in ("offensive", "extreme_offensive"):
            return 0.0
        erp = float(sig_k.get("erp_pct", 5.5))
        if 0.0 < erp < 5.0:
            return 0.0
        if spec.sizing_mode == "nt_cap":
            return etf3._cap_ar45(dt_k, reg_k, sig_k)
        if spec.sizing_mode == "fixed":
            return float(spec.max_stock_cap)
        # JFE 波动率直接控制进攻个股仓位（移除国家队 35/50/65% 死档位）
        rv = ar_rvol60.get(dt_k)
        if rv is None or rv <= 1e-4:
            return min(spec.max_stock_cap, 0.70)
        raw_w = (spec.vol_target / rv) ** spec.convexity
        return float(np.clip(raw_w, spec.w_min, spec.max_stock_cap))

    def _pick_etf_weighted(prev_dt: str, is_off: bool, sig_prev: dict[str, float]) -> dict[str, float]:
        if prev_dt not in ret20.index:
            return {SAFE_BOND_CODE: 1.0}
        if is_off and spec.off_etf_mode == "bond_only":
            return {SAFE_BOND_CODE: 1.0}

        r20_row = ret20.loc[prev_dt]
        ram_row = risk_adj_mom.loc[prev_dt]
        a_row = above_ma20.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
        rv60_row = etf_rvol60.loc[prev_dt]
        sb20 = float(sig_prev.get("sb_net_20d_yi", 0.0))

        def _score_pool(pool: list[str], use_ram: bool) -> list[tuple[str, float, float]]:
            res = []
            for c in pool:
                if c not in r20_row.index or pd.isna(r20_row[c]) or pd.isna(ram_row.get(c)):
                    continue
                if not (bool(a_row.get(c, False)) and float(r20_row[c]) > 0.0):
                    continue
                if c in hk_codes and sb20 < 0.0:
                    continue
                sc = float(ram_row[c] if use_ram else r20_row[c])
                if c in hk_codes and sb20 >= 600.0:
                    sc *= 1.25
                vol = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                res.append((c, sc, max(0.04, vol)))
            res.sort(key=lambda x: x[1], reverse=True)
            return res

        if is_off:
            cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
            if not cands:
                cands = _score_pool(non_cn_broad, use_ram=True)[:1]
        else:
            cands = _score_pool(non_cn_broad, use_ram=True)[:2]

        if not cands:
            return {SAFE_BOND_CODE: 1.0}
        if len(cands) >= 2:
            ivs = [1.0 / v for _, _, v in cands]
            s_iv = sum(ivs)
            weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, ivs)}
        else:
            weights = {cands[0][0]: 1.0}

        if not is_off:
            scaled: dict[str, float] = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    v = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                    mult = min(1.0, 0.18 / max(0.05, v))
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    bond_add += w * (1.0 - mult)
            if bond_add > 0.01:
                scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
            weights = scaled
        elif spec.off_etf_mode == "jfe_broad":
            scaled = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    rv = float(rv60_row.get(c, np.nan)) if pd.notna(rv60_row.get(c)) else 0.25
                    mult = float(np.clip((0.25 / max(0.05, rv)) ** 1.3, 0.20, 1.0))
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    bond_add += w * (1.0 - mult)
            if bond_add > 0.01:
                scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
            weights = scaled
        return weights

    def _etf_open(dt: str, c: str) -> float:
        if dt in piv_o.index and c in piv_o.columns and pd.notna(piv_o.loc[dt, c]) and float(piv_o.loc[dt, c]) > 0:
            return float(piv_o.loc[dt, c])
        if dt in piv_c.index and c in piv_c.columns and pd.notna(piv_c.loc[dt, c]) and float(piv_c.loc[dt, c]) > 0:
            return float(piv_c.loc[dt, c])
        return 0.0

    def _etf_close(dt: str, c: str) -> float:
        if dt in piv_c.index and c in piv_c.columns and pd.notna(piv_c.loc[dt, c]) and float(piv_c.loc[dt, c]) > 0:
            return float(piv_c.loc[dt, c])
        return _etf_open(dt, c)

    cash = 1.0
    stock_pos: dict[str, StockPos] = {}
    etf_shares: dict[str, float] = {}
    pending_stock_buys: list[dict[str, Any]] = []
    etf_target_norm: dict[str, float] = {}

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    stock_trades = 0
    off_caps_used: list[float] = []
    off_actual_stk_w: list[float] = []
    nav_list: list[float] = [1.0]

    hard_stop_pct = -0.10
    max_hold_days = 60

    for i in range(1, len(dates)):
        prev_dt = dates[i - 1]
        dt = dates[i]
        reg_prev = reg_map.get(prev_dt, "balanced")
        sig_prev = sig_map.get(prev_dt, {})

        # A. 除权除息
        for code, pos in stock_pos.items():
            ev = div_lookup.get((code, dt))
            if ev is not None:
                b10, c10 = ev
                cash_ps = c10 / 10.0
                mult = 1.0 + b10 / 10.0
                if cash_ps > 0:
                    cash += pos.shares * cash_ps
                if mult > 1.0:
                    pos.shares *= mult
                pos.entry_px = max(0.01, (pos.entry_px - cash_ps) / mult)
                pos.peak_close = max(0.01, (pos.peak_close - cash_ps) / mult)
                pos.last_close = max(0.01, (pos.last_close - cash_ps) / mult)

        is_off_prev = reg_prev in ("offensive", "extreme_offensive")
        reg_changed = (i >= 2) and (reg_prev != reg_map.get(dates[i - 2], reg_prev))

        # B. 评估 ETF 目标权重
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm)
        if reg_changed:
            need_etf_eval = True
        if need_etf_eval:
            etf_target_norm = _pick_etf_weighted(prev_dt, is_off_prev, sig_prev)
            if anchor_phase > 0 and (i == 1 or reg_changed):
                days_since_rebal = anchor_phase
            else:
                days_since_rebal = 0

        # C1. 股票退出
        dyn_stock_cap = _stock_cap_for_day(prev_dt, reg_prev, sig_prev)
        if is_off_prev and dyn_stock_cap > 0.0:
            off_caps_used.append(dyn_stock_cap)
        slot_w = dyn_stock_cap / max(1, spec.max_slots)

        to_sell_stocks: list[tuple[str, str]] = []
        for code, pos in stock_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is None:
                continue
            op, _hi, _lo, _cl, prev_cl = px_t
            if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                continue
            ret_prev = (pos.last_close / pos.entry_px) - 1.0
            dd_peak = (pos.last_close / pos.peak_close) - 1.0
            force_erp_exit = dyn_stock_cap <= 0.0
            exit_reason = ""
            if ret_prev <= hard_stop_pct:
                exit_reason = "hard_stop"
            elif dd_peak <= -spec.base_trail_pct:
                exit_reason = "trail_stop"
            elif reg_prev in ("defensive", "extreme_panic"):
                exit_reason = "regime_exit"
            elif force_erp_exit:
                exit_reason = "erp_exit"
            elif pos.days_held >= max_hold_days:
                exit_reason = "max_hold"
            if exit_reason:
                to_sell_stocks.append((code, exit_reason))

        for code, _ in to_sell_stocks:
            pos = stock_pos.pop(code)
            op = px_lookup[(code, dt)][0]
            cash += pos.shares * op * (1.0 - sell_cost)

        cur_stock_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in stock_pos.items()
        )
        cur_etf_val_open = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val_open + cur_etf_val_open + panic_ab_val

        # JFE 动态缩仓：在 5 日评估日若波动飙升导致当前个股权重高出目标仓位 >8%（死区防碎单），等比缩仓回流国债
        if spec.sizing_mode == "jfe_uncapped" and need_etf_eval and is_off_prev and stock_pos and total_eq_open > 1e-9:
            tgt_stk_val = total_eq_open * dyn_stock_cap
            if cur_stock_val_open > tgt_stk_val + 0.08 * total_eq_open:
                trim_ratio = 1.0 - max(0.0, tgt_stk_val / cur_stock_val_open)
                for code in list(stock_pos.keys()):
                    px_t = px_lookup.get((code, dt))
                    if px_t is None:
                        continue
                    op, _hi, _lo, _cl, prev_cl = px_t
                    if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                        continue
                    pos = stock_pos[code]
                    sell_sh = pos.shares * trim_ratio
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        nl = int(sell_sh / lot_sh)
                        if nl <= 0:
                            continue
                        sell_sh = min(pos.shares, nl * lot_sh)
                    pos.shares -= sell_sh
                    cash += sell_sh * op * (1.0 - sell_cost)
                    if pos.shares <= 1e-12:
                        del stock_pos[code]

        # B2. 冰点 30m
        pab_ev = sl_wb_w.get(dt)
        if pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_prev):
            target_pab = total_eq_open * 0.50
            if cash < target_pab and etf_shares:
                need = (target_pab - cash) / (1.0 - etf_cost)
                cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                if cur_e_val > 1e-9:
                    frac = min(1.0, need / cur_e_val)
                    for ec in list(etf_shares.keys()):
                        e_op = _etf_open(dt, ec)
                        if e_op <= 0 or etf_shares[ec] <= 1e-12:
                            continue
                        sell_sh = etf_shares[ec] * frac
                        etf_shares[ec] -= sell_sh
                        cash += sell_sh * e_op * (1.0 - etf_cost)
                        if etf_shares[ec] <= 1e-12:
                            del etf_shares[ec]
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab

        # C2. 进攻个股开仓（含温和期高仓位释放）
        if pending_stock_buys and is_off_prev and dyn_stock_cap > 0.0:
            for cand in pending_stock_buys:
                code = cand["code"]
                if code in stock_pos or len(stock_pos) >= spec.max_slots:
                    continue
                if cand["ind"] and any(p.industry == cand["ind"] for p in stock_pos.values()):
                    continue
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):
                    continue
                cur_stock_val_now = sum(
                    pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
                    for c, pos in stock_pos.items()
                )
                rem_budget = max(0.0, total_eq_open * dyn_stock_cap - cur_stock_val_now)
                target_notional = min(total_eq_open * slot_w, rem_budget)
                if target_notional <= 1e-4:
                    break
                if lot_mode:
                    lot_sh = 100.0 / capital_yuan
                    lot_cost = lot_sh * op
                    if lot_cost > target_notional * 1.15:
                        continue
                    n_lots = max(1, int(target_notional / lot_cost))
                    desired_spend = n_lots * lot_cost
                else:
                    desired_spend = target_notional

                if cash < desired_spend and etf_shares:
                    need = (desired_spend - cash) / (1.0 - etf_cost)
                    cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                    if cur_e_val > 1e-9:
                        frac = min(1.0, need / cur_e_val)
                        for ec in list(etf_shares.keys()):
                            e_op = _etf_open(dt, ec)
                            if e_op <= 0 or etf_shares[ec] <= 1e-12:
                                continue
                            sell_sh = etf_shares[ec] * frac
                            etf_shares[ec] -= sell_sh
                            cash += sell_sh * e_op * (1.0 - etf_cost)
                            if etf_shares[ec] <= 1e-12:
                                del etf_shares[ec]

                if lot_mode:
                    lot_sh = 100.0 / capital_yuan
                    lot_cost = lot_sh * op
                    n_lots = min(int(cash / lot_cost), max(1, int(desired_spend / lot_cost)))
                    if n_lots <= 0:
                        continue
                    spend = n_lots * lot_cost
                else:
                    spend = min(desired_spend, cash)
                    if spend <= 1e-4:
                        break
                shares = (spend * (1.0 - buy_cost)) / op
                cash -= spend
                stock_pos[code] = StockPos(
                    code=code, name=cand["name"], industry=cand["ind"] or "未分类",
                    shares=shares, entry_px=op, entry_date=dt, signal_date=prev_dt,
                    notice_date=cand.get("notice_date", ""), report_date=cand.get("report_date", ""),
                    pit_np_yoy=float(cand.get("pit_np_yoy") or 0.0), peak_close=op, last_close=op,
                )
                stock_trades += 1
        pending_stock_buys = []

        # C3. ETF 配置
        cur_etf_val_after_stock = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        etf_pool_budget = cash + cur_etf_val_after_stock
        cur_etf_norm = {
            c: (sh * _etf_open(dt, c)) / etf_pool_budget
            for c, sh in etf_shares.items()
            if etf_pool_budget > 1e-9 and sh > 1e-12
        }
        drift = sum(
            abs(cur_etf_norm.get(c, 0.0) - etf_target_norm.get(c, 0.0))
            for c in set(cur_etf_norm) | set(etf_target_norm)
        )
        need_trade_etf = need_etf_eval or (cash > total_eq_open * 0.03) or (drift > 0.10)

        if need_trade_etf and etf_pool_budget > 1e-6 and etf_target_norm:
            min_gap_norm = (min_rebal_gap_yuan / capital_yuan) if lot_mode else 1e-6
            for ec in list(etf_shares.keys()):
                e_op = _etf_open(dt, ec)
                if e_op <= 0:
                    continue
                cur_val = etf_shares[ec] * e_op
                tgt_val = etf_pool_budget * etf_target_norm.get(ec, 0.0)
                excess = cur_val - tgt_val
                if excess > (min_gap_norm if tgt_val > 1e-6 else 1e-6):
                    if lot_mode and tgt_val > 1e-6:
                        lot_sh = 100.0 / capital_yuan
                        sell_lots = int(excess / (e_op * lot_sh))
                        if sell_lots <= 0:
                            continue
                        sell_sh = min(etf_shares[ec], sell_lots * lot_sh)
                    else:
                        sell_sh = min(etf_shares[ec], excess / e_op)
                    if sell_sh <= 1e-12:
                        continue
                    etf_shares[ec] -= sell_sh
                    cash += sell_sh * e_op * (1.0 - etf_cost)
                    if etf_shares[ec] <= 1e-12:
                        del etf_shares[ec]

            buy_needs: dict[str, float] = {}
            total_buy_need = 0.0
            for ec, w in etf_target_norm.items():
                e_op = _etf_open(dt, ec)
                if e_op <= 0 or w <= 0:
                    continue
                cur_val = etf_shares.get(ec, 0.0) * e_op
                tgt_val = etf_pool_budget * w
                gap = tgt_val - cur_val
                if gap > min_gap_norm:
                    buy_needs[ec] = gap
                    total_buy_need += gap

            if total_buy_need > 1e-6 and cash > 1e-6:
                scale = min(1.0, cash / total_buy_need)
                for ec, bn in buy_needs.items():
                    e_op = _etf_open(dt, ec)
                    if e_op <= 0:
                        continue
                    spend = min(cash, bn * scale)
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        lot_cost = lot_sh * e_op
                        max_lots_cash = int(cash / lot_cost)
                        n_lots = min(max_lots_cash, int(spend / lot_cost))
                        if n_lots == 0 and bn >= 0.5 * lot_cost and max_lots_cash >= 1:
                            n_lots = 1
                        if n_lots <= 0:
                            continue
                        actual_spend = n_lots * lot_cost
                    else:
                        actual_spend = spend
                        if actual_spend <= 1e-9:
                            continue
                    add_sh = (actual_spend * (1.0 - etf_cost)) / e_op
                    etf_shares[ec] = etf_shares.get(ec, 0.0) + add_sh
                    cash -= actual_spend

        # D. 收盘市值
        if panic_ab_val > 1e-9 and pab_ev is not None:
            panic_ab_val *= (1.0 + float(pab_ev.get("daily_ret", 0.0)))
            if pab_ev.get("is_exit"):
                cash += panic_ab_val
                panic_ab_val = 0.0
        elif panic_ab_val > 1e-9:
            cash += panic_ab_val
            panic_ab_val = 0.0

        s_val_close = 0.0
        for code, pos in stock_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is not None and px_t[3] > 0:
                pos.last_close = px_t[3]
                if pos.last_close > pos.peak_close:
                    pos.peak_close = pos.last_close
            pos.days_held += 1
            s_val_close += pos.shares * pos.last_close

        e_val_close = sum(sh * _etf_close(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        tot_c = cash + s_val_close + e_val_close + panic_ab_val
        nav_list.append(tot_c)
        if is_off_prev and tot_c > 1e-9:
            off_actual_stk_w.append(s_val_close / tot_c * 100.0)

        # E. T日收盘选股
        today_reg = reg_map.get(dt, "balanced")
        today_cap = _stock_cap_for_day(dt, today_reg, sig_map.get(dt, {}))
        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0.0:
            cands = off_pools[spec.pool_key].get(dt)
            if cands:
                pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    meta = {
        "stock_trades": stock_trades,
        "cap_avg_pct": round(float(np.mean(off_caps_used) * 100.0), 1) if off_caps_used else 0.0,
        "cap_min_pct": round(float(np.min(off_caps_used) * 100.0), 1) if off_caps_used else 0.0,
        "cap_max_pct": round(float(np.max(off_caps_used) * 100.0), 1) if off_caps_used else 0.0,
        "stk_w_avg_pct": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,
    }
    return nav, meta


def make_ablation_specs() -> list[UncapJfeSpec]:
    return [
        # 逐年对照：核心基准 + 最优 JFE + 同仓位静态归因控制组
        UncapJfeSpec("AR48_B0", "bench", "cd_base", "nt_cap", off_etf_mode="raw_broad"),
        UncapJfeSpec("NT_CD_bond", "abl_cd", "cd_base", "nt_cap", off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_CD_70_bond", "abl_cd", "cd_base", "fixed", max_stock_cap=0.70, off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_CD_80_bond", "abl_cd", "cd_base", "fixed", max_stock_cap=0.80, off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_CD_100_bond", "abl_cd", "cd_base", "fixed", max_stock_cap=1.00, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt25_g13_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.25, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_CD_100_vt28_g13_bond", "jfe_cd", "cd_base", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("NT_DA_bond", "abl_da", "mix_cd_hi60", "nt_cap", off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_DA_70_bond", "abl_da", "mix_cd_hi60", "fixed", max_stock_cap=0.70, off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_DA_80_bond", "abl_da", "mix_cd_hi60", "fixed", max_stock_cap=0.80, off_etf_mode="bond_only"),
        UncapJfeSpec("FIX_DA_100_bond", "abl_da", "mix_cd_hi60", "fixed", max_stock_cap=1.00, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_100_vt25_g13_bond", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.25, convexity=1.3, off_etf_mode="bond_only"),
        UncapJfeSpec("JFE_DA_100_vt28_g13_bond", "jfe_da", "mix_cd_hi60", "jfe_uncapped", max_stock_cap=1.00, vol_target=0.28, convexity=1.3, off_etf_mode="bond_only"),
    ]


def _yearly_rets(nav: pd.Series) -> dict[str, float]:
    idx = pd.to_datetime(nav.index)
    s = pd.Series(nav.values, index=idx)
    out: dict[str, float] = {}
    for yr in range(2020, 2027):
        sub = s[s.index.year == yr]
        if len(sub) >= 2:
            prev_sub = s[s.index.year < yr]
            base = float(prev_sub.iloc[-1]) if len(prev_sub) > 0 else float(sub.iloc[0])
            out[f"y{yr}"] = round((float(sub.iloc[-1]) / base - 1.0) * 100.0, 1)
        else:
            out[f"y{yr}"] = 0.0
    return out


def main() -> None:
    is_abl = "--ablation" in sys.argv
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    title = "同仓位静态归因消融 + 逐年收益拆分" if is_abl else "移除国家队上限 · JFE 直接控制进攻个股仓位（温和满仓/高波减仓）"
    print(f"=== [{title}] {FULL_START} ~ {FULL_END} ===", flush=True)

    env = etf3.load_isolated_modern_env(FULL_START, FULL_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    jfe_sig = jm.build_whitebox_and_unscaled_vol_signals(env)
    off_data = ob3.build_offensive_pools_and_early_flags(env, FULL_START, FULL_END)
    ar_rvol60 = jfe_sig["ar_rvol"][60]
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= SEG_VAULT_L2[0]], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    specs = make_ablation_specs() if is_abl else make_specs()
    rows: list[dict[str, Any]] = []
    print("\n[Results: 5 相位均值 | 7Y / 3x / ex25 / 20-21 / 22-25H1 / V17 / 2026 / Lot10w / 进攻股仓范围]...", flush=True)

    for sp in specs:
        ann7, dd7, sh7, cal7, sh3, cal3 = [], [], [], [], [], []
        r_anc, r_l1, r_l2, r_26 = [], [], [], []
        tail0: dict[str, Any] = {}
        meta0: dict[str, Any] = {}
        yrs0: dict[str, float] = {}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_uncapped_jfe(env, off_data["pools"], ar_rvol60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ann7.append(ev["ann_ret_pct"]); dd7.append(ev["max_dd_pct"]); sh7.append(ev["sharpe"]); cal7.append(ev["calmar"])
                r_anc.append(etf3.slice_metrics(nav, dates, *SEG_ANCIENT)["cum_ret_pct"])
                r_l1.append(etf3.slice_metrics(nav, dates, *SEG_MODERN_L1)["cum_ret_pct"])
                r_l2.append(etf3.slice_metrics(nav, dates, *SEG_VAULT_L2)["cum_ret_pct"])
                r_26.append(etf3.slice_metrics(nav, dates, *SEG_2026)["cum_ret_pct"])
                if ph == 0:
                    tail0 = jm.compute_monthly_tail_and_ex2025(nav)
                    meta0 = meta
                    yrs0 = _yearly_rets(nav)
            nav_lot, _ = simulate_uncapped_jfe(env, off_data["pools"], ar_rvol60, start_date=SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=sl_v17, spec=sp, anchor_phase=0, lot_mode=True)
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_uncapped_jfe(env, off_data["pools"], ar_rvol60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                ev3 = _eval_nav(nav3)
                sh3.append(ev3["sharpe"]); cal3.append(ev3["calmar"])

        row = {
            "spec_id": sp.spec_id, "group": sp.group,
            "ann7": round(float(np.mean(ann7)), 2), "dd7": round(float(np.mean(dd7)), 2),
            "sh7": round(float(np.mean(sh7)), 3), "cal7": round(float(np.mean(cal7)), 3),
            "sh3x": round(float(np.mean(sh3)), 3), "cal3x": round(float(np.mean(cal3)), 3),
            "ex25_ann": tail0["ex25_ann_pct"], "ex25_sh": tail0["ex25_sharpe"],
            "worst_m": tail0["worst_month_pct"], "m_gt5": tail0["months_loss_gt5"],
            "anc_ret": round(float(np.mean(r_anc)), 1), "l1_ret": round(float(np.mean(r_l1)), 1),
            "v17_ret": round(float(np.mean(r_l2)), 1), "r26_ret": round(float(np.mean(r_26)), 1),
            "lot_v17": ev_lot["cum_ret_pct"],
            "cap_range": f"{meta0['cap_min_pct']:.0f}~{meta0['cap_max_pct']:.0f}%(avg {meta0['cap_avg_pct']:.0f}%)",
            "stk_w_avg": meta0["stk_w_avg_pct"],
            **yrs0,
        }
        rows.append(row)
        yr_str = " ".join(f"{yr}:{yrs0[f'y{yr}']:+5.1f}%" for yr in range(2020, 2027))
        print(
            f"  {sp.spec_id:25s} | 7Y:{row['ann7']:+5.1f}% DD:{row['dd7']:4.1f}% Sh:{row['sh7']:.2f} Cal:{row['cal7']:.2f} (3xSh:{row['sh3x']:.2f}) | "
            f"ex25:{row['ex25_ann']:+5.1f}%/Sh:{row['ex25_sh']:.2f} WM:{row['worst_m']:+5.1f}% | cap={row['cap_range']:17s} | {yr_str}",
            flush=True,
        )

    out_name = "jfe_uncapped_stock_sizing_ablation.csv" if is_abl else "jfe_uncapped_stock_sizing_7yr.csv"
    with (REPORT_DIR / out_name).open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\n[DONE in {time.time() - t0:.1f}s]", flush=True)


if __name__ == "__main__":
    main()
