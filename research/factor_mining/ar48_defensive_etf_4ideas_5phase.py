# -*- coding: utf-8 -*-
"""AR4.8 防守 ETF 买入/持仓时机 4 思路 × 5 相位去运气离线研究引擎。

严格遵守研究隔离与反过拟合规范：
1. 纯离线研究脚本，零改动 services/、scripts/pipeline_scheduler.py 或任何实盘配置；
2. 保留卖出侧 5 日轮动缓冲锁不变（绝不做每日破 MA20 清仓）；
3. 基准升级为「5 锚点相位去运气均值（phase in 0..4）」，消除单一 phase=0 极值运气偏差；
4. 显式区隔：
   - 现代主评估段（2022-01-04 ~ 2025-06-30，含 18m 子段 2024-01-02 ~ 2025-06-30）；
   - 开箱后参考期（2025-07-01 ~ 2026-12-01，显式标注 Post-Unlock 非全新盲测参考，严禁凭此直接改实盘，仅作后续 /g3/strategy-health 影子观察选型依据）。
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research.factor_mining.ar48_defensive_etf_timing_3layer as round1  # noqa: E402
import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar3_cross_asset_experiment import SAFE_BOND_CODE  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
SUMMARY_CSV = REPORT_DIR / "ar48_4ideas_5phase_summary.csv"
DETAIL_CSV = REPORT_DIR / "ar48_4ideas_5phase_detail.csv"
SUMMARY_JSON = REPORT_DIR / "ar48_4ideas_5phase_summary.json"

BJ_TZ = timezone(timedelta(hours=8))

MODERN_START = round1.MODERN_START          # "2022-01-04"
PRE_VAULT_END = round1.PRE_VAULT_END        # "2025-06-30"
WF_OOS_START = round1.WF_OOS_START          # "2024-01-02"
VAULT_START = round1.VAULT_START            # "2025-07-01"
VAULT_CACHE_END = round1.VAULT_CACHE_END    # "2026-11-26"
VAULT_TARGET_END = round1.VAULT_TARGET_END  # "2026-12-01"
SUB_2026_START = round1.SUB_2026_START      # "2026-01-05"


@dataclass(frozen=True)
class IdeaSpec:
    """统一 4 思路与正交组合配置签名。"""

    spec_id: str
    group: str  # baseline | round1 | idea1 | idea2 | idea3 | idea4a | idea4b | combo
    desc: str
    # Idea 1 / R1 / Idea 4A: 过热暂缓买入 -> 现金，回踩 MA5/降温后再买
    defer_mode: str = "none"       # none | bias | z | atr
    defer_thresh: float = 0.0
    vol_confirm: str = "none"      # none | r5_gt_12 | r5_gt_14 | r1_gt_15
    # Idea 2: 老仓极端抛物线冲顶右侧减半锁利 -> 现金（不破MA20止损）
    trim_mode: str = "none"        # none | bias | z
    trim_thresh: float = 0.0
    # Idea 3: 2 份错峰平滑轮动
    n_tranches: int = 1            # 1 | 2
    stagger_offset: int = 2        # 2 | 3
    reset_mode: str = "off_cross"  # off_cross | reg_any
    min_drift: float = 0.10
    # Idea 4B: 大盘周期边界滞回/防抖
    regime_mode: str = "raw"       # raw | etf_cd2 | hyst_b48 | hyst_b45


def build_4ideas_specs() -> list[IdeaSpec]:
    """构建 40 组研究配置：基线 + R1 + 4 组独立思路(18) + 20 组正交组合。"""
    specs: list[IdeaSpec] = [
        IdeaSpec("B0_baseline", "baseline", "现役AR4.8基线(AllVol18%+CleanDual+冰点30m+5日轮动锁)"),
        IdeaSpec("R1_b6_ma5", "round1", "Round1代表: bias>6%暂泊现金, <=MA5或<=3%回踩买", defer_mode="bias", defer_thresh=0.06),
        # Idea 1: 波动率归一化动态乖离 (4组)
        IdeaSpec("I1_z40", "idea1", "Idea1: bias_z>4.0暂泊现金, <=2.0或<=MA5回踩买", defer_mode="z", defer_thresh=4.0),
        IdeaSpec("I1_z50", "idea1", "Idea1: bias_z>5.0暂泊现金, <=2.5或<=MA5回踩买", defer_mode="z", defer_thresh=5.0),
        IdeaSpec("I1_atr30", "idea1", "Idea1: bias_atr>3.0暂泊现金, <=1.5或<=MA5回踩买", defer_mode="atr", defer_thresh=3.0),
        IdeaSpec("I1_atr40", "idea1", "Idea1: bias_atr>4.0暂泊现金, <=2.0或<=MA5回踩买", defer_mode="atr", defer_thresh=4.0),
        # Idea 2: 老仓极端抛物线右侧减半锁利 (4组)
        IdeaSpec("I2_trim10", "idea2", "Idea2: 已持非债ETF bias>10%减半锁利留现金", trim_mode="bias", trim_thresh=0.10),
        IdeaSpec("I2_trim12", "idea2", "Idea2: 已持非债ETF bias>12%减半锁利留现金", trim_mode="bias", trim_thresh=0.12),
        IdeaSpec("I2_trim15", "idea2", "Idea2: 已持非债ETF bias>15%减半锁利留现金", trim_mode="bias", trim_thresh=0.15),
        IdeaSpec("I2_trim_z75", "idea2", "Idea2: 已持非债ETF bias_z>7.5减半锁利留现金", trim_mode="z", trim_thresh=7.5),
        # Idea 3: 2 份错峰平滑轮动 (4组)
        IdeaSpec("I3_s2_off2_d02", "idea3", "Idea3: 2份错峰(offset=2,跨界重置,drift>=2%)", n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.02),
        IdeaSpec("I3_s2_off2_d05", "idea3", "Idea3: 2份错峰(offset=2,跨界重置,drift>=5%)", n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("I3_s2_reg2_d05", "idea3", "Idea3: 2份错峰(offset=2,任意切换重置,drift>=5%)", n_tranches=2, stagger_offset=2, reset_mode="reg_any", min_drift=0.05),
        IdeaSpec("I3_s2_off3_d05", "idea3", "Idea3: 2份错峰(offset=3,跨界重置,drift>=5%)", n_tranches=2, stagger_offset=3, reset_mode="off_cross", min_drift=0.05),
        # Idea 4A: 放量高乖离拥挤度过滤 (3组)
        IdeaSpec("I4a_b6_vr12", "idea4a", "Idea4A: bias>6%且5日均量比>1.2x暂泊现金", defer_mode="bias", defer_thresh=0.06, vol_confirm="r5_gt_12"),
        IdeaSpec("I4a_b6_vr14", "idea4a", "Idea4A: bias>6%且5日均量比>1.4x暂泊现金", defer_mode="bias", defer_thresh=0.06, vol_confirm="r5_gt_14"),
        IdeaSpec("I4a_b6_v1d15", "idea4a", "Idea4A: bias>6%且当日量比>1.5x暂泊现金", defer_mode="bias", defer_thresh=0.06, vol_confirm="r1_gt_15"),
        # Idea 4B: 大盘周期边界滞回/防抖 (3组)
        IdeaSpec("I4b_etf_cd2", "idea4b", "Idea4B: 进攻->震荡ETF侧2日防抖(不延误防守/冰点)", regime_mode="etf_cd2"),
        IdeaSpec("I4b_hyst_b48", "idea4b", "Idea4B: 进攻态宽度>=48%且>MA20维持进攻(不延误防守)", regime_mode="hyst_b48"),
        IdeaSpec("I4b_hyst_b45", "idea4b", "Idea4B: 进攻态宽度>=45%且mom20>0维持进攻(不延误防守)", regime_mode="hyst_b45"),
        # 正交组合 (20组)
        IdeaSpec("C_b6_trim12", "combo", "R1(b6)+I2(trim12)", defer_mode="bias", defer_thresh=0.06, trim_mode="bias", trim_thresh=0.12),
        IdeaSpec("C_b6_s2", "combo", "R1(b6)+I3(s2_off2_d05)", defer_mode="bias", defer_thresh=0.06, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_b6_cd2", "combo", "R1(b6)+I4B(etf_cd2)", defer_mode="bias", defer_thresh=0.06, regime_mode="etf_cd2"),
        IdeaSpec("C_b6_h48", "combo", "R1(b6)+I4B(hyst_b48)", defer_mode="bias", defer_thresh=0.06, regime_mode="hyst_b48"),
        IdeaSpec("C_z50_trim12", "combo", "I1(z5.0)+I2(trim12)", defer_mode="z", defer_thresh=5.0, trim_mode="bias", trim_thresh=0.12),
        IdeaSpec("C_z50_trimz75", "combo", "I1(z5.0)+I2(trim_z7.5)", defer_mode="z", defer_thresh=5.0, trim_mode="z", trim_thresh=7.5),
        IdeaSpec("C_z50_s2", "combo", "I1(z5.0)+I3(s2_off2_d05)", defer_mode="z", defer_thresh=5.0, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_z50_vr12", "combo", "I1(z5.0)+I4A(vr1.2)", defer_mode="z", defer_thresh=5.0, vol_confirm="r5_gt_12"),
        IdeaSpec("C_z50_cd2", "combo", "I1(z5.0)+I4B(etf_cd2)", defer_mode="z", defer_thresh=5.0, regime_mode="etf_cd2"),
        IdeaSpec("C_atr30_s2", "combo", "I1(atr3.0)+I3(s2_off2_d05)", defer_mode="atr", defer_thresh=3.0, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_atr30_trim12", "combo", "I1(atr3.0)+I2(trim12)", defer_mode="atr", defer_thresh=3.0, trim_mode="bias", trim_thresh=0.12),
        IdeaSpec("C_trim12_s2", "combo", "I2(trim12)+I3(s2_off2_d05)", trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_vr12_s2", "combo", "I4A(b6_vr12)+I3(s2_off2_d05)", defer_mode="bias", defer_thresh=0.06, vol_confirm="r5_gt_12", n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_s2_cd2", "combo", "I3(s2_off2_d05)+I4B(etf_cd2)", n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05, regime_mode="etf_cd2"),
        IdeaSpec("C_z50_trim12_s2", "combo", "I1(z5.0)+I2(trim12)+I3(s2)", defer_mode="z", defer_thresh=5.0, trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_b6_trim12_s2", "combo", "R1(b6)+I2(trim12)+I3(s2)", defer_mode="bias", defer_thresh=0.06, trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_z50_trim12_s2_cd2", "combo", "I1(z5.0)+I2(trim12)+I3(s2)+I4B(cd2)", defer_mode="z", defer_thresh=5.0, trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05, regime_mode="etf_cd2"),
        IdeaSpec("C_z50_vr12_trim12_s2", "combo", "I1(z5.0)+I4A(vr12)+I2(trim12)+I3(s2)", defer_mode="z", defer_thresh=5.0, vol_confirm="r5_gt_12", trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05),
        IdeaSpec("C_all4_h48", "combo", "I1(z5.0)+I2(trim12)+I3(s2)+I4B(h48)", defer_mode="z", defer_thresh=5.0, trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05, regime_mode="hyst_b48"),
        IdeaSpec("C_b6_vr12_trim12_s2_cd2", "combo", "R1(b6)+I4A(vr12)+I2(trim12)+I3(s2)+I4B(cd2)", defer_mode="bias", defer_thresh=0.06, vol_confirm="r5_gt_12", trim_mode="bias", trim_thresh=0.12, n_tranches=2, stagger_offset=2, reset_mode="off_cross", min_drift=0.05, regime_mode="etf_cd2"),
    ]
    assert len(specs) == 40, f"Expected 40 specs, got {len(specs)}"
    return specs


def load_etf_ohlcv_from_ch(max_date: str, warm_start: str = "2021-08-01") -> dict[str, Any]:
    """从 ClickHouse 加载 15 只核心 ETF 的完整 OHLCV 面板并截断至 <= max_date。"""
    cls_sql = ",".join(f"'{c}'" for c in round1.LIVE_CORE_ETF_CLASSES)
    raw = round1._ch_query_df(
        f"""
        SELECT code, name, asset_class, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(high) AS high,
               toFloat64(low) AS low, toFloat64(close) AS close,
               toFloat64(amount) AS amount
        FROM stock.etf_kline_daily FINAL
        WHERE trade_date >= '{warm_start}' AND trade_date <= '{max_date}'
          AND asset_class IN ({cls_sql})
        ORDER BY code, trade_date
        """,
        timeout=60,
    )
    meta_df = raw.drop_duplicates("code")[["code", "name", "asset_class"]]
    code_to_class = dict(zip(meta_df["code"].astype(str), meta_df["asset_class"].astype(str)))
    code_to_name = dict(zip(meta_df["code"].astype(str), meta_df["name"].astype(str)))

    def _piv(col: str) -> pd.DataFrame:
        return round1.norm_piv(raw.pivot(index="trade_date", columns="code", values=col).sort_index().ffill()).loc[:max_date]

    return {
        "piv_o": _piv("open"),
        "piv_h": _piv("high"),
        "piv_l": _piv("low"),
        "piv_c": _piv("close"),
        "piv_amt": _piv("amount"),
        "code_to_class": code_to_class,
        "code_to_name": code_to_name,
    }


def _df_to_nested_dict(df: pd.DataFrame) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    cols = list(df.columns)
    arr = df.to_numpy(dtype=float)
    for idx_i, dt in enumerate(df.index):
        row = arr[idx_i]
        d_map: dict[str, float] = {}
        for j, c in enumerate(cols):
            v = row[j]
            if not math.isnan(v):
                d_map[c] = float(v)
        out[str(dt)] = d_map
    return out


def precompute_fast_env(env: dict[str, Any], ohlcv: dict[str, Any]) -> dict[str, Any]:
    """预计算逐日指标、_pick_etf_weighted 缓存与 Idea 4B 滞回候选股缓存。"""
    piv_o = ohlcv["piv_o"]
    piv_h = ohlcv["piv_h"]
    piv_l = ohlcv["piv_l"]
    piv_c = ohlcv["piv_c"]
    piv_amt = ohlcv["piv_amt"]
    code_to_class = ohlcv["code_to_class"]

    ret20 = piv_c.pct_change(20, fill_method=None)
    ma5 = piv_c.rolling(5).mean()
    ma20 = piv_c.rolling(20).mean()
    daily_ret = piv_c.pct_change(fill_method=None)
    vol20 = daily_ret.rolling(20).std() * np.sqrt(242.0)
    daily_std20 = daily_ret.rolling(20).std().clip(lower=0.003)
    bias_ma20 = piv_c / ma20 - 1.0
    bias_z = bias_ma20 / daily_std20
    risk_adj_mom = ret20 / (vol20 + 0.05)

    prev_c = piv_c.shift(1)
    tr1 = (piv_h - piv_l).abs()
    tr2 = (piv_h - prev_c).abs()
    tr3 = (piv_l - prev_c).abs()
    tr = tr1.combine(tr2, np.fmax).combine(tr3, np.fmax)
    atr20 = tr.rolling(20).mean()
    bias_atr = (piv_c - ma20) / atr20.clip(lower=1e-6)

    amt20 = piv_amt.rolling(20).mean().clip(lower=1.0)
    amt_r5 = piv_amt.rolling(5).mean() / amt20
    amt_r1 = piv_amt / amt20

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    etf_open_d = _df_to_nested_dict(piv_o)
    etf_close_d = _df_to_nested_dict(piv_c)
    ret20_d = _df_to_nested_dict(ret20)
    ma5_d = _df_to_nested_dict(ma5)
    ma20_d = _df_to_nested_dict(ma20)
    vol20_d = _df_to_nested_dict(vol20)
    ram_d = _df_to_nested_dict(risk_adj_mom)
    bias20_d = _df_to_nested_dict(bias_ma20)
    bias_z_d = _df_to_nested_dict(bias_z)
    bias_atr_d = _df_to_nested_dict(bias_atr)
    amt_r5_d = _df_to_nested_dict(amt_r5)
    amt_r1_d = _df_to_nested_dict(amt_r1)

    dates = env["dates"]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]

    # 预计算 (prev_dt, is_off) -> ETF 目标权重
    pick_cache: dict[tuple[str, bool], dict[str, float]] = {}
    for prev_dt in dates:
        r20_row = ret20_d.get(prev_dt)
        ram_row = ram_d.get(prev_dt)
        c_row = etf_close_d.get(prev_dt, {})
        m20_row = ma20_d.get(prev_dt, {})
        v_row = vol20_d.get(prev_dt, {})
        sb20 = float(sig_map.get(prev_dt, {}).get("sb_net_20d_yi", 0.0))

        def _score_pool(pool: list[str], use_ram: bool) -> list[tuple[str, float, float]]:
            if not r20_row or not ram_row:
                return []
            res = []
            for c in pool:
                r20_v = r20_row.get(c)
                ram_v = ram_row.get(c)
                c_v = c_row.get(c)
                m20_v = m20_row.get(c)
                if r20_v is None or ram_v is None or c_v is None or m20_v is None:
                    continue
                if not (c_v > m20_v and r20_v > 0.0):
                    continue
                if c in hk_codes and sb20 < 0.0:
                    continue
                sc = float(ram_v if use_ram else r20_v)
                if c in hk_codes and sb20 >= 600.0:
                    sc *= 1.25
                vol = float(v_row.get(c, 0.20))
                res.append((c, sc, max(0.04, vol)))
            res.sort(key=lambda x: x[1], reverse=True)
            return res

        for is_off in (True, False):
            if not r20_row:
                pick_cache[(prev_dt, is_off)] = {SAFE_BOND_CODE: 1.0}
                continue
            if is_off:
                cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
                if not cands:
                    cands = _score_pool(non_cn_broad, use_ram=True)[:1]
            else:
                cands = _score_pool(non_cn_broad, use_ram=True)[:2]

            if not cands:
                pick_cache[(prev_dt, is_off)] = {SAFE_BOND_CODE: 1.0}
                continue

            if len(cands) >= 2:
                inv_vols = [1.0 / v for _, _, v in cands]
                s_iv = sum(inv_vols)
                weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, inv_vols)}
            else:
                weights = {c: 1.0 / len(cands) for c, _, _ in cands}

            if not is_off:
                scaled: dict[str, float] = {}
                bond_add = 0.0
                for c, w in weights.items():
                    if c in bond_codes:
                        scaled[c] = scaled.get(c, 0.0) + w
                    else:
                        v = float(v_row.get(c, 0.20))
                        mult = min(1.0, 0.18 / max(0.05, v))
                        scaled[c] = scaled.get(c, 0.0) + w * mult
                        bond_add += w * (1.0 - mult)
                if bond_add > 0.01:
                    scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
                weights = scaled
            pick_cache[(prev_dt, is_off)] = weights

    # 预构建 Idea 4B 大盘滞回状态映射 + 补齐对应进攻候选股
    day_df = env["day_df"].sort_values("trade_date").reset_index(drop=True)
    day_df["ma20_sh"] = day_df["idx_close"].astype(float).rolling(20, min_periods=10).mean()
    sel_off_fn = round1.build_ar48_offensive_selector(env["cd_lookup"])
    by_date_pit = env["by_date_pit"]
    hyst_off_cands = dict(env["off_cands_cache"])

    def _build_hyst_reg_map(mode: str) -> dict[str, str]:
        out_map = dict(reg_map)
        prev_eff = "balanced"
        for row in day_df.itertuples(index=False):
            dt = str(row.trade_date)
            raw_r = str(row.ar1_regime)
            if raw_r in ("defensive", "extreme_panic"):
                eff_r = raw_r
            elif raw_r in ("offensive", "extreme_offensive"):
                eff_r = raw_r
            else:
                # balanced
                eff_r = raw_r
                if prev_eff in ("offensive", "extreme_offensive"):
                    b = float(row.market_above_ma20_pct)
                    c_sh = float(row.idx_close)
                    m20_sh = float(row.ma20_sh) if pd.notna(row.ma20_sh) else c_sh + 1.0
                    m20_pct = float(row.idx_mom20_pct) if pd.notna(row.idx_mom20_pct) else 0.0
                    cond = (b >= 48.0 and c_sh > m20_sh) if mode == "hyst_b48" else (b >= 45.0 and m20_pct > 0.0)
                    if cond:
                        if dt not in hyst_off_cands:
                            tbl = by_date_pit.get(dt)
                            if tbl is not None and not tbl.empty:
                                ranked = sel_off_fn(tbl)
                                if ranked is not None and not ranked.empty:
                                    hyst_off_cands[dt] = [
                                        {
                                            "code": str(rr["code"]),
                                            "name": str(rr.get("name") or rr["code"]),
                                            "ind": str(rr.get("industry") or ""),
                                            "notice_date": str(rr.get("pit_notice_date") or rr.get("notice_date") or ""),
                                            "report_date": str(rr.get("pit_report_date") or rr.get("report_date") or ""),
                                            "pit_np_yoy": float(rr.get("net_profit_yoy_pct") or 0.0),
                                        }
                                        for _, rr in ranked.head(12).iterrows()
                                    ]
                        # 若无 CleanDual 选股表 (如尾部无PIT样本日)，安全回退 raw_r
                        if dt in hyst_off_cands:
                            eff_r = "offensive"
            out_map[dt] = eff_r
            prev_eff = eff_r
        return out_map

    hyst_reg_maps = {
        "raw": reg_map,
        "etf_cd2": reg_map,
        "hyst_b48": _build_hyst_reg_map("hyst_b48"),
        "hyst_b45": _build_hyst_reg_map("hyst_b45"),
    }

    return {
        "dates": dates,
        "sig_map": sig_map,
        "px_lookup": env["px_lookup"],
        "div_lookup": env["div_lookup"],
        "off_cands_cache": hyst_off_cands,
        "hyst_reg_maps": hyst_reg_maps,
        "bond_codes": bond_codes,
        "etf_open_d": etf_open_d,
        "etf_close_d": etf_close_d,
        "ma5_d": ma5_d,
        "ma20_d": ma20_d,
        "bias20_d": bias20_d,
        "bias_z_d": bias_z_d,
        "bias_atr_d": bias_atr_d,
        "amt_r5_d": amt_r5_d,
        "amt_r1_d": amt_r1_d,
        "pick_cache": pick_cache,
    }


def simulate_ar48_4ideas(
    fenv: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: IdeaSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
) -> tuple[pd.Series, dict[str, Any]]:
    """统一物理单账户 AR4.8 仿真引擎（支持 4 思路 + 正交组合 + 5 相位 + 100 股整手执行）。"""
    all_dates = fenv["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = fenv["hyst_reg_maps"][spec.regime_mode]
    sig_map = fenv["sig_map"]
    off_cands_cache = fenv["off_cands_cache"]
    px_lookup = fenv["px_lookup"]
    div_lookup = fenv["div_lookup"]
    bond_codes = fenv["bond_codes"]
    etf_open_d = fenv["etf_open_d"]
    etf_close_d = fenv["etf_close_d"]
    ma5_d = fenv["ma5_d"]
    ma20_d = fenv["ma20_d"]
    bias20_d = fenv["bias20_d"]
    bias_z_d = fenv["bias_z_d"]
    bias_atr_d = fenv["bias_atr_d"]
    amt_r5_d = fenv["amt_r5_d"]
    amt_r1_d = fenv["amt_r1_d"]
    pick_cache = fenv["pick_cache"]

    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    etf_cost = float(ar3_mod.ETF_ONE_WAY_COST)
    buy_cost = float(ar1_mod.BUY_COST)
    sell_cost = float(ar1_mod.SELL_COST)

    def _etf_open(dt: str, c: str) -> float:
        v = etf_open_d.get(dt, {}).get(c, 0.0)
        if v > 0.0:
            return v
        return etf_close_d.get(dt, {}).get(c, 0.0)

    def _etf_close(dt: str, c: str) -> float:
        v = etf_close_d.get(dt, {}).get(c, 0.0)
        if v > 0.0:
            return v
        return etf_open_d.get(dt, {}).get(c, 0.0)

    def _is_overheated_buy(prev_dt: str, ec: str) -> bool:
        if spec.defer_mode == "none":
            return False
        if spec.defer_mode == "bias":
            val = bias20_d.get(prev_dt, {}).get(ec)
        elif spec.defer_mode == "z":
            val = bias_z_d.get(prev_dt, {}).get(ec)
        else:
            val = bias_atr_d.get(prev_dt, {}).get(ec)
        if val is None or val <= spec.defer_thresh:
            return False
        if spec.vol_confirm == "none":
            return True
        if spec.vol_confirm == "r5_gt_12":
            vr = amt_r5_d.get(prev_dt, {}).get(ec)
            return bool(vr is not None and vr > 1.2)
        if spec.vol_confirm == "r5_gt_14":
            vr = amt_r5_d.get(prev_dt, {}).get(ec)
            return bool(vr is not None and vr > 1.4)
        vr = amt_r1_d.get(prev_dt, {}).get(ec)
        return bool(vr is not None and vr > 1.5)

    def _is_pullback_hit(prev_dt: str, ec: str) -> bool:
        c_p = etf_close_d.get(prev_dt, {}).get(ec)
        m20_p = ma20_d.get(prev_dt, {}).get(ec)
        if c_p is None or m20_p is None or m20_p <= 0.0 or c_p <= m20_p:
            return False
        if spec.defer_mode == "bias":
            val = bias20_d.get(prev_dt, {}).get(ec)
        elif spec.defer_mode == "z":
            val = bias_z_d.get(prev_dt, {}).get(ec)
        else:
            val = bias_atr_d.get(prev_dt, {}).get(ec)
        if val is not None and val <= spec.defer_thresh * 0.5:
            return True
        m5_p = ma5_d.get(prev_dt, {}).get(ec)
        return bool(m5_p is not None and c_p <= m5_p)

    def _is_extreme_trim(prev_dt: str, ec: str) -> bool:
        if spec.trim_mode == "none" or ec in bond_codes:
            return False
        if spec.trim_mode == "bias":
            val = bias20_d.get(prev_dt, {}).get(ec)
        else:
            val = bias_z_d.get(prev_dt, {}).get(ec)
        return bool(val is not None and val > spec.trim_thresh)

    def _build_slice_state(prev_dt: str, raw_t: dict[str, float], cur_w_map: dict[str, float], apply_defer: bool) -> dict[str, Any]:
        nonlocal scheme_a_defer_events
        eff: dict[str, float] = {}
        pending: dict[str, float] = {}
        cash_w = 0.0
        for ec, rw in raw_t.items():
            if rw <= 1e-9:
                continue
            if (not apply_defer) or (ec in bond_codes):
                eff[ec] = eff.get(ec, 0.0) + rw
                continue
            cur_w = float(cur_w_map.get(ec, 0.0))
            new_buy_w = max(0.0, rw - cur_w)
            if new_buy_w > 0.02 and _is_overheated_buy(prev_dt, ec):
                imm_w = rw - new_buy_w
                if imm_w > 1e-9:
                    eff[ec] = eff.get(ec, 0.0) + imm_w
                pending[ec] = new_buy_w
                cash_w += new_buy_w
                scheme_a_defer_events += 1
            else:
                eff[ec] = eff.get(ec, 0.0) + rw
        return {
            "raw": dict(raw_t),
            "pending": pending,
            "trimmed": {},
            "eff": eff,
            "cash_w": cash_w,
        }

    def _recalc_slice_eff(sl: dict[str, Any]) -> None:
        eff: dict[str, float] = {}
        cash_w = 0.0
        for ec, rw in sl["raw"].items():
            dw = float(sl["pending"].get(ec, 0.0))
            rem = max(0.0, rw - dw)
            tw = float(sl["trimmed"].get(ec, 0.0))
            rem_after_trim = max(0.0, rem - tw)
            if rem_after_trim > 1e-9:
                eff[ec] = eff.get(ec, 0.0) + rem_after_trim
            cash_w += dw + (rem - rem_after_trim)
        sl["eff"] = eff
        sl["cash_w"] = cash_w

    cash = 1.0
    stock_pos: dict[str, StockPos] = {}
    etf_shares: dict[str, float] = {}
    pending_stock_buys: list[dict[str, Any]] = []
    etf_target_norm: dict[str, float] = {}
    intended_cash_w = 0.0

    # 统一 1 份 / 2 份切片状态
    slices: list[dict[str, Any]] = []
    s2_counter = 0
    etf_in_off_mode: bool | None = None
    bal_streak_after_off = 0

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    panic_ab_triggers = 0
    stock_trades = 0
    nav_list: list[float] = [1.0]

    etf_buy_notional = 0.0
    etf_sell_notional = 0.0
    etf_cost_paid_norm = 0.0
    bond_cost_paid_norm = 0.0
    etf_order_count = 0
    lot_skipped_gap_cnt = 0
    scheme_a_defer_events = 0
    scheme_a_reentry_events = 0
    scheme_a_expired_events = 0
    trim_events = 0
    def_days = 0
    def_daily_gross_rets: list[float] = []
    def_track_errs: list[float] = []

    max_slots = 4
    hard_stop_pct = -0.10
    base_trail_pct = 0.10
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

        is_off_stock = reg_prev in ("offensive", "extreme_offensive")

        # ETF 侧有效大盘状态 (支持 Idea 4B etf_cd2 防抖；严禁延误 defensive/extreme_panic)
        if spec.regime_mode == "etf_cd2":
            if reg_prev in ("defensive", "extreme_panic"):
                is_off_etf = False
                bal_streak_after_off = 0
            elif is_off_stock:
                is_off_etf = True
                bal_streak_after_off = 0
            else:
                # balanced
                if etf_in_off_mode:
                    bal_streak_after_off += 1
                    if bal_streak_after_off >= 2:
                        is_off_etf = False
                    else:
                        is_off_etf = True
                else:
                    is_off_etf = False
            etf_reg_prev = "offensive" if (is_off_etf and not is_off_stock) else reg_prev
        else:
            is_off_etf = is_off_stock
            etf_reg_prev = reg_prev

        if i == 1:
            reg_changed = False
            off_boundary_crossed = False
            etf_reg_changed = False
        else:
            prev2_dt = dates[i - 2]
            reg_prev2 = reg_map.get(prev2_dt, reg_prev)
            reg_changed = (reg_prev != reg_prev2)
            etf_reg_changed = (etf_reg_prev != prev_etf_reg)
            off_boundary_crossed = (is_off_etf != etf_in_off_mode)

        etf_in_off_mode = is_off_etf
        prev_etf_reg = etf_reg_prev

        # B. 评估 ETF 轮动时点
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm and intended_cash_w <= 1e-9)
        if etf_reg_changed:
            need_etf_eval = True

        slice_refresh_indices: list[int] = []
        reset_all_slices = False
        if spec.n_tranches == 1 or is_off_etf:
            if need_etf_eval:
                reset_all_slices = True
                slice_refresh_indices = [0]
                if anchor_phase > 0 and (i == 1 or etf_reg_changed):
                    days_since_rebal = anchor_phase
                else:
                    days_since_rebal = 0
        else:
            # Idea 3: 非进攻期 2 份错峰平滑轮动
            force_reset_s2 = (
                (len(slices) != 2)
                or off_boundary_crossed
                or (spec.reset_mode == "reg_any" and etf_reg_changed)
            )
            if force_reset_s2:
                reset_all_slices = True
                s2_counter = 0
                slice_refresh_indices = [0, 1]
                need_etf_eval = True
            else:
                s2_counter += 1
                cyc = (s2_counter + anchor_phase) % rebal_every
                if cyc == 0:
                    slice_refresh_indices.append(0)
                    need_etf_eval = True
                if cyc == spec.stagger_offset:
                    slice_refresh_indices.append(1)
                    need_etf_eval = True
            days_since_rebal = 0

        # C1. 股票退出
        dyn_stock_cap = round1._cap_ar45(prev_dt, reg_prev, sig_prev)
        slot_w = dyn_stock_cap / max(1, max_slots)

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
            elif dd_peak <= -base_trail_pct:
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

        # B2. 冰点 30m 半仓资金划转
        pab_ev = sl_wb_w.get(dt)
        if pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_stock):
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
                        gross_amt = sell_sh * e_op
                        fee_amt = gross_amt * etf_cost
                        etf_shares[ec] -= sell_sh
                        cash += gross_amt - fee_amt
                        etf_sell_notional += gross_amt
                        etf_cost_paid_norm += fee_amt
                        if ec in bond_codes:
                            bond_cost_paid_norm += fee_amt
                        if etf_shares[ec] <= 1e-12:
                            del etf_shares[ec]
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab
                panic_ab_triggers += 1

        # C2. 进攻个股开仓
        if pending_stock_buys and is_off_stock and dyn_stock_cap > 0.0:
            for cand in pending_stock_buys:
                code = cand["code"]
                if code in stock_pos or len(stock_pos) >= max_slots:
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
                if cash < target_notional and etf_shares:
                    need = (target_notional - cash) / (1.0 - etf_cost)
                    cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                    if cur_e_val > 1e-9:
                        frac = min(1.0, need / cur_e_val)
                        for ec in list(etf_shares.keys()):
                            e_op = _etf_open(dt, ec)
                            if e_op <= 0 or etf_shares[ec] <= 1e-12:
                                continue
                            sell_sh = etf_shares[ec] * frac
                            gross_amt = sell_sh * e_op
                            fee_amt = gross_amt * etf_cost
                            etf_shares[ec] -= sell_sh
                            cash += gross_amt - fee_amt
                            etf_sell_notional += gross_amt
                            etf_cost_paid_norm += fee_amt
                            if ec in bond_codes:
                                bond_cost_paid_norm += fee_amt
                            if etf_shares[ec] <= 1e-12:
                                del etf_shares[ec]
                spend = min(target_notional, cash)
                if spend <= 1e-4:
                    break
                shares = (spend * (1.0 - buy_cost)) / op
                cash -= spend
                stock_pos[code] = StockPos(
                    code=code,
                    name=cand["name"],
                    industry=cand["ind"] or "未分类",
                    shares=shares,
                    entry_px=op,
                    entry_date=dt,
                    signal_date=prev_dt,
                    notice_date=cand.get("notice_date", ""),
                    report_date=cand.get("report_date", ""),
                    pit_np_yoy=float(cand.get("pit_np_yoy") or 0.0),
                    peak_close=op,
                    last_close=op,
                )
                stock_trades += 1
        pending_stock_buys = []

        # C3. ETF 状态机更新（支持 R1/I1/I2/I3/I4A/I4B）
        cur_etf_val_after_stock = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        etf_pool_budget = cash + cur_etf_val_after_stock
        cur_etf_norm = {
            c: (sh * _etf_open(dt, c)) / etf_pool_budget
            for c, sh in etf_shares.items()
            if etf_pool_budget > 1e-9 and sh > 1e-12
        }

        reentry_fired = False
        trim_fired = False

        if reset_all_slices:
            for sl in slices:
                scheme_a_expired_events += len(sl["pending"])
            raw_now = pick_cache.get((prev_dt, is_off_etf), {SAFE_BOND_CODE: 1.0})
            apply_def = (spec.defer_mode != "none") and (not is_off_etf)
            if spec.n_tranches == 1 or is_off_etf:
                slices = [_build_slice_state(prev_dt, raw_now, cur_etf_norm, apply_def)]
            else:
                slices = [
                    _build_slice_state(prev_dt, raw_now, cur_etf_norm, apply_def),
                    _build_slice_state(prev_dt, raw_now, cur_etf_norm, apply_def),
                ]
        else:
            if slice_refresh_indices:
                raw_now = pick_cache.get((prev_dt, is_off_etf), {SAFE_BOND_CODE: 1.0})
                apply_def = (spec.defer_mode != "none") and (not is_off_etf)
                for idx in slice_refresh_indices:
                    if idx < len(slices):
                        scheme_a_expired_events += len(slices[idx]["pending"])
                        slices[idx] = _build_slice_state(prev_dt, raw_now, cur_etf_norm, apply_def)

            # 对所有处于非进攻期的切片检查：(1) 暂缓回踩买入 (2) 老仓极端冲顶减半
            if not is_off_etf:
                for sl_idx, sl in enumerate(slices):
                    if sl_idx in slice_refresh_indices:
                        continue
                    changed_sl = False
                    if sl["pending"]:
                        hits = [ec for ec in list(sl["pending"].keys()) if _is_pullback_hit(prev_dt, ec)]
                        for ec in hits:
                            sl["pending"].pop(ec, None)
                            scheme_a_reentry_events += 1
                            reentry_fired = True
                            changed_sl = True
                    if spec.trim_mode != "none":
                        for ec, cur_eff_w in list(sl["eff"].items()):
                            if cur_eff_w > 0.05 and (ec not in sl["trimmed"]) and _is_extreme_trim(prev_dt, ec):
                                sl["trimmed"][ec] = cur_eff_w * 0.50
                                trim_events += 1
                                trim_fired = True
                                changed_sl = True
                    if changed_sl:
                        _recalc_slice_eff(sl)

        # 汇总切片得到总目标权重
        if len(slices) == 1:
            etf_target_norm = dict(slices[0]["eff"])
            intended_cash_w = float(slices[0]["cash_w"])
        elif len(slices) == 2:
            agg_w: dict[str, float] = {}
            agg_c = 0.0
            for sl in slices:
                for ec, wv in sl["eff"].items():
                    agg_w[ec] = agg_w.get(ec, 0.0) + wv * 0.5
                agg_c += sl["cash_w"] * 0.5
            etf_target_norm = agg_w
            intended_cash_w = agg_c

        cur_cash_norm = (cash / etf_pool_budget) if etf_pool_budget > 1e-9 else 0.0
        drift = sum(
            abs(cur_etf_norm.get(c, 0.0) - etf_target_norm.get(c, 0.0))
            for c in set(cur_etf_norm) | set(etf_target_norm)
        ) + (abs(cur_cash_norm - intended_cash_w) if intended_cash_w > 0.0 else 0.0)
        unintended_cash = max(0.0, cash - etf_pool_budget * intended_cash_w)

        if spec.n_tranches == 2 and (not is_off_etf):
            need_trade_etf = (
                need_etf_eval
                or reentry_fired
                or trim_fired
                or (unintended_cash > total_eq_open * 0.03)
                or (drift >= spec.min_drift)
            )
        else:
            need_trade_etf = (
                need_etf_eval
                or reentry_fired
                or trim_fired
                or (unintended_cash > total_eq_open * 0.03)
                or (drift > 0.10)
            )

        if need_trade_etf and etf_pool_budget > 1e-6 and (etf_target_norm or intended_cash_w > 0.0):
            min_gap_norm = (min_rebal_gap_yuan / capital_yuan) if lot_mode else 1e-6

            # 1) 卖出超配 ETF
            for ec in list(etf_shares.keys()):
                e_op = _etf_open(dt, ec)
                if e_op <= 0:
                    continue
                cur_val = etf_shares[ec] * e_op
                tgt_val = etf_pool_budget * etf_target_norm.get(ec, 0.0)
                if reentry_fired and (not trim_fired) and tgt_val > 1e-6 and abs(cur_val - tgt_val) < 0.01 * etf_pool_budget:
                    continue
                excess = cur_val - tgt_val
                if excess > (min_gap_norm if tgt_val > 1e-6 else 1e-6):
                    if lot_mode and tgt_val > 1e-6:
                        lot_sh = 100.0 / capital_yuan
                        sell_lots = int(excess / (e_op * lot_sh))
                        if sell_lots <= 0:
                            lot_skipped_gap_cnt += 1
                            continue
                        sell_sh = min(etf_shares[ec], sell_lots * lot_sh)
                    else:
                        sell_sh = min(etf_shares[ec], excess / e_op)
                    if sell_sh <= 1e-12:
                        continue
                    gross_amt = sell_sh * e_op
                    fee_amt = gross_amt * etf_cost
                    etf_shares[ec] -= sell_sh
                    cash += gross_amt - fee_amt
                    etf_sell_notional += gross_amt
                    etf_cost_paid_norm += fee_amt
                    etf_order_count += 1
                    if ec in bond_codes:
                        bond_cost_paid_norm += fee_amt
                    if etf_shares[ec] <= 1e-12:
                        del etf_shares[ec]

            # 2) 买入欠配 ETF
            buy_needs: dict[str, float] = {}
            total_buy_need = 0.0
            for ec, w in etf_target_norm.items():
                e_op = _etf_open(dt, ec)
                if e_op <= 0 or w <= 0:
                    continue
                cur_val = etf_shares.get(ec, 0.0) * e_op
                tgt_val = etf_pool_budget * w
                if reentry_fired and (not trim_fired) and abs(tgt_val - cur_val) < 0.01 * etf_pool_budget:
                    continue
                gap = tgt_val - cur_val
                if gap > min_gap_norm:
                    buy_needs[ec] = gap
                    total_buy_need += gap
                elif lot_mode and gap > 1e-6:
                    lot_skipped_gap_cnt += 1

            avail_buy_cash = max(0.0, cash - etf_pool_budget * intended_cash_w)
            if total_buy_need > 1e-6 and avail_buy_cash > 1e-6:
                scale = min(1.0, avail_buy_cash / total_buy_need)
                for ec, bn in buy_needs.items():
                    e_op = _etf_open(dt, ec)
                    if e_op <= 0:
                        continue
                    spend = min(avail_buy_cash, bn * scale)
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        lot_cost = lot_sh * e_op
                        max_lots_cash = int(avail_buy_cash / lot_cost)
                        n_lots = min(max_lots_cash, int(spend / lot_cost))
                        if n_lots == 0 and bn >= 0.5 * lot_cost and max_lots_cash >= 1:
                            n_lots = 1
                        if n_lots <= 0:
                            lot_skipped_gap_cnt += 1
                            continue
                        actual_spend = n_lots * lot_cost
                    else:
                        actual_spend = spend
                        if actual_spend <= 1e-9:
                            continue
                    add_sh = (actual_spend * (1.0 - etf_cost)) / e_op
                    etf_shares[ec] = etf_shares.get(ec, 0.0) + add_sh
                    cash -= actual_spend
                    avail_buy_cash = max(0.0, avail_buy_cash - actual_spend)
                    etf_buy_notional += actual_spend
                    fee_amt = actual_spend * etf_cost
                    etf_cost_paid_norm += fee_amt
                    etf_order_count += 1
                    if ec in bond_codes:
                        bond_cost_paid_norm += fee_amt

        # D. 收盘净值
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
        total_eq_close = cash + s_val_close + e_val_close + panic_ab_val
        nav_list.append(total_eq_close)

        if not is_off_etf:
            def_days += 1
            def_daily_gross_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)
            pool_close = cash + e_val_close
            if pool_close > 1e-9:
                cur_c_w = {c: (sh * _etf_close(dt, c)) / pool_close for c, sh in etf_shares.items() if sh > 1e-12}
                t_err = sum(abs(cur_c_w.get(c, 0.0) - etf_target_norm.get(c, 0.0)) for c in set(cur_c_w) | set(etf_target_norm))
                def_track_errs.append(t_err * 100.0)

        # E. T日收盘进攻选股 (Strict T -> T+1；仅当今日有效大盘处于进攻态且有候选表)
        today_reg = reg_map.get(dt, "balanced")
        today_cap = round1._cap_ar45(dt, today_reg, sig_map.get(dt, {}))
        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
            cands = off_cands_cache.get(dt)
            if cands:
                pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    def_cum = 1.0
    for r in def_daily_gross_rets:
        def_cum *= (1.0 + r)
    return nav, {
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "etf_order_count": int(etf_order_count),
        "etf_turnover": round(etf_buy_notional + etf_sell_notional, 4),
        "etf_cost_pct": round(etf_cost_paid_norm * 100.0, 3),
        "bond_cost_pct": round(bond_cost_paid_norm * 100.0, 3),
        "def_leg_ret_pct": round((def_cum - 1.0) * 100.0, 2),
        "defers": int(scheme_a_defer_events),
        "reentries": int(scheme_a_reentry_events),
        "expired": int(scheme_a_expired_events),
        "trims": int(trim_events),
        "avg_track_err_pct": round(float(np.mean(def_track_errs)), 2) if def_track_errs else 0.0,
    }


def verify_dual_equivalence(env1: dict[str, Any], fenv1: dict[str, Any], sl_wb1: dict[str, Any]) -> None:
    """双重等价硬校验：B0 对齐官方 simulate_ar45_physical，R1_b6_ma5 对齐 Round1 引擎。"""
    dates = env1["dates"]
    sel_off = round1.build_ar48_offensive_selector(env1["cd_lookup"])
    nav_ref, meta_ref = simulate_ar45_physical(
        env1["day_df"], env1["sig_map"], env1["by_date_pit"], env1["px_lookup"], env1["div_lookup"],
        env1["piv_o"], env1["piv_c"], env1["code_to_class"],
        name="ref_b0", stock_cap_fn=round1._cap_ar45, erp_active_exit=True,
        etf_policy="def_ram_top2_invvol", etf_vol_target=0.18, etf_vol_target_def_only=True,
        southbound_hk_filter=True, southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb1, panic_ab_weight=0.50, custom_selector_fn=sel_off,
        max_slots=4, hard_stop_pct=-0.10, base_trail_pct=0.10, max_hold_days=60, rebal_every=5,
    )
    b0_spec = IdeaSpec("B0_baseline", "baseline", "")
    nav_b0, meta_b0 = simulate_ar48_4ideas(fenv1, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb1, spec=b0_spec)
    diff_b0 = float(np.max(np.abs(nav_ref.to_numpy() - nav_b0.to_numpy())))
    assert diff_b0 < 1e-12, f"B0 equivalence failed: {diff_b0}"
    assert meta_ref["stock_trades"] == meta_b0["stock_trades"], "B0 stock_trades mismatch"
    assert meta_ref["panic_ab_triggers"] == meta_b0["panic_ab_triggers"], "B0 panic mismatch"

    r1_old = round1.EtfTimingSpec(
        spec_id="A_b6_ma5_d100_cash", family="scheme_a",
        bias_thresh=0.06, reentry_rule="ma5_or_cool", defer_frac=1.0, park_to="cash",
    )
    nav_r1_ref, meta_r1_ref = round1.simulate_ar48_etf_timing(
        env1, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb1, spec=r1_old
    )
    r1_new = IdeaSpec("R1_b6_ma5", "round1", "", defer_mode="bias", defer_thresh=0.06)
    nav_r1_new, meta_r1_new = simulate_ar48_4ideas(fenv1, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb1, spec=r1_new)
    diff_r1 = float(np.max(np.abs(nav_r1_ref.to_numpy() - nav_r1_new.to_numpy())))
    assert diff_r1 < 1e-12, f"R1_b6_ma5 equivalence failed: {diff_r1}"
    assert meta_r1_ref["scheme_a_defers"] == meta_r1_new["defers"], "R1 defers mismatch"
    assert meta_r1_ref["scheme_a_reentries"] == meta_r1_new["reentries"], "R1 reentries mismatch"
    print(
        f"[Equivalence PASS] B0 max_diff={diff_b0:.2e} (trades={meta_b0['stock_trades']}, panic={meta_b0['panic_ab_triggers']}) | "
        f"R1_b6_ma5 max_diff={diff_r1:.2e} (defers={meta_r1_new['defers']}, reentries={meta_r1_new['reentries']})",
        flush=True,
    )


def main() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    specs = build_4ideas_specs()

    print("=== [1/4] 加载双段环境与 ClickHouse 15只ETF OHLCV 面板 ===", flush=True)
    env1 = round1.load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    ohlcv1 = load_etf_ohlcv_from_ch(PRE_VAULT_END)
    fenv1 = precompute_fast_env(env1, ohlcv1)
    dates1 = fenv1["dates"]
    _sel_pan1 = round1.build_panic_whitebox_selector(env1["pv_corr_lookup"])
    sl_wb1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates1, env1["breadth_map"], env1["by_date_pit"], _sel_pan1)

    verify_dual_equivalence(env1, fenv1, sl_wb1)

    env2 = round1.load_isolated_modern_env(MODERN_START, VAULT_CACHE_END, include_commodity=True, use_layer1_cache=False)
    env2 = round1.extend_vault_env_to_target(env2, VAULT_TARGET_END, include_commodity=True)
    ohlcv2 = load_etf_ohlcv_from_ch(VAULT_TARGET_END)
    fenv2 = precompute_fast_env(env2, ohlcv2)
    dates2 = fenv2["dates"]
    vault_end = dates2[-1]
    dates_v17 = [d for d in dates2 if VAULT_START <= d <= vault_end]
    _sel_pan2 = round1.build_panic_whitebox_selector(env2["pv_corr_lookup"])
    sl_wb_v17 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_v17, env2["breadth_map"], env2["by_date_pit"], _sel_pan2)
    sl_wb_all = bb_mod._build_ar46_panic_30m_sleeve_map(dates2, env2["breadth_map"], env2["by_date_pit"], _sel_pan2)

    print(f"\n=== [2/4] 运行 {len(specs)} 组 × 5 相位（现代 3.5Y + 17m 参考期 × 1x/3x/10万整手）===", flush=True)
    detail_rows: list[dict[str, Any]] = []

    # 按成本/窗口批量跑，减少 contextmanager 切换
    l1_res: dict[tuple[str, str, int], tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
    for tier, mult, lot in [("1x", 1.0, False), ("3x", 3.0, False), ("lot10w", 1.0, True)]:
        with round1.scale_costs(mult, "full"):
            sl_w = bb_mod._build_ar46_panic_30m_sleeve_map(dates1, env1["breadth_map"], env1["by_date_pit"], _sel_pan1)
            for sp in specs:
                for ph in range(5):
                    nav, meta = simulate_ar48_4ideas(
                        fenv1, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_w, spec=sp,
                        anchor_phase=ph, lot_mode=lot, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                    )
                    ev_35 = _eval_nav(nav)
                    ev_18 = round1.slice_metrics(nav, dates1, WF_OOS_START, PRE_VAULT_END)
                    l1_res[(sp.spec_id, tier, ph)] = (ev_35, ev_18, meta)
        print(f"  [Layer1 {tier:6s}] {len(specs)*5} runs done ({time.time()-t0:.1f}s)", flush=True)

    v17_res: dict[tuple[str, str, int], tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
    for tier, mult, lot in [("1x", 1.0, False), ("3x", 3.0, False), ("lot10w", 1.0, True)]:
        with round1.scale_costs(mult, "full"):
            sl_w = bb_mod._build_ar46_panic_30m_sleeve_map(dates_v17, env2["breadth_map"], env2["by_date_pit"], _sel_pan2)
            for sp in specs:
                for ph in range(5):
                    nav, meta = simulate_ar48_4ideas(
                        fenv2, start_date=VAULT_START, end_date=vault_end, sl_wb=sl_w, spec=sp,
                        anchor_phase=ph, lot_mode=lot, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                    )
                    ev_17 = _eval_nav(nav)
                    ev_25h2 = round1.slice_metrics(nav, dates_v17, VAULT_START, "2025-12-31")
                    ev_26 = round1.slice_metrics(nav, dates_v17, SUB_2026_START, vault_end)
                    v17_res[(sp.spec_id, tier, ph)] = (ev_17, ev_25h2, ev_26, meta)
        print(f"  [Ref17m {tier:6s}] {len(specs)*5} runs done ({time.time()-t0:.1f}s)", flush=True)

    for sp in specs:
        for ph in range(5):
            e35_1, e18_1, m1 = l1_res[(sp.spec_id, "1x", ph)]
            e35_3, e18_3, _ = l1_res[(sp.spec_id, "3x", ph)]
            e35_l, e18_l, ml = l1_res[(sp.spec_id, "lot10w", ph)]
            v17_1, v25_1, v26_1, vm1 = v17_res[(sp.spec_id, "1x", ph)]
            v17_3, _, _, _ = v17_res[(sp.spec_id, "3x", ph)]
            v17_l, _, _, vml = v17_res[(sp.spec_id, "lot10w", ph)]
            detail_rows.append({
                "spec_id": sp.spec_id,
                "group": sp.group,
                "phase": ph,
                "l1_35y_ret": e35_1["cum_ret_pct"],
                "l1_35y_dd": e35_1["max_dd_pct"],
                "l1_35y_cal": e35_1["calmar"],
                "l1_35y_3x_cal": e35_3["calmar"],
                "l1_35y_lot_ret": e35_l["cum_ret_pct"],
                "l1_35y_lot_cal": e35_l["calmar"],
                "l1_35y_lot_orders": ml["etf_order_count"],
                "l1_18m_ret": e18_1["cum_ret_pct"],
                "l1_18m_cal": e18_1["calmar"],
                "v17_1x_ret": v17_1["cum_ret_pct"],
                "v17_1x_dd": v17_1["max_dd_pct"],
                "v17_1x_cal": v17_1["calmar"],
                "v17_25h2_ret": v25_1["cum_ret_pct"],
                "v17_26_ret": v26_1["cum_ret_pct"],
                "v17_3x_cal": v17_3["calmar"],
                "v17_lot_ret": v17_l["cum_ret_pct"],
                "v17_lot_cal": v17_l["calmar"],
                "v17_lot_orders": vml["etf_order_count"],
                "l1_defers": m1["defers"],
                "l1_reentries": m1["reentries"],
                "l1_trims": m1["trims"],
                "v17_defers": vm1["defers"],
                "v17_reentries": vm1["reentries"],
                "v17_trims": vm1["trims"],
            })

    round1._write_csv(detail_rows, DETAIL_CSV)
    ddf = pd.DataFrame(detail_rows)

    b0_d = ddf[ddf["spec_id"] == "B0_baseline"].set_index("phase")

    summary_rows: list[dict[str, Any]] = []
    for sp in specs:
        sub = ddf[ddf["spec_id"] == sp.spec_id].set_index("phase")
        l1_wins = int((sub["l1_35y_cal"] > b0_d["l1_35y_cal"]).sum())
        l18_wins = int((sub["l1_18m_cal"] > b0_d["l1_18m_cal"]).sum())
        v17_wins = int((sub["v17_1x_cal"] > b0_d["v17_1x_cal"]).sum())
        # 综合无未来信息去运气指标：同时考核 L1 3.5Y 与 L1 18m，再看 17m 参考
        l1_mean_ret = float(sub["l1_35y_ret"].mean())
        l1_mean_cal = float(sub["l1_35y_cal"].mean())
        l1_std_ret = float(sub["l1_35y_ret"].std(ddof=1))
        l1_mean_3x_cal = float(sub["l1_35y_3x_cal"].mean())
        l1_mean_lot_ret = float(sub["l1_35y_lot_ret"].mean())
        l1_mean_lot_cal = float(sub["l1_35y_lot_cal"].mean())
        l1_mean_orders = float(sub["l1_35y_lot_orders"].mean())

        l18_mean_ret = float(sub["l1_18m_ret"].mean())
        l18_mean_cal = float(sub["l1_18m_cal"].mean())
        l18_std_ret = float(sub["l1_18m_ret"].std(ddof=1))

        v17_mean_ret = float(sub["v17_1x_ret"].mean())
        v17_mean_cal = float(sub["v17_1x_cal"].mean())
        v17_std_ret = float(sub["v17_1x_ret"].std(ddof=1))
        v17_mean_3x_cal = float(sub["v17_3x_cal"].mean())
        v17_mean_lot_ret = float(sub["v17_lot_ret"].mean())
        v17_mean_lot_cal = float(sub["v17_lot_cal"].mean())
        v17_mean_orders = float(sub["v17_lot_orders"].mean())

        summary_rows.append({
            "spec_id": sp.spec_id,
            "group": sp.group,
            "desc": sp.desc,
            "l1_35y_mean_ret": round(l1_mean_ret, 2),
            "l1_35y_std_ret": round(l1_std_ret, 2),
            "l1_35y_mean_dd": round(float(sub["l1_35y_dd"].mean()), 2),
            "l1_35y_mean_cal": round(l1_mean_cal, 3),
            "l1_35y_3x_cal": round(l1_mean_3x_cal, 3),
            "l1_35y_lot_ret": round(l1_mean_lot_ret, 2),
            "l1_35y_lot_cal": round(l1_mean_lot_cal, 3),
            "l1_35y_lot_ord": round(l1_mean_orders, 1),
            "l1_35y_wins_vs_b0": f"{l1_wins}/5",
            "l1_18m_mean_ret": round(l18_mean_ret, 2),
            "l1_18m_std_ret": round(l18_std_ret, 2),
            "l1_18m_mean_cal": round(l18_mean_cal, 3),
            "l1_18m_wins_vs_b0": f"{l18_wins}/5",
            "v17_mean_ret": round(v17_mean_ret, 2),
            "v17_std_ret": round(v17_std_ret, 2),
            "v17_mean_dd": round(float(sub["v17_1x_dd"].mean()), 2),
            "v17_mean_cal": round(v17_mean_cal, 3),
            "v17_3x_cal": round(v17_mean_3x_cal, 3),
            "v17_lot_ret": round(v17_mean_lot_ret, 2),
            "v17_lot_cal": round(v17_mean_lot_cal, 3),
            "v17_lot_ord": round(v17_mean_orders, 1),
            "v17_wins_vs_b0": f"{v17_wins}/5",
            "l1_defers_avg": round(float(sub["l1_defers"].mean()), 1),
            "l1_trims_avg": round(float(sub["l1_trims"].mean()), 1),
            "v17_defers_avg": round(float(sub["v17_defers"].mean()), 1),
            "v17_trims_avg": round(float(sub["v17_trims"].mean()), 1),
        })

    b0_s = [r for r in summary_rows if r["spec_id"] == "B0_baseline"][0]
    for r in summary_rows:
        r["d_l1_cal"] = round(r["l1_35y_mean_cal"] - b0_s["l1_35y_mean_cal"], 3)
        r["d_l1_lot_cal"] = round(r["l1_35y_lot_cal"] - b0_s["l1_35y_lot_cal"], 3)
        r["d_18m_cal"] = round(r["l1_18m_mean_cal"] - b0_s["l1_18m_mean_cal"], 3)
        r["d_v17_cal"] = round(r["v17_mean_cal"] - b0_s["v17_mean_cal"], 3)
        r["d_v17_lot_cal"] = round(r["v17_lot_cal"] - b0_s["v17_lot_cal"], 3)
        # 严格优先按 L1 现代全段(3.5Y+18m+整手)排序，防 Post-Unlock 过拟合；仅作参考对比
        r["l1_composite_dcal"] = round(0.45 * r["d_l1_cal"] + 0.35 * r["d_18m_cal"] + 0.20 * r["d_l1_lot_cal"], 3)
        r["all_5y_clean_score"] = round(
            0.35 * r["d_l1_cal"] + 0.25 * r["d_18m_cal"] + 0.20 * (r["d_v17_cal"] / 5.0) + 0.20 * (r["d_v17_lot_cal"] / 5.0), 3
        )

    summary_rows.sort(key=lambda x: x["l1_composite_dcal"], reverse=True)
    round1._write_csv(summary_rows, SUMMARY_CSV)

    print("\n=== [3/4] 4 思路 × 5 相位去运气汇总（按现代主窗口 L1_3.5Y+18m+Lot10w 排序）===", flush=True)
    hdr = f"{'Spec':22s} {'Grp':7s} | {'3.5YMean':>8s} {'Std':>5s} {'Cal':>5s} {'3xCal':>5s} {'LotCal':>6s} {'Ord':>5s} {'Win':>3s} | {'18mMean':>8s} {'Cal':>5s} {'Win':>3s} | {'17mRef':>8s} {'Std':>5s} {'Cal':>5s} {'LotCal':>6s} {'Ord':>5s} {'Win':>3s}"
    print(hdr, flush=True)
    for r in summary_rows:
        print(
            f"{r['spec_id']:22s} {r['group']:7s} | "
            f"{r['l1_35y_mean_ret']:+7.2f}% {r['l1_35y_std_ret']:5.1f} {r['l1_35y_mean_cal']:5.2f} {r['l1_35y_3x_cal']:5.2f} {r['l1_35y_lot_cal']:6.2f} {r['l1_35y_lot_ord']:5.0f} {r['l1_35y_wins_vs_b0']:>3s} | "
            f"{r['l1_18m_mean_ret']:+7.2f}% {r['l1_18m_mean_cal']:5.2f} {r['l1_18m_wins_vs_b0']:>3s} | "
            f"{r['v17_mean_ret']:+7.2f}% {r['v17_std_ret']:5.1f} {r['v17_mean_cal']:5.2f} {r['v17_lot_cal']:6.2f} {r['v17_lot_ord']:5.0f} {r['v17_wins_vs_b0']:>3s}",
            flush=True,
        )

    # 全 5 年（2022-01 ~ 2026-12）连续 5 相位均值补充检验：Baseline + R1 + 现代 Top 4 + 综合 Top 4
    top_ids = ["B0_baseline", "R1_b6_ma5"]
    for r in summary_rows:
        if r["spec_id"] not in top_ids and len(top_ids) < 10:
            top_ids.append(r["spec_id"])
    for r in sorted(summary_rows, key=lambda x: x["all_5y_clean_score"], reverse=True)[:4]:
        if r["spec_id"] not in top_ids:
            top_ids.append(r["spec_id"])
    spec_by_id = {s.spec_id: s for s in specs}

    cont5y_rows: list[dict[str, Any]] = []
    print("\n=== [4/4] 代表方案 2022-01 ~ 2026-12 近 5 年全连续 5 相位均值对照 ===", flush=True)
    for sid in top_ids:
        sp = spec_by_id[sid]
        rets_1, cals_1, dds_1, cals_3, rets_l, cals_l, ords_l = [], [], [], [], [], [], []
        with round1.scale_costs(1.0, "full"):
            for ph in range(5):
                n1, _ = simulate_ar48_4ideas(fenv2, start_date=MODERN_START, end_date=vault_end, sl_wb=sl_wb_all, spec=sp, anchor_phase=ph)
                e1 = _eval_nav(n1)
                rets_1.append(e1["cum_ret_pct"])
                dds_1.append(e1["max_dd_pct"])
                cals_1.append(e1["calmar"])
                nl, ml = simulate_ar48_4ideas(
                    fenv2, start_date=MODERN_START, end_date=vault_end, sl_wb=sl_wb_all, spec=sp,
                    anchor_phase=ph, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                el = _eval_nav(nl)
                rets_l.append(el["cum_ret_pct"])
                cals_l.append(el["calmar"])
                ords_l.append(ml["etf_order_count"])
        with round1.scale_costs(3.0, "full"):
            for ph in range(5):
                n3, _ = simulate_ar48_4ideas(fenv2, start_date=MODERN_START, end_date=vault_end, sl_wb=sl_wb_all, spec=sp, anchor_phase=ph)
                cals_3.append(_eval_nav(n3)["calmar"])
        row5 = {
            "spec_id": sid,
            "cont5y_mean_ret": round(float(np.mean(rets_1)), 2),
            "cont5y_std_ret": round(float(np.std(rets_1, ddof=1)), 2),
            "cont5y_mean_dd": round(float(np.mean(dds_1)), 2),
            "cont5y_mean_cal": round(float(np.mean(cals_1)), 3),
            "cont5y_3x_cal": round(float(np.mean(cals_3)), 3),
            "cont5y_lot_ret": round(float(np.mean(rets_l)), 2),
            "cont5y_lot_cal": round(float(np.mean(cals_l)), 3),
            "cont5y_lot_ord": round(float(np.mean(ords_l)), 1),
        }
        cont5y_rows.append(row5)
        print(
            f"  {sid:22s} | 5YMean:{row5['cont5y_mean_ret']:+7.2f}% (std={row5['cont5y_std_ret']:5.1f}) "
            f"DD:{row5['cont5y_mean_dd']:5.2f}% Cal:{row5['cont5y_mean_cal']:5.2f} 3xCal:{row5['cont5y_3x_cal']:5.2f} "
            f"| Lot10w:{row5['cont5y_lot_ret']:+7.2f}% Cal:{row5['cont5y_lot_cal']:5.2f} Ord:{row5['cont5y_lot_ord']:.0f}",
            flush=True,
        )

    payload = {
        "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "note": "v17 (2025-07-01 ~ 2026-12-01) is Post-Unlock reference only; live AR4.8 stays frozen; promote top low-DoF candidates only to /g3/strategy-health paper shadow.",
        "summary_rows": summary_rows,
        "cont5y_rows": cont5y_rows,
    }
    SUMMARY_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[Done] 输出写入 {SUMMARY_CSV}, {DETAIL_CSV}, {SUMMARY_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
