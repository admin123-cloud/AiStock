# -*- coding: utf-8 -*-
"""AR3 v3.0 终极双核实盘雷达引擎（50% AB 混合 F3A+F2A 基本面个股 + #01 跨资产 ETF 轮动）。

核心职责：
1. 持久化 AR3 双核主引擎模式配置（ab_blend / f2a_trend / f3a_pullback + #01/#02 ETF 引擎 + 个股仓位上限），
   支持随市场赚钱效应一键热切换；
2. 实时计算 #01 AR3_9_RegimeFocus_Top1+Panic（及可选 #02 AR3_6_RiskAdjMom_Top2+Panic）
   14 只跨资产 ETF 动量排行与今日精确目标持仓指令（支持冰点企稳反抽接管）；
3. 实时扫描 F2A（CANSLIM 业绩趋势主升）与 F3A（绩优高增回踩低吸）双选股雷达，严格按真实公告披露日
   notice_date <= latest_trade_date 对齐（零未来函数）并叠加近 75 天业绩预亏/预减排雷盾；
4. 滚动回算近 20 个交易日 F2A vs F3A 的真实 5 日（T+1开盘 -> T+6收盘）赚钱效应（胜率与均收益），
   为动态切换主引擎提供客观量化依据。
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from services.mining.panic_rebound_monitor import PANIC_MAX_LOT_YUAN
from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))

SAFE_BOND_CODE = "511260.SH"
BOND_ETF_CODES = frozenset({SAFE_BOND_CODE, "511090.SH"})
DEFAULT_ETF_VOL_TARGET_PCT = 18.0
HK_TECH_ETF_CODES = frozenset({"513180.SH", "513050.SH"})
CORE_CROSS_ASSET_CLASSES = ("cn_broad", "cn_dividend", "gold", "commodity", "overseas", "bond")
VALID_STOCK_MODES = ("ab_blend", "auto_lag_me20", "f2a_trend", "f3a_pullback")
VALID_ETF_MODES = ("regime_focus", "risk_adj_mom")
F3A_MAX_DD_FROM_HIGH20_PCT = -20.0  # F3A 极端 A 字杀尾部风控护栏（2023~2026 物理单账户消融实证：仅限 F3A、严禁严于 -20%）

STOCK_MODE_META: dict[str, dict[str, Any]] = {
    "ab_blend": {
        "label": "AB 混合（AR4.8 CleanDual 主力）",
        "short_label": "AB 混合（AR4.8 CleanDual）",
        "desc": "AR4.8 现役主力：进攻期叠加 Purged 正交双引擎 CleanDual(base60_mse+v2_ranker, a=0.60) 重排 F3A+F2A 真龙；冰点<=18%经30m确认采用透明双因子白盒(PIT_ROE+负5日量价相关)半仓切入10万可执行Top4；非进攻防守腿升级 AllVol_18% 全池无差别波动率控仓，7年收益 +535.7%、最大回撤压至 20.2%（Calmar 1.52）",
    },
    "auto_lag_me20": {
        "label": "AR4.8-L4 赚钱效应自动热切（低回撤版）",
        "short_label": "L4 赚钱效应自动切（低回撤）",
        "desc": "严格按近20日已闭合5日实现赚钱效应差（±1.5%）自动切换 F2A/F3A/AB，配合 AllVol_18% 大幅压低回撤并拉升卡玛比率",
    },
    "f2a_trend": {
        "label": "F2A 业绩趋势主升优先",
        "short_label": "F2A 业绩趋势主升",
        "desc": "主升行情/高风险偏好赚钱效应强时主攻：高增财报池 + 均线多头排列 + 强势相对强度",
    },
    "f3a_pullback": {
        "label": "F3A 绩优高增回踩低吸优先",
        "short_label": "F3A 绩优回踩低吸",
        "desc": "结构震荡/追高易亏时主攻：高景气高ROE池 + 中期多头缩量回踩MA10企稳低吸",
    },
}

ETF_MODE_META: dict[str, dict[str, Any]] = {
    "regime_focus": {
        "label": "AR4.8 AllVol_18% 全池波动率控仓 + 南向港科滤网 + 冰点50%避险",
        "short_label": "AR4.8 AllVol_18% 逆波控仓",
        "desc": "进攻期配 A 股强势宽基 Top2（不缩放）；非进攻常规期 100% 配非 A 股风险调整 Top2 逆波 ETF，并全池无差别执行 AllVol_18% 波动率目标控仓（vol20>18% 自动缩仓泊入十年国债/F3现金）；极端冰点 30m 确认时配 50% 避险 ETF 护航 50% 透明白盒 AB 真龙",
    },
    "risk_adj_mom": {
        "label": "#02 全市场5大类跨资产分散 Top2",
        "short_label": "#02 全天候跨类分散 Top2",
        "desc": "全市场 5 大类资产风险调整动量 Top2（每类限 1 只，强制跨资产分散防单品黑天鹅）+ 极端冰点企稳反抽",
    },
}

ASSET_CLASS_LABELS: dict[str, str] = {
    "cn_broad": "A股宽基",
    "cn_dividend": "A股红利",
    "gold": "黄金避险",
    "commodity": "商品期货",
    "overseas": "跨境QDII",
    "bond": "利率债",
}

_RADAR_CACHE: dict[str, Any] = {
    "key": "",
    "date": "",
    "expires_at": 0.0,
    "swr_until": 0.0,
    "payload": None,
    "refreshing": False,
    "epoch": 0,
}
_RADAR_LOCK = threading.Lock()
_SCAN_BASE_CACHE: dict[str, Any] = {
    "date": "",
    "expires_at": 0.0,
    "swr_until": 0.0,
    "data": None,
    "refreshing": False,
    "epoch": 0,
}
_SCAN_BASE_LOCK = threading.Lock()

RADAR_FRESH_TTL_SEC = 300.0
RADAR_SWR_GRACE_SEC = 3600.0
SCAN_BASE_FRESH_TTL_SEC = 600.0
SCAN_BASE_SWR_GRACE_SEC = 3600.0


def _config_path() -> Path:
    d = runtime_path("mining_contracts")
    d.mkdir(parents=True, exist_ok=True)
    return d / "ar3_dual_core_config.json"


def load_ar3_config() -> dict[str, Any]:
    """读取持久化的 AR4.8 双核主引擎配置（CleanDual 进攻 + 冰点白盒 + AllVol_18% 波动控仓，支持 1 秒热回滚至 AR4.7/AR4.6）。"""
    default_cfg: dict[str, Any] = {
        "active_stock_mode": "ab_blend",
        "etf_core_mode": "regime_focus",
        "stock_budget_cap_pct": 50,
        "enable_macro_dynamic_cap": True,
        "max_slots": 4,
        "enable_cleandual_offensive": True,
        "cleandual_alpha": 0.60,
        "enable_panic_whitebox": True,
        "etf_vol_target_pct": DEFAULT_ETF_VOL_TARGET_PCT,
        "updated_at": None,
        "note": "AR4.8 现役定型：AllVol_18% 防守波动率控仓 + CleanDual 进攻双引擎(a=0.60) + 冰点30m透明白盒 + 核心跨资产ETF",
    }
    p = _config_path()
    if not p.exists():
        return default_cfg
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_cfg
        sm = str(raw.get("active_stock_mode") or "ab_blend")
        em = str(raw.get("etf_core_mode") or "regime_focus")
        cap = int(raw.get("stock_budget_cap_pct") or 50)
        dyn = bool(raw.get("enable_macro_dynamic_cap", True))
        slots = int(raw.get("max_slots") or 4)
        cd_on = bool(raw.get("enable_cleandual_offensive", True))
        cd_alpha = float(raw.get("cleandual_alpha", 0.60))
        pwb_on = bool(raw.get("enable_panic_whitebox", True))
        raw_vt = raw.get("etf_vol_target_pct")
        vt_pct = float(DEFAULT_ETF_VOL_TARGET_PCT if raw_vt is None else raw_vt)
        vt_pct = max(0.0, min(50.0, round(vt_pct, 1)))
        return {
            "active_stock_mode": sm if sm in VALID_STOCK_MODES else "ab_blend",
            "etf_core_mode": em if em in VALID_ETF_MODES else "regime_focus",
            "stock_budget_cap_pct": max(20, min(65, cap)),
            "enable_macro_dynamic_cap": dyn,
            "max_slots": max(2, min(6, slots)),
            "enable_cleandual_offensive": cd_on,
            "cleandual_alpha": max(0.0, min(1.5, round(cd_alpha, 2))),
            "enable_panic_whitebox": pwb_on,
            "etf_vol_target_pct": vt_pct,
            "updated_at": raw.get("updated_at"),
            "note": str(raw.get("note") or default_cfg["note"]),
        }
    except Exception:
        return default_cfg


def save_ar3_config(
    *,
    active_stock_mode: Optional[str] = None,
    etf_core_mode: Optional[str] = None,
    stock_budget_cap_pct: Optional[int] = None,
    enable_macro_dynamic_cap: Optional[bool] = None,
    max_slots: Optional[int] = None,
    enable_cleandual_offensive: Optional[bool] = None,
    cleandual_alpha: Optional[float] = None,
    enable_panic_whitebox: Optional[bool] = None,
    etf_vol_target_pct: Optional[float] = None,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """热更新 AR4.8 主引擎配置（含 AllVol_18% / CleanDual / 冰点白盒 1 秒热回滚开关）并失效内存缓存。"""
    cur = load_ar3_config()
    if active_stock_mode is not None:
        if active_stock_mode not in VALID_STOCK_MODES:
            raise ValueError(f"不支持的个股引擎模式: {active_stock_mode}")
        cur["active_stock_mode"] = active_stock_mode
    if etf_core_mode is not None:
        if etf_core_mode not in VALID_ETF_MODES:
            raise ValueError(f"不支持的 ETF 核心模式: {etf_core_mode}")
        cur["etf_core_mode"] = etf_core_mode
    if stock_budget_cap_pct is not None:
        cur["stock_budget_cap_pct"] = max(20, min(65, int(stock_budget_cap_pct)))
    if enable_macro_dynamic_cap is not None:
        cur["enable_macro_dynamic_cap"] = bool(enable_macro_dynamic_cap)
    if max_slots is not None:
        cur["max_slots"] = max(2, min(6, int(max_slots)))
    if enable_cleandual_offensive is not None:
        cur["enable_cleandual_offensive"] = bool(enable_cleandual_offensive)
    if cleandual_alpha is not None:
        cur["cleandual_alpha"] = max(0.0, min(1.5, round(float(cleandual_alpha), 2)))
    if enable_panic_whitebox is not None:
        cur["enable_panic_whitebox"] = bool(enable_panic_whitebox)
    if etf_vol_target_pct is not None:
        cur["etf_vol_target_pct"] = max(0.0, min(50.0, round(float(etf_vol_target_pct), 1)))
    if note is not None:
        cur["note"] = str(note).strip()
    cur["updated_at"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _config_path().write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    invalidate_ar3_radar_cache(clear_base=False)
    return cur


def invalidate_ar3_radar_cache(*, clear_base: bool = True) -> None:
    with _RADAR_LOCK:
        _RADAR_CACHE["key"] = ""
        _RADAR_CACHE["date"] = ""
        _RADAR_CACHE["expires_at"] = 0.0
        _RADAR_CACHE["swr_until"] = 0.0
        _RADAR_CACHE["payload"] = None
        _RADAR_CACHE["refreshing"] = False
        _RADAR_CACHE["epoch"] = int(_RADAR_CACHE.get("epoch", 0)) + 1
    if clear_base:
        with _SCAN_BASE_LOCK:
            _SCAN_BASE_CACHE["date"] = ""
            _SCAN_BASE_CACHE["expires_at"] = 0.0
            _SCAN_BASE_CACHE["swr_until"] = 0.0
            _SCAN_BASE_CACHE["data"] = None
            _SCAN_BASE_CACHE["refreshing"] = False
            _SCAN_BASE_CACHE["epoch"] = int(_SCAN_BASE_CACHE.get("epoch", 0)) + 1


def _ch_query_df(sql: str, timeout: int = 30) -> pd.DataFrame:
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    req = urllib.request.Request(
        f"http://{host}:{port}/",
        data=(sql.strip() + "\nFORMAT Parquet").encode("utf-8"),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return pq.read_table(io.BytesIO(r.read())).to_pandas()


def _build_etf_radar(
    *,
    regime: str,
    etf_core_mode: str,
    stock_budget_cap_pct: int,
    panic_signal: Optional[Mapping[str, Any]] = None,
    sb_net_20d_yi: float = 0.0,
    etf_vol_target_pct: float = DEFAULT_ETF_VOL_TARGET_PCT,
    breadth_pct: Optional[float] = None,
) -> dict[str, Any]:
    """从 stock.etf_kline_daily 计算 15 只跨资产 ETF 最新动量与 AR4.8（AllVol_18%）今日目标配置。"""
    since_90 = (datetime.now(BJ_TZ) - timedelta(days=100)).strftime("%Y-%m-%d")
    try:
        cls_sql = ",".join(f"'{c}'" for c in CORE_CROSS_ASSET_CLASSES)
        raw = _ch_query_df(
            f"""
            SELECT code, name, asset_class, toString(trade_date) AS trade_date, open, close
            FROM stock.etf_kline_daily FINAL
            WHERE trade_date >= '{since_90}'
              AND asset_class IN ({cls_sql})
            ORDER BY code, trade_date
            """,
            timeout=15,
        )
    except Exception as exc:
        return {
            "available": False,
            "error": f"读取 stock.etf_kline_daily 失败: {exc}",
            "latest_date": None,
            "targets": [],
            "universe": [],
        }

    if raw.empty:
        return {
            "available": False,
            "error": "stock.etf_kline_daily 暂无数据，请先执行跨资产 ETF 同步。",
            "latest_date": None,
            "targets": [],
            "universe": [],
        }

    latest_date = str(raw["trade_date"].max())
    meta_df = raw.drop_duplicates("code")[["code", "name", "asset_class"]]
    name_map = dict(zip(meta_df["code"], meta_df["name"]))
    cls_map = dict(zip(meta_df["code"], meta_df["asset_class"]))

    piv_c = raw.pivot(index="trade_date", columns="code", values="close").sort_index()
    ret1 = piv_c.pct_change(1, fill_method=None) * 100.0
    ret10 = piv_c.pct_change(10, fill_method=None) * 100.0
    ret20 = piv_c.pct_change(20, fill_method=None) * 100.0
    ma20 = piv_c.rolling(20).mean()
    vol20 = piv_c.pct_change(fill_method=None).rolling(20).std() * np.sqrt(242.0)

    universe: list[dict[str, Any]] = []
    for code in sorted(piv_c.columns):
        s_c = piv_c[code].dropna()
        if len(s_c) < 21:
            continue
        dt_c = str(s_c.index[-1])
        close_px = float(s_c.iloc[-1])
        r1 = float(ret1[code].loc[dt_c]) if pd.notna(ret1[code].loc[dt_c]) else 0.0
        r10 = float(ret10[code].loc[dt_c]) if pd.notna(ret10[code].loc[dt_c]) else 0.0
        r20 = float(ret20[code].loc[dt_c]) if pd.notna(ret20[code].loc[dt_c]) else 0.0
        m20 = float(ma20[code].loc[dt_c]) if pd.notna(ma20[code].loc[dt_c]) else close_px
        v20 = float(vol20[code].loc[dt_c]) if pd.notna(vol20[code].loc[dt_c]) else 0.20
        above = close_px > m20
        ram = (r20 / 100.0) / (v20 + 0.05)
        cls = str(cls_map.get(code, "other"))
        is_hk = str(code) in HK_TECH_ETF_CODES
        sb_filtered = bool(is_hk and sb_net_20d_yi < 0.0)
        sb_boosted = bool(is_hk and sb_net_20d_yi >= 600.0)
        ar45_score = ram * 1.25 if sb_boosted else ram
        universe.append({
            "code": str(code).split(".")[0],
            "ts_code": str(code),
            "name": str(name_map.get(code, code)),
            "asset_class": cls,
            "asset_class_label": ASSET_CLASS_LABELS.get(cls, cls),
            "trade_date": dt_c,
            "close": round(close_px, 4),
            "ret_1d_pct": round(r1, 2),
            "ret_10d_pct": round(r10, 2),
            "ret_20d_pct": round(r20, 2),
            "ma20": round(m20, 4),
            "above_ma20": above,
            "vol_20d_pct": round(v20 * 100.0, 1),
            "risk_adj_mom": round(ram, 3),
            "ar45_score": round(ar45_score, 3),
            "sb_filtered": sb_filtered,
            "sb_boosted": sb_boosted,
            "is_hk_tech": is_hk,
            "is_qdii": cls == "overseas",
            "eligible": bool(above and r20 > 0.0 and not sb_filtered),
        })

    def _pick(pool: list[dict[str, Any]], key: str, k: int, per_class: bool) -> list[dict[str, Any]]:
        cands = [x for x in pool if x["eligible"]]
        cands.sort(key=lambda x: float(x[key]), reverse=True)
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in cands:
            if per_class and item["asset_class"] in seen:
                continue
            out.append(item)
            seen.add(item["asset_class"])
            if len(out) >= k:
                break
        return out

    by_ts = {x["ts_code"]: x for x in universe}
    non_cn = [x for x in universe if x["asset_class"] != "cn_broad"]
    cn_broad = [x for x in universe if x["asset_class"] == "cn_broad"]

    is_offensive = regime in ("offensive", "extreme_offensive")
    panic_triggered = bool((panic_signal or {}).get("triggered"))
    is_panic_ab = bool(panic_triggered and not is_offensive)
    etf_total_budget_pct = (100 - stock_budget_cap_pct) if is_offensive else (50 if is_panic_ab else 100)

    # 计算 ETF 子篮子内部归一化权重（总和 = 100% 或扣减 F3 现金缓冲，再按 etf_total_budget_pct 折算账户绝对权重）
    norm_targets: list[tuple[str, float, str]] = []
    decision_headline = ""
    fallback_mode = "normal"
    cash_defense_pct = 0.0
    vol_parked_pct = 0.0
    vol_parked_mode = "none"

    def _apply_f3_fallback(scene_label: str, bond_reason: str, bond_headline: str) -> None:
        """F3 分层兜底：全池均不达标时，若 511260 20日动量仍 > 0 则用十年国债；否则切纯现金/逆回购/短融避险。"""
        nonlocal decision_headline, fallback_mode, cash_defense_pct
        bond_info = by_ts.get(SAFE_BOND_CODE)
        bond_r20 = float(bond_info.get("ret_20d_pct") or 0.0) if bond_info else -1.0
        if bond_info and bond_r20 > 0.0:
            fallback_mode = "bond_fallback"
            norm_targets.append((SAFE_BOND_CODE, 1.0, f"{bond_reason}（F3确认511260 20d {bond_r20:+.2f}%>0）"))
            decision_headline = bond_headline
        else:
            fallback_mode = "cash_defense"
            cash_defense_pct = float(etf_total_budget_pct)
            decision_headline = (
                f"🛡️ {scene_label}且十年国债(511260) 20日动量亦转负（{bond_r20:+.2f}% ≤ 0），"
                f"触发 F3 分层避险：ETF 预算 {etf_total_budget_pct}% 保持空仓现金 / 国债逆回购 / 短融货基，暂不硬买破位国债。"
            )

    def _inv_vol_weights(items: list[dict[str, Any]]) -> list[float]:
        """按 20 日年化波动率倒数（1/vol20，下限 4%）计算风险平价权重。"""
        if not items:
            return []
        if len(items) == 1:
            return [1.0]
        ivs = [1.0 / max(4.0, float(x.get("vol_20d_pct") or 20.0)) for x in items]
        total_iv = sum(ivs)
        return [iv / total_iv for iv in ivs]

    def _apply_allvol_defense(
        items: list[dict[str, Any]],
        weights: list[float],
        reason_builder: Any,
    ) -> list[tuple[str, float, str]]:
        """AR4.8 AllVol_18% 全防守池无差别波动率目标控仓（仅控非利率债资产；超额波动泊入 511260 或 F3 现金）。"""
        nonlocal vol_parked_pct, vol_parked_mode, cash_defense_pct
        vt = float(etf_vol_target_pct or 0.0)
        if vt <= 0.0:
            return [(it["ts_code"], w, reason_builder(it, w, 1.0)) for it, w in zip(items, weights)]

        merged_w: dict[str, float] = {}
        merged_reasons: dict[str, list[str]] = {}
        order: list[str] = []
        park_w = 0.0

        def _add_entry(ts_code: str, add_w: float, rsn: str) -> None:
            if ts_code not in merged_w:
                merged_w[ts_code] = 0.0
                merged_reasons[ts_code] = []
                order.append(ts_code)
            merged_w[ts_code] += add_w
            if rsn and rsn not in merged_reasons[ts_code]:
                merged_reasons[ts_code].append(rsn)

        for item, w in zip(items, weights):
            ts_c = str(item["ts_code"])
            is_bond = (item.get("asset_class") == "bond") or (ts_c in BOND_ETF_CODES)
            if is_bond:
                _add_entry(ts_c, w, reason_builder(item, w, 1.0))
                continue
            v_pct = max(5.0, float(item.get("vol_20d_pct") or 20.0))
            mult = min(1.0, vt / v_pct)
            scaled_w = w * mult
            _add_entry(ts_c, scaled_w, reason_builder(item, scaled_w, mult))
            park_w += w * (1.0 - mult)

        if park_w > 0.01:
            vol_parked_pct = round(park_w * etf_total_budget_pct, 1)
            bond_info = by_ts.get(SAFE_BOND_CODE)
            bond_r20 = float(bond_info.get("ret_20d_pct") or 0.0) if bond_info else -1.0
            if bond_info and bond_r20 > 0.0:
                vol_parked_mode = "bond_park"
                _add_entry(
                    SAFE_BOND_CODE,
                    park_w,
                    f"AllVol_{vt:g}% 超额波动泊入十年国债（{vol_parked_pct:.1f}%账户仓 · 511260 20d {bond_r20:+.2f}%>0）",
                )
            else:
                vol_parked_mode = "f3_cash_park"
                cash_defense_pct = round(cash_defense_pct + park_w * etf_total_budget_pct, 1)

        return [(c, merged_w[c], "；".join(merged_reasons[c])) for c in order if merged_w[c] > 1e-4]

    if is_panic_ab:
        # AR4.8 冰点期：50% 透明双因子白盒 AB_BLEND 真龙（个股腿）+ 50% AllVol_18% 避险 ETF（本 ETF 腿）
        def_top = _pick(non_cn, "ar45_score", 2, False)
        if def_top:
            ws = _inv_vol_weights(def_top)
            applied = _apply_allvol_defense(
                def_top,
                ws,
                lambda it, _w, mult: (
                    f"AR4.8 冰点期 50% 非A股避险底仓（护航透明白盒真龙"
                    + (f" · AllVol_{etf_vol_target_pct:g}% 缩仓x{mult:.2f}" if mult < 0.999 else "")
                    + "）"
                ),
            )
            norm_targets.extend(applied)
            names_txt = " + ".join(
                f"{(by_ts.get(c) or {}).get('name', c)} {w * etf_total_budget_pct:.0f}%"
                for c, w, _ in applied
            )
            cash_note = f" + 现金/逆回购 {cash_defense_pct:.0f}%" if cash_defense_pct > 0 else ""
            decision_headline = (
                f"⚡ AR4.8 极端冰点 30m 确认触发：半仓 50% 切入透明双因子白盒 Top4 抗跌真龙（逐票-6%止损/+5%后-3.5%追踪/≤5日）"
                f" + 50% AllVol_{etf_vol_target_pct:g}% 避险底仓「{names_txt}{cash_note}」（严禁 T+1 高开≥+2% 追买）。"
            )
        else:
            _apply_f3_fallback(
                "⚡ AR4.8 极端冰点期（半仓个股+半仓避险）全部非A股资产未达标",
                "AR4.8 冰点期 50% 十年国债避险底仓",
                "⚡ AR4.8 极端冰点 30m 确认触发：半仓 50% 切入透明双因子白盒 Top4 抗跌真龙（逐票-6%止损/+5%后-3.5%追踪/≤5日）"
                " + 50% 十年国债ETF 避险底仓（严禁 T+1 高开≥+2% 追买）。",
            )
    elif etf_core_mode == "regime_focus":
        # AR4.8 现役：进攻期配 A股宽基 Top2（不缩放）；非进攻期配非A股风险调整 Top2 + AllVol_18% 控仓 + 南向港科滤网
        if is_offensive:
            cn_top = _pick(cn_broad, "ret_20d_pct", 2, False)
            if cn_top:
                w_each = 1.0 / len(cn_top)
                for item in cn_top:
                    norm_targets.append((item["ts_code"], w_each, "AR4.8 进攻期 · A股宽基20日动量 Top2（不缩放）"))
                decision_headline = (
                    f"当前处于 A 股进攻期：个股预算 {stock_budget_cap_pct}%（CleanDual 进攻选股 + 日收盘-10%宽追踪死拿，未满槽闲置现金归入 ETF），"
                    f"ETF 底仓配置 A 股最强宽基 Top{len(cn_top)}。"
                )
            else:
                def_top = _pick(non_cn, "ar45_score", 2, False)
                if def_top:
                    ws = _inv_vol_weights(def_top)
                    applied = _apply_allvol_defense(
                        def_top,
                        ws,
                        lambda it, _w, mult: (
                            "A股宽基动量未达标，切非A股风险调整 Top2 逆波"
                            + (f"（AllVol_{etf_vol_target_pct:g}% x{mult:.2f}）" if mult < 0.999 else "")
                        ),
                    )
                    norm_targets.extend(applied)
                    names_txt = " + ".join(f"{(by_ts.get(c) or {}).get('name', c)}({w*100:.0f}%)" for c, w, _ in applied)
                    decision_headline = f"A 股宽基未达标，ETF 暂切非 A 股风险调整逆波：{names_txt}。"
                else:
                    _apply_f3_fallback(
                        "A 股宽基与非 A 股资产均未站上 MA20",
                        "全市场趋势偏弱 · 十年国债避险",
                        "A 股宽基与非 A 股资产均未站上 MA20，暂切十年国债避险。",
                    )
        else:
            def_top = _pick(non_cn, "ar45_score", 2, False)
            if def_top:
                ws = _inv_vol_weights(def_top)
                applied = _apply_allvol_defense(
                    def_top,
                    ws,
                    lambda it, _w, mult: (
                        f"AR4.8 非进攻期 · 风险调整逆波(20d波动{it['vol_20d_pct']}%"
                        + (f" · AllVol_{etf_vol_target_pct:g}% 缩仓x{mult:.2f}" if mult < 0.999 else "")
                        + (" · 南向+25%共振" if it.get("sb_boosted") else "")
                        + ")"
                    ),
                )
                norm_targets.extend(applied)
                names_txt = " + ".join(
                    f"{(by_ts.get(c) or {}).get('name', c)} {w * 100:.0f}%"
                    for c, w, _ in applied
                )
                sb_hint = "（南向20日净流出，已自动拦截港科ETF）" if sb_net_20d_yi < 0 else (
                    f"（南向20日净买 +{sb_net_20d_yi:.0f}亿，港科享+25%顺风加权）" if sb_net_20d_yi >= 600 else ""
                )
                park_hint = (
                    f"；触发 AllVol_{etf_vol_target_pct:g}% 超额波动保护，{vol_parked_pct:.1f}% 已自动泊入十年国债"
                    if vol_parked_mode == "bond_park"
                    else (
                        f"；触发 AllVol_{etf_vol_target_pct:g}% 且国债动量转负，{cash_defense_pct:.1f}% 转入 F3 现金/逆回购"
                        if vol_parked_mode == "f3_cash_park"
                        else ""
                    )
                )
                decision_headline = (
                    f"AR4.8 非进攻期（{regime}）：18%~52% 半山腰个股硬锁 0%，"
                    f"100% 切入 AllVol_{etf_vol_target_pct:g}% 逆波组合「{names_txt}」{park_hint}{sb_hint}。"
                )
            else:
                _apply_f3_fallback(
                    "当前非进攻期且全部跨资产均跌破趋势线",
                    "全球权益/商品趋势全灭 · 100% 十年国债避险",
                    "当前非进攻期且全部跨资产均跌破趋势线，100% 转入十年国债 ETF 避险。",
                )
    else:
        # #02 全市场5大类资产风险调整动量 Top2
        top2 = _pick(universe, "ar45_score", 2, True)
        if top2:
            ws = _inv_vol_weights(top2)
            for item, w in zip(top2, ws):
                norm_targets.append((item["ts_code"], w, "全市场5大类资产风险调整动量 Top2 逆波（跨类分散）"))
            names_txt = " + ".join(f"{x['name']} {w*100:.0f}%" for x, w in zip(top2, ws))
            decision_headline = f"#02 全天候跨资产分散模式：ETF 预算 {etf_total_budget_pct}% 逆波配置「{names_txt}」。"
        else:
            _apply_f3_fallback(
                "全市场资产均未满足动量门槛",
                "全市场动量为负 · 100% 十年国债避险",
                "全市场资产均未满足动量门槛，ETF 预算 100% 转入十年国债 ETF。",
            )

    targets: list[dict[str, Any]] = []
    for ts, nw, reason in norm_targets:
        info = by_ts.get(ts)
        if not info:
            continue
        targets.append({
            **info,
            "basket_weight_pct": round(nw * 100.0, 1),
            "account_weight_pct": round(nw * etf_total_budget_pct, 1),
            "reason": reason,
            "qdii_notice": "跨境QDII场内若溢价 > 4% 建议限价或换同方向次优标的" if info["is_qdii"] else None,
        })

    # 全景表按 AR4.5 风险调整综合得分排序
    universe_sorted = sorted(universe, key=lambda x: float(x.get("ar45_score", x["risk_adj_mom"])), reverse=True)
    sb_hk_status = "blocked" if sb_net_20d_yi < 0.0 else ("boosted" if sb_net_20d_yi >= 600.0 else "pass")

    return {
        "available": True,
        "latest_date": latest_date,
        "etf_core_mode": etf_core_mode,
        "etf_core_label": ETF_MODE_META[etf_core_mode]["label"],
        "etf_total_budget_pct": etf_total_budget_pct,
        "etf_vol_target_pct": round(float(etf_vol_target_pct or 0.0), 1),
        "vol_parked_pct": vol_parked_pct,
        "vol_parked_mode": vol_parked_mode,
        "stock_budget_active_pct": stock_budget_cap_pct if is_offensive else (50 if is_panic_ab else 0),
        "panic_triggered": panic_triggered,
        "is_panic_ab": is_panic_ab,
        "sb_net_20d_yi": round(sb_net_20d_yi, 1),
        "sb_hk_status": sb_hk_status,
        "fallback_mode": fallback_mode,
        "cash_defense_pct": round(float(cash_defense_pct), 1),
        "headline": decision_headline,
        "breadth_pct": breadth_pct,
        "targets": targets,
        "universe": universe_sorted,
    }


def _compute_stock_scan_base() -> dict[str, Any]:
    """全市场日线与 PIT 财报/预告扫描底层（与主引擎模式/仓位配置无关，可跨配置复用）。"""
    # 1. 并发拉取活跃股票池、行业映射与沪深300索引（消除串行等待）
    since_160 = (datetime.now(BJ_TZ) - timedelta(days=160)).strftime("%Y-%m-%d")
    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_stocks = pool.submit(
            _ch_query_df,
            """
            SELECT code, name
            FROM stock.stocks FINAL
            WHERE type = 'stock'
              AND st = 0 AND quit = 0 AND listing_status = 'active'
              AND positionCaseInsensitive(name, 'ST') = 0
              AND position(name, '退') = 0
            """,
            15,
        )
        fut_ind = pool.submit(
            _ch_query_df,
            """
            SELECT ss.stock_code AS code, any(s.name) AS industry
            FROM stock.sector_stocks ss
            INNER JOIN stock.sectors s ON ss.sector_code = s.code
            WHERE s.type = 'industry' AND length(s.name) > 0
            GROUP BY ss.stock_code
            """,
            15,
        )
        fut_hs = pool.submit(
            _ch_query_df,
            f"""
            SELECT toString(trade_date) AS trade_date, close AS hs300_close
            FROM stock.kline_daily FINAL
            WHERE code = '000300.SH' AND trade_date >= '{since_160}'
            ORDER BY trade_date
            """,
            15,
        )
        stocks_df = fut_stocks.result()
        ind_df = fut_ind.result()
        hs_df = fut_hs.result()

    valid_codes = set(stocks_df["code"].astype(str))
    name_map = dict(zip(stocks_df["code"].astype(str), stocks_df["name"].astype(str)))
    ind_map = dict(zip(ind_df["code"].astype(str), ind_df["industry"].astype(str)))

    if len(hs_df) < 25:
        return {"available": False, "error": "沪深300日线数据不足，无法扫描双选股雷达。"}
    hs_df = hs_df.tail(70).reset_index(drop=True)
    hs_df["hs300_ret_20d"] = hs_df["hs300_close"].pct_change(20) * 100.0
    start_dt = str(hs_df["trade_date"].iloc[0])
    latest_dt = str(hs_df["trade_date"].iloc[-1])
    start_dt_obj = datetime.strptime(start_dt, "%Y-%m-%d")
    fin_since = (start_dt_obj - timedelta(days=210)).strftime("%Y-%m-%d")
    fc_since = (start_dt_obj - timedelta(days=100)).strftime("%Y-%m-%d")

    # 2. 并发拉取全市场近 70 日个股日K、PIT 财报（notice_date <= latest_dt）与业绩预告
    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_kline = pool.submit(
            _ch_query_df,
            f"""
            SELECT code, toString(trade_date) AS trade_date, open, high, close, amount
            FROM stock.kline_daily FINAL
            WHERE trade_date >= '{start_dt}' AND trade_date <= '{latest_dt}'
              AND close > 0 AND amount > 0
            ORDER BY code, trade_date
            """,
            30,
        )
        fut_fin = pool.submit(
            _ch_query_df,
            f"""
            SELECT
                code,
                toString(report_date) AS report_date,
                toString(notice_date) AS notice_date,
                source_type,
                revenue_yoy_pct,
                net_profit,
                net_profit_yoy_pct,
                roe_pct
            FROM stock.stock_financial_disclosure FINAL
            WHERE notice_date > report_date
              AND notice_date >= '{fin_since}'
              AND notice_date <= '{latest_dt}'
            ORDER BY code, notice_date, report_date
            """,
            20,
        )
        fut_fc = pool.submit(
            _ch_query_df,
            f"""
            SELECT
                code,
                toString(report_date) AS fc_report_date,
                toString(notice_date) AS fc_notice_date,
                predict_type AS fc_predict_type,
                yoy_lower_pct AS fc_yoy_lower
            FROM stock.stock_earnings_forecast FINAL
            WHERE notice_date >= '{fc_since}'
              AND notice_date <= '{latest_dt}'
            ORDER BY code, notice_date, report_date
            """,
            20,
        )
        kline = fut_kline.result()
        fin = fut_fin.result()
        fc = fut_fc.result()

    kline = kline.loc[kline["code"].astype(str).isin(valid_codes)].reset_index(drop=True)
    if kline.empty:
        return {"available": False, "error": "个股日线为空。"}

    # 3. 计算技术指标（严格基于当日及之前收盘，零未来函数；使用 Cython 原生 rolling 替代 transform(lambda)）
    g = kline.groupby("code", sort=False)
    kline["prev_close"] = g["close"].shift(1)
    kline["ret_1d_pct"] = (kline["close"] / (kline["prev_close"] + 1e-6) - 1.0) * 100.0
    kline["ret_20d_pct"] = g["close"].pct_change(20) * 100.0
    ma5 = g["close"].rolling(5, min_periods=5).mean().reset_index(level=0, drop=True)
    ma10 = g["close"].rolling(10, min_periods=10).mean().reset_index(level=0, drop=True)
    ma20 = g["close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    ma60 = g["close"].rolling(60, min_periods=45).mean().reset_index(level=0, drop=True)
    amt20 = g["amount"].rolling(20, min_periods=15).mean().reset_index(level=0, drop=True)
    high20 = g["high"].rolling(20, min_periods=5).max().reset_index(level=0, drop=True)

    kline["above_ma20"] = (kline["close"] > ma20).astype(np.int8)
    kline["ma_bull_align"] = ((ma5 > ma10) & (ma10 > ma20)).astype(np.int8)
    kline["ma20_gt_ma60"] = (ma20 > ma60).astype(np.int8)
    kline["ma10_bias_pct"] = (kline["close"] / (ma10 + 1e-6) - 1.0) * 100.0
    kline["vol_ratio_20d"] = kline["amount"] / (amt20 + 1.0)
    kline["amt_20d_yi"] = amt20 / 1e8
    kline["dd_from_high20_pct"] = (kline["close"] / (high20 + 1e-6) - 1.0) * 100.0
    # AR4.7 冰点透明白盒所需近 5 日量价相关性（零额外 SQL，直接基于现有 70 日日线计算）
    from services.mining.ar47_panic_whitebox import compute_corr_pv_5d_from_kline

    kline["corr_pv_5d"] = compute_corr_pv_5d_from_kline(kline, price_col="close")

    # 前向 5 日真实撮合收益（严格仅用于历史 T-25 ~ T-6 的近 20 日赚钱效应评估，绝不进入选股逻辑！）
    kline["next_open"] = g["open"].shift(-1)
    kline["fwd_close_5"] = g["close"].shift(-6)
    kline["fwd_ret_5d_pct"] = (kline["fwd_close_5"] / (kline["next_open"] + 1e-6) - 1.0) * 100.0 - 0.26

    # 过滤掉流动性不足 2 亿的行再做 merge_asof，速度极快
    kline = kline.loc[kline["amt_20d_yi"] >= 2.0].copy()
    kline = kline.merge(hs_df[["trade_date", "hs300_ret_20d"]], on="trade_date", how="left")
    kline["rs_20d_vs_hs300"] = kline["ret_20d_pct"] - kline["hs300_ret_20d"].fillna(0.0)
    kline["trade_dt"] = pd.to_datetime(kline["trade_date"])

    # 4. 严格 PIT merge_asof（notice_date <= trade_date）
    if not fin.empty:
        fin["src_prio"] = (fin["source_type"] == "official").astype(int)
        fin = fin.sort_values(["code", "notice_date", "report_date", "src_prio"]).drop_duplicates(
            subset=["code", "notice_date"], keep="last"
        )
        fin["notice_dt"] = pd.to_datetime(fin["notice_date"])
        kline = kline.sort_values(["trade_dt", "code"]).reset_index(drop=True)
        fin = fin.sort_values(["notice_dt", "code"]).reset_index(drop=True)
        kline = pd.merge_asof(
            kline,
            fin[["code", "notice_dt", "notice_date", "report_date", "revenue_yoy_pct", "net_profit", "net_profit_yoy_pct", "roe_pct"]],
            left_on="trade_dt",
            right_on="notice_dt",
            by="code",
            direction="backward",
        )
        kline["pit_days_since_notice"] = (kline["trade_dt"] - kline["notice_dt"]).dt.days
    else:
        for col in ("notice_date", "report_date", "revenue_yoy_pct", "net_profit", "net_profit_yoy_pct", "roe_pct", "pit_days_since_notice"):
            kline[col] = np.nan

    if not fc.empty:
        fc = fc.sort_values(["code", "fc_notice_date", "fc_report_date"]).drop_duplicates(
            subset=["code", "fc_notice_date"], keep="last"
        )
        fc["fc_notice_dt"] = pd.to_datetime(fc["fc_notice_date"])
        kline = kline.sort_values(["trade_dt", "code"]).reset_index(drop=True)
        fc = fc.sort_values(["fc_notice_dt", "code"]).reset_index(drop=True)
        kline = pd.merge_asof(
            kline,
            fc[["code", "fc_notice_dt", "fc_notice_date", "fc_report_date", "fc_predict_type", "fc_yoy_lower"]],
            left_on="trade_dt",
            right_on="fc_notice_dt",
            by="code",
            direction="backward",
        )
        kline["fc_days_since"] = (kline["trade_dt"] - kline["fc_notice_dt"]).dt.days
    else:
        kline["fc_days_since"] = np.nan
        kline["fc_report_date"] = ""
        kline["fc_predict_type"] = ""
        kline["fc_yoy_lower"] = np.nan

    bad_types = {"首亏", "续亏", "预减", "略减", "增亏"}
    fc_newer = kline["fc_report_date"].fillna("") >= kline["report_date"].fillna("")
    kline["has_earnings_mine"] = (
        kline["fc_days_since"].notna()
        & (kline["fc_days_since"] >= 0)
        & (kline["fc_days_since"] <= 75)
        & fc_newer
        & (kline["fc_predict_type"].isin(bad_types) | (kline["fc_yoy_lower"].fillna(0.0) < -20.0))
    )

    kline["rs20_rank"] = kline.groupby("trade_date")["rs_20d_vs_hs300"].rank(pct=True)
    kline["np_yoy_rank"] = kline.groupby("trade_date")["net_profit_yoy_pct"].rank(pct=True)
    kline["name"] = kline["code"].astype(str).map(name_map).fillna(kline["code"])
    kline["industry"] = kline["code"].astype(str).map(ind_map).fillna("未分类")

    def _select_f2a(df: pd.DataFrame) -> pd.DataFrame:
        m = (
            (~df["has_earnings_mine"])
            & (df["pit_days_since_notice"] <= 185)
            & (df["net_profit_yoy_pct"] >= 30.0)
            & (df["revenue_yoy_pct"] >= 15.0)
            & (df["roe_pct"] >= 6.0)
            & (df["net_profit"] >= 50_000_000.0)
            & (df["amt_20d_yi"] >= 2.0)
            & (df["above_ma20"] > 0)
            & (df["ma_bull_align"] > 0)
            & (df["ret_20d_pct"].between(3.0, 35.0))
        )
        sub = df.loc[m].copy()
        if sub.empty:
            return sub
        sub["score"] = 0.55 * sub["rs20_rank"].fillna(0.5) + 0.45 * sub["np_yoy_rank"].fillna(0.5)
        return sub.sort_values("score", ascending=False)

    def _select_f3a(df: pd.DataFrame) -> pd.DataFrame:
        m = (
            (~df["has_earnings_mine"])
            & (df["pit_days_since_notice"] <= 185)
            & (df["net_profit_yoy_pct"] >= 30.0)
            & (df["revenue_yoy_pct"] >= 15.0)
            & (df["roe_pct"] >= 8.0)
            & (df["net_profit"] >= 50_000_000.0)
            & (df["amt_20d_yi"] >= 2.0)
            & (df["ma20_gt_ma60"] > 0)
            & (df["ma10_bias_pct"].between(-3.0, 2.0))
            & (df["ret_1d_pct"] > 0.5)
            & (df["vol_ratio_20d"] <= 1.3)
            & (df["dd_from_high20_pct"] >= F3A_MAX_DD_FROM_HIGH20_PCT)
        )
        sub = df.loc[m].copy()
        if sub.empty:
            return sub
        sub["score"] = 0.5 * sub["np_yoy_rank"].fillna(0.5) + 0.5 * sub["rs20_rank"].fillna(0.5)
        return sub.sort_values("score", ascending=False)

    # 5. 最新交易日双雷达结果
    latest_slice = kline.loc[kline["trade_date"] == latest_dt]
    f2a_df = _select_f2a(latest_slice)
    f3a_df = _select_f3a(latest_slice)
    f2a_codes = set(f2a_df["code"].astype(str))
    f3a_codes = set(f3a_df["code"].astype(str))

    # 6. 滚动回算近 20 个已验证交易日（T-25 ~ T-6）F2A vs F3A 的真实 5 日赚钱效应（严格零未来函数）
    all_dts = sorted(kline["trade_date"].astype(str).unique())
    eval_dts = all_dts[-26:-6] if len(all_dts) >= 26 else all_dts[:-6]

    def _eval_money_effect(sel_fn) -> dict[str, Any]:
        rets: list[float] = []
        active_days = 0
        for d in eval_dts:
            sl = kline.loc[kline["trade_date"] == d]
            cands = sel_fn(sl)
            if cands.empty:
                continue
            picked_r: list[float] = []
            seen_i: set[str] = set()
            for r in cands.head(12).itertuples(index=False):
                ind = str(r.industry)
                if ind != "未分类" and ind in seen_i:
                    continue
                if pd.notna(r.fwd_ret_5d_pct):
                    picked_r.append(float(r.fwd_ret_5d_pct))
                    seen_i.add(ind)
                if len(picked_r) >= 4:
                    break
            if picked_r:
                active_days += 1
                rets.extend(picked_r)
        if not rets:
            return {"samples": 0, "active_days": 0, "win_rate_pct": None, "avg_5d_ret_pct": None, "median_5d_ret_pct": None}
        arr = np.array(rets, dtype=float)
        return {
            "samples": int(len(arr)),
            "active_days": int(active_days),
            "win_rate_pct": round(float((arr > 0).mean() * 100.0), 1),
            "avg_5d_ret_pct": round(float(arr.mean()), 2),
            "median_5d_ret_pct": round(float(np.median(arr)), 2),
        }

    me_f2a = _eval_money_effect(_select_f2a)
    me_f3a = _eval_money_effect(_select_f3a)

    return {
        "available": True,
        "latest_dt": latest_dt,
        "f2a_df": f2a_df,
        "f3a_df": f3a_df,
        "f2a_codes": f2a_codes,
        "f3a_codes": f3a_codes,
        "eval_dts": eval_dts,
        "me_f2a": me_f2a,
        "me_f3a": me_f3a,
    }


def _get_stock_scan_base(*, force_refresh: bool = False) -> dict[str, Any]:
    """带 Single-Flight 锁与 SWR 的 10 分钟全市场扫描底座缓存（过期先返旧值 + 后台刷新）。"""
    today_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    now_mono = time.monotonic()
    stale_data: Optional[dict[str, Any]] = None
    should_bg = False

    if not force_refresh:
        with _SCAN_BASE_LOCK:
            cached = _SCAN_BASE_CACHE.get("data")
            same_day = _SCAN_BASE_CACHE.get("date") == today_bj
            if cached is not None and same_day:
                if now_mono < float(_SCAN_BASE_CACHE.get("expires_at", 0.0)):
                    return cached
                if now_mono < float(_SCAN_BASE_CACHE.get("swr_until", 0.0)):
                    stale_data = cached
                    if not _SCAN_BASE_CACHE.get("refreshing"):
                        _SCAN_BASE_CACHE["refreshing"] = True
                        should_bg = True
                        bg_epoch = int(_SCAN_BASE_CACHE.get("epoch", 0))
        if stale_data is not None:
            if should_bg:
                def _bg_refresh_base() -> None:
                    try:
                        fresh = _compute_stock_scan_base()
                        if fresh.get("available"):
                            with _SCAN_BASE_LOCK:
                                if int(_SCAN_BASE_CACHE.get("epoch", 0)) == bg_epoch:
                                    t_now = time.monotonic()
                                    _SCAN_BASE_CACHE["data"] = fresh
                                    _SCAN_BASE_CACHE["date"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                                    _SCAN_BASE_CACHE["expires_at"] = t_now + SCAN_BASE_FRESH_TTL_SEC
                                    _SCAN_BASE_CACHE["swr_until"] = t_now + SCAN_BASE_SWR_GRACE_SEC
                    except Exception:
                        pass
                    finally:
                        with _SCAN_BASE_LOCK:
                            _SCAN_BASE_CACHE["refreshing"] = False

                threading.Thread(
                    target=_bg_refresh_base,
                    name="ar3-scan-base-swr",
                    daemon=True,
                ).start()
            return stale_data

    with _SCAN_BASE_LOCK:
        now_mono = time.monotonic()
        if (
            not force_refresh
            and _SCAN_BASE_CACHE.get("data") is not None
            and _SCAN_BASE_CACHE.get("date") == today_bj
            and now_mono < float(_SCAN_BASE_CACHE.get("expires_at", 0.0))
        ):
            return _SCAN_BASE_CACHE["data"]
        req_epoch = int(_SCAN_BASE_CACHE.get("epoch", 0))
        try:
            res = _compute_stock_scan_base()
        except Exception as exc:
            return {"available": False, "error": f"扫描 F2A/F3A 雷达查询失败: {exc}"}
        if res.get("available") and int(_SCAN_BASE_CACHE.get("epoch", 0)) == req_epoch:
            t_now = time.monotonic()
            _SCAN_BASE_CACHE["data"] = res
            _SCAN_BASE_CACHE["date"] = today_bj
            _SCAN_BASE_CACHE["expires_at"] = t_now + SCAN_BASE_FRESH_TTL_SEC
            _SCAN_BASE_CACHE["swr_until"] = t_now + SCAN_BASE_SWR_GRACE_SEC
        return res


def _scan_f2a_f3a_and_money_effect(
    *,
    active_stock_mode: str,
    max_slots: int,
    stock_budget_cap_pct: int,
    is_offensive: bool,
    is_panic_ab_active: bool = False,
    enable_cleandual_offensive: bool = True,
    cleandual_alpha: float = 0.60,
    enable_panic_whitebox: bool = True,
    etf_vol_target_pct: float = DEFAULT_ETF_VOL_TARGET_PCT,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """实时扫描 F2A / F3A 双选股雷达（接入 AR4.8 CleanDual 进攻重排 + 冰点透明白盒 + Fail-Closed 降级）。"""
    base = _get_stock_scan_base(force_refresh=force_refresh)
    if not base.get("available"):
        return base

    latest_dt = str(base["latest_dt"])
    f2a_df: pd.DataFrame = base["f2a_df"].copy()
    f3a_df: pd.DataFrame = base["f3a_df"].copy()
    f2a_codes: set[str] = base["f2a_codes"]
    f3a_codes: set[str] = base["f3a_codes"]
    eval_dts: list[str] = base["eval_dts"]
    me_f2a: dict[str, Any] = base["me_f2a"]
    me_f3a: dict[str, Any] = base["me_f3a"]

    # AR4.7 双腿分治重排（绝不改动 F2A/F3A 海选门槛与 AI 排雷门禁）：
    # 1) 极端冰点 30m 腿：纯透明双因子白盒（pit_roe*0.30 + (-corr_pv_5d)*0.25）
    # 2) 常规进攻/观察腿：毫秒读取预计算 CleanDual 快照，强校日期与 SHA256，Fail-Closed 自动降级 AR4.6
    # 保存重排前 AR4.6 基线 Top 候选（供每日 AR4.7 vs AR4.6 影子对照落盘）
    ar46_baseline_top = [
        {"code": str(r.code), "name": str(r.name), "score": float(r.score)}
        for r in pd.concat([f3a_df.head(6), f2a_df.head(6)], ignore_index=True)
        .drop_duplicates(subset=["code"])
        .sort_values("score", ascending=False)
        .head(6)
        .itertuples(index=False)
    ] if (not f2a_df.empty or not f3a_df.empty) else []

    from services.mining.ar47_cleandual_service import (
        apply_cleandual_offensive_rerank,
        get_ar47_ops_health_snapshot,
        load_ar47_daily_scores,
        record_ar47_vs_ar46_shadow_snapshot,
    )

    ops_health = get_ar47_ops_health_snapshot(expected_trade_date=latest_dt)

    active_ver = "AR4.8" if float(etf_vol_target_pct or 0.0) > 0.0 else "AR4.7"

    ar47_meta: dict[str, Any] = {
        "strategy_version": active_ver,
        "active_leg_scorer": "ar46_baseline",
        "cleandual_active": False,
        "panic_whitebox_active": False,
        "fallback_to_ar46": False,
        "model_version": ops_health.get("model_version"),
        "score_trade_date": ops_health.get("snapshot_trade_date"),
        "liq200_count": ops_health.get("liq200_count"),
        "feature_min_cov_pct": ops_health.get("feature_min_cov_pct"),
        "weekly_audit_healthy": ops_health.get("weekly_audit_healthy"),
        "cleandual_snapshot_health": ops_health,
        "alpha": round(float(cleandual_alpha), 2),
        "reason": "",
    }
    if is_panic_ab_active and enable_panic_whitebox:
        from services.mining.ar47_panic_whitebox import apply_panic_whitebox_rerank

        f2a_df = apply_panic_whitebox_rerank(f2a_df)
        f3a_df = apply_panic_whitebox_rerank(f3a_df)
        ar47_meta.update({
            "active_leg_scorer": "ar47_panic_whitebox",
            "panic_whitebox_active": True,
            "reason": f"{active_ver} 冰点 30m 透明白盒生效（pit_roe*0.30 + (-corr_pv_5d)*0.25）",
        })
    elif enable_cleandual_offensive and float(cleandual_alpha) > 0.0:
        snap = load_ar47_daily_scores(expected_trade_date=latest_dt)
        if snap.get("available"):
            smap = snap["scores_by_code"]
            f2a_df = apply_cleandual_offensive_rerank(f2a_df, smap, alpha=float(cleandual_alpha))
            f3a_df = apply_cleandual_offensive_rerank(f3a_df, smap, alpha=float(cleandual_alpha))
            ar47_meta.update({
                "active_leg_scorer": "ar47_cleandual_offensive",
                "cleandual_active": True,
                "model_version": snap.get("model_version"),
                "score_trade_date": snap.get("trade_date"),
                "liq200_count": snap.get("liq200_count"),
                "feature_min_cov_pct": snap.get("feature_min_cov_pct"),
                "reason": f"{active_ver} CleanDual 正交双引擎生效（model={snap.get('model_version')}, a={cleandual_alpha:.2f}）",
            })
        else:
            raw_fb_reason = str(snap.get("reason") or f"{active_ver} CleanDual 打分快照未就绪，自动降级 AR4.6")
            if active_ver == "AR4.7" and raw_fb_reason.startswith("AR4.8"):
                raw_fb_reason = "AR4.7" + raw_fb_reason[len("AR4.8"):]
            ar47_meta.update({
                "strategy_version": "AR4.6",
                "active_leg_scorer": "ar46_baseline_fallback",
                "fallback_to_ar46": True,
                "score_trade_date": snap.get("score_date"),
                "reason": raw_fb_reason,
            })
    else:
        ar47_meta.update({
            "strategy_version": "AR4.6",
            "active_leg_scorer": "ar46_baseline_manual_off",
            "reason": "配置已手动关闭 CleanDual 进攻开关（热回滚 AR4.6 基线）",
        })

    # 记录每日 AR4.7 vs AR4.6 Top 候选影子对照（只写 runtime/mining_cache/ar47_scores/shadow_compare/）
    if ar46_baseline_top:
        ar47_post_top = [
            {
                "code": str(r.code),
                "name": str(r.name),
                "score": float(r.score),
                "ar47_cleandual_pct": getattr(r, "ar47_cleandual_pct", None),
            }
            for r in pd.concat([f3a_df.head(6), f2a_df.head(6)], ignore_index=True)
            .drop_duplicates(subset=["code"])
            .sort_values("score", ascending=False)
            .head(6)
            .itertuples(index=False)
        ]
        sh_doc = record_ar47_vs_ar46_shadow_snapshot(
            trade_date=latest_dt,
            active_leg_scorer=str(ar47_meta["active_leg_scorer"]),
            ar47_top=ar47_post_top,
            ar46_top=ar46_baseline_top,
            model_version=ar47_meta.get("model_version"),
        )
        if sh_doc:
            ar47_meta["shadow_compare"] = {
                "trade_date": sh_doc.get("trade_date"),
                "top4_overlap_count": sh_doc.get("top4_overlap_count"),
                "ar47_promoted_codes": sh_doc.get("ar47_promoted_codes"),
                "ar46_replaced_codes": sh_doc.get("ar46_replaced_codes"),
            }

    from services.g3.ai_screening import (
        evaluate_buy_risk_gate,
        get_screening_freshness,
        load_recent_st_alias_map,
        load_saved_screening,
    )

    saved_screening_doc = load_saved_screening()
    screening_freshness = get_screening_freshness(saved_screening_doc)
    recent_st_map = load_recent_st_alias_map()

    slot_w_pct = round(stock_budget_cap_pct / max(1, max_slots), 1)

    def _pack_rows(df: pd.DataFrame, engine_tag: str, limit: int = 12) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_inds: set[str] = set()
        slot_idx = 0
        for r in df.head(limit * 2).itertuples(index=False):
            code = str(r.code)
            ind = str(r.industry)
            c6 = code.split(".")[0]
            nm = str(r.name)
            ai_gate = evaluate_buy_risk_gate(
                c6,
                name=nm,
                is_etf=False,
                saved_doc=saved_screening_doc,
                recent_st_map=recent_st_map,
            )
            hard_blocked = bool(ai_gate["hard_blocked"])
            ind_dup = (not hard_blocked) and (ind != "未分类") and (ind in seen_inds)
            if not hard_blocked and not ind_dup:
                seen_inds.add(ind)
                slot_idx += 1
            both = (code in f2a_codes) and (code in f3a_codes)
            cl = float(r.close)
            min_lot = 200 if c6.startswith("688") else 100
            min_lot_yuan = round(cl * min_lot, 1)
            out.append({
                "code": c6,
                "ts_code": code,
                "name": nm,
                "industry": ind,
                "source_engine": "BOTH" if both else engine_tag,
                "source_label": "F2A+F3A双共振" if both else ("F2A业绩趋势" if engine_tag == "F2A" else "F3A绩优回踩"),
                "close": round(cl, 2),
                "min_lot_shares": min_lot,
                "min_lot_yuan": min_lot_yuan,
                "executable_10w": bool(min_lot_yuan <= PANIC_MAX_LOT_YUAN),
                "stop_loss_price": round(cl * (0.94 if is_panic_ab_active else 0.90), 2),
                "ret_1d_pct": round(float(r.ret_1d_pct), 2) if pd.notna(r.ret_1d_pct) else 0.0,
                "ret_20d_pct": round(float(r.ret_20d_pct), 2) if pd.notna(r.ret_20d_pct) else 0.0,
                "rs_20d_pct": round(float(r.rs_20d_vs_hs300), 2) if pd.notna(r.rs_20d_vs_hs300) else 0.0,
                "amt_20d_yi": round(float(r.amt_20d_yi), 2) if pd.notna(r.amt_20d_yi) else 0.0,
                "ma10_bias_pct": round(float(r.ma10_bias_pct), 2) if pd.notna(r.ma10_bias_pct) else 0.0,
                "dd_from_high20_pct": round(float(r.dd_from_high20_pct), 2) if pd.notna(getattr(r, "dd_from_high20_pct", np.nan)) else None,
                "vol_ratio_20d": round(float(r.vol_ratio_20d), 2) if pd.notna(r.vol_ratio_20d) else 0.0,
                "notice_date": str(r.notice_date or ""),
                "report_date": str(r.report_date or ""),
                "net_profit_yoy_pct": round(float(r.net_profit_yoy_pct), 1) if pd.notna(r.net_profit_yoy_pct) else None,
                "revenue_yoy_pct": round(float(r.revenue_yoy_pct), 1) if pd.notna(r.revenue_yoy_pct) else None,
                "roe_pct": round(float(r.roe_pct), 1) if pd.notna(r.roe_pct) else None,
                "score": round(float(r.score) * 100.0, 1),
                "ar47_base_score": round(float(getattr(r, "ar47_base_score", r.score)) * 100.0, 1) if pd.notna(getattr(r, "ar47_base_score", np.nan)) else round(float(r.score) * 100.0, 1),
                "ar47_cleandual_pct": round(float(getattr(r, "ar47_cleandual_pct", np.nan)), 1) if pd.notna(getattr(r, "ar47_cleandual_pct", np.nan)) else None,
                "ar47_base60_pct": round(float(getattr(r, "ar47_base60_pct", np.nan)), 1) if pd.notna(getattr(r, "ar47_base60_pct", np.nan)) else None,
                "ar47_ranker_pct": round(float(getattr(r, "ar47_ranker_pct", np.nan)), 1) if pd.notna(getattr(r, "ar47_ranker_pct", np.nan)) else None,
                "ar47_deduct_ratio": round(float(getattr(r, "ar47_deduct_ratio", np.nan)), 2) if pd.notna(getattr(r, "ar47_deduct_ratio", np.nan)) else None,
                "ar47_fc_surprise": round(float(getattr(r, "ar47_fc_surprise", np.nan)), 1) if pd.notna(getattr(r, "ar47_fc_surprise", np.nan)) else None,
                "corr_pv_5d": round(float(getattr(r, "corr_pv_5d", np.nan)), 3) if pd.notna(getattr(r, "corr_pv_5d", np.nan)) else None,
                "industry_duplicate": ind_dup,
                "slot_rank": None if (hard_blocked or ind_dup) else slot_idx,
                "suggested_weight_pct": (slot_w_pct if (not hard_blocked and not ind_dup and slot_idx <= max_slots and is_offensive) else 0.0),
                "ai_risk_light": ai_gate["risk_light"],
                "ai_catalyst_score": ai_gate["catalyst_score"],
                "ai_risk_flags": ai_gate["risk_flags"],
                "ai_thesis": ai_gate["one_line_thesis"],
                "ai_buy_action": ai_gate["buy_action"],
                "ai_hard_blocked": hard_blocked,
                "ai_block_reason": ai_gate["reason"] if hard_blocked else "",
            })
            if len(out) >= limit:
                break
        return out

    f2a_list = _pack_rows(f2a_df, "F2A", limit=12)
    f3a_list = _pack_rows(f3a_df, "F3A", limit=12)

    # 客观赚钱效应切换建议（AR4.5-L4 实证 ±1.5% 滞后实现收益差阈值）
    r_f2a = me_f2a.get("avg_5d_ret_pct")
    r_f3a = me_f3a.get("avg_5d_ret_pct")
    effective_stock_mode = active_stock_mode
    if r_f2a is not None and r_f3a is not None:
        diff = r_f2a - r_f3a
        if r_f2a < 0 and r_f3a < 0:
            suggested_mode = "ab_blend"
            me_headline = (
                f"近20日两条线5日均收益均偏弱（F2A {r_f2a:+.2f}% vs F3A {r_f3a:+.2f}%），"
                "赚钱效应退潮阶段切勿重仓追高，优先执行 AR4.8 跨资产 ETF 防守。"
            )
        elif diff >= 1.5:
            suggested_mode = "f2a_trend"
            me_headline = (
                f"近20日 F2A 业绩趋势主升明显领跑（5日均 {r_f2a:+.2f}% / 胜率 {me_f2a['win_rate_pct']}% vs "
                f"F3A {r_f3a:+.2f}%），进攻期可侧重 F2A 或维持 AB 混合。"
            )
        elif diff <= -1.5:
            suggested_mode = "f3a_pullback"
            me_headline = (
                f"近20日 F3A 绩优回踩低吸明显占优（5日均 {r_f3a:+.2f}% / 胜率 {me_f3a['win_rate_pct']}% vs "
                f"F2A {r_f2a:+.2f}%），追高易吃面，进攻期建议侧重 F3A 低吸或维持 AB 混合。"
            )
        else:
            suggested_mode = "ab_blend"
            me_headline = (
                f"近20日两条线赚钱效应接近（F2A {r_f2a:+.2f}% vs F3A {r_f3a:+.2f}%），"
                "推荐保持默认「AB 混合（AR4.8 冠军主力）」交替填槽。"
            )
        if active_stock_mode == "auto_lag_me20":
            if me_f2a["samples"] >= 3 and me_f3a["samples"] >= 3:
                if diff >= 1.5:
                    effective_stock_mode = "f2a_trend"
                elif diff <= -1.5:
                    effective_stock_mode = "f3a_pullback"
                else:
                    effective_stock_mode = "ab_blend"
            else:
                effective_stock_mode = "ab_blend"
    else:
        suggested_mode = "ab_blend"
        me_headline = "近期有效样本较少，默认保持「AB 混合（AR4.8 冠军主力）」。"
        if active_stock_mode == "auto_lag_me20":
            effective_stock_mode = "ab_blend"

    # 7. 按生效主引擎模式拼装「优先执行队列」（单行业限1只，前 max_slots 只标红/绿重点执行）
    if effective_stock_mode == "f2a_trend":
        raw_exec = list(f2a_list)
    elif effective_stock_mode == "f3a_pullback":
        raw_exec = list(f3a_list)
    else:
        # AB 交错混合：优先 F3A[0], F2A[0], F3A[1], F2A[1]...
        raw_exec = []
        seen_c: set[str] = set()
        for idx in range(max(len(f3a_list), len(f2a_list))):
            if idx < len(f3a_list) and f3a_list[idx]["ts_code"] not in seen_c:
                raw_exec.append(dict(f3a_list[idx]))
                seen_c.add(f3a_list[idx]["ts_code"])
            if idx < len(f2a_list) and f2a_list[idx]["ts_code"] not in seen_c:
                raw_exec.append(dict(f2a_list[idx]))
                seen_c.add(f2a_list[idx]["ts_code"])

    stock_open = is_offensive or is_panic_ab_active
    # 严格版 AI 排雷排序与硬拦截：
    # - 红灯 / 黄灯且催化分<=2 / 近12个月刚摘帽：直接剔除出 exec_queue，自动顺延合规标的补槽；
    # - 黄灯且催化分>=3（demote_warn）：降权排在所有绿灯（allow）和未排雷（unscreened_warn）之后。
    ai_blocked_candidates: list[dict[str, Any]] = []
    eligible_raw_exec: list[tuple[int, int, dict[str, Any]]] = []
    for orig_idx, item in enumerate(raw_exec):
        if item.get("ai_hard_blocked"):
            ai_blocked_candidates.append({
                "code": item["code"],
                "ts_code": item["ts_code"],
                "name": item["name"],
                "industry": item["industry"],
                "score": item["score"],
                "ai_risk_light": item.get("ai_risk_light"),
                "ai_catalyst_score": item.get("ai_catalyst_score"),
                "reason": item.get("ai_block_reason") or "AI排雷严格版禁买",
            })
            continue
        act = str(item.get("ai_buy_action") or "unscreened_warn")
        prio = 0 if act == "allow" else (1 if act == "unscreened_warn" else 2)
        eligible_raw_exec.append((prio, orig_idx, item))

    eligible_raw_exec.sort(key=lambda t: (t[0], t[1]))

    exec_queue: list[dict[str, Any]] = []
    seen_inds_exec: set[str] = set()
    rank_exec = 0
    for _, _, item in eligible_raw_exec:
        ind = item["industry"]
        if is_panic_ab_active and not item.get("executable_10w", True):
            continue
        dup = (ind != "未分类") and (ind in seen_inds_exec)
        if not dup:
            seen_inds_exec.add(ind)
            rank_exec += 1
        item_copy = dict(item)
        item_copy["industry_duplicate"] = dup
        item_copy["slot_rank"] = None if dup else rank_exec
        item_copy["suggested_weight_pct"] = (
            slot_w_pct if (not dup and rank_exec <= max_slots and stock_open) else 0.0
        )
        exec_queue.append(item_copy)
        if len(exec_queue) >= 10:
            break

    return {
        "available": True,
        "latest_date": latest_dt,
        "is_offensive": is_offensive,
        "is_panic_ab_active": is_panic_ab_active,
        "effective_stock_mode": "ab_blend" if is_panic_ab_active else effective_stock_mode,
        "stock_budget_active_pct": stock_budget_cap_pct if stock_open else 0,
        "slot_weight_pct": slot_w_pct if stock_open else 0.0,
        "max_slots": max_slots,
        "f2a_total_hits": int(len(f2a_df)),
        "f3a_total_hits": int(len(f3a_df)),
        "ar47_meta": ar47_meta,
        "exec_queue": exec_queue,
        "f2a_candidates": f2a_list,
        "f3a_candidates": f3a_list,
        "ai_blocked_candidates": ai_blocked_candidates,
        "ai_screening_meta": {
            **screening_freshness,
            "policy": "strict_yellow_le2_block",
            "blocked_count": len(ai_blocked_candidates),
        },
        "money_effect_20d": {
            "window": f"{eval_dts[0]} ~ {eval_dts[-1]}" if eval_dts else "",
            "f2a": me_f2a,
            "f3a": me_f3a,
            "suggested_mode": suggested_mode,
            "headline": me_headline,
        },
    }


def _overlay_live_quotes_on_radar(
    base_payload: Mapping[str, Any],
    *,
    live_quotes_override: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """在不污染日线基线缓存的前提下，为 ETF 全景与双核选股雷达批量叠加实时行情（~80ms）。"""
    payload = dict(base_payload)
    etf_raw = payload.get("etf_radar")
    sr_raw = payload.get("stock_radar")
    etf_radar = dict(etf_raw) if isinstance(etf_raw, Mapping) else etf_raw
    stock_radar = dict(sr_raw) if isinstance(sr_raw, Mapping) else sr_raw

    codes_set: set[str] = set()
    if isinstance(etf_radar, Mapping):
        for bucket_k in ("universe", "targets"):
            for item in etf_radar.get(bucket_k) or []:
                if isinstance(item, Mapping) and item.get("code"):
                    codes_set.add(str(item["code"]).split(".")[0].strip().zfill(6))
    if isinstance(stock_radar, Mapping):
        for bucket_k in ("exec_queue", "f2a_candidates", "f3a_candidates"):
            for item in stock_radar.get(bucket_k) or []:
                if isinstance(item, Mapping) and item.get("code"):
                    codes_set.add(str(item["code"]).split(".")[0].strip().zfill(6))

    codes = sorted(codes_set)
    live_quotes: Mapping[str, Mapping[str, Any]] = {}
    if live_quotes_override is not None:
        live_quotes = live_quotes_override
    elif codes:
        try:
            from services.trading.t_daily_plan import fetch_batch_live_quotes

            live_quotes = fetch_batch_live_quotes(codes) or {}
        except Exception:
            live_quotes = {}

    matched_codes: set[str] = set()
    latest_ts = ""

    def _enrich_row(item: Mapping[str, Any], *, is_etf: bool) -> dict[str, Any]:
        nonlocal latest_ts
        row = dict(item)
        c6 = str(row.get("code") or "").split(".")[0].strip().zfill(6)
        q = live_quotes.get(c6) if isinstance(live_quotes, Mapping) else None
        if not isinstance(q, Mapping):
            row["is_live_quote"] = False
            return row
        px = q.get("price")
        try:
            px_f = float(px) if px is not None else 0.0
        except (TypeError, ValueError):
            px_f = 0.0
        if px_f <= 0:
            row["is_live_quote"] = False
            return row

        chg = q.get("change_pct")
        try:
            chg_f: Optional[float] = float(chg) if chg is not None else None
        except (TypeError, ValueError):
            chg_f = None
        if chg_f is None:
            prev_c = q.get("prev_close") or row.get("close")
            try:
                prev_f = float(prev_c) if prev_c else 0.0
                if prev_f > 0:
                    chg_f = (px_f / prev_f - 1.0) * 100.0
            except (TypeError, ValueError):
                chg_f = None

        q_ts = str(q.get("quote_ts") or "")
        if q_ts and q_ts > latest_ts:
            latest_ts = q_ts
        matched_codes.add(c6)
        row["live_price"] = round(px_f, 3 if is_etf else 2)
        if chg_f is not None:
            row["live_change_pct"] = round(chg_f, 2)
        row["live_quote_ts"] = q_ts or None
        row["live_quote_source"] = str(q.get("source") or "live")
        row["is_live_quote"] = True
        if is_etf:
            ma20 = row.get("ma20")
            try:
                ma20_f = float(ma20) if ma20 else 0.0
                if ma20_f > 0:
                    row["live_above_ma20"] = bool(px_f > ma20_f)
            except (TypeError, ValueError):
                pass
        return row

    if isinstance(etf_radar, dict):
        for bucket_k in ("universe", "targets"):
            if isinstance(etf_radar.get(bucket_k), list):
                etf_radar[bucket_k] = [
                    _enrich_row(x, is_etf=True) if isinstance(x, Mapping) else x
                    for x in etf_radar[bucket_k]
                ]
        payload["etf_radar"] = etf_radar

    if isinstance(stock_radar, dict):
        for bucket_k in ("exec_queue", "f2a_candidates", "f3a_candidates"):
            if isinstance(stock_radar.get(bucket_k), list):
                stock_radar[bucket_k] = [
                    _enrich_row(x, is_etf=False) if isinstance(x, Mapping) else x
                    for x in stock_radar[bucket_k]
                ]
        payload["stock_radar"] = stock_radar

    payload["live_quotes_meta"] = {
        "available": len(matched_codes) > 0,
        "matched_count": len(matched_codes),
        "total_codes": len(codes),
        "quote_ts": latest_ts or None,
        "fetched_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
    }
    return payload


def _compute_radar_payload(
    *,
    cfg: Mapping[str, Any],
    regime: str,
    panic_signal: Optional[Mapping[str, Any]],
    panic_flag: bool,
    dyn_enabled: bool,
    cd_enabled: bool,
    cd_alpha: float,
    pwb_enabled: bool,
    etf_vt_pct: float,
    force_refresh: bool,
    breadth_pct: Optional[float] = None,
) -> dict[str, Any]:
    """构建 AR4.8 双核雷达负载（由冷路径与 SWR 后台刷新共享）。"""
    from services.mining.ar4_macro_service import get_ar4_macro_snapshot

    macro_snap = get_ar4_macro_snapshot(
        base_stock_cap_pct=int(cfg["stock_budget_cap_pct"]),
        enable_dynamic=dyn_enabled,
        force_refresh=force_refresh,
    )
    macro_dec = macro_snap.get("decision") or {}
    effective_stock_cap = int(macro_dec.get("effective_stock_cap_pct", cfg["stock_budget_cap_pct"]))
    sb_net_20d_yi = float(macro_snap.get("sb_net_20d_yi") or 0.0) if macro_snap.get("available") else 0.0

    is_offensive = regime in ("offensive", "extreme_offensive")
    is_panic_ab_active = bool(panic_flag and not is_offensive)
    stock_cap_for_scan = 50 if is_panic_ab_active else effective_stock_cap

    etf_radar = _build_etf_radar(
        regime=regime,
        etf_core_mode=cfg["etf_core_mode"],
        stock_budget_cap_pct=effective_stock_cap,
        panic_signal=panic_signal,
        sb_net_20d_yi=sb_net_20d_yi,
        etf_vol_target_pct=etf_vt_pct,
        breadth_pct=breadth_pct,
    )
    stock_radar = _scan_f2a_f3a_and_money_effect(
        active_stock_mode="ab_blend" if is_panic_ab_active else cfg["active_stock_mode"],
        max_slots=cfg["max_slots"],
        stock_budget_cap_pct=stock_cap_for_scan,
        is_offensive=is_offensive and effective_stock_cap > 0,
        is_panic_ab_active=is_panic_ab_active,
        enable_cleandual_offensive=cd_enabled,
        cleandual_alpha=cd_alpha,
        enable_panic_whitebox=pwb_enabled,
        etf_vol_target_pct=etf_vt_pct,
        force_refresh=force_refresh,
    )

    cfg_with_eff = dict(cfg)
    cfg_with_eff["effective_stock_budget_cap_pct"] = stock_cap_for_scan if is_panic_ab_active else effective_stock_cap
    cfg_with_eff["dynamic_cap_reason"] = (
        f"AR4.8 极端冰点 30m 确认：透明双因子白盒(ROE+负5日量价)半仓切入 10 万可执行 Top4 真龙 + 50% AllVol_{etf_vt_pct:g}% 避险 ETF"
        if is_panic_ab_active
        else str(macro_dec.get("cap_reason") or "")
    )

    ar47_meta = dict((stock_radar.get("ar47_meta") or {}) if isinstance(stock_radar, Mapping) else {})
    raw_ver = str(ar47_meta.get("strategy_version") or ("AR4.8" if etf_vt_pct > 0.0 else "AR4.7"))
    if raw_ver == "AR4.7" and etf_vt_pct > 0.0:
        eff_ver = "AR4.8"
        ar47_meta["strategy_version"] = "AR4.8"
    else:
        eff_ver = raw_ver
    if eff_ver == "AR4.8" and etf_vt_pct > 0.0:
        ar47_meta["etf_vol_target_pct"] = round(etf_vt_pct, 1)
    if isinstance(stock_radar, dict):
        stock_radar["ar47_meta"] = ar47_meta

    return {
        "version": eff_ver,
        "generated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "regime": regime,
        "is_offensive": is_offensive,
        "is_panic_ab_active": is_panic_ab_active,
        "config": cfg_with_eff,
        "ar47_status": ar47_meta,
        "macro_dashboard": macro_snap,
        "stock_mode_options": [
            {"id": k, **v} for k, v in STOCK_MODE_META.items()
        ],
        "etf_mode_options": [
            {"id": k, **v} for k, v in ETF_MODE_META.items()
        ],
        "evidence": {
            "ar48": {"cum_ret_pct": 535.7, "ann_ret_pct": 30.7, "max_dd_pct": 20.2, "sharpe": 1.41, "calmar": 1.52, "yr4_ret_pct": 430.5, "yr4_dd_pct": 16.7, "yr4_calmar": 3.20, "oos_pct": 33.1},
            "ar47": {"cum_ret_pct": 557.58, "ann_ret_pct": 31.34, "max_dd_pct": 27.68, "sharpe": 1.35, "calmar": 1.13, "wf5yr_oos_pct": 507.32, "wf5yr_calmar": 2.32, "oos_pct": 28.77},
            "ar46": {"cum_ret_pct": 432.73, "ann_ret_pct": 27.39, "max_dd_pct": 28.81, "sharpe": 1.21, "calmar": 0.95, "wf5yr_oos_pct": 395.72, "wf5yr_calmar": 2.00, "oos_pct": 25.17},
            "ar45_l3b": {"cum_ret_pct": 281.55, "ann_ret_pct": 41.06, "max_dd_pct": 19.07, "sharpe": 1.64, "calmar": 2.15, "oos_pct": 8.48, "oos_dd_pct": 11.61},
            "ar45_l4": {"cum_ret_pct": 255.91, "ann_ret_pct": 38.56, "max_dd_pct": 14.42, "sharpe": 1.63, "calmar": 2.67, "oos_pct": 7.77},
        },
        "etf_radar": etf_radar,
        "stock_radar": stock_radar,
    }


def build_ar3_dual_core_radar(
    *,
    market_gate: Optional[Mapping[str, Any]] = None,
    panic_signal: Optional[Mapping[str, Any]] = None,
    force_refresh: bool = False,
    include_live_quotes: bool = True,
) -> dict[str, Any]:
    """构建 AR4.6 终极双核实时雷达（SWR 缓存防过期阻塞，并实时叠加盘中现价）。"""
    cfg = load_ar3_config()
    regime = str((market_gate or {}).get("regime") or "balanced")
    panic_flag = bool((panic_signal or {}).get("triggered"))
    dyn_enabled = bool(cfg.get("enable_macro_dynamic_cap", True))
    cd_enabled = bool(cfg.get("enable_cleandual_offensive", True))
    cd_alpha = float(cfg.get("cleandual_alpha", 0.60))
    pwb_enabled = bool(cfg.get("enable_panic_whitebox", True))
    etf_vt_pct = float(DEFAULT_ETF_VOL_TARGET_PCT if cfg.get("etf_vol_target_pct") is None else cfg.get("etf_vol_target_pct"))
    breadth_pct_raw = (
        ((market_gate or {}).get("sources") or {}).get("breadth", {}).get("above_ma20_pct")
        if isinstance(market_gate, Mapping)
        else None
    )
    if breadth_pct_raw is None and isinstance(market_gate, Mapping):
        breadth_pct_raw = market_gate.get("breadth_pct")
    breadth_pct = float(breadth_pct_raw) if breadth_pct_raw is not None else None
    cache_key = f"{regime}|{panic_flag}|{cfg['active_stock_mode']}|{cfg['etf_core_mode']}|{cfg['stock_budget_cap_pct']}|{dyn_enabled}|{cfg['max_slots']}|{cd_enabled}|{cd_alpha:.2f}|{pwb_enabled}|{etf_vt_pct:.1f}|{breadth_pct}"
    today_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d")

    now_mono = time.monotonic()
    stale_payload: Optional[dict[str, Any]] = None
    should_bg = False

    if not force_refresh:
        with _RADAR_LOCK:
            cached = _RADAR_CACHE.get("payload")
            if (
                cached is not None
                and _RADAR_CACHE.get("key") == cache_key
                and _RADAR_CACHE.get("date") == today_bj
            ):
                if now_mono < float(_RADAR_CACHE.get("expires_at", 0.0)):
                    return _overlay_live_quotes_on_radar(cached) if include_live_quotes else cached
                if now_mono < float(_RADAR_CACHE.get("swr_until", 0.0)):
                    stale_payload = cached
                    if not _RADAR_CACHE.get("refreshing"):
                        _RADAR_CACHE["refreshing"] = True
                        should_bg = True
                        bg_epoch = int(_RADAR_CACHE.get("epoch", 0))
        if stale_payload is not None:
            if should_bg:
                def _bg_refresh_radar() -> None:
                    try:
                        fresh_payload = _compute_radar_payload(
                            cfg=cfg,
                            regime=regime,
                            panic_signal=panic_signal,
                            panic_flag=panic_flag,
                            dyn_enabled=dyn_enabled,
                            cd_enabled=cd_enabled,
                            cd_alpha=cd_alpha,
                            pwb_enabled=pwb_enabled,
                            etf_vt_pct=etf_vt_pct,
                            force_refresh=True,
                            breadth_pct=breadth_pct,
                        )
                        with _RADAR_LOCK:
                            if int(_RADAR_CACHE.get("epoch", 0)) == bg_epoch:
                                t_now = time.monotonic()
                                _RADAR_CACHE["key"] = cache_key
                                _RADAR_CACHE["date"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                                _RADAR_CACHE["expires_at"] = t_now + RADAR_FRESH_TTL_SEC
                                _RADAR_CACHE["swr_until"] = t_now + RADAR_SWR_GRACE_SEC
                                _RADAR_CACHE["payload"] = fresh_payload
                    except Exception:
                        pass
                    finally:
                        with _RADAR_LOCK:
                            _RADAR_CACHE["refreshing"] = False

                threading.Thread(
                    target=_bg_refresh_radar,
                    name="ar3-radar-swr",
                    daemon=True,
                ).start()
            return _overlay_live_quotes_on_radar(stale_payload) if include_live_quotes else stale_payload

    with _RADAR_LOCK:
        now_mono = time.monotonic()
        if (
            not force_refresh
            and _RADAR_CACHE.get("payload") is not None
            and _RADAR_CACHE.get("key") == cache_key
            and _RADAR_CACHE.get("date") == today_bj
            and now_mono < float(_RADAR_CACHE.get("expires_at", 0.0))
        ):
            cached = _RADAR_CACHE["payload"]
            return _overlay_live_quotes_on_radar(cached) if include_live_quotes else cached

        req_epoch = int(_RADAR_CACHE.get("epoch", 0))
        payload = _compute_radar_payload(
            cfg=cfg,
            regime=regime,
            panic_signal=panic_signal,
            panic_flag=panic_flag,
            dyn_enabled=dyn_enabled,
            cd_enabled=cd_enabled,
            cd_alpha=cd_alpha,
            pwb_enabled=pwb_enabled,
            etf_vt_pct=etf_vt_pct,
            force_refresh=force_refresh,
            breadth_pct=breadth_pct,
        )
        if int(_RADAR_CACHE.get("epoch", 0)) == req_epoch:
            t_now = time.monotonic()
            _RADAR_CACHE["key"] = cache_key
            _RADAR_CACHE["date"] = today_bj
            _RADAR_CACHE["expires_at"] = t_now + RADAR_FRESH_TTL_SEC
            _RADAR_CACHE["swr_until"] = t_now + RADAR_SWR_GRACE_SEC
            _RADAR_CACHE["payload"] = payload
        return _overlay_live_quotes_on_radar(payload) if include_live_quotes else payload
