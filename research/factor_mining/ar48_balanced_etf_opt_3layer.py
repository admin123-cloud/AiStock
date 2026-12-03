# -*- coding: utf-8 -*-
"""AR4.8 平衡震荡期（balanced）ETF 侧四大方向优化：三层现代研究门禁 + 5 相位去运气 + 参数高原 + 跨周期盲测。

严格遵循 AiStock 量化研究铁律：
1. 工程红线：纯离线研究脚本，零改动 services/、api/、scripts/pipeline_scheduler.py 或任何实盘参数；
2. 保留卖出侧 5 日轮动缓冲锁不变，零重炒已淘汰方向（5份错峰/固定乖离暂泊/bias_z买侧/大盘防抖）；
3. 四大全新正交 ETF 侧优化方向（共 21 组极简低自由度方案，单边成本 0.06%）：
   - E1（平衡期开放 A 股宽基参与 AllVol_18% 竞争）：defensive/panic 仍硬禁，balanced 放开 5 只宽基受 AllVol_18% 自动缩仓控险；
   - E2（平衡期低拥挤行业主题 ETF 轻卫星仓）：从 61 只池筛选高流动性主流行业 ETF（>=1亿且2020+全历史），叠拥挤度护栏与 AllVol_18% 控仓；
   - E3（平衡期防守 ETF 配权/排序机制升级）：强制跨大类 Top2、Top3 分散、多周期复合动量(10/20/60d)、20日夏普排序、平衡期差异化波动目标(22%/25%)、F3 现金泊车；
   - E4（跨资产核心池精选单标扩容）：在 AR4.8 AllVol_18% 框架下按 5 层准入门禁重测 159980.SZ 有色期货 ETF（国内实物商品、零QDII溢价、日均4.7亿）。
4. 三层现代门禁 + 跨周期防过拟合：
   - Layer 1 (--phase layer1_wf_freeze, 2022-01-04 ~ 2025-06-30)：物理截断零加载黑箱，5 相位均值 + Rolling 2Y -> Next 6M + 1x/3x/Lot10w，冻结唯一挑战者锁；
   - Layer 2 (--phase layer2_vault_unlock, 2025-07-01 ~ 2026-12-01)：一次性开箱黑箱金库 + rebal=3/5/7/10d 参数高原 + 2020~2022 反周期远古盲测。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3  # noqa: E402
import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar3_cross_asset_experiment import SAFE_BOND_CODE  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

CACHE_DIR = artifacts_root() / "factor_mining" / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
LOCK_PATH = REPORT_DIR / "ar48_bal_etf_opt_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_bal_etf_opt_vault_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_END = "2026-12-01"
SUB_2026_START = "2026-01-05"
ANCIENT_START = "2020-01-02"
ANCIENT_END = "2022-12-30"

# 15 只现役核心 ETF 的类别
CORE_CLASSES = ("cn_broad", "cn_dividend", "gold", "commodity", "overseas", "bond")
# 61 只库中历史最完整（覆盖 2020~2026）且当前日均成交 >= 1 亿的高流动性 A 股行业 ETF（18 只）
LIQUID_SECTOR_ETFS = (
    "515880.SH",  # 通信
    "512880.SH",  # 证券
    "512480.SH",  # 半导体
    "512800.SH",  # 银行
    "515220.SH",  # 煤炭
    "159995.SZ",  # 芯片
    "159992.SZ",  # 创新药
    "512400.SH",  # 有色金属
    "512690.SH",  # 酒
    "159869.SZ",  # 游戏
    "512170.SH",  # 医疗
    "159928.SZ",  # 消费
    "512010.SH",  # 医药
    "512660.SH",  # 军工
    "512200.SH",  # 房地产
    "515790.SH",  # 光伏
    "159865.SZ",  # 养殖
    "515070.SH",  # 人工智能AI
    "515030.SH",  # 新能源车
)
EXTRA_COMMODITY_ETF = "159980.SZ"  # 有色期货ETF（上期所实物期货，零QDII溢价，日均4.71亿，覆盖2019-12起）

ROLLING_WF_STEPS: list[dict[str, str]] = [
    {"step": "2024H1", "train_start": "2022-01-04", "train_end": "2023-12-29", "oos_start": "2024-01-02", "oos_end": "2024-06-28"},
    {"step": "2024H2", "train_start": "2022-07-01", "train_end": "2024-06-28", "oos_start": "2024-07-01", "oos_end": "2024-12-31"},
    {"step": "2025H1", "train_start": "2023-01-03", "train_end": "2024-12-31", "oos_start": "2025-01-02", "oos_end": "2025-06-30"},
]
FINAL_FREEZE_FOLD: dict[str, str] = {
    "step": "VaultFreeze_2Y",
    "train_start": "2023-07-03",
    "train_end": "2025-06-30",
    "oos_start": VAULT_START,
    "oos_end": VAULT_END,
}


@dataclass(frozen=True)
class BalEtfSpec:
    """平衡期 ETF 侧优化候选规则签名（低自由度、纯因果）。"""

    spec_id: str
    family: str  # "baseline" | "e1_broad" | "e2_sector" | "e3_alloc" | "e4_comm"
    # E1: balanced 期放开 cn_broad 参与 AllVol_18% 竞争
    allow_broad_in_bal: bool = False
    broad_min_breadth: float = 0.0
    broad_max_slots: int = 2
    broad_crowd_max_vr: float = 999.0  # 5/20日量比上限（如 1.35 防追高）
    # E2: balanced 期低拥挤行业 ETF 卫星仓
    sector_mode: str = "none"          # "none" | "sat" | "compete_cap1"
    sector_budget: float = 0.0         # 0.25 | 0.30
    sector_top_k: int = 1
    sector_barren_bond_min: float = 0.0
    sector_crowd_max_vr: float = 1.40
    sector_require_ma60: bool = False
    # E3: 防守 ETF 配权与排序优化（作用于 balanced 或全非进攻）
    per_class_cap1: bool = False
    bal_top_k: int = 2
    score_mode: str = "ram20"          # "ram20" | "blend_10_20_60" | "blend_20_60" | "sharpe20"
    bal_vol_target: float = 0.18       # balanced 期 AllVol 目标波动率（defensive 恒定 0.18）
    f3_cash_park: bool = False         # 511260 20日动量 <= 0 时泊现金而非硬买国债
    # E4: 跨资产池单加 159980 有色期货 ETF
    include_159980: bool = False


def make_candidate_grid() -> list[BalEtfSpec]:
    """事前锁定 21 组高解释性 ETF 侧平衡期优化方案。"""
    return [
        BalEtfSpec("B0_baseline", "baseline"),
        # --- E1: balanced 期放开 A 股宽基参与 AllVol_18% 竞争 (4 组) ---
        BalEtfSpec("E1_bal_allow_broad", "e1_broad", allow_broad_in_bal=True),
        BalEtfSpec("E1_bal_broad_b30", "e1_broad", allow_broad_in_bal=True, broad_min_breadth=30.0),
        BalEtfSpec("E1_bal_broad_cap1", "e1_broad", allow_broad_in_bal=True, broad_max_slots=1),
        BalEtfSpec("E1_bal_broad_cap1_cr135", "e1_broad", allow_broad_in_bal=True, broad_max_slots=1, broad_crowd_max_vr=1.35),
        # --- E2: balanced 期低拥挤行业 ETF 轻卫星仓 (5 组) ---
        BalEtfSpec("E2_sec_sat25_top1", "e2_sector", sector_mode="sat", sector_budget=0.25, sector_top_k=1),
        BalEtfSpec("E2_sec_sat30_top2", "e2_sector", sector_mode="sat", sector_budget=0.30, sector_top_k=2),
        BalEtfSpec("E2_sec_barren_sat30", "e2_sector", sector_mode="sat", sector_budget=0.30, sector_top_k=1, sector_barren_bond_min=0.50),
        BalEtfSpec("E2_sec_compete_cap1", "e2_sector", sector_mode="compete_cap1", sector_top_k=1),
        BalEtfSpec("E2_sec_ma60_sat25", "e2_sector", sector_mode="sat", sector_budget=0.25, sector_top_k=1, sector_require_ma60=True),
        # --- E3: balanced 期防守 ETF 排序与配权升级 (7 组) ---
        BalEtfSpec("E3_per_class_top2", "e3_alloc", per_class_cap1=True),
        BalEtfSpec("E3_bal_top3_invvol", "e3_alloc", bal_top_k=3),
        BalEtfSpec("E3_blend_mom_10_20_60", "e3_alloc", score_mode="blend_10_20_60"),
        BalEtfSpec("E3_blend_mom_20_60", "e3_alloc", score_mode="blend_20_60"),
        BalEtfSpec("E3_sharpe_20d", "e3_alloc", score_mode="sharpe20"),
        BalEtfSpec("E3_bal_vt22", "e3_alloc", bal_vol_target=0.22),
        BalEtfSpec("E3_bal_vt25_f3cash", "e3_alloc", bal_vol_target=0.25, f3_cash_park=True),
        # --- E4: 跨资产核心池单加 159980.SZ 有色期货 ETF 及其组合 (4 组) ---
        BalEtfSpec("E4_add_159980", "e4_comm", include_159980=True),
        BalEtfSpec("E4_add_159980_percls", "e4_comm", include_159980=True, per_class_cap1=True),
        BalEtfSpec("E4_add_159980_vt22", "e4_comm", include_159980=True, bal_vol_target=0.22),
        BalEtfSpec("E4_add_159980_broad_cap1", "e4_comm", include_159980=True, allow_broad_in_bal=True, broad_max_slots=1),
    ]


def _write_csv(rows: list[dict[str, Any]], path: Path, cols: list[str] | None = None) -> None:
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    fieldnames = cols or list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def load_extended_etf_panels(
    *,
    max_date: str,
    warm_start: str = "2019-06-01",
) -> dict[str, Any]:
    """从 ClickHouse 加载 15 只核心 ETF + 159980 有色期货 + 19 只高流动性行业 ETF，物理截断至 <= max_date。"""
    extra_codes = list(LIQUID_SECTOR_ETFS) + [EXTRA_COMMODITY_ETF]
    cls_sql = ",".join(f"'{c}'" for c in CORE_CLASSES)
    ext_sql = ",".join(f"'{c}'" for c in extra_codes)
    raw = etf3._ch_query_df(
        f"""
        SELECT code, name, asset_class, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(close) AS close, toFloat64(amount) AS amount
        FROM stock.etf_kline_daily FINAL
        WHERE trade_date >= '{warm_start}' AND trade_date <= '{max_date}'
          AND (asset_class IN ({cls_sql}) OR code IN ({ext_sql}))
        ORDER BY code, trade_date
        """,
        timeout=60,
    )
    meta_df = raw.drop_duplicates("code")[["code", "name", "asset_class"]]
    code_to_class = dict(zip(meta_df["code"].astype(str), meta_df["asset_class"].astype(str)))
    code_to_name = dict(zip(meta_df["code"].astype(str), meta_df["name"].astype(str)))

    piv_o = etf3.norm_piv(raw.pivot(index="trade_date", columns="code", values="open").sort_index().ffill()).loc[:max_date]
    piv_c = etf3.norm_piv(raw.pivot(index="trade_date", columns="code", values="close").sort_index().ffill()).loc[:max_date]
    piv_amt = etf3.norm_piv(raw.pivot(index="trade_date", columns="code", values="amount").sort_index().fillna(0.0)).loc[:max_date]

    core_codes = [c for c in piv_c.columns if code_to_class.get(c) in CORE_CLASSES]
    sec_codes = [c for c in piv_c.columns if c in set(LIQUID_SECTOR_ETFS)]
    print(
        f"[ExtETF] {warm_start}~{max_date}: total={len(piv_c.columns)} (core={len(core_codes)}, sec={len(sec_codes)}, has_159980={EXTRA_COMMODITY_ETF in piv_c.columns})",
        flush=True,
    )
    return {
        "piv_o": piv_o,
        "piv_c": piv_c,
        "piv_amt": piv_amt,
        "code_to_class": code_to_class,
        "code_to_name": code_to_name,
        "core_codes": core_codes,
        "sec_codes": sec_codes,
    }


def simulate_ar48_bal_etf(
    env: dict[str, Any],
    ext_etf: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: BalEtfSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
    spec_schedule_fn: Callable[[str], BalEtfSpec] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """完整物理单账户 AR4.8 + 平衡期 ETF 侧优化仿真引擎。"""
    all_dates = env["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = env["reg_map"]
    breadth_map = env["breadth_map"]
    sig_map = env["sig_map"]
    off_cands_cache = env["off_cands_cache"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = ext_etf["code_to_class"]

    piv_c_full = ext_etf["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 90)])
    piv_o = ext_etf["piv_o"].loc[warm_dt:end_date]
    piv_c = piv_c_full.loc[warm_dt:end_date]
    piv_amt = ext_etf["piv_amt"].loc[warm_dt:end_date]
    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    etf_cost = float(ar3_mod.ETF_ONE_WAY_COST)
    buy_cost = float(ar1_mod.BUY_COST)
    sell_cost = float(ar1_mod.SELL_COST)

    daily_r = piv_c.pct_change(fill_method=None)
    ret10 = piv_c.pct_change(10, fill_method=None)
    ret20 = piv_c.pct_change(20, fill_method=None)
    ret60 = piv_c.pct_change(60, fill_method=None)
    ma20 = piv_c.rolling(20).mean()
    ma60 = piv_c.rolling(60).mean()
    above_ma20 = piv_c > ma20
    above_ma60 = piv_c > ma60
    vol20 = daily_r.rolling(20).std() * np.sqrt(242.0)
    mean_r20 = daily_r.rolling(20).mean() * 242.0
    sharpe20 = mean_r20 / (vol20 + 0.05)
    risk_adj_mom = ret20 / (vol20 + 0.05)
    blend_10_20_60 = (0.25 * ret10.fillna(ret20) + 0.50 * ret20 + 0.25 * ret60.fillna(ret20)) / (vol20 + 0.05)
    blend_20_60 = (0.50 * ret20 + 0.50 * ret60.fillna(ret20)) / (vol20 + 0.05)
    amt5 = piv_amt.rolling(5).mean()
    amt20 = piv_amt.rolling(20).mean()
    vr_5_20 = amt5 / (amt20 + 1.0)

    core_codes = list(ext_etf["core_codes"])
    sec_codes = list(ext_etf["sec_codes"])
    non_cn_core = [c for c in core_codes if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in core_codes if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    def _pick_etf_weighted(
        prev_dt: str,
        reg_prev: str,
        sig_prev: dict[str, float],
        active_spec: BalEtfSpec,
    ) -> tuple[dict[str, float], float]:
        """返回 (etf_weights_dict, intended_cash_weight)。"""
        if prev_dt not in ret20.index:
            return {SAFE_BOND_CODE: 1.0}, 0.0
        r20_row = ret20.loc[prev_dt]
        a20_row = above_ma20.loc[prev_dt]
        a60_row = above_ma60.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
        vr_row = vr_5_20.loc[prev_dt]
        sb20 = float(sig_prev.get("sb_net_20d_yi", 0.0))
        b_prev = float(breadth_map.get(prev_dt, 35.0))

        is_off = reg_prev in ("offensive", "extreme_offensive")
        is_bal = reg_prev == "balanced"

        if active_spec.score_mode == "blend_10_20_60" and is_bal:
            sc_row = blend_10_20_60.loc[prev_dt]
        elif active_spec.score_mode == "blend_20_60" and is_bal:
            sc_row = blend_20_60.loc[prev_dt]
        elif active_spec.score_mode == "sharpe20" and is_bal:
            sc_row = sharpe20.loc[prev_dt]
        else:
            sc_row = risk_adj_mom.loc[prev_dt]

        def _score_pool(
            pool: list[str],
            use_ram: bool,
            *,
            crowd_vr_max: float = 999.0,
            req_ma60: bool = False,
        ) -> list[tuple[str, float, float]]:
            res = []
            for c in pool:
                if c not in r20_row.index or pd.isna(r20_row[c]) or pd.isna(sc_row.get(c)):
                    continue
                if not (bool(a20_row.get(c, False)) and float(r20_row[c]) > 0.0):
                    continue
                if req_ma60 and not bool(a60_row.get(c, False)):
                    continue
                if c in hk_codes and sb20 < 0.0:
                    continue
                if crowd_vr_max < 900.0:
                    vr_v = vr_row.get(c, np.nan)
                    if pd.notna(vr_v) and float(vr_v) > crowd_vr_max:
                        continue
                sc = float(sc_row[c] if use_ram else r20_row[c])
                if c in hk_codes and sb20 >= 600.0:
                    sc *= 1.25
                vol = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                res.append((c, sc, max(0.04, vol)))
            res.sort(key=lambda x: x[1], reverse=True)
            return res

        def _apply_allvol(weights: dict[str, float], vt: float, use_f3_cash: bool) -> tuple[dict[str, float], float]:
            scaled: dict[str, float] = {}
            park_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    v = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                    mult = min(1.0, vt / max(0.05, v))
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    park_add += w * (1.0 - mult)
            cash_w = 0.0
            if park_add > 0.01:
                br20 = float(r20_row.get(SAFE_BOND_CODE, 0.0)) if pd.notna(r20_row.get(SAFE_BOND_CODE)) else 0.0
                if use_f3_cash and br20 <= 0.0:
                    cash_w = park_add
                else:
                    scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + park_add
            return scaled, cash_w

        def _invvol_dict(items: list[tuple[str, float, float]]) -> dict[str, float]:
            if not items:
                return {SAFE_BOND_CODE: 1.0}
            if len(items) == 1:
                return {items[0][0]: 1.0}
            ivs = [1.0 / v for _, _, v in items]
            s_iv = sum(ivs)
            return {c: iv / s_iv for (c, _, _), iv in zip(items, ivs)}

        def _select_top_k(cands: list[tuple[str, float, float]], k: int, per_class: bool, broad_cap: int = 99, sec_cap: int = 99) -> list[tuple[str, float, float]]:
            out: list[tuple[str, float, float]] = []
            seen_cls: set[str] = set()
            n_broad = 0
            n_sec = 0
            for item in cands:
                c = item[0]
                cls = str(code_to_class.get(c, "other"))
                if cls == "commodity_ext":
                    cls = "commodity"
                if per_class and cls in seen_cls:
                    continue
                if cls == "cn_broad" and n_broad >= broad_cap:
                    continue
                if cls == "cn_sector" and n_sec >= sec_cap:
                    continue
                out.append(item)
                seen_cls.add(cls)
                if cls == "cn_broad":
                    n_broad += 1
                if cls == "cn_sector":
                    n_sec += 1
                if len(out) >= k:
                    break
            return out

        # 防守底层池
        def_pool = list(non_cn_core)
        if active_spec.include_159980 and EXTRA_COMMODITY_ETF in piv_c.columns:
            def_pool.append(EXTRA_COMMODITY_ETF)

        if is_off:
            cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
            if not cands:
                cands = _score_pool(def_pool, use_ram=True)[:1]
            return _invvol_dict(cands), 0.0

        # 非进攻期（balanced 或 defensive / extreme_panic）
        vt = active_spec.bal_vol_target if is_bal else 0.18
        top_k = active_spec.bal_top_k if is_bal else 2
        use_per_cls = active_spec.per_class_cap1 and is_bal

        # 先构建主防守候选池
        main_pool = list(def_pool)
        extra_broad_cands: list[tuple[str, float, float]] = []
        extra_sec_cands: list[tuple[str, float, float]] = []

        if is_bal and active_spec.allow_broad_in_bal and b_prev >= active_spec.broad_min_breadth:
            extra_broad_cands = _score_pool(cn_broad_codes, use_ram=True, crowd_vr_max=active_spec.broad_crowd_max_vr)

        if is_bal and active_spec.sector_mode == "compete_cap1":
            extra_sec_cands = _score_pool(sec_codes, use_ram=True, crowd_vr_max=active_spec.sector_crowd_max_vr, req_ma60=active_spec.sector_require_ma60)

        base_cands = _score_pool(main_pool, use_ram=True)
        merged_cands = sorted(base_cands + extra_broad_cands + extra_sec_cands, key=lambda x: x[1], reverse=True)
        chosen = _select_top_k(
            merged_cands,
            k=top_k,
            per_class=use_per_cls,
            broad_cap=active_spec.broad_max_slots,
            sec_cap=1 if active_spec.sector_mode == "compete_cap1" else 0,
        )
        base_w = _invvol_dict(chosen)
        final_w, cash_w = _apply_allvol(base_w, vt, active_spec.f3_cash_park and is_bal)

        # E2 独立轻卫星仓模式（仅 balanced 态）
        if is_bal and active_spec.sector_mode == "sat" and active_spec.sector_budget > 0.0:
            bond_w_now = float(final_w.get(SAFE_BOND_CODE, 0.0))
            if bond_w_now >= active_spec.sector_barren_bond_min:
                s_cands = _score_pool(
                    sec_codes,
                    use_ram=True,
                    crowd_vr_max=active_spec.sector_crowd_max_vr,
                    req_ma60=active_spec.sector_require_ma60,
                )[: active_spec.sector_top_k]
                if s_cands:
                    sb = active_spec.sector_budget
                    s_raw = _invvol_dict(s_cands)
                    s_scaled, s_cash = _apply_allvol(s_raw, vt, active_spec.f3_cash_park)
                    comb: dict[str, float] = {}
                    for c, w in final_w.items():
                        comb[c] = comb.get(c, 0.0) + w * (1.0 - sb)
                    for c, w in s_scaled.items():
                        comb[c] = comb.get(c, 0.0) + w * sb
                    final_w = comb
                    cash_w = cash_w * (1.0 - sb) + s_cash * sb

        return final_w, cash_w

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
    intended_cash_w = 0.0

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    panic_ab_triggers = 0
    stock_trades = 0
    etf_order_count = 0
    bal_daily_rets: list[float] = []
    bal_broad_days = 0
    bal_sec_days = 0
    bal_comm_ext_days = 0
    nav_list: list[float] = [1.0]

    max_slots = 4
    hard_stop_pct = -0.10
    base_trail_pct = 0.10
    max_hold_days = 60

    for i in range(1, len(dates)):
        prev_dt = dates[i - 1]
        dt = dates[i]
        reg_prev = reg_map.get(prev_dt, "balanced")
        sig_prev = sig_map.get(prev_dt, {})
        active_spec = spec_schedule_fn(prev_dt) if spec_schedule_fn is not None else spec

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

        # B. 评估 ETF 目标权重（严格保留 5 日轮动锁）
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm and intended_cash_w <= 1e-9)
        if reg_changed:
            need_etf_eval = True
        if need_etf_eval:
            etf_target_norm, intended_cash_w = _pick_etf_weighted(prev_dt, reg_prev, sig_prev, active_spec)
            if anchor_phase > 0 and (i == 1 or reg_changed):
                days_since_rebal = anchor_phase
            else:
                days_since_rebal = 0

        # C1. 进攻股票退出
        dyn_stock_cap = etf3._cap_ar45(prev_dt, reg_prev, sig_prev)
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
                panic_ab_triggers += 1

        # C2. 进攻个股开仓
        if pending_stock_buys and is_off_prev and dyn_stock_cap > 0.0:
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
                            etf_shares[ec] -= sell_sh
                            cash += sell_sh * e_op * (1.0 - etf_cost)
                            if etf_shares[ec] <= 1e-12:
                                del etf_shares[ec]
                spend = min(target_notional, cash)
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
        cur_cash_norm = (cash / etf_pool_budget) if etf_pool_budget > 1e-9 else 0.0
        drift = sum(
            abs(cur_etf_norm.get(c, 0.0) - etf_target_norm.get(c, 0.0))
            for c in set(cur_etf_norm) | set(etf_target_norm)
        ) + (abs(cur_cash_norm - intended_cash_w) if intended_cash_w > 0.0 else 0.0)
        unintended_cash = max(0.0, cash - etf_pool_budget * intended_cash_w)
        need_trade_etf = need_etf_eval or (unintended_cash > total_eq_open * 0.03) or (drift > 0.10)

        if need_trade_etf and etf_pool_budget > 1e-6 and (etf_target_norm or intended_cash_w > 0.0):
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
                    etf_order_count += 1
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
                    etf_order_count += 1

        # D. 收盘市值与冰点推进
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

        if reg_prev == "balanced":
            bal_daily_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)
            if any(c in cn_broad_codes for c in etf_shares):
                bal_broad_days += 1
            if any(c in sec_codes for c in etf_shares):
                bal_sec_days += 1
            if EXTRA_COMMODITY_ETF in etf_shares:
                bal_comm_ext_days += 1

        # E. T日收盘进攻选股
        today_reg = reg_map.get(dt, "balanced")
        today_cap = etf3._cap_ar45(dt, today_reg, sig_map.get(dt, {}))
        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
            cands = off_cands_cache.get(dt)
            if cands:
                pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    bal_comp = 1.0
    for r in bal_daily_rets:
        bal_comp *= (1.0 + r)
    meta = {
        "spec_id": spec.spec_id,
        "family": spec.family,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "etf_order_count": etf_order_count,
        "bal_leg_comp_ret_pct": round((bal_comp - 1.0) * 100.0, 2),
        "bal_broad_days": bal_broad_days,
        "bal_sec_days": bal_sec_days,
        "bal_159980_days": bal_comm_ext_days,
    }
    return nav, meta


def verify_baseline_equivalence(env: dict[str, Any], ext_etf: dict[str, Any], sl_wb: dict[str, Any]) -> None:
    dates = env["dates"]
    sel_off = etf3.build_ar48_offensive_selector(env["cd_lookup"])
    nav_ref, meta_ref = simulate_ar45_physical(
        env["day_df"], env["sig_map"], env["by_date_pit"], env["px_lookup"], env["div_lookup"],
        env["piv_o"], env["piv_c"], env["code_to_class"],
        name="ref_b0", stock_cap_fn=etf3._cap_ar45, erp_active_exit=True,
        etf_policy="def_ram_top2_invvol", etf_vol_target=0.18, etf_vol_target_def_only=True,
        southbound_hk_filter=True, southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb, panic_ab_weight=0.50,
        custom_selector_fn=sel_off, max_slots=4, hard_stop_pct=-0.10, base_trail_pct=0.10, max_hold_days=60, rebal_every=5,
    )
    b0 = BalEtfSpec("B0_baseline", "baseline")
    nav_new, meta_new = simulate_ar48_bal_etf(env, ext_etf, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb, spec=b0)
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_new.to_numpy())))
    assert diff < 1e-12, f"Equivalence mismatch! max_diff={diff}"
    assert meta_ref["stock_trades"] == meta_new["stock_trades"]
    assert meta_ref["panic_ab_triggers"] == meta_new["panic_ab_triggers"]
    print(f"[Equivalence PASS] {dates[0]}~{dates[-1]}: max_diff={diff:.2e}, stock_trades={meta_new['stock_trades']}, panic={meta_new['panic_ab_triggers']}", flush=True)


def run_phase_layer1() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: 平衡期 ETF 侧四大方向优化] {MODERN_START} ~ {PRE_VAULT_END}（黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = etf3.load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    dates = env["dates"]
    ext_etf = load_extended_etf_panels(max_date=PRE_VAULT_END, warm_start="2021-06-01")
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    verify_baseline_equivalence(env, ext_etf, sl_wb_pre)

    specs = make_candidate_grid()
    spec_by_id = {s.spec_id: s for s in specs}
    b0_spec = spec_by_id["B0_baseline"]

    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_18m_1x = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= WF_OOS_START], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    print("\n[Step 1.1] 21 组 ETF 侧平衡期优化 × 5 锚点相位去运气 (2022-01 ~ 2025-06)...", flush=True)
    l1_rows: list[dict[str, Any]] = []
    b0_ph35, b0_ph18 = [], []

    for sp in specs:
        r35, dd35, cal35, sh35, r18, cal18, cal35_3x, bal_legs = [], [], [], [], [], [], [], []
        meta0: dict[str, Any] = {}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_ar48_bal_etf(env, ext_etf, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ev18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r35.append(ev["cum_ret_pct"])
                dd35.append(ev["max_dd_pct"])
                cal35.append(ev["calmar"])
                sh35.append(ev["sharpe"])
                r18.append(ev18["cum_ret_pct"])
                cal18.append(ev18["calmar"])
                bal_legs.append(meta["bal_leg_comp_ret_pct"])
                if ph == 0:
                    meta0 = meta
            nav_lot, meta_lot = simulate_ar48_bal_etf(
                env, ext_etf, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=sp,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                cal35_3x.append(_eval_nav(nav3)["calmar"])

        if sp.family == "baseline":
            b0_ph35, b0_ph18 = list(r35), list(r18)
        w35 = sum(1 for a, b in zip(r35, b0_ph35) if a > b + 1e-6)
        w18 = sum(1 for a, b in zip(r18, b0_ph18) if a > b + 1e-6)
        row = {
            "spec_id": sp.spec_id,
            "family": sp.family,
            "ret35_mean": round(float(np.mean(r35)), 2),
            "dd35_mean": round(float(np.mean(dd35)), 2),
            "cal35_mean": round(float(np.mean(cal35)), 3),
            "cal35_3x_mean": round(float(np.mean(cal35_3x)), 3),
            "sh35_mean": round(float(np.mean(sh35)), 3),
            "win_ph_35y": w35,
            "ret18_mean": round(float(np.mean(r18)), 2),
            "cal18_mean": round(float(np.mean(cal18)), 3),
            "win_ph_18m": w18,
            "lot18_ret": ev_lot["cum_ret_pct"],
            "lot18_cal": ev_lot["calmar"],
            "bal_leg_ret_mean": round(float(np.mean(bal_legs)), 2),
            "etf_orders_35y": meta0.get("etf_order_count", 0),
            "bal_broad_days": meta0.get("bal_broad_days", 0),
            "bal_sec_days": meta0.get("bal_sec_days", 0),
            "bal_159980_days": meta0.get("bal_159980_days", 0),
        }
        l1_rows.append(row)
        print(
            f"  {sp.spec_id:27s} | 3.5Y:{row['ret35_mean']:+6.2f}% DD:{row['dd35_mean']:5.2f}% Cal:{row['cal35_mean']:.3f} "
            f"3xCal:{row['cal35_3x_mean']:.3f} ({w35}/5) | 18m:{row['ret18_mean']:+6.2f}% ({w18}/5) | "
            f"BAL:{row['bal_leg_ret_mean']:+6.2f}% ord={row['etf_orders_35y']:3d} d(B{row['bal_broad_days']}/S{row['bal_sec_days']}/C{row['bal_159980_days']})",
            flush=True,
        )
    _write_csv(l1_rows, REPORT_DIR / "ar48_bal_etf_opt_l1_5phase.csv")

    # Step 1.2: Rolling 2Y -> Next 6M 滚动训练定型
    print("\n[Step 1.2] Rolling 2Y -> Next 6M 滚动训练定型（5相位均值 1x+3x 联合门禁）...", flush=True)
    fold_picks: dict[str, dict[str, Any]] = {}
    fold_rows_all: list[dict[str, Any]] = []
    for fcfg in ROLLING_WF_STEPS + [FINAL_FREEZE_FOLD]:
        step, tr_s, tr_e = fcfg["step"], fcfg["train_start"], fcfg["train_end"]
        dates_f = [d for d in dates if tr_s <= d <= tr_e]
        with etf3.scale_costs(1.0, "full"):
            sl_f1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)
        with etf3.scale_costs(3.0, "full"):
            sl_f3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)
        f_rows = []
        for sp in specs:
            c1s, r1s, d1s, sh1s, c3s = [], [], [], [], []
            with etf3.scale_costs(1.0, "full"):
                for ph in range(5):
                    nav, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=tr_s, end_date=tr_e, sl_wb=sl_f1, spec=sp, anchor_phase=ph)
                    ev = _eval_nav(nav)
                    c1s.append(ev["calmar"])
                    r1s.append(ev["cum_ret_pct"])
                    d1s.append(ev["max_dd_pct"])
                    sh1s.append(ev["sharpe"])
            with etf3.scale_costs(3.0, "full"):
                for ph in range(5):
                    nav3, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=tr_s, end_date=tr_e, sl_wb=sl_f3, spec=sp, anchor_phase=ph)
                    c3s.append(_eval_nav(nav3)["calmar"])
            f_rows.append({
                "fold": step, "spec_id": sp.spec_id, "family": sp.family,
                "ret_1x": round(float(np.mean(r1s)), 2), "dd_1x": round(float(np.mean(d1s)), 2),
                "cal_1x": round(float(np.mean(c1s)), 4), "cal_3x": round(float(np.mean(c3s)), 4),
                "sh_1x": round(float(np.mean(sh1s)), 4),
            })
        fdf = pd.DataFrame(f_rows)
        b0_r = fdf[fdf["spec_id"] == "B0_baseline"].iloc[0]
        fdf["d_cal1"] = fdf["cal_1x"] - float(b0_r["cal_1x"])
        fdf["d_cal3"] = fdf["cal_3x"] - float(b0_r["cal_3x"])
        fdf["d_dd"] = fdf["dd_1x"] - float(b0_r["dd_1x"])
        fdf["score_J"] = 0.5 * fdf["d_cal1"] + 0.5 * fdf["d_cal3"] + 0.1 * (fdf["sh_1x"] - float(b0_r["sh_1x"]))
        active = fdf[fdf["family"] != "baseline"].sort_values(["score_J", "d_cal3"], ascending=False)
        top = active.iloc[0]
        passed = bool((float(top["d_cal1"]) > 0.0) and (float(top["d_cal3"]) > 0.0) and (float(top["d_dd"]) <= 1.0))
        fold_picks[step] = {
            "top_spec_id": str(top["spec_id"]),
            "passed_gate": passed,
            "effective_spec_id": str(top["spec_id"]) if passed else "B0_baseline",
            "d_cal1": round(float(top["d_cal1"]), 4),
            "d_cal3": round(float(top["d_cal3"]), 4),
            "d_dd": round(float(top["d_dd"]), 2),
            "b0_ret": float(b0_r["ret_1x"]),
            "top_ret": float(top["ret_1x"]),
        }
        fold_rows_all.extend(fdf.to_dict("records"))
        print(
            f"  [{step:14s}] B0={b0_r['ret_1x']:+6.2f}%/Cal {b0_r['cal_1x']:.3f} | "
            f"Top1={top['spec_id']:26s} {top['ret_1x']:+6.2f}%/Cal {top['cal_1x']:.3f} "
            f"(dCal1={top['d_cal1']:+.3f}, dCal3={top['d_cal3']:+.3f}, dDD={top['d_dd']:+.2f}pp) -> {'PASS' if passed else 'FALLBACK_B0'}",
            flush=True,
        )
    _write_csv(fold_rows_all, REPORT_DIR / "ar48_bal_etf_opt_wf_folds.csv")

    # Step 1.3: 18m 滚动 OOS
    def _make_wf_sched(gated: bool) -> Callable[[str], BalEtfSpec]:
        def _fn(dt: str) -> BalEtfSpec:
            if dt < WF_OOS_START:
                return b0_spec
            for fc in ROLLING_WF_STEPS:
                if fc["oos_start"] <= dt <= fc["oos_end"]:
                    pk = fold_picks[fc["step"]]
                    return spec_by_id[pk["effective_spec_id"] if gated else pk["top_spec_id"]]
            return b0_spec
        return _fn

    print("\n[Step 1.3] 现代样本外 18m Rolling OOS 验证 (2024H1 -> 2024H2 -> 2025H1, 5相位均值)...", flush=True)
    wf_oos_rows: list[dict[str, Any]] = []
    for label, sched in [("B0_baseline", None), ("WF_Gated", _make_wf_sched(True)), ("WF_Forced", _make_wf_sched(False))]:
        r18, dd18, c18_1, c18_3 = [], [], [], []
        h_rets = {"2024H1": [], "2024H2": [], "2025H1": []}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                m18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r18.append(m18["cum_ret_pct"])
                dd18.append(m18["max_dd_pct"])
                c18_1.append(m18["calmar"])
                for fc in ROLLING_WF_STEPS:
                    h_rets[fc["step"]].append(etf3.slice_metrics(nav, dates, fc["oos_start"], fc["oos_end"])["cum_ret_pct"])
            nav_lot, _ = simulate_ar48_bal_etf(
                env, ext_etf, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=b0_spec,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0, spec_schedule_fn=sched,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                c18_3.append(etf3.slice_metrics(nav3, dates, WF_OOS_START, PRE_VAULT_END)["calmar"])
        row = {
            "challenger": label,
            "oos18_ret_mean": round(float(np.mean(r18)), 2),
            "oos18_dd_mean": round(float(np.mean(dd18)), 2),
            "oos18_cal_1x": round(float(np.mean(c18_1)), 3),
            "oos18_cal_3x": round(float(np.mean(c18_3)), 3),
            "h24_1": round(float(np.mean(h_rets["2024H1"])), 2),
            "h24_2": round(float(np.mean(h_rets["2024H2"])), 2),
            "h25_1": round(float(np.mean(h_rets["2025H1"])), 2),
            "lot18_ret": ev_lot["cum_ret_pct"],
            "lot18_cal": ev_lot["calmar"],
        }
        wf_oos_rows.append(row)
        print(
            f"  {label:12s} | 18m:{row['oos18_ret_mean']:+6.2f}% DD:{row['oos18_dd_mean']:5.2f}% "
            f"Cal1x:{row['oos18_cal_1x']:.3f} Cal3x:{row['oos18_cal_3x']:.3f} | "
            f"24H1:{row['h24_1']:+5.2f}% 24H2:{row['h24_2']:+5.2f}% 25H1:{row['h25_1']:+5.2f}% | Lot10w:{row['lot18_ret']:+6.2f}%",
            flush=True,
        )
    _write_csv(wf_oos_rows, REPORT_DIR / "ar48_bal_etf_opt_wf_oos.csv")

    vf = fold_picks["VaultFreeze_2Y"]
    frozen_spec = spec_by_id[vf["top_spec_id"]]
    # 记录四大方向各自 L1 最佳（仅作开箱诊断对照，冻结裁决严格只看唯一 frozen_spec）
    df_l1 = pd.DataFrame(l1_rows)
    fam_bests: dict[str, dict[str, Any]] = {}
    for fam in ("e1_broad", "e2_sector", "e3_alloc", "e4_comm"):
        sub = df_l1[df_l1["family"] == fam].sort_values(["cal35_3x_mean", "cal35_mean"], ascending=False)
        if not sub.empty:
            fam_bests[fam] = asdict(spec_by_id[str(sub.iloc[0]["spec_id"])])

    b0_oos = next(x for x in wf_oos_rows if x["challenger"] == "B0_baseline")
    wf_g = next(x for x in wf_oos_rows if x["challenger"] == "WF_Gated")
    wf_f = next(x for x in wf_oos_rows if x["challenger"] == "WF_Forced")
    # 以 WF_Gated 或 WF_Forced 判定第一层门禁
    eval_wf = wf_g if any(fold_picks[fc["step"]]["passed_gate"] for fc in ROLLING_WF_STEPS) else wf_f
    l1_checks = {
        "wf_oos_cal1x_beat_b0": bool(eval_wf["oos18_cal_1x"] > b0_oos["oos18_cal_1x"]),
        "wf_oos_cal3x_beat_b0": bool(eval_wf["oos18_cal_3x"] > b0_oos["oos18_cal_3x"]),
        "wf_oos_lot10w_beat_b0": bool(eval_wf["lot18_cal"] >= b0_oos["lot18_cal"]),
        "wf_half_year_win_ge2": bool(sum(1 for k in ("h24_1", "h24_2", "h25_1") if eval_wf[k] > b0_oos[k]) >= 2),
        "vault_freeze_fold_pass": bool(vf["passed_gate"]),
    }
    gate1_pass = all(l1_checks.values())

    lock_payload = {
        "schema": "ar48_bal_etf_opt_frozen_lock/1",
        "created_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "gate1_pass": gate1_pass,
        "gate1_checks": l1_checks,
        "fold_picks": fold_picks,
        "frozen_challenger": asdict(frozen_spec),
        "family_bests_l1": fam_bests,
    }
    raw_sig = json.dumps(lock_payload["frozen_challenger"], sort_keys=True, ensure_ascii=False).encode("utf-8")
    lock_payload["frozen_sha256"] = hashlib.sha256(raw_sig).hexdigest()
    LOCK_PATH.write_text(json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"\n[Layer 1 DONE in {time.time() - t0:.1f}s] Gate1={'PASS' if gate1_pass else 'FAIL'} {l1_checks}\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock_payload['frozen_sha256'][:12]}...)\n"
        f"  Family Bests: { {k: v['spec_id'] for k, v in fam_bests.items()} }",
        flush=True,
    )


def run_phase_layer2_vault(allow_if_gate1_fail: bool = False) -> None:
    t0 = time.time()
    assert LOCK_PATH.is_file(), f"Missing frozen lock: {LOCK_PATH}"
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if (not lock.get("gate1_pass")) and (not allow_if_gate1_fail):
        print("[Layer 2 BLOCKED] Gate 1 FAIL. Pass --allow-if-gate1-fail for diagnostic unboxing.", flush=True)
        return

    frozen_spec = BalEtfSpec(**lock["frozen_challenger"])
    b0_spec = BalEtfSpec("B0_baseline", "baseline")
    test_specs = [b0_spec, frozen_spec]
    seen_ids = {b0_spec.spec_id, frozen_spec.spec_id}
    for fam, d in (lock.get("family_bests_l1") or {}).items():
        if d["spec_id"] not in seen_ids:
            test_specs.append(BalEtfSpec(**d))
            seen_ids.add(d["spec_id"])

    print(
        f"=== [Layer 2: 平衡期 ETF 优化黑箱金库一次性开箱 + 参数高原 + 2020~2022 远古盲测] {VAULT_START} ~ {VAULT_END} ===\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock['frozen_sha256'][:12]}...)",
        flush=True,
    )

    env = etf3.load_isolated_modern_env(MODERN_START, "2026-11-26", include_commodity=True, use_layer1_cache=False)
    env = etf3.extend_vault_env_to_target(env, target_end=VAULT_END, include_commodity=True)
    dates = env["dates"]
    vault_end_actual = dates[-1]
    ext_etf = load_extended_etf_panels(max_date=vault_end_actual, warm_start="2021-06-01")
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    vault_rows: list[dict[str, Any]] = []
    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with etf3.scale_costs(mult, cost_mode):
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], sel_pan)
            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], sel_pan)
            for sp in test_specs:
                r17, dd17, cal17, r26, dd26, cal26, bal17 = [], [], [], [], [], [], []
                for ph in range(5):
                    nav17, meta17 = simulate_ar48_bal_etf(env, ext_etf, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=sp, anchor_phase=ph)
                    ev17 = _eval_nav(nav17)
                    r17.append(ev17["cum_ret_pct"])
                    dd17.append(ev17["max_dd_pct"])
                    cal17.append(ev17["calmar"])
                    bal17.append(meta17["bal_leg_comp_ret_pct"])

                    nav26, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=SUB_2026_START, end_date=vault_end_actual, sl_wb=sl_v26, spec=sp, anchor_phase=ph)
                    ev26 = _eval_nav(nav26)
                    r26.append(ev26["cum_ret_pct"])
                    dd26.append(ev26["max_dd_pct"])
                    cal26.append(ev26["calmar"])

                nav_lot, _ = simulate_ar48_bal_etf(
                    env, ext_etf, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=sp,
                    anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                ev_lot = _eval_nav(nav_lot)
                row = {
                    "cost_tier": cost_lbl,
                    "spec_id": sp.spec_id,
                    "v17_ret_mean": round(float(np.mean(r17)), 2),
                    "v17_dd_mean": round(float(np.mean(dd17)), 2),
                    "v17_cal_mean": round(float(np.mean(cal17)), 3),
                    "v26_ret_mean": round(float(np.mean(r26)), 2),
                    "v26_dd_mean": round(float(np.mean(dd26)), 2),
                    "v26_cal_mean": round(float(np.mean(cal26)), 3),
                    "lot17_ret": ev_lot["cum_ret_pct"],
                    "lot17_cal": ev_lot["calmar"],
                    "bal_leg_ret_mean": round(float(np.mean(bal17)), 2),
                }
                vault_rows.append(row)
                print(
                    f"  {sp.spec_id:27s} | V17:{row['v17_ret_mean']:+6.2f}% DD:{row['v17_dd_mean']:5.2f}% Cal:{row['v17_cal_mean']:.3f} | "
                    f"2026:{row['v26_ret_mean']:+6.2f}% Cal:{row['v26_cal_mean']:.3f} | Lot10w:{row['lot17_ret']:+6.2f}%/Cal:{row['lot17_cal']:.3f} | BAL:{row['bal_leg_ret_mean']:+6.2f}%",
                    flush=True,
                )

    # 参数高原测试：rebal = 3 / 5 / 7 / 10d（在 2022~2026 全现代段 + 2025-07~2026-12 金库段）
    print("\n--- [Rebal Plateau Check: rebal = 3 / 5 / 7 / 10d (1x, V17)] ---", flush=True)
    plateau_rows: list[dict[str, Any]] = []
    with etf3.scale_costs(1.0, "full"):
        sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], sel_pan)
        for sp in test_specs:
            p_res = {"spec_id": sp.spec_id}
            for rb in (3, 5, 7, 10):
                nav_rb, _ = simulate_ar48_bal_etf(env, ext_etf, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=sp, rebal_every=rb, anchor_phase=0)
                ev_rb = _eval_nav(nav_rb)
                p_res[f"r{rb}_ret"] = ev_rb["cum_ret_pct"]
                p_res[f"r{rb}_cal"] = ev_rb["calmar"]
            plateau_rows.append(p_res)
            print(
                f"  {sp.spec_id:27s} | r3:{p_res['r3_ret']:+6.2f}%({p_res['r3_cal']:.2f}) | r5:{p_res['r5_ret']:+6.2f}%({p_res['r5_cal']:.2f}) | "
                f"r7:{p_res['r7_ret']:+6.2f}%({p_res['r7_cal']:.2f}) | r10:{p_res['r10_ret']:+6.2f}%({p_res['r10_cal']:.2f})",
                flush=True,
            )

    # 远古反周期盲测：2020-01-02 ~ 2022-12-30（含 2020~2022 疫情/通胀/股债双杀，5 层门禁必考！）
    print(f"\n--- [Ancient Counter-Cycle Blind Test: {ANCIENT_START} ~ {ANCIENT_END} (5相位均值)] ---", flush=True)
    env_anc = etf3.load_isolated_modern_env(ANCIENT_START, ANCIENT_END, include_commodity=True, use_layer1_cache=False)
    ext_anc = load_extended_etf_panels(max_date=ANCIENT_END, warm_start="2019-06-01")
    sel_pan_anc = etf3.build_panic_whitebox_selector(env_anc["pv_corr_lookup"])
    sl_anc = bb_mod._build_ar46_panic_30m_sleeve_map(env_anc["dates"], env_anc["breadth_map"], env_anc["by_date_pit"], sel_pan_anc)
    ancient_rows: list[dict[str, Any]] = []
    with etf3.scale_costs(1.0, "full"):
        for sp in test_specs:
            rs, dds, cals, bal_rs = [], [], [], []
            for ph in range(5):
                nav_a, meta_a = simulate_ar48_bal_etf(env_anc, ext_anc, start_date=ANCIENT_START, end_date=ANCIENT_END, sl_wb=sl_anc, spec=sp, anchor_phase=ph)
                ev_a = _eval_nav(nav_a)
                rs.append(ev_a["cum_ret_pct"])
                dds.append(ev_a["max_dd_pct"])
                cals.append(ev_a["calmar"])
                bal_rs.append(meta_a["bal_leg_comp_ret_pct"])
            arow = {
                "spec_id": sp.spec_id,
                "anc3y_ret_mean": round(float(np.mean(rs)), 2),
                "anc3y_dd_mean": round(float(np.mean(dds)), 2),
                "anc3y_cal_mean": round(float(np.mean(cals)), 3),
                "anc_bal_leg_mean": round(float(np.mean(bal_rs)), 2),
            }
            ancient_rows.append(arow)
            print(
                f"  {sp.spec_id:27s} | 2020~2022:{arow['anc3y_ret_mean']:+6.2f}% DD:{arow['anc3y_dd_mean']:5.2f}% Cal:{arow['anc3y_cal_mean']:.3f} | BAL:{arow['anc_bal_leg_mean']:+6.2f}%",
                flush=True,
            )

    _write_csv(vault_rows, REPORT_DIR / "ar48_bal_etf_opt_vault_results.csv")
    _write_csv(plateau_rows, REPORT_DIR / "ar48_bal_etf_opt_plateau.csv")
    _write_csv(ancient_rows, REPORT_DIR / "ar48_bal_etf_opt_ancient.csv")

    def _pick(tier: str, sid: str) -> dict[str, Any]:
        return next(x for x in vault_rows if x["cost_tier"] == tier and x["spec_id"] == sid)

    v1_b0, v1_ch = _pick("1x", "B0_baseline"), _pick("1x", frozen_spec.spec_id)
    v3f_b0, v3f_ch = _pick("3x_full", "B0_baseline"), _pick("3x_full", frozen_spec.spec_id)
    v3s_b0, v3s_ch = _pick("3x_slip", "B0_baseline"), _pick("3x_slip", frozen_spec.spec_id)
    anc_b0 = next(x for x in ancient_rows if x["spec_id"] == "B0_baseline")
    anc_ch = next(x for x in ancient_rows if x["spec_id"] == frozen_spec.spec_id)

    vault_checks = {
        "v17_1x_calmar_beat": bool(v1_ch["v17_cal_mean"] > v1_b0["v17_cal_mean"]),
        "v17_3x_full_calmar_beat": bool(v3f_ch["v17_cal_mean"] > v3f_b0["v17_cal_mean"]),
        "v17_3x_slip_calmar_beat": bool(v3s_ch["v17_cal_mean"] > v3s_b0["v17_cal_mean"]),
        "v26_1x_calmar_beat": bool(v1_ch["v26_cal_mean"] >= v1_b0["v26_cal_mean"]),
        "lot10w_1x_calmar_beat": bool(v1_ch["lot17_cal"] > v1_b0["lot17_cal"]),
        "ancient_20_22_no_drag": bool(anc_ch["anc3y_cal_mean"] >= anc_b0["anc3y_cal_mean"] - 0.02),
    }
    vault_pass = all(vault_checks.values())
    final_verdict = "GO_TO_LIVE_SHADOW" if (bool(lock.get("gate1_pass")) and vault_pass) else "NO_GO"

    receipt = {
        "schema": "ar48_bal_etf_opt_vault_receipt/1",
        "unboxed_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "frozen_spec_id": frozen_spec.spec_id,
        "frozen_sha256": lock["frozen_sha256"],
        "gate1_pass": bool(lock.get("gate1_pass")),
        "vault_pass": vault_pass,
        "vault_checks": vault_checks,
        "final_verdict": final_verdict,
        "vault_results": vault_rows,
        "plateau_results": plateau_rows,
        "ancient_2020_2022": ancient_rows,
    }
    RECEIPT_PATH.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Layer 2 DONE in {time.time() - t0:.1f}s] Vault={'PASS' if vault_pass else 'FAIL'} {vault_checks} => FINAL VERDICT: {final_verdict}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["layer1_wf_freeze", "layer2_vault_unlock"], required=True)
    ap.add_argument("--allow-if-gate1-fail", action="store_true")
    args = ap.parse_args()
    if args.phase == "layer1_wf_freeze":
        run_phase_layer1()
    else:
        run_phase_layer2_vault(allow_if_gate1_fail=bool(args.allow_if_gate1_fail))


if __name__ == "__main__":
    main()
