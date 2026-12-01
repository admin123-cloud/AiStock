# -*- coding: utf-8 -*-
"""AR3 v3.0 唯一权威每日持仓 Diff 调仓编译器 + 批量 L2 预填派发 + 影子对账引擎。

核心设计原则：
1. 默认精准锁定主力单账号 ct1曾（account_id='acct1'），严格按该账号真实总资产、可用现金与真实持仓计算，
   绝不混入其他账号资金；
2. 物理单账户零杠杆（总目标仓位 <= 100%）、先卖后买现金守恒（留 1% 佣金/滑点缓冲）；
3. 所有买卖股数精确向下取整为 100 股整数倍（清仓零股除外），同时区分「现有现金立即可买股数」与「卖后总计应买股数」；
4. 统一输出标准 OrderIntent 协议：当前默认走 AiStock_G3_PrefillBridge（严格 prefill_only + allow_submit=False），
   预留 MiniQMT xtquant.xttrader 内存直连适配器字段供后续能力演练；
5. 自动落盘每日计划单至 runtime/ar3_execution_plans/，盘后与真实成交回执做 Shadow Ledger 滑点与完成率对账。
"""
from __future__ import annotations

import json
import math
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from services.broker.broker_accounts import get_accounts_overview
from services.g3.fill_autosync import dispatch_prefill_order
from services.g3.order_prefill import (
    AR3_CROSS_ASSET_ETF_WHITELIST,
    DEFAULT_MAX_ORDER_AMOUNT,
    evaluate_and_build_prefill_draft,
)
from services.mining.ar3_dual_core_live import build_ar3_dual_core_radar
from services.mining.panic_rebound_monitor import (
    PANIC_MAX_LOT_YUAN,
    PANIC_SLOT_FLEX_MULT,
    allocate_panic_ab_pooled_flex,
)
from services.trading.t_daily_plan import fetch_batch_live_quotes, load_intraday_executions
from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_PRIMARY_ACCOUNT_ID = "acct1"  # 广发证券-曾* (ct1曾)
MIN_REBALANCE_GAP_YUAN = 1800.0  # 小于 1800 元的微小差额不折腾换手
CASH_SAFETY_BUFFER = 0.99  # 买单预留 1% 费用与滑点缓冲
SMOOTH_MAX_SELL_PCT_PER_DAY = 30.0  # AR1 平稳减仓步长上限：单日 <= 30% 总资产


def _plans_dir(base_dir: Optional[Path] = None) -> Path:
    p = base_dir or runtime_path("ar3_execution_plans")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _floor_lot(shares: float, code6: Optional[str] = None) -> int:
    if code6 and str(code6).startswith("688"):
        return int(math.floor(shares)) if shares >= 200 else 0
    if shares < 100:
        return 0
    return int(math.floor(shares / 100.0) * 100)


def _is_etf_code(code6: str) -> bool:
    return code6 in AR3_CROSS_ASSET_ETF_WHITELIST or code6.startswith(("51", "56", "58", "159"))


def _round_px(px: float, is_etf: bool) -> float:
    return round(float(px), 3 if is_etf else 2)


_CANONICAL_NAME_CACHE: dict[str, str] = {}


def _needs_name_fix(name: str, code6: str) -> bool:
    s = str(name or "").strip()
    if not s or s == code6 or len(s) < 2:
        return True
    if any(ch in s for ch in (":", "：", "?", "|")):
        return True
    return False


def _resolve_canonical_names(codes: Sequence[str]) -> dict[str, str]:
    """从本地 ClickHouse 证券主表与 ETF 白名单补齐标准中文名，纠正券商 OCR 错字（如 000711 '三:' -> '京蓝科技'）。"""
    wanted = sorted({str(c).split(".")[0].strip().zfill(6) for c in codes if str(c).strip()})
    missing = [c for c in wanted if c not in _CANONICAL_NAME_CACHE]
    if missing:
        try:
            from services.mining.ar3_dual_core_live import CORE_ETF_META

            for code6, meta in CORE_ETF_META.items():
                if meta.get("name"):
                    _CANONICAL_NAME_CACHE[str(code6).zfill(6)] = str(meta["name"])
        except Exception:
            pass
        still_missing = [c for c in missing if c not in _CANONICAL_NAME_CACHE]
        if still_missing:
            try:
                from utils.kline.market_warehouse import clickhouse_client

                in_list = ",".join(f"'{c}'" for c in still_missing)
                with clickhouse_client() as ch:
                    res = ch.query(
                        f"SELECT substring(code, 1, 6) AS code6, any(name) AS name "
                        f"FROM stock.stocks WHERE substring(code, 1, 6) IN ({in_list}) GROUP BY code6"
                    )
                    for row in (res.result_rows or []):
                        c6 = str(row[0] or "").zfill(6)
                        nm = str(row[1] or "").strip()
                        if c6 and nm:
                            _CANONICAL_NAME_CACHE[c6] = nm
            except Exception:
                pass
    return {c: _CANONICAL_NAME_CACHE[c] for c in wanted if c in _CANONICAL_NAME_CACHE}


def _compute_buy_price_bounds(
    *,
    ref_price: float,
    is_etf: bool,
    entry_rule: str,
    ma20: Optional[float] = None,
    ma10: Optional[float] = None,
    live_price: Optional[float] = None,
) -> dict[str, Any]:
    """计算买单「跌破放弃买入下限」与「不追高上限」及当前价格区间状态。"""
    ref = float(ref_price or 0.0)
    if ref <= 0:
        return {
            "min_buy_price": None,
            "min_buy_reason": "",
            "max_buy_price": None,
            "max_buy_reason": "",
            "buy_price_status": "ok",
        }
    rule = str(entry_rule or ("trend_above_ma20" if is_etf else "offensive_ab_blend"))
    if rule == "trend_above_ma20":
        min_px = _round_px(ma20 if (ma20 and ma20 > 0) else ref * 0.98, True)
        min_reason = "MA20 参考线（T-1收盘已确认，盘中毛刺不硬拦截）"
        max_px = _round_px(ref * 1.015, True)
        max_reason = "涨超 +1.5% 不追高"
    elif rule in ("panic_30m_ab_blend", "panic_rebound_etf"):
        min_px = _round_px(ref * 0.97, is_etf)
        min_reason = "回撤超 -3% 放弃买入"
        max_px = _round_px(ref * 1.03, is_etf)
        max_reason = "涨超 +3% 不追高"
    else:
        ma10_floor = float(ma10) * 0.98 if (ma10 and float(ma10) > 0) else 0.0
        min_px = _round_px(max(ma10_floor, ref * 0.96), False)
        min_reason = "跌破 MA10/回撤 -4% 放弃买入"
        max_px = _round_px(ref * 1.03, False)
        max_reason = "涨超 +3% 不追高"

    eff_px = float(live_price) if (live_price and float(live_price) > 0) else ref
    if eff_px < min_px:
        status = "below_min"
    elif eff_px > max_px:
        status = "above_max"
    else:
        status = "ok"
    return {
        "min_buy_price": min_px,
        "min_buy_reason": min_reason,
        "max_buy_price": max_px,
        "max_buy_reason": max_reason,
        "buy_price_status": status,
    }


def _parse_snapshot_bj(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    except ValueError:
        return None


def _extract_account_snapshot(
    overview: Mapping[str, Any],
    account_id: str = DEFAULT_PRIMARY_ACCOUNT_ID,
    *,
    today_str: Optional[str] = None,
) -> dict[str, Any]:
    """从双账号采集结果中精准提取目标单账号（默认 acct1 / ct1曾）的资金与持仓。

    跨交易日 T+1 自动解冻规则：
    若券商快照采集日期（北京时间）早于今日交易日（`snapshot_date_bj < today_str`），
    昨日快照里尚未清算的 `available_quantity=0` 在今日已自动解冻为可卖（仅保留今日手工核销新买入的 `today_locked_shares` 锁仓）。
    """
    eff_today = today_str or datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    accounts = overview.get("accounts") or []
    chosen: Optional[Mapping[str, Any]] = None
    available_accounts: list[dict[str, Any]] = []
    for a in accounts:
        if not isinstance(a, Mapping):
            continue
        aid = str(a.get("account_id") or "")
        lbl = str(a.get("label") or aid)
        funds = a.get("funds") if isinstance(a.get("funds"), Mapping) else {}
        available_accounts.append({
            "account_id": aid,
            "label": lbl,
            "total_assets": funds.get("total_assets"),
            "available_cash": funds.get("available"),
            "market_value": funds.get("market_value"),
            "holdings_count": len(a.get("holdings") or []),
        })
        if aid == account_id:
            chosen = a

    if chosen is None and accounts:
        chosen = accounts[0]
        account_id = str(chosen.get("account_id") or account_id)

    if chosen is None:
        return {
            "account_id": account_id,
            "label": "未检测到账户快照",
            "available": False,
            "total_assets": 0.0,
            "available_cash": 0.0,
            "market_value": 0.0,
            "position_pct": 0.0,
            "holdings": [],
            "fills": [],
            "available_accounts": available_accounts,
            "snapshot_at": None,
            "snapshot_at_bj": None,
            "snapshot_stale_prev_day": False,
            "t1_inferred_unlocked_count": 0,
        }

    snap_dt_bj = _parse_snapshot_bj(chosen.get("generated_at"))
    snap_date_bj = snap_dt_bj.strftime("%Y-%m-%d") if snap_dt_bj is not None else None
    snapshot_stale_prev_day = bool(snap_date_bj and snap_date_bj < eff_today)
    t1_inferred_unlocked_count = 0

    funds = chosen.get("funds") if isinstance(chosen.get("funds"), Mapping) else {}
    holdings_out: list[dict[str, Any]] = []
    computed_mv = 0.0
    for h in chosen.get("holdings") or []:
        code6 = str(h.get("code") or "").split(".")[0].strip().zfill(6)
        if not code6 or code6 == "000000":
            continue
        qty = int(float(h.get("quantity") or h.get("shares") or h.get("qty") or 0))
        if qty <= 0:
            continue
        raw_avail = int(float(h.get("available_quantity") if h.get("available_quantity") is not None else qty))
        today_locked = max(0, int(float(h.get("today_locked_shares") or 0)))
        inferred_unlocked = False
        if snapshot_stale_prev_day:
            # 昨日（或更早）收盘快照的持仓在今日已完成清算解冻，仅扣减今日新买入的 T+1 锁仓股数
            eff_avail = max(raw_avail, max(0, qty - today_locked))
            if eff_avail > raw_avail:
                inferred_unlocked = True
                t1_inferred_unlocked_count += 1
        else:
            eff_avail = raw_avail
        px = float(h.get("current_price") or h.get("price") or 0.0)
        cost = float(h.get("cost_price") or 0.0)
        mv = float(h.get("market_value") or 0.0)
        if mv <= 0 and px > 0:
            mv = round(px * qty, 2)
        computed_mv += mv
        pnl_pct = round((px / cost - 1.0) * 100.0, 2) if (px > 0 and cost > 0) else None
        holdings_out.append({
            "code": code6,
            "name": str(h.get("name") or code6),
            "shares": qty,
            "available_shares": max(0, min(qty, eff_avail)),
            "raw_available_shares": max(0, min(qty, raw_avail)),
            "t1_inferred_unlocked": inferred_unlocked,
            "current_price": px,
            "cost_price": cost,
            "market_value": round(mv, 2),
            "profit_pct": pnl_pct,
            "is_etf": _is_etf_code(code6),
        })

    avail_cash = float(funds.get("available") or 0.0)
    mv_total = float(funds.get("market_value") or computed_mv)
    total_assets = float(funds.get("total_assets") or (avail_cash + mv_total))
    pos_pct = round((mv_total / total_assets) * 100.0, 1) if total_assets > 0 else 0.0

    return {
        "account_id": str(chosen.get("account_id") or account_id),
        "label": str(chosen.get("label") or account_id),
        "available": True,
        "total_assets": round(total_assets, 2),
        "available_cash": round(avail_cash, 2),
        "market_value": round(mv_total, 2),
        "position_pct": pos_pct,
        "holdings": holdings_out,
        "fills": list(chosen.get("fills") or []),
        "available_accounts": available_accounts,
        "snapshot_at": chosen.get("generated_at"),
        "snapshot_at_bj": snap_dt_bj.strftime("%Y-%m-%d %H:%M:%S") if snap_dt_bj else None,
        "snapshot_stale_prev_day": snapshot_stale_prev_day,
        "t1_inferred_unlocked_count": t1_inferred_unlocked_count,
    }


def _split_l2_suborders(
    *,
    code: str,
    name: str,
    side: str,
    price: float,
    total_shares: int,
    max_order_amount: float = DEFAULT_MAX_ORDER_AMOUNT,
) -> list[dict[str, Any]]:
    """若单笔委托超过 L2 单笔金额上限，自动拆分为合规的 100 股整数倍子单。"""
    if total_shares <= 0 or price <= 0:
        return []
    if total_shares * price <= max_order_amount:
        return [{
            "code": code,
            "name": name,
            "side": side,
            "price": price,
            "shares": total_shares,
            "est_amount": round(total_shares * price, 2),
        }]
    max_lots = _floor_lot((max_order_amount * 0.98) / price)
    if max_lots < 100:
        max_lots = 100
    suborders: list[dict[str, Any]] = []
    rem = total_shares
    while rem >= 100:
        chunk = min(rem, max_lots)
        chunk = _floor_lot(chunk) if rem > max_lots else rem
        if chunk <= 0:
            break
        suborders.append({
            "code": code,
            "name": name,
            "side": side,
            "price": price,
            "shares": chunk,
            "est_amount": round(chunk * price, 2),
        })
        rem -= chunk
        if len(suborders) >= 8:
            break
    return suborders


def compile_ar3_rebalance_plan(
    *,
    market_gate: Mapping[str, Any],
    panic_signal: Optional[Mapping[str, Any]] = None,
    account_id: str = DEFAULT_PRIMARY_ACCOUNT_ID,
    smooth_step: bool = True,
    persist: bool = True,
    accounts_overview: Optional[Mapping[str, Any]] = None,
    ar3_radar: Optional[Mapping[str, Any]] = None,
    base_dir: Optional[Path] = None,
    panic_campaign_dir: Optional[Path] = None,
    now_bj: Optional[datetime] = None,
    fetch_panic_15m: Optional[bool] = None,
) -> dict[str, Any]:
    """编译唯一权威「AR3 v3.0 今日精确买卖调仓单（主力单账号 ct1曾）」。"""
    now = now_bj or datetime.now(BJ_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ_TZ)
    today_str = now.strftime("%Y-%m-%d")
    ymd = now.strftime("%Y%m%d")

    if accounts_overview is not None:
        overview = accounts_overview
    else:
        overview = get_accounts_overview()
        if account_id == DEFAULT_PRIMARY_ACCOUNT_ID:
            try:
                from services.g3.acct1_intraday_advisor import apply_manual_fills_overlay

                overview, _ = apply_manual_fills_overlay(overview, today_str)
            except Exception:
                pass
    acct = _extract_account_snapshot(overview, account_id=account_id, today_str=today_str)
    # 纠正券商 OCR 错字（如 000711 '三:' -> '京蓝科技'）
    need_fix_codes = [h["code"] for h in acct["holdings"] if _needs_name_fix(h.get("name", ""), h["code"])]
    if need_fix_codes:
        canon_map = _resolve_canonical_names(need_fix_codes)
        for h in acct["holdings"]:
            if h["code"] in canon_map and _needs_name_fix(h.get("name", ""), h["code"]):
                h["name"] = canon_map[h["code"]]
    radar = (
        dict(ar3_radar)
        if ar3_radar is not None
        else build_ar3_dual_core_radar(market_gate=market_gate, panic_signal=panic_signal)
    )

    cfg = radar.get("config") or {}
    etf_radar = radar.get("etf_radar") or {}
    stock_radar = radar.get("stock_radar") or {}
    regime = str(radar.get("regime") or market_gate.get("regime") or "defensive")
    is_offensive = bool(radar.get("is_offensive"))
    # 检测副号纯 ETF 镜像策略（如 acct2 方案 A：AR4.7_ETF_ONLY_MIRROR，硬锁零个股、100% 跟随 AR4.7 ETF 池）
    is_etf_only_mirror = False
    if acct["account_id"] == "acct2":
        is_etf_only_mirror = True
        try:
            p2 = runtime_path("acct2_managed") / "ar46_etf_policy.json"
            if p2.is_file():
                p2_doc = json.loads(p2.read_text(encoding="utf-8-sig"))
                if isinstance(p2_doc, dict):
                    if "etf_only_mirror" in p2_doc:
                        is_etf_only_mirror = bool(p2_doc.get("etf_only_mirror"))
                    elif p2_doc.get("strategy_mode"):
                        is_etf_only_mirror = str(p2_doc.get("strategy_mode")).upper().endswith("_ETF_ONLY_MIRROR")
        except Exception:
            pass
    is_panic_ab_active = bool(stock_radar.get("is_panic_ab_active")) and not is_offensive and not is_etf_only_mirror
    max_slots = int(cfg.get("max_slots") or 4)
    raw_eff_cap = cfg.get("effective_stock_budget_cap_pct")
    base_stock_cap = float(raw_eff_cap if raw_eff_cap is not None else (cfg.get("stock_budget_cap_pct") or 50))
    if is_etf_only_mirror:
        stock_cap_pct = 0.0
    else:
        stock_cap_pct = float(stock_radar.get("stock_budget_active_pct") or 50.0) if is_panic_ab_active else base_stock_cap
    slot_w_pct = stock_cap_pct / max(1, max_slots)

    total_assets = float(acct["total_assets"])
    avail_cash = float(acct["available_cash"])
    holdings_by_code = {h["code"]: h for h in acct["holdings"]}

    # 预先拉取当前持仓实时行情，供活跃冰点战役 B 档止损/追踪止盈及实时浮盈即时评估
    holding_live_quotes: dict[str, dict[str, Any]] = {}
    try:
        if holdings_by_code:
            holding_live_quotes = fetch_batch_live_quotes(sorted(holdings_by_code.keys()))
    except Exception:
        holding_live_quotes = {}

    # 用实时盘口价同步校准持仓现价、市值与浮盈比例，杜绝页面同表左列显示旧快照浮盈、右列显示实时浮盈的割裂
    if holding_live_quotes:
        refreshed_mv = 0.0
        any_live_updated = False
        for h in acct["holdings"]:
            q_live = holding_live_quotes.get(h["code"]) or {}
            lp = float(q_live.get("price") or 0.0)
            if lp > 0:
                h["current_price"] = round(lp, 3 if h["is_etf"] else 2)
                h["market_value"] = round(h["shares"] * lp, 2)
                if h["cost_price"] and float(h["cost_price"]) > 0:
                    h["profit_pct"] = round((lp / float(h["cost_price"]) - 1.0) * 100.0, 2)
                any_live_updated = True
            refreshed_mv += float(h.get("market_value") or 0.0)
        if any_live_updated:
            acct["market_value"] = round(refreshed_mv, 2)
            total_assets = round(refreshed_mv + avail_cash, 2)
            acct["total_assets"] = total_assets
            acct["position_pct"] = round((refreshed_mv / total_assets) * 100.0, 1) if total_assets > 0 else 0.0

    _b_src_gate = ((market_gate.get("sources") or {}).get("breadth") or {}) if isinstance(market_gate, Mapping) else {}
    try:
        _breadth_val: Optional[float] = (
            float(_b_src_gate["above_ma20_pct"]) if _b_src_gate.get("above_ma20_pct") is not None else None
        )
    except (TypeError, ValueError):
        _breadth_val = None

    panic_campaign: dict[str, Any] = {
        "active": False,
        "in_cooldown": False,
        "held_days": 0,
        "max_hold_days": 5,
        "cooldown_days": 6,
        "entry_date": None,
        "exit_deadline_date": None,
        "cooldown_until_date": None,
        "positions": {},
        "compliant_hold_codes": [],
        "exit_signals": {},
        "summary": None,
    }
    # 仅在读取真实实盘账户（accounts_overview is None）或显式指定 panic_campaign_dir 时加载生产冰点战役档案，
    # 避免外部传入模拟 accounts_overview 的单测/推演误读宿主机实盘战役状态
    if acct["account_id"] == DEFAULT_PRIMARY_ACCOUNT_ID and not is_offensive and (
        panic_campaign_dir is not None or accounts_overview is None
    ):
        try:
            from services.g3.panic_campaign import (
                evaluate_panic_campaign_state,
                fetch_panic_15m_bars,
                load_active_panic_campaign,
            )

            holding_px_map = {
                c6: float((holding_live_quotes.get(c6) or {}).get("price") or h["current_price"] or 0.0)
                for c6, h in holdings_by_code.items()
            }
            bars_15m_map = None
            should_fetch_15m = (accounts_overview is None) if fetch_panic_15m is None else bool(fetch_panic_15m)
            if should_fetch_15m:
                # 生产实盘统一拉取活跃冰点持仓的真实 15m 已闭合 K 线（严格对齐回测基线 A0_Orig_15mClose）；
                # 隔离单测传入模拟 accounts_overview 或显式 fetch_panic_15m=False 时不访问外网。
                camp_doc = load_active_panic_campaign(base_dir=panic_campaign_dir)
                camp_pos = (camp_doc or {}).get("positions") if isinstance(camp_doc, Mapping) else None
                if isinstance(camp_pos, Mapping) and camp_pos:
                    held_camp_codes = [
                        str(rc).split(".")[0].strip().zfill(6)
                        for rc in camp_pos.keys()
                        if str(rc).split(".")[0].strip().zfill(6) in holdings_by_code
                    ]
                    if held_camp_codes:
                        bars_15m_map = fetch_panic_15m_bars(held_camp_codes, now_bj=now)
            panic_campaign = evaluate_panic_campaign_state(
                holdings=acct["holdings"],
                live_prices=holding_px_map,
                breadth_pct=_breadth_val,
                now_bj=now,
                account_id=acct["account_id"],
                base_dir=panic_campaign_dir,
                persist_updates=bool(persist),
                bars_15m_by_code=bars_15m_map,
            )
        except Exception:
            pass

    panic_positions_map: dict[str, dict[str, Any]] = dict(panic_campaign.get("positions") or {})
    panic_exit_map: dict[str, dict[str, Any]] = dict(panic_campaign.get("exit_signals") or {})
    panic_in_cooldown = bool(panic_campaign.get("in_cooldown"))

    # 0B. 评估 AR4.8 进攻期个股趋势持仓账本（严格对齐 simulate_ar45_physical：不因掉出买点池而换股，
    # 仅按日收盘 -10% 硬止损 / -10% 峰值追踪 / 防守切仓 / ERP<5% / 满 60 日退出；balanced 仅停开新仓不强清旧股）
    offensive_positions: dict[str, Any] = {"active": False, "positions": {}, "hold_codes": [], "exit_signals": {}}
    if acct["account_id"] == DEFAULT_PRIMARY_ACCOUNT_ID and (
        panic_campaign_dir is not None or accounts_overview is None
    ):
        try:
            from services.g3.offensive_positions import (
                evaluate_offensive_positions_state,
                fetch_offensive_daily_closes,
                load_offensive_positions,
            )

            holding_px_map_off = {
                c6: float((holding_live_quotes.get(c6) or {}).get("price") or h["current_price"] or 0.0)
                for c6, h in holdings_by_code.items()
            }
            macro_dash = radar.get("macro_dashboard") if isinstance(radar.get("macro_dashboard"), Mapping) else {}
            raw_erp = macro_dash.get("erp_pct")
            erp_val: Optional[float] = float(raw_erp) if raw_erp is not None else None
            cand_codes_off = [
                str(c.get("code") or "").split(".")[0].zfill(6)
                for c in (stock_radar.get("f2a_candidates") or []) + (stock_radar.get("f3a_candidates") or [])
                if isinstance(c, Mapping) and c.get("code")
            ]
            daily_closes_map = None
            should_fetch_daily = (accounts_overview is None) if fetch_panic_15m is None else bool(fetch_panic_15m)
            if should_fetch_daily:
                off_doc = load_offensive_positions(base_dir=panic_campaign_dir)
                open_off = {
                    str(rc).split(".")[0].zfill(6): str(pv.get("entry_date") or today_str)[:10]
                    for rc, pv in (off_doc.get("positions") or {}).items()
                    if isinstance(pv, Mapping)
                    and pv.get("status") == "open"
                    and str(rc).split(".")[0].zfill(6) in holdings_by_code
                }
                if open_off:
                    min_ed = min(open_off.values())
                    max_td = today_str if now.time() >= dt_time(15, 5) else (now - timedelta(days=1)).strftime("%Y-%m-%d")
                    daily_closes_map = fetch_offensive_daily_closes(
                        list(open_off.keys()),
                        since_date=min_ed,
                        max_trade_date=max_td,
                    )
            offensive_positions = evaluate_offensive_positions_state(
                holdings=acct["holdings"],
                live_prices=holding_px_map_off,
                regime=regime,
                erp_pct=erp_val,
                candidate_pool_codes=cand_codes_off,
                excluded_codes=list(panic_positions_map.keys()),
                now_bj=now,
                account_id=acct["account_id"],
                base_dir=panic_campaign_dir,
                persist_updates=bool(persist),
                daily_closes_by_code=daily_closes_map,
            )
        except Exception:
            pass

    offensive_positions_map: dict[str, dict[str, Any]] = dict(offensive_positions.get("positions") or {})
    offensive_exit_map: dict[str, dict[str, Any]] = dict(offensive_positions.get("exit_signals") or {})

    # 1. 构建 AR4.8 物理单账户目标权重表（总和硬锁死 <= 100.0%）
    target_map: dict[str, dict[str, Any]] = {}
    stock_used_pct = 0.0
    off_slots_used = 0
    off_kept_inds: set[str] = set()

    # 1A. 若存在未结束的 AR4.8 冰点战役（T0~T0+5）且未触发 B 档退出，合规冰点真龙归入策略预期内保留槽位
    if panic_campaign.get("active") and not is_offensive and total_assets > 0:
        for c6 in panic_campaign.get("compliant_hold_codes") or []:
            h = holdings_by_code.get(c6)
            p_info = panic_positions_map.get(c6)
            if not h or not p_info:
                continue
            live_px = float(p_info.get("live_price") or h["current_price"] or 0.0)
            cur_mv_h = (h["shares"] * live_px) if live_px > 0 else float(h.get("market_value") or 0.0)
            kept_w = round(cur_mv_h / total_assets * 100.0, 2)
            target_map[c6] = {
                "code": c6,
                "name": h["name"],
                "asset_kind": "stock",
                "entry_rule": "panic_btier_hold",
                "target_weight_pct": kept_w,
                "ref_price": live_px,
                "stop_loss_price": p_info.get("stop_loss_price"),
                "trail_arm_price": p_info.get("trail_arm_price"),
                "trail_stop_price": p_info.get("trail_stop_price"),
                "reason": (
                    f"AR4.8 冰点真龙 B 档持有（T+{p_info['held_days']}/{p_info['max_hold_days']} · "
                    f"硬止损 ¥{p_info['stop_loss_price']} · 追踪激活 ¥{p_info['trail_arm_price']} · 最晚 {p_info['exit_deadline_date']}）"
                ),
                "source_label": f"冰点战役 T+{p_info['held_days']}/{p_info['max_hold_days']}",
                "notice_date": p_info.get("entry_date"),
                "net_profit_yoy_pct": None,
                "qdii_notice": None,
            }
            stock_used_pct += kept_w

    # 1B. 进攻期趋势持仓保留（含 balanced 平衡期不强清旧股，严防因涨超买点区间掉出 F2A/F3A 榜而被提前洗出）
    if offensive_positions.get("hold_codes") and total_assets > 0:
        for c6 in offensive_positions.get("hold_codes") or []:
            if c6 in target_map:
                continue
            h = holdings_by_code.get(c6)
            o_info = offensive_positions_map.get(c6)
            if not h or not o_info:
                continue
            live_px = float(o_info.get("live_price") or h["current_price"] or 0.0)
            cur_mv_h = (h["shares"] * live_px) if live_px > 0 else float(h.get("market_value") or 0.0)
            kept_w = round(cur_mv_h / total_assets * 100.0, 2)
            target_map[c6] = {
                "code": c6,
                "name": h["name"],
                "asset_kind": "stock",
                "entry_rule": "offensive_trend_hold",
                "target_weight_pct": kept_w,
                "ref_price": live_px,
                "stop_loss_price": o_info.get("stop_loss_price"),
                "trail_stop_price": o_info.get("trail_stop_price"),
                "reason": (
                    f"AR4.8 进攻趋势死拿（第 {o_info['days_held']}/{o_info['max_hold_days']} 日 · "
                    f"日收峰值 ¥{o_info['peak_close']} · -10%追踪止盈 ¥{o_info['trail_stop_price']}）"
                ),
                "source_label": f"进攻趋势持仓({o_info['days_held']}d)",
                "notice_date": o_info.get("entry_date"),
                "net_profit_yoy_pct": None,
                "qdii_notice": None,
            }
            stock_used_pct += kept_w
            off_slots_used += 1

    # 冷却锁 i+6 期内（panic_in_cooldown 且非主升进攻期）严禁新开/补买/换股个股槽位
    allow_stock_new_entries = is_offensive or (is_panic_ab_active and not panic_in_cooldown)
    if allow_stock_new_entries and stock_cap_pct > 0 and stock_radar.get("available"):
        # 防频繁换手：若现有持仓已在 F2A/F3A 候选池内且未触发硬止损/追踪退出，优先保留槽位
        hard_stop_thr = -6.0 if is_panic_ab_active else -10.0
        stop_mult = 0.94 if is_panic_ab_active else 0.90
        f2a_pool = {c["code"]: c for c in (stock_radar.get("f2a_candidates") or [])}
        f3a_pool = {c["code"]: c for c in (stock_radar.get("f3a_candidates") or [])}
        all_pool = {**f3a_pool, **f2a_pool}
        kept_inds: set[str] = set(off_kept_inds)
        slots_taken = off_slots_used

        kept_codes: set[str] = set(c for c in target_map.keys() if target_map[c].get("asset_kind") == "stock")
        kept_spent_yuan = 0.0
        for h in acct["holdings"]:
            if h["is_etf"]:
                continue
            if h["code"] in target_map or h["code"] in offensive_exit_map:
                continue
            cand = all_pool.get(h["code"])
            if cand and (h["profit_pct"] is None or h["profit_pct"] > hard_stop_thr) and slots_taken < max_slots:
                cur_mv_h = float(h.get("market_value") or (h["shares"] * float(cand["close"])))
                kept_w = round(cur_mv_h / total_assets * 100.0, 2) if (is_panic_ab_active and total_assets > 0) else round(slot_w_pct, 2)
                target_map[h["code"]] = {
                    "code": h["code"],
                    "name": cand["name"],
                    "asset_kind": "stock",
                    "entry_rule": "panic_30m_ab_blend" if is_panic_ab_active else "offensive_ab_blend",
                    "target_weight_pct": kept_w,
                    "ref_price": float(cand["close"]),
                    "stop_loss_price": round(float(cand["close"]) * stop_mult, 2),
                    "reason": (
                        f"AR4.8 冰点真龙持仓保留（逐票-6%止损/+5%后-3.5%追踪/≤5日）"
                        if is_panic_ab_active
                        else f"已在持仓且仍在 {cand['source_label']} 池内（防换手保留槽位）"
                    ),
                    "source_label": cand["source_label"],
                    "notice_date": cand.get("notice_date"),
                    "net_profit_yoy_pct": cand.get("net_profit_yoy_pct"),
                    "qdii_notice": None,
                }
                kept_codes.add(h["code"])
                kept_spent_yuan += cur_mv_h
                if cand.get("industry") and cand["industry"] != "未分类":
                    kept_inds.add(str(cand["industry"]))
                slots_taken += 1
                stock_used_pct += kept_w

        from services.g3.ai_screening import (
            evaluate_buy_risk_gate,
            load_recent_st_alias_map,
            load_saved_screening,
        )

        _saved_sc_doc = load_saved_screening()
        _recent_st_map = load_recent_st_alias_map()

        def _gate_stock_buy(cand_obj: Mapping[str, Any]) -> dict[str, Any]:
            c6_g = str(cand_obj.get("code") or "").split(".")[0].zfill(6)
            return evaluate_buy_risk_gate(
                c6_g,
                name=str(cand_obj.get("name") or c6_g),
                is_etf=False,
                saved_doc=_saved_sc_doc,
                recent_st_map=_recent_st_map,
            )

        if is_panic_ab_active and total_assets > 0:
            # AR4.7 冰点 30m 固化执行层：4 槽池化弹性整手分配（pooled_flex 1.25x + 自适应单手门槛 ≤1.8万，名义总仓严守 50%）
            # 按买单 0.2% 溢价限价测算整手，确保后续下限价单不因 +0.2% 缓冲掉手；同时二次校验 AI 排雷严格版硬门禁
            flex_cands = []
            for cand in stock_radar.get("exec_queue") or []:
                cl_c = float(cand.get("close") or 0.0)
                if cl_c <= 0:
                    continue
                if cand.get("ai_hard_blocked") or _gate_stock_buy(cand)["hard_blocked"]:
                    continue
                lim_c = _round_px(cl_c * 1.002, False)
                flex_cands.append({**dict(cand), "price": lim_c})
            alloc = allocate_panic_ab_pooled_flex(
                flex_cands,
                total_assets=total_assets,
                target_weight_pct=stock_cap_pct,
                max_slots=max_slots,
                flex_mult=PANIC_SLOT_FLEX_MULT,
                max_lot_yuan_floor=PANIC_MAX_LOT_YUAN,
                existing_codes=kept_codes,
                existing_industries=kept_inds,
                existing_spent_yuan=kept_spent_yuan,
            )
            for row in alloc["picked"]:
                cand = row["raw"]
                c6 = str(row["code"])
                cl_c = float(cand["close"])
                alloc_w = float(row["allocated_weight_pct"])
                ai_g = _gate_stock_buy(cand)
                target_map[c6] = {
                    "code": c6,
                    "name": cand["name"],
                    "asset_kind": "stock",
                    "entry_rule": "panic_30m_ab_blend",
                    "target_weight_pct": alloc_w,
                    "ref_price": cl_c,
                    "stop_loss_price": round(cl_c * stop_mult, 2),
                    "reason": (
                        f"AR4.8 冰点 30m 真龙第 {slots_taken + 1} 槽（pooled_flex 1.25x弹性 · 约{row['suggested_shares']}股 · "
                        f"逐票-6%止损/+5%后-3.5%追踪/≤5日 · 净利+{cand.get('net_profit_yoy_pct')}%）"
                    ),
                    "source_label": cand["source_label"],
                    "notice_date": cand.get("notice_date"),
                    "net_profit_yoy_pct": cand.get("net_profit_yoy_pct"),
                    "qdii_notice": None,
                    "ai_risk_light": ai_g["risk_light"],
                    "ai_catalyst_score": ai_g["catalyst_score"],
                    "ai_risk_warning": ai_g["reason"] if ai_g["buy_action"] in ("demote_warn", "unscreened_warn") else None,
                }
                slots_taken += 1
                stock_used_pct += alloc_w
        else:
            for cand in stock_radar.get("exec_queue") or []:
                if slots_taken >= max_slots:
                    break
                c6 = str(cand["code"])
                ind = str(cand.get("industry") or "未分类")
                if c6 in target_map:
                    continue
                if ind != "未分类" and ind in kept_inds:
                    continue
                if is_panic_ab_active and cand.get("executable_10w") is False:
                    continue
                ai_g = _gate_stock_buy(cand)
                if cand.get("ai_hard_blocked") or ai_g["hard_blocked"]:
                    continue
                cl_c = float(cand["close"])
                target_map[c6] = {
                    "code": c6,
                    "name": cand["name"],
                    "asset_kind": "stock",
                    "entry_rule": "panic_30m_ab_blend" if is_panic_ab_active else "offensive_ab_blend",
                    "target_weight_pct": round(slot_w_pct, 2),
                    "ref_price": cl_c,
                    "stop_loss_price": round(cl_c * stop_mult, 2) if is_panic_ab_active else float(cand["stop_loss_price"]),
                    "reason": (
                        f"AR4.8 冰点 30m 真龙第 {slots_taken + 1} 槽（10万可执行 · 逐票-6%止损/+5%后-3.5%追踪/≤5日 · 净利+{cand.get('net_profit_yoy_pct')}%）"
                        if is_panic_ab_active
                        else f"{cand['source_label']} 优先第 {slots_taken + 1} 槽（公告 {cand.get('notice_date')} · 净利+{cand.get('net_profit_yoy_pct')}%）"
                    ),
                    "source_label": cand["source_label"],
                    "notice_date": cand.get("notice_date"),
                    "net_profit_yoy_pct": cand.get("net_profit_yoy_pct"),
                    "qdii_notice": None,
                    "ai_risk_light": ai_g["risk_light"],
                    "ai_catalyst_score": ai_g["catalyst_score"],
                    "ai_risk_warning": ai_g["reason"] if ai_g["buy_action"] in ("demote_warn", "unscreened_warn") else None,
                }
                if ind != "未分类":
                    kept_inds.add(ind)
                slots_taken += 1
                stock_used_pct += slot_w_pct

    # 剩余全部预算（含股票未满槽闲置现金 + 非进攻期 100%）分配给跨资产 ETF 目标篮子
    etf_budget_pct = max(0.0, 100.0 - stock_used_pct)
    etf_targets = etf_radar.get("targets") or []
    # 2026-11-30 AR4.8 全周期 ETF 5日轮动锁（含进攻宽基 & 防守跨资产，自动续锁）：
    # 严格对齐 simulate_ar45_physical(rebal_every=5)：
    # ① 5日冰点战役活跃期内冻结现有防守底仓；
    # ② 距上次 ETF 调仓未满 5 个交易日且大盘周期未切换时，锁定现有同类持仓 ETF 不提前换手；
    # ③ 满 5 个交易日或周期切换重评后，自动原子续写 etf_rebal_lock.json，杜绝到期后退回天天重算。
    frozen_etf_weights: dict[str, float] = {}
    etf_rebal_locked = False
    etf_lock_reason = ""
    etf_lock_next_date: Optional[str] = None
    etf_univ_by_code = {str(u.get("code") or "").zfill(6): u for u in (etf_radar.get("universe") or []) if isinstance(u, Mapping)}
    _etf_lock_fp: Optional[Path] = None
    _etf_lock_rebal_every = 5
    _etf_lock_needs_renew = False

    if total_assets > 0:
        if (not is_offensive) and panic_campaign.get("active"):
            etf_rebal_locked = True
            etf_lock_next_date = str(panic_campaign.get("exit_deadline_date") or "") or None
            etf_lock_reason = f"AR4.8 冰点战役 T+{int(panic_campaign.get('held_days') or 0)}/{int(panic_campaign.get('max_hold_days') or 5)} 期间冻结现有防守底仓，待战役结束统一重评"
        elif acct["account_id"] == DEFAULT_PRIMARY_ACCOUNT_ID and (panic_campaign_dir is not None or accounts_overview is None):
            try:
                from services.g3.panic_campaign import add_trading_days, count_trading_days_between

                lock_dir = Path(panic_campaign_dir) if panic_campaign_dir is not None else runtime_path("acct1_advisor")
                _etf_lock_fp = lock_dir / "etf_rebal_lock.json"
                if _etf_lock_fp.is_file():
                    l_doc = json.loads(_etf_lock_fp.read_text(encoding="utf-8-sig"))
                    last_dt = str(l_doc.get("last_rebal_date") or "").strip()[:10]
                    locked_reg = str(l_doc.get("locked_regime") or "").strip()
                    _etf_lock_rebal_every = max(1, int(l_doc.get("rebal_every_days") or 5))
                    if last_dt and (not locked_reg or locked_reg == regime):
                        elapsed_td = count_trading_days_between(last_dt, today_str)
                        if 0 <= elapsed_td < _etf_lock_rebal_every:
                            etf_rebal_locked = True
                            etf_lock_next_date = str(l_doc.get("next_scheduled_rebal_date") or add_trading_days(last_dt, _etf_lock_rebal_every))
                            etf_lock_reason = (
                                f"AR4.8 {'进攻' if is_offensive else '防守'} ETF 5日轮动锁"
                                f"（上次调仓 {last_dt}，已持 {elapsed_td}/{_etf_lock_rebal_every} 交易日且大盘周期未切换）"
                            )
                        else:
                            _etf_lock_needs_renew = True
                    else:
                        _etf_lock_needs_renew = True
                else:
                    _etf_lock_needs_renew = True
            except Exception:
                pass

    if etf_rebal_locked and total_assets > 0:
        rem_budget = etf_budget_pct
        held_locked_etfs = [
            h_e for h_e in acct["holdings"]
            if h_e.get("is_etf") and int(h_e.get("shares") or 0) > 0
            and (
                (is_offensive and str((etf_univ_by_code.get(h_e["code"]) or {}).get("asset_class") or "") == "cn_broad")
                or ((not is_offensive) and str((etf_univ_by_code.get(h_e["code"]) or {}).get("asset_class") or "bond") != "cn_broad")
            )
        ]
        for h_e in held_locked_etfs:
            c6 = h_e["code"]
            e_px = float((holding_live_quotes.get(c6) or {}).get("price") or h_e["current_price"] or 0.0)
            cur_w_pct = (h_e["shares"] * e_px / total_assets * 100.0) if e_px > 0 else 0.0
            if cur_w_pct > 0 and rem_budget > 0.5:
                kept_e_w = round(min(rem_budget, cur_w_pct), 2)
                frozen_etf_weights[c6] = kept_e_w
                rem_budget = max(0.0, rem_budget - kept_e_w)
                u_info = etf_univ_by_code.get(c6) or {}
                if c6 not in {str(x["code"]) for x in etf_targets}:
                    target_map[c6] = {
                        "code": c6,
                        "name": str(u_info.get("name") or h_e.get("name") or c6),
                        "asset_kind": "etf",
                        "entry_rule": "offensive_etf_rebal_lock" if is_offensive else "defensive_etf_rebal_lock",
                        "is_panic_etf": False,
                        "target_weight_pct": kept_e_w,
                        "ref_price": round(e_px, 4),
                        "ma20": u_info.get("ma20"),
                        "ma10": None,
                        "stop_loss_price": round(float(u_info["ma20"]), 3) if u_info.get("ma20") else None,
                        "reason": etf_lock_reason,
                        "source_label": "AR4.8 5日轮动锁底仓",
                        "notice_date": None,
                        "net_profit_yoy_pct": None,
                        "qdii_notice": None,
                    }

    # 满 5 交易日或周期切换触发重评时，自动原子续写 etf_rebal_lock.json，避免到期退回天天重算
    if (
        persist
        and _etf_lock_needs_renew
        and _etf_lock_fp is not None
        and etf_targets
        and not panic_campaign.get("active")
    ):
        try:
            from services.g3.panic_campaign import add_trading_days

            next_rebal_dt = add_trading_days(today_str, _etf_lock_rebal_every)
            new_lock_doc = {
                "schema": "ar48_etf_rebal_lock/1",
                "account_id": acct["account_id"],
                "last_rebal_date": today_str,
                "locked_regime": regime,
                "rebal_every_days": _etf_lock_rebal_every,
                "next_scheduled_rebal_date": next_rebal_dt,
                "locked_codes": [str(x["code"]).zfill(6) for x in etf_targets],
                "note": "AR4.8 simulate_ar45_physical(rebal_every=5) 自动续锁：满5交易日或周期切换自动重评并更新。",
                "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            }
            _etf_lock_fp.parent.mkdir(parents=True, exist_ok=True)
            tmp_fp = _etf_lock_fp.with_suffix(".json.tmp")
            tmp_fp.write_text(json.dumps(new_lock_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp_fp.replace(_etf_lock_fp)
            etf_lock_next_date = next_rebal_dt
        except Exception:
            pass

    cash_defense_pct = max(0.0, float(etf_radar.get("cash_defense_pct") or 0.0))
    rem_etf_budget = max(0.0, etf_budget_pct - cash_defense_pct - sum(frozen_etf_weights.values()))
    rem_bw_sum = sum(
        float(item.get("basket_weight_pct") or 0.0) / 100.0
        for item in etf_targets
        if str(item["code"]) not in frozen_etf_weights
    )
    for item in etf_targets:
        c6 = str(item["code"])
        # 冰点战役或防守 5 日轮动锁活跃期内，已有防守底仓被锁定时，绝不把剩余零头现金（如 2% 现金缓冲）拿去新开新 ETF 碎单
        if etf_rebal_locked and frozen_etf_weights and c6 not in frozen_etf_weights:
            continue
        bw = float(item.get("basket_weight_pct") or 0.0) / 100.0
        if c6 in frozen_etf_weights:
            w_pct = frozen_etf_weights[c6]
        elif frozen_etf_weights and rem_bw_sum > 1e-9:
            w_pct = round(rem_etf_budget * (bw / rem_bw_sum), 2)
        else:
            w_pct = round(etf_budget_pct * bw, 2)
        if w_pct <= 0.5:
            continue
        is_panic_etf = bool(etf_radar.get("panic_triggered")) and c6 in ("159915", "512100")
        cl = float(item.get("close") or 0.0)
        stop_px = round(cl * 0.94, 3) if is_panic_etf else round(float(item.get("ma20") or cl * 0.95), 3)
        target_map[c6] = {
            "code": c6,
            "name": str(item["name"]),
            "asset_kind": "etf",
            "entry_rule": "panic_rebound_etf" if is_panic_etf else "trend_above_ma20",
            "is_panic_etf": is_panic_etf,
            "target_weight_pct": w_pct,
            "ref_price": cl,
            "ma20": float(item["ma20"]) if item.get("ma20") else None,
            "ma10": float(item["ma10"]) if item.get("ma10") else None,
            "stop_loss_price": stop_px,
            "reason": (
                "AR4.8 冰点战役期间冻结防守 ETF 现有底仓（防短期比例缩放无意义换手）"
                if c6 in frozen_etf_weights
                else str(item.get("reason") or "AR4.8 跨资产 ETF 轮动目标")
            ),
            "source_label": str(item.get("asset_class_label") or "跨资产ETF"),
            "notice_date": None,
            "net_profit_yoy_pct": None,
            "qdii_notice": item.get("qdii_notice"),
        }

    # 尝试补充最新实时行情价（复用意图拉取的持仓行情，再补拉目标池其余标的）
    missing_quote_codes = sorted(set(target_map.keys()) - set(holding_live_quotes.keys()))
    live_quotes: dict[str, dict[str, Any]] = dict(holding_live_quotes)
    try:
        if missing_quote_codes:
            live_quotes.update(fetch_batch_live_quotes(missing_quote_codes))
    except Exception:
        pass

    def _eff_price(code6: str, fallback_px: float) -> float:
        q = live_quotes.get(code6) or {}
        p = q.get("price")
        if p and float(p) > 0:
            return float(p)
        return float(fallback_px)

    # 2. 第一步 Diff：生成「卖出指令单」（严格受 available_shares 与平稳减仓步长约束）
    sell_orders: list[dict[str, Any]] = []
    hold_keep_list: list[dict[str, Any]] = []

    # 优先处置：硬止损破位 / 非目标个股 / 浮亏最重
    def _sell_prio(h: Mapping[str, Any]) -> tuple[int, float]:
        in_tgt = h["code"] in target_map
        pnl = float(h["profit_pct"]) if h["profit_pct"] is not None else 0.0
        prio = 0
        if not in_tgt:
            prio += 100
        if not h["is_etf"] and not is_offensive:
            prio += 50
        if pnl <= -10.0:
            prio += 40
        return (-prio, pnl)

    smooth_budget_yuan = (
        total_assets * (SMOOTH_MAX_SELL_PCT_PER_DAY / 100.0) if (smooth_step and total_assets > 0) else float("inf")
    )
    rem_smooth_yuan = smooth_budget_yuan

    is_small_or_etf_mirror = total_assets > 0 and (total_assets <= 50000.0 or is_etf_only_mirror)
    min_rebal_gap_yuan = (
        min(MIN_REBALANCE_GAP_YUAN, max(500.0, total_assets * 0.05))
        if is_small_or_etf_mirror
        else MIN_REBALANCE_GAP_YUAN
    )

    for h in sorted(acct["holdings"], key=_sell_prio):
        c6 = h["code"]
        px = _eff_price(c6, h["current_price"])
        if px <= 0:
            continue
        cur_mv = h["shares"] * px
        tgt = target_map.get(c6)
        tgt_yuan = total_assets * (float(tgt["target_weight_pct"]) / 100.0) if (tgt and total_assets > 0) else 0.0
        excess_yuan = cur_mv - tgt_yuan

        if excess_yuan <= min_rebal_gap_yuan:
            hold_keep_list.append({
                "code": c6,
                "name": h["name"],
                "shares": h["shares"],
                "market_value": round(cur_mv, 2),
                "target_weight_pct": tgt["target_weight_pct"] if tgt else 0.0,
                "action": "HOLD",
                "reason": "已在目标仓位区间内，继续持有",
            })
            continue

        avail_sh = int(h["available_shares"])
        if avail_sh <= 0:
            sell_orders.append({
                "code": c6,
                "name": h["name"],
                "is_etf": h["is_etf"],
                "side": "SELL",
                "order_type": "base_rebalance",
                "current_shares": h["shares"],
                "available_shares": 0,
                "full_clear_shares": 0,
                "suggested_shares": 0,
                "limit_price": _round_px(px * 0.998, h["is_etf"]),
                "ref_price": _round_px(px, h["is_etf"]),
                "est_amount": 0.0,
                "profit_pct": h["profit_pct"],
                "reason": "非目标持仓但今日 T+1 可卖股数为 0，待下一交易日卖出",
                "blocked_t1": True,
                "suborders": [],
            })
            continue

        # 一步到位应卖股数（清仓全卖可用，减仓按整百）
        if tgt_yuan <= 0:
            full_sh = avail_sh
        else:
            full_sh = min(avail_sh, _floor_lot(excess_yuan / px))
            if full_sh == 0 and excess_yuan >= px * 100:
                full_sh = min(avail_sh, 100)

        # 平稳步长约束（单日 <= 30% 总资产），小市值零头（<= 10% 总资产如 5855 元的鼎龙股份）直接清掉不留尾巴
        if smooth_step and total_assets > 0:
            if cur_mv <= total_assets * 0.12 and tgt_yuan <= 0:
                sug_sh = full_sh
            else:
                cap_sh = _floor_lot(max(0.0, rem_smooth_yuan) / px)
                sug_sh = min(full_sh, cap_sh)
                if sug_sh == 0 and rem_smooth_yuan >= px * 100 and full_sh >= 100:
                    sug_sh = 100
        else:
            sug_sh = full_sh

        est_amt = round(sug_sh * px, 2)
        if smooth_step and sug_sh > 0:
            rem_smooth_yuan = max(0.0, rem_smooth_yuan - est_amt)

        limit_px = _round_px(px * 0.998, h["is_etf"])  # 卖单让价 0.2% 保障成交
        p_exit = panic_exit_map.get(c6)
        o_exit = offensive_exit_map.get(c6)
        why_parts: list[str] = []
        if p_exit is not None:
            why_parts.append(str(p_exit.get("exit_reason") or "触及冰点 B 档退出条件"))
        elif o_exit is not None:
            why_parts.append(str(o_exit.get("exit_reason") or "触及进攻腿日收盘退出条件"))
        elif tgt is None:
            why_parts.append("非 AR4.8 当前目标标的")
        else:
            why_parts.append(f"超配（现 {round(cur_mv / total_assets * 100, 1)}% > 目标 {tgt['target_weight_pct']}%）")
        if h["profit_pct"] is not None and h["profit_pct"] <= -10.0:
            why_parts.append(f"已破-10%硬止损({h['profit_pct']:+.1f}%)")
        if smooth_step and sug_sh < full_sh:
            why_parts.append(f"按单日≤30%平稳步长分批减仓（可切一步到位清 {full_sh} 股）")

        sell_orders.append({
            "code": c6,
            "name": h["name"],
            "is_etf": h["is_etf"],
            "side": "SELL",
            "order_type": "base_rebalance",
            "current_shares": h["shares"],
            "available_shares": avail_sh,
            "full_clear_shares": full_sh,
            "suggested_shares": sug_sh,
            "limit_price": limit_px,
            "ref_price": _round_px(px, h["is_etf"]),
            "est_amount": est_amt,
            "profit_pct": h["profit_pct"],
            "reason": "；".join(why_parts),
            "blocked_t1": False,
            "panic_action": p_exit.get("action") if p_exit else (o_exit.get("action") if o_exit else None),
            "bypass_panic_floor_guard": bool(
                (p_exit and p_exit.get("bypass_floor_guard")) or (o_exit and o_exit.get("bypass_floor_guard"))
            ),
            "suborders": _split_l2_suborders(
                code=c6, name=h["name"], side="SELL", price=limit_px, total_shares=sug_sh
            ),
        })

    est_total_sell_proceeds = round(sum(o["est_amount"] for o in sell_orders), 2)

    # 3. 第二步 Diff：生成「买入指令单」（严格现金守恒：区分现有现金立即可买 & 卖后总计应买）
    buy_orders: list[dict[str, Any]] = []
    immediate_pool = max(0.0, avail_cash * CASH_SAFETY_BUFFER)
    post_sell_pool = max(0.0, (avail_cash + est_total_sell_proceeds) * CASH_SAFETY_BUFFER)

    raw_gaps: list[tuple[str, dict[str, Any], float, float]] = []
    for c6, tgt in target_map.items():
        px = _eff_price(c6, tgt["ref_price"])
        if px <= 0:
            continue
        cur_mv = (holdings_by_code[c6]["shares"] * px) if c6 in holdings_by_code else 0.0
        tgt_yuan = total_assets * (float(tgt["target_weight_pct"]) / 100.0) if total_assets > 0 else 0.0
        gap_yuan = tgt_yuan - cur_mv
        if gap_yuan >= min_rebal_gap_yuan:
            raw_gaps.append((c6, tgt, px, gap_yuan))

    # 优先给股票槽位或最大缺口分配资金，若总缺口 > post_sell_pool 则按比例缩放保持严格零杠杆
    total_gap = sum(x[3] for x in raw_gaps)
    scale_imm = min(1.0, immediate_pool / total_gap) if total_gap > 0 else 0.0
    scale_post = min(1.0, post_sell_pool / total_gap) if total_gap > 0 else 0.0
    rem_imm_pool = immediate_pool
    rem_post_pool = post_sell_pool

    for c6, tgt, px, gap_yuan in sorted(raw_gaps, key=lambda x: (0 if x[1]["asset_kind"] == "stock" else 1, -x[3])):
        is_etf = tgt["asset_kind"] == "etf"
        entry_rule = str(tgt.get("entry_rule") or ("offensive_ab_blend" if not is_etf else "trend_above_ma20"))
        limit_px = _round_px(px * 1.002, is_etf)  # 买单溢价 0.2% 保障成交且符合 L2 0.5% 偏离限制
        bounds = _compute_buy_price_bounds(
            ref_price=float(tgt.get("ref_price") or px),
            is_etf=is_etf,
            entry_rule=entry_rule,
            ma20=tgt.get("ma20"),
            ma10=tgt.get("ma10"),
            live_price=px,
        )
        code_arg = None if is_etf else c6
        imm_sh = _floor_lot((gap_yuan * scale_imm) / limit_px, code6=code_arg)
        post_sh = _floor_lot((gap_yuan * scale_post) / limit_px, code6=code_arg)
        lot_cost_100 = 100.0 * limit_px
        if is_etf and imm_sh == 0 and gap_yuan >= 0.5 * lot_cost_100 and lot_cost_100 <= rem_imm_pool:
            imm_sh = 100
        if is_etf and post_sh == 0 and gap_yuan >= 0.5 * lot_cost_100 and lot_cost_100 <= rem_post_pool:
            post_sh = 100
        imm_sh = min(imm_sh, _floor_lot(rem_imm_pool / limit_px, code6=code_arg))
        post_sh = min(post_sh, _floor_lot(rem_post_pool / limit_px, code6=code_arg))
        min_sh = 200 if (not is_etf and c6.startswith("688")) else 100
        if post_sh < min_sh and imm_sh < min_sh:
            continue
        if imm_sh >= min_sh:
            rem_imm_pool = max(0.0, rem_imm_pool - imm_sh * limit_px)
        if post_sh >= min_sh:
            rem_post_pool = max(0.0, rem_post_pool - post_sh * limit_px)
        buy_orders.append({
            "code": c6,
            "name": tgt["name"],
            "asset_kind": tgt["asset_kind"],
            "entry_rule": entry_rule,
            "is_panic_etf": bool(tgt.get("is_panic_etf")),
            "is_etf": is_etf,
            "side": "BUY",
            "order_type": "base_rebalance",
            "target_weight_pct": tgt["target_weight_pct"],
            "source_label": tgt["source_label"],
            "ref_price": _round_px(px, is_etf),
            "limit_price": limit_px,
            "stop_loss_price": tgt["stop_loss_price"],
            **bounds,
            "immediate_shares": imm_sh,
            "est_immediate_amount": round(imm_sh * limit_px, 2),
            "post_sell_shares": post_sh,
            "est_post_sell_amount": round(post_sh * limit_px, 2),
            "suggested_shares": post_sh if est_total_sell_proceeds > 0 else imm_sh,
            "reason": tgt["reason"],
            "qdii_notice": tgt.get("qdii_notice"),
            "ai_risk_light": tgt.get("ai_risk_light"),
            "ai_catalyst_score": tgt.get("ai_catalyst_score"),
            "ai_risk_warning": tgt.get("ai_risk_warning"),
            "suborders_immediate": _split_l2_suborders(
                code=c6, name=tgt["name"], side="BUY", price=limit_px, total_shares=imm_sh
            ),
            "suborders_post_sell": _split_l2_suborders(
                code=c6, name=tgt["name"], side="BUY", price=limit_px, total_shares=post_sh
            ),
        })

    # 4. 标准化 OrderIntent（统一协议：先卖后买，供 L2.5 同花顺批量预填 & 未来 MiniQMT 适配器共用）
    order_intents: list[dict[str, Any]] = []
    seq = 1
    for so in sell_orders:
        if so["suggested_shares"] > 0:
            order_intents.append({
                "seq": seq,
                "phase": "1_SELL_FIRST",
                "account_id": acct["account_id"],
                "code": so["code"],
                "name": so["name"],
                "side": "SELL",
                "order_type": "base_rebalance",
                "price": so["limit_price"],
                "shares": so["suggested_shares"],
                "est_amount": so["est_amount"],
                "reason": so["reason"],
            })
            seq += 1
    for bo in buy_orders:
        sh = bo["post_sell_shares"] if est_total_sell_proceeds > 0 else bo["immediate_shares"]
        if sh > 0:
            order_intents.append({
                "seq": seq,
                "phase": "2_BUY_AFTER_SELL",
                "account_id": acct["account_id"],
                "code": bo["code"],
                "name": bo["name"],
                "side": "BUY",
                "order_type": "base_rebalance",
                "price": bo["limit_price"],
                "shares": sh,
                "immediate_shares": bo["immediate_shares"],
                "est_amount": round(sh * bo["limit_price"], 2),
                "stop_loss_price": bo["stop_loss_price"],
                "reason": bo["reason"],
            })
            seq += 1

    # 4.5 融合 AI 每 10 分钟盘中巡检实时判决，构建两张唯一权威决策表（表1 实盘持仓全量 + 表2 待买入清单）与持仓合规评分
    live_orders_map: dict[str, dict[str, Any]] = {}
    live_skipped_map: dict[str, str] = {}
    live_poll_at: Optional[str] = None
    if acct["account_id"] == DEFAULT_PRIMARY_ACCOUNT_ID:
        try:
            from services.g3.acct1_intraday_advisor import load_live_signals

            ls = load_live_signals(today_str)
            live_poll_at = ls.get("updated_at")
            for lo in ls.get("orders") or []:
                k = f"{str(lo.get('code') or '').zfill(6)}:{str(lo.get('side') or '').upper()}"
                live_orders_map[k] = lo
            for sk in ls.get("skipped_summary") or []:
                k = f"{str(sk.get('code') or '').zfill(6)}:{str(sk.get('side') or '').upper()}"
                live_skipped_map[k] = str(sk.get("reason") or "")
        except Exception:
            pass

    sell_by_code = {str(s["code"]).zfill(6): s for s in sell_orders}
    buy_by_code = {str(b["code"]).zfill(6): b for b in buy_orders}

    def _humanize_skip_reason(raw_reason: str) -> str:
        if not raw_reason:
            return ""
        if "panic_zone_no_floor_sell" in raw_reason:
            return "冰点急跌暂缓地板割肉，等反抽或 14:35 确认"
        if "etf_below_ma20" in raw_reason:
            return "盘中跌破 MA20 趋势线，暂不买入"
        if "below_min_buy" in raw_reason:
            return "已跌破放弃买入红线，不适合再买"
        if "limit_down" in raw_reason:
            return "跌停封板，暂不可卖"
        if "limit_up" in raw_reason:
            return "逼近涨停，不追高买入"
        if "smooth_step_daily_done" in raw_reason:
            return "今日 30% 平稳减仓步长已完成"
        if "after_1445_buy_cutoff" in raw_reason:
            return "已过 14:45 买入截止窗"
        if "insufficient_cash" in raw_reason:
            return "现金不足，待卖出回款后加仓"
        return ""

    decision_holdings: list[dict[str, Any]] = []
    unexpected_weight_pct = 0.0
    unexpected_count = 0
    underweight_count = 0
    aligned_count = 0

    for h in acct["holdings"]:
        c6 = h["code"]
        px = _eff_price(c6, h["current_price"])
        mv = round(h["shares"] * px, 2) if px > 0 else float(h.get("market_value") or 0.0)
        actual_w = round((mv / total_assets) * 100.0, 1) if total_assets > 0 else 0.0
        tgt = target_map.get(c6)
        tgt_w = round(float(tgt["target_weight_pct"]), 1) if tgt else 0.0
        diff_w = round(actual_w - tgt_w, 1)
        so = sell_by_code.get(c6)
        bo = buy_by_code.get(c6)

        live_sell = live_orders_map.get(f"{c6}:SELL")
        live_buy = live_orders_map.get(f"{c6}:BUY")
        skip_sell = live_skipped_map.get(f"{c6}:SELL", "")
        skip_buy = live_skipped_map.get(f"{c6}:BUY", "")

        alignment = "aligned"
        action_side: Optional[str] = None
        can_execute = False
        action_shares = 0
        action_price = _round_px(px, h["is_etf"])
        action_amount = 0.0
        ai_label = "策略预期内 · 持有"
        ai_tone = "emerald"
        ai_detail = "仓位与目标一致，继续持有"
        bounds_info: dict[str, Any] = {
            "min_buy_price": None,
            "min_buy_reason": "",
            "max_buy_price": None,
            "max_buy_reason": "",
            "buy_price_status": "ok",
        }

        p_pos = panic_positions_map.get(c6)
        p_exit = panic_exit_map.get(c6)
        if tgt is None:
            alignment = "unexpected"
            unexpected_weight_pct += actual_w
            unexpected_count += 1
            action_side = "SELL"
            if so and so.get("blocked_t1"):
                ai_label = "T+1 冻结 · 明日可卖"
                ai_tone = "amber"
                ai_detail = "非策略目标持仓，今日可用股数为 0，下一交易日优先清退"
                can_execute = False
            elif (
                (not (p_exit and p_exit.get("bypass_floor_guard")))
                and ("panic_zone_no_floor_sell" in skip_sell or "limit_down" in skip_sell or "smooth_step_daily_done" in skip_sell)
            ):
                ai_label = "AI 暂缓卖出"
                ai_tone = "amber"
                ai_detail = _humanize_skip_reason(skip_sell)
                can_execute = False
            elif so and int(so.get("suggested_shares") or 0) >= 100:
                action_shares = int(live_sell["shares"]) if live_sell else int(so["suggested_shares"])
                action_price = float(live_sell["price"]) if live_sell else float(so["limit_price"])
                action_amount = round(action_shares * action_price, 2)
                can_execute = True
                if p_exit is not None:
                    p_act = str(p_exit.get("action") or "")
                    if p_act == "EXIT_HARD_STOP":
                        ai_label = "🚨 触发 -6% 硬止损 · 立即卖出"
                    elif p_act == "EXIT_TRAILING_STOP":
                        ai_label = "🎯 触发追踪止盈 · 建议卖出"
                    elif p_act == "EXIT_BREADTH_RECOVERY":
                        ai_label = "📈 宽度修复 ≥38% · 清退回防"
                    elif p_act == "EXIT_TIME_STOP":
                        ai_label = "⏰ T0+5 尾盘到期 · 时间止损"
                    elif p_act == "SELL_VIOLATION_STOP":
                        ai_label = "🚨 排雷违规+破-6% · 立即清退"
                    else:
                        ai_label = "🔴 排雷违规 · 逢反抽优先处置"
                else:
                    ai_label = "⚡ 10m 触发 · 清退卖出" if live_sell else "预期外 · 建议清退"
                ai_tone = "red"
                ai_detail = str(so.get("reason") or "非 AR4.8 当前目标标的")
            else:
                ai_label = "零头仓 · 观察"
                ai_tone = "zinc"
                ai_detail = "差额较小或可用不足 1 手"
        elif so is not None:
            alignment = "overweight"
            action_side = "SELL"
            if so.get("blocked_t1"):
                ai_label = "超配 · T+1 冻结"
                ai_tone = "amber"
                ai_detail = "仓位超目标，待 T+1 解冻后减仓"
            elif int(so.get("suggested_shares") or 0) >= 100:
                action_shares = int(live_sell["shares"]) if live_sell else int(so["suggested_shares"])
                action_price = float(live_sell["price"]) if live_sell else float(so["limit_price"])
                action_amount = round(action_shares * action_price, 2)
                can_execute = True
                ai_label = "⚡ 10m 触发 · 超配减仓" if live_sell else "超配 · 建议减仓"
                ai_tone = "amber"
                ai_detail = str(so.get("reason") or f"超配 {diff_w:+.1f}%")
        elif bo is not None or (tgt_w - actual_w >= 3.0):
            alignment = "underweight"
            underweight_count += 1
            action_side = "BUY"
            entry_rule = str(tgt.get("entry_rule") or ("trend_above_ma20" if h["is_etf"] else "offensive_ab_blend"))
            bounds_info = _compute_buy_price_bounds(
                ref_price=float(tgt.get("ref_price") or px),
                is_etf=h["is_etf"],
                entry_rule=entry_rule,
                ma20=tgt.get("ma20"),
                ma10=tgt.get("ma10"),
                live_price=px,
            )
            imm_sh = int(bo["immediate_shares"]) if bo else 0
            post_sh = int(bo["post_sell_shares"]) if bo else 0
            is_etf_ma20_soft = h["is_etf"] and entry_rule == "trend_above_ma20"
            if (not is_etf_ma20_soft) and (bounds_info["buy_price_status"] == "below_min" or "below_min_buy" in skip_buy):
                ai_label = f"🚫 已破放弃线 ¥{bounds_info['min_buy_price']} · 不再加仓"
                ai_tone = "red"
                ai_detail = bounds_info["min_buy_reason"] or _humanize_skip_reason(skip_buy)
                can_execute = False
            elif imm_sh >= 100:
                action_shares = int(live_buy["shares"]) if live_buy else imm_sh
                action_price = float(live_buy["price"]) if live_buy else float(bo["limit_price"])
                action_amount = round(action_shares * action_price, 2)
                can_execute = True
                if bounds_info["buy_price_status"] == "above_max":
                    ai_label = "⚠️ 已涨离买点 · 谨慎加仓"
                    ai_tone = "amber"
                elif is_etf_ma20_soft and bounds_info["buy_price_status"] == "below_min":
                    ai_label = "⚠️ 盘中暂低MA20 · T-1已确认可买"
                    ai_tone = "amber"
                else:
                    ai_label = "⚡ 10m 触发 · 可加仓" if live_buy else "欠配 · 建议加仓"
                    ai_tone = "blue"
                ai_detail = f"目标 {tgt_w:.0f}%，现 {actual_w:.0f}%（现金可立买 {action_shares} 股）"
            else:
                ai_label = "待卖出回款后加仓"
                ai_tone = "zinc"
                ai_detail = f"目标 {tgt_w:.0f}%，现 {actual_w:.0f}%；当前可用现金不足 1 手，清退预期外持仓后自动衔接"
                action_shares = post_sh
                action_price = float(bo["limit_price"]) if bo else _round_px(px * 1.002, h["is_etf"])
                can_execute = False
        else:
            aligned_count += 1
            if tgt is not None and tgt.get("entry_rule") == "panic_btier_hold" and p_pos is not None:
                ai_label = f"冰点 B 档持有 (T+{p_pos['held_days']}/{p_pos['max_hold_days']})"
                ai_tone = "emerald"
                trail_txt = (
                    f"追踪止盈已激活（峰值 +{p_pos['peak_gain_pct']:.1f}%，跌破 ¥{p_pos['trail_stop_price']:.2f} 止盈）"
                    if p_pos.get("trail_armed") and p_pos.get("trail_stop_price")
                    else f"追踪激活 ¥{p_pos['trail_arm_price']:.2f}(+5%)"
                )
                ai_detail = (
                    f"成本 ¥{p_pos['entry_price']:.2f} · 硬止损 ¥{p_pos['stop_loss_price']:.2f}(-6%) · "
                    f"{trail_txt} · 最晚 {p_pos['exit_deadline_date']} 尾盘"
                )
            elif h["is_etf"] and c6 in frozen_etf_weights:
                ai_label = "防守底仓 · 锁仓持有"
                ai_tone = "emerald"
                ai_detail = etf_lock_reason or "AR4.8 防守 ETF 锁仓期内保持持有，避免短期频繁换手"
            elif h["is_etf"]:
                ai_label = "防守 ETF · 趋势持有"
                ai_tone = "emerald"
                ai_detail = str((tgt or {}).get("reason") or "AR4.8 跨资产防守 ETF 达标持有")
            else:
                ai_label = "进攻主升 · 持有"
                ai_tone = "emerald"
                ai_detail = str((tgt or {}).get("reason") or "AR4.8 CleanDual 进攻目标持仓，按 -10% 硬止损与 10% 追踪止盈管理")

        # 结构化策略解释与风控价位（供实战交易台表 1 一眼掌握止损/动态止盈/MA20/退出条件）
        q_info = live_quotes.get(c6) or {}
        day_change_pct = round(float(q_info["change_pct"]), 2) if q_info.get("change_pct") is not None else None
        cost_px = float(h.get("cost_price") or 0.0)
        profit_yuan = round((px - cost_px) * h["shares"], 2) if (cost_px > 0 and px > 0 and h["shares"] > 0) else None
        u_etf = etf_univ_by_code.get(c6) or {}
        ma20_raw = (tgt.get("ma20") if tgt else None) or u_etf.get("ma20")
        ma20_px = _round_px(float(ma20_raw), h["is_etf"]) if ma20_raw and float(ma20_raw) > 0 else None
        ma20_dist_pct = round((px / ma20_px - 1.0) * 100.0, 2) if (ma20_px and ma20_px > 0 and px > 0) else None

        eff_stop_px = tgt.get("stop_loss_price") if tgt else (p_pos.get("stop_loss_price") if p_pos else None)
        if eff_stop_px is None and (not h["is_etf"]) and cost_px > 0 and tgt is not None:
            eff_stop_px = round(cost_px * 0.90, 2)
        stop_dist_pct = (
            round((float(eff_stop_px) / px - 1.0) * 100.0, 2)
            if (eff_stop_px and float(eff_stop_px) > 0 and px > 0)
            else None
        )

        o_pos = offensive_positions_map.get(c6)
        trail_armed = bool(p_pos.get("trail_armed")) if p_pos else bool(o_pos is not None)
        trail_peak_px = (
            round(float(p_pos["peak_price"]), 3)
            if (p_pos and p_pos.get("peak_price"))
            else (round(float(o_pos["peak_close"]), 3) if (o_pos and o_pos.get("peak_close")) else None)
        )
        trail_peak_gain_pct = (
            round(float(p_pos["peak_gain_pct"]), 2)
            if (p_pos and p_pos.get("peak_gain_pct") is not None)
            else (round(float(o_pos["peak_gain_pct"]), 2) if (o_pos and o_pos.get("peak_gain_pct") is not None) else None)
        )
        trail_arm_px = p_pos.get("trail_arm_price") if p_pos else None
        trail_stop_px = p_pos.get("trail_stop_price") if p_pos else (o_pos.get("trail_stop_price") if o_pos else None)
        trail_stop_dist_pct = (
            round((float(trail_stop_px) / px - 1.0) * 100.0, 2)
            if (trail_stop_px and float(trail_stop_px) > 0 and px > 0)
            else None
        )
        trail_arm_dist_pct = (
            round((float(trail_arm_px) / px - 1.0) * 100.0, 2)
            if (trail_arm_px and float(trail_arm_px) > 0 and px > 0 and not trail_armed)
            else None
        )

        if p_pos is not None:
            strategy_role = f"AR4.8 冰点白盒真龙 · T+{p_pos['held_days']}/{p_pos['max_hold_days']}"
            exit_deadline = str(p_pos.get("exit_deadline_date") or "") or None
            exit_rule_summary = f"宽度≥38%次日清 · 15m收盘破-6%硬止损 / +5%后-3.5%追踪 · 最晚 {exit_deadline or 'T+5'} 14:40"
        elif h["is_etf"] and c6 in frozen_etf_weights:
            strategy_role = "AR4.8 防守避险底仓 · 锁仓"
            exit_deadline = etf_lock_next_date
            exit_rule_summary = (
                f"锁仓冻结至 {etf_lock_next_date}（冰点收官/满5日统一按 AllVol_18% 重评轮换）"
                if etf_lock_next_date
                else "5日轮动/冰点锁仓期内不频繁换手，到期按 AllVol_18% 与 MA20 重评"
            )
        elif h["is_etf"] and tgt is not None:
            strategy_role = f"AR4.8 {str(tgt.get('source_label') or '跨资产ETF')}"
            exit_deadline = etf_lock_next_date
            exit_rule_summary = "5日轮动重评 · 跌破 MA20 或动量掉出前2时轮换；大盘转进攻切回个股"
        elif tgt is not None:
            strategy_role = (
                f"AR4.8 CleanDual 进攻趋势持仓({o_pos['days_held']}d)"
                if o_pos is not None
                else "AR4.8 CleanDual 进攻持仓"
            )
            exit_deadline = None
            exit_rule_summary = "日收盘硬止损 -10% · 自峰值回撤 -10% 追踪止盈 · balanced不强清 · 防守/ERP<5%/满60日清仓"
        else:
            strategy_role = "非策略目标 · 待清退"
            exit_deadline = None
            exit_rule_summary = "非当前 AR4.8 目标池，按每日≤30%平稳步长或信号触发分批清退"

        decision_holdings.append({
            "code": c6,
            "name": h["name"],
            "is_etf": h["is_etf"],
            "shares": h["shares"],
            "available_shares": h["available_shares"],
            "t1_inferred_unlocked": bool(h.get("t1_inferred_unlocked")),
            "current_price": _round_px(px, h["is_etf"]),
            "day_change_pct": day_change_pct,
            "cost_price": h["cost_price"],
            "market_value": mv,
            "profit_pct": h["profit_pct"],
            "profit_yuan": profit_yuan,
            "actual_weight_pct": actual_w,
            "target_weight_pct": tgt_w,
            "weight_diff_pct": diff_w,
            "alignment": alignment,
            "action_side": action_side,
            "can_execute": can_execute,
            "live_10m_triggered": bool(live_sell or live_buy),
            "action_shares": action_shares,
            "full_clear_shares": int(so.get("full_clear_shares") or 0) if so else 0,
            "action_price": action_price,
            "action_amount": action_amount,
            "strategy_role": strategy_role,
            "exit_rule_summary": exit_rule_summary,
            "exit_deadline_date": exit_deadline,
            "stop_loss_price": eff_stop_px,
            "stop_loss_dist_pct": stop_dist_pct,
            "trail_armed": trail_armed,
            "trail_peak_price": trail_peak_px,
            "trail_peak_gain_pct": trail_peak_gain_pct,
            "trail_arm_price": trail_arm_px,
            "trail_arm_dist_pct": trail_arm_dist_pct,
            "trail_stop_price": trail_stop_px,
            "trail_stop_dist_pct": trail_stop_dist_pct,
            "ma20_price": ma20_px,
            "ma20_dist_pct": ma20_dist_pct,
            "panic_action": p_pos.get("action") if p_pos else None,
            **bounds_info,
            "ai_status_label": ai_label,
            "ai_status_tone": ai_tone,
            "ai_status_detail": ai_detail,
        })

    # 排序：10m实时触发 > 可执行 > 预期外/超配 > 欠配 > 已对齐
    _align_prio = {"unexpected": 0, "overweight": 1, "underweight": 2, "aligned": 3}
    decision_holdings.sort(
        key=lambda r: (
            0 if r["live_10m_triggered"] else 1,
            0 if r["can_execute"] else 1,
            _align_prio.get(r["alignment"], 9),
            -abs(r["weight_diff_pct"]),
        )
    )

    # 表 2：待买入股票 / ETF 列表（当前未持仓的策略目标标的）
    decision_pending_buys: list[dict[str, Any]] = []
    for c6, tgt in target_map.items():
        if c6 in holdings_by_code:
            continue
        px = _eff_price(c6, tgt["ref_price"])
        if px <= 0:
            continue
        is_etf = tgt["asset_kind"] == "etf"
        entry_rule = str(tgt.get("entry_rule") or ("trend_above_ma20" if is_etf else "offensive_ab_blend"))
        bo = buy_by_code.get(c6)
        bounds_info = _compute_buy_price_bounds(
            ref_price=float(tgt.get("ref_price") or px),
            is_etf=is_etf,
            entry_rule=entry_rule,
            ma20=tgt.get("ma20"),
            ma10=tgt.get("ma10"),
            live_price=px,
        )
        live_buy = live_orders_map.get(f"{c6}:BUY")
        skip_buy = live_skipped_map.get(f"{c6}:BUY", "")
        imm_sh = int(bo["immediate_shares"]) if bo else 0
        post_sh = int(bo["post_sell_shares"]) if bo else 0
        lim_px = float(live_buy["price"]) if live_buy else (float(bo["limit_price"]) if bo else _round_px(px * 1.002, is_etf))
        sug_sh = int(live_buy["shares"]) if live_buy else (imm_sh if imm_sh >= 100 else post_sh)

        can_exec = False
        is_etf_ma20_soft = is_etf and entry_rule == "trend_above_ma20"
        if (not is_etf_ma20_soft) and (bounds_info["buy_price_status"] == "below_min" or "below_min_buy" in skip_buy):
            ai_label = f"🚫 已破放弃线 ¥{bounds_info['min_buy_price']} · 不再买"
            ai_tone = "red"
            ai_detail = bounds_info["min_buy_reason"] or _humanize_skip_reason(skip_buy)
        elif not is_offensive and not is_etf and not is_panic_ab_active:
            ai_label = "非进攻期锁定"
            ai_tone = "zinc"
            ai_detail = "大盘非进攻期，个股预算 0%"
        elif imm_sh >= 100:
            can_exec = True
            if bounds_info["buy_price_status"] == "above_max":
                ai_label = "⚠️ 已涨离买点 · 谨慎追高"
                ai_tone = "amber"
            elif is_etf_ma20_soft and bounds_info["buy_price_status"] == "below_min":
                ai_label = "⚠️ 盘中暂低MA20 · T-1已确认可买"
                ai_tone = "amber"
            else:
                ai_label = "⚡ 10m 触发 · 可立即买入" if live_buy else "现金充足 · 可买入"
                ai_tone = "emerald"
            ai_detail = str(tgt.get("reason") or "AR4.8 目标配置建仓")
        else:
            tgt_yuan_i = total_assets * (float(tgt["target_weight_pct"]) / 100.0) if total_assets > 0 else 0.0
            if bo is None and tgt_yuan_i < min_rebal_gap_yuan:
                ai_label = "低于最小调仓门槛"
                ai_tone = "zinc"
                ai_detail = f"目标 {tgt['target_weight_pct']}%（约 ¥{tgt_yuan_i:,.0f}）低于最小调仓门槛 ¥{min_rebal_gap_yuan:,.0f}，暂不折腾换手"
            elif post_sh < 100:
                ai_label = "资金不足 1 手"
                ai_tone = "zinc"
                ai_detail = f"目标 {tgt['target_weight_pct']}%，可用/卖后资金不足 1 手（约需 ¥{100 * lim_px:,.0f}）"
            else:
                ai_label = "待卖出回款后买入"
                ai_tone = "zinc"
                ai_detail = f"目标 {tgt['target_weight_pct']}%，当前现金不足 1 手，卖后预计可买 {post_sh} 股"

        decision_pending_buys.append({
            "code": c6,
            "name": tgt["name"],
            "is_etf": is_etf,
            "source_label": tgt["source_label"],
            "target_weight_pct": round(float(tgt["target_weight_pct"]), 1),
            "ref_price": _round_px(px, is_etf),
            "limit_price": lim_px,
            "immediate_shares": imm_sh,
            "post_sell_shares": post_sh,
            "suggested_shares": sug_sh,
            "est_amount": round(sug_sh * lim_px, 2),
            "stop_loss_price": tgt["stop_loss_price"],
            **bounds_info,
            "can_execute": can_exec,
            "live_10m_triggered": bool(live_buy),
            "ai_status_label": ai_label,
            "ai_status_tone": ai_tone,
            "ai_status_detail": ai_detail,
            "reason": tgt["reason"],
            "qdii_notice": tgt.get("qdii_notice"),
        })

    decision_pending_buys.sort(
        key=lambda r: (0 if r["live_10m_triggered"] else 1, 0 if r["can_execute"] else 1, -r["target_weight_pct"])
    )

    # 组合合规度评分（L1 权重重合度：100% 表示完全对齐）
    all_codes_comp = set(target_map.keys()) | {h["code"] for h in acct["holdings"]}
    actual_w_map = {r["code"]: r["actual_weight_pct"] for r in decision_holdings}
    l1_diff = 0.0
    for c6 in all_codes_comp:
        aw = actual_w_map.get(c6, 0.0)
        tw = float(target_map[c6]["target_weight_pct"]) if c6 in target_map else 0.0
        l1_diff += abs(aw - tw)
    actual_cash_w = round((avail_cash / total_assets) * 100.0, 1) if total_assets > 0 else 100.0
    target_cash_w = max(0.0, round(100.0 - sum(float(t["target_weight_pct"]) for t in target_map.values()), 1))
    l1_diff += abs(actual_cash_w - target_cash_w)
    compliance_pct = round(max(0.0, 100.0 - l1_diff / 2.0), 1)
    if unexpected_count > 0:
        comp_headline = f"偏离策略 {round(100.0 - compliance_pct, 0):.0f}% · {unexpected_count} 只预期外持仓待清退"
        comp_tone = "red"
    elif underweight_count > 0 or len(decision_pending_buys) > 0:
        comp_headline = f"合规度 {compliance_pct:.0f}% · 存在待补仓标的"
        comp_tone = "amber"
    else:
        comp_headline = "持仓结构已与策略对齐"
        comp_tone = "emerald"

    portfolio_compliance = {
        "compliance_pct": compliance_pct,
        "unexpected_weight_pct": round(unexpected_weight_pct, 1),
        "unexpected_count": unexpected_count,
        "underweight_count": underweight_count,
        "aligned_count": aligned_count,
        "pending_buy_count": len(decision_pending_buys),
        "live_poll_at": live_poll_at,
        "headline": comp_headline,
        "tone": comp_tone,
    }

    plan: dict[str, Any] = {
        "schema": "ar3_rebalance_plan/1",
        "date": today_str,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "regime": regime,
        "regime_label": str(market_gate.get("regime_label") or regime),
        "is_offensive": is_offensive,
        "panic_triggered": bool(etf_radar.get("panic_triggered")),
        "panic_campaign": panic_campaign,
        "offensive_positions": offensive_positions,
        "smooth_step": smooth_step,
        "config": cfg,
        "account": {k: v for k, v in acct.items() if k != "fills"},
        "cash_flow": {
            "current_available_cash": round(avail_cash, 2),
            "est_sell_proceeds": est_total_sell_proceeds,
            "est_post_sell_cash": round(avail_cash + est_total_sell_proceeds, 2),
            "immediate_buy_budget": round(immediate_pool, 2),
            "post_sell_buy_budget": round(post_sell_pool, 2),
        },
        "target_allocation": list(target_map.values()),
        "sell_orders": sell_orders,
        "buy_orders": buy_orders,
        "hold_keep": hold_keep_list,
        "decision_holdings": decision_holdings,
        "decision_pending_buys": decision_pending_buys,
        "portfolio_compliance": portfolio_compliance,
        "order_intents": order_intents,
        "money_effect_20d": stock_radar.get("money_effect_20d"),
        "macro_dashboard": radar.get("macro_dashboard"),
        "execution_adapter": {
            "active": "ths_prefill_bridge",
            "mode": "prefill_only",
            "allow_submit": False,
            "qmt_ready_protocol": "ar3_rebalance_plan/1 -> order_intents (适配 MiniQMT xtquant 内存接口演练)",
        },
    }

    if persist and acct["available"]:
        pdir = _plans_dir(base_dir)
        dated = pdir / f"{ymd}_{acct['account_id']}.json"
        latest = pdir / f"latest_{acct['account_id']}.json"
        txt = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
        dated.write_text(txt, encoding="utf-8")
        latest.write_text(txt, encoding="utf-8")

    return plan


def execute_ar3_batch_prefill(
    *,
    account_id: str,
    orders: Sequence[Mapping[str, Any]],
    market_gate: Mapping[str, Any],
    auto_split_l2: bool = True,
    accounts_overview: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """按「先卖后买」顺序对 AR3 调仓委托执行 L2 硬风控预检并派发到同花顺预填桥（严格 prefill_only）。"""
    overview = accounts_overview if accounts_overview is not None else get_accounts_overview()
    acct = _extract_account_snapshot(overview, account_id=account_id)
    h_by_code = {h["code"]: h for h in acct["holdings"]}
    avail_cash = float(acct["available_cash"])

    # 强制先卖后买排序
    ordered = sorted(
        [dict(o) for o in orders if int(o.get("shares") or 0) >= 100 and float(o.get("price") or 0) > 0],
        key=lambda x: (0 if str(x.get("side") or "").upper() == "SELL" else 1),
    )

    codes = sorted({str(o.get("code") or "").split(".")[0].zfill(6) for o in ordered})
    quotes = fetch_batch_live_quotes(codes) if codes else {}

    # 若启用自动拆单，超过 L2 单笔 25,000 元上限的委托拆分为多笔合规子单
    expanded: list[dict[str, Any]] = []
    for o in ordered:
        c6 = str(o.get("code") or "").split(".")[0].zfill(6)
        side = str(o.get("side") or "").upper()
        px = float(o.get("price") or 0.0)
        sh = int(o.get("shares") or 0)
        nm = str(o.get("name") or c6)
        otype = str(o.get("order_type") or "base_rebalance")
        if auto_split_l2 and px * sh > DEFAULT_MAX_ORDER_AMOUNT:
            for sub in _split_l2_suborders(code=c6, name=nm, side=side, price=px, total_shares=sh):
                expanded.append({**sub, "order_type": otype})
        else:
            expanded.append({"code": c6, "name": nm, "side": side, "price": px, "shares": sh, "order_type": otype})

    results: list[dict[str, Any]] = []
    dispatched_count = 0
    blocked_count = 0
    # 模拟同批卖单释放现金（仅在同批先卖后买时，提示或顺延校验）
    sim_cash = avail_cash
    for item in expanded:
        c6 = item["code"]
        h = h_by_code.get(c6) or {}
        live_px = (quotes.get(c6) or {}).get("price") or h.get("current_price") or item["price"]
        check_res = evaluate_and_build_prefill_draft(
            code=c6,
            name=item["name"],
            side=item["side"],
            price=float(item["price"]),
            shares=int(item["shares"]),
            order_type=item["order_type"],
            account_id=acct["account_id"],
            live_price=float(live_px) if live_px else None,
            total_shares=int(h.get("shares") or 0),
            available_shares=int(h.get("available_shares") or 0),
            available_cash=sim_cash,
            market_gate=market_gate,
        )
        row: dict[str, Any] = {
            **item,
            "draft_id": check_res.get("draft_id"),
            "approved": bool(check_res.get("approved")),
            "blockers": check_res.get("blockers") or [],
            "warnings": check_res.get("warnings") or [],
            "dispatched": False,
            "dispatch_detail": None,
        }
        if check_res.get("approved") and check_res.get("draft_id"):
            try:
                disp = dispatch_prefill_order(draft_id=str(check_res["draft_id"]))
                row["dispatched"] = True
                row["dispatch_detail"] = disp
                dispatched_count += 1
                if item["side"] == "SELL":
                    sim_cash += float(item["price"]) * int(item["shares"]) * 0.998
                else:
                    sim_cash = max(0.0, sim_cash - float(item["price"]) * int(item["shares"]))
            except Exception as exc:
                row["dispatch_detail"] = {"error": str(exc)}
                blocked_count += 1
        else:
            blocked_count += 1
        results.append(row)

    return {
        "status": "ok" if dispatched_count > 0 else "blocked",
        "account_id": acct["account_id"],
        "account_label": acct["label"],
        "mode": "prefill_only",
        "allow_submit": False,
        "total_orders": len(expanded),
        "dispatched_count": dispatched_count,
        "blocked_count": blocked_count,
        "results": results,
    }


def reconcile_ar3_shadow_ledger(
    *,
    account_id: str = DEFAULT_PRIMARY_ACCOUNT_ID,
    days: int = 20,
    base_dir: Optional[Path] = None,
    accounts_overview: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Shadow Ledger 对账：核对近 N 日 AR3 计划单 vs 实盘成交回执/台账（完成率与平均滑点）。"""
    pdir = _plans_dir(base_dir)
    files = sorted(pdir.glob(f"20*_{account_id}.json"), reverse=True)[:days]
    overview = accounts_overview if accounts_overview is not None else get_accounts_overview()
    acct = _extract_account_snapshot(overview, account_id=account_id)

    # 聚合券商近期回执 (date, code, side) -> {shares, amount}
    broker_fills: dict[tuple[str, str, str], dict[str, float]] = {}
    for f in acct.get("fills") or []:
        raw_d = str(f.get("date") or "").replace("-", "")
        if len(raw_d) != 8:
            continue
        d_iso = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
        c6 = str(f.get("code") or "").split(".")[0].zfill(6)
        side = str(f.get("side") or "").upper()
        qty = float(f.get("quantity") or 0)
        amt = float(f.get("amount") or (qty * float(f.get("price") or 0)))
        if qty <= 0 or side not in ("BUY", "SELL"):
            continue
        slot = broker_fills.setdefault((d_iso, c6, side), {"shares": 0.0, "amount": 0.0})
        slot["shares"] += qty
        slot["amount"] += amt

    daily_records: list[dict[str, Any]] = []
    tot_planned = 0
    tot_executed = 0
    slippages_bps: list[float] = []

    for fp in files:
        try:
            plan = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        dt = str(plan.get("date") or "")
        intents = plan.get("order_intents") or []
        # 结合当日手工/自动同步的 desk executions
        desk_execs = load_intraday_executions(dt) if dt else []
        exec_map: dict[tuple[str, str], dict[str, float]] = {}
        for (fd, fc, fs), v in broker_fills.items():
            if fd == dt:
                exec_map[(fc, fs)] = dict(v)
        for ex in desk_execs:
            c6 = str(ex.get("code") or "").split(".")[0].zfill(6)
            side = str(ex.get("side") or "").upper()
            if (c6, side) not in exec_map:
                sh = float(ex.get("shares") or 0)
                px = float(ex.get("price") or 0)
                if sh > 0 and px > 0:
                    exec_map[(c6, side)] = {"shares": sh, "amount": sh * px}

        matched_cnt = 0
        items_out: list[dict[str, Any]] = []
        for it in intents:
            c6 = str(it.get("code") or "")
            side = str(it.get("side") or "").upper()
            plan_sh = int(it.get("shares") or 0)
            plan_px = float(it.get("price") or 0.0)
            actual = exec_map.get((c6, side))
            act_sh = int(actual["shares"]) if actual else 0
            act_px = round(actual["amount"] / actual["shares"], 4) if (actual and actual["shares"] > 0) else None
            slip_bps = None
            if act_px and plan_px > 0:
                raw_diff = (act_px - plan_px) / plan_px if side == "BUY" else (plan_px - act_px) / plan_px
                slip_bps = round(raw_diff * 10000.0, 1)
                slippages_bps.append(slip_bps)
            if act_sh > 0:
                matched_cnt += 1
            items_out.append({
                "code": c6,
                "name": it.get("name"),
                "side": side,
                "plan_shares": plan_sh,
                "plan_price": plan_px,
                "actual_shares": act_sh,
                "actual_price": act_px,
                "slippage_bps": slip_bps,
                "status": "MATCHED" if act_sh >= plan_sh * 0.8 else ("PARTIAL" if act_sh > 0 else "UNEXECUTED"),
            })

        tot_planned += len(intents)
        tot_executed += matched_cnt
        daily_records.append({
            "date": dt,
            "regime": plan.get("regime"),
            "planned_orders": len(intents),
            "executed_orders": matched_cnt,
            "completion_pct": round(matched_cnt / len(intents) * 100.0, 1) if intents else 100.0,
            "items": items_out,
        })

    matched_count = sum(
        1
        for rec in daily_records
        for item in rec.get("items") or []
        if int(item.get("actual_shares") or 0) > 0
    )
    avg_abs_slippage_pct = (
        round(sum(abs(x) for x in slippages_bps) / len(slippages_bps) / 100.0, 4)
        if slippages_bps
        else None
    )
    return {
        "schema": "ar3_shadow_reconcile/1",
        "account_id": acct["account_id"],
        "account_label": acct["label"],
        "days_tracked": len(daily_records),
        "total_planned_orders": tot_planned,
        "total_executed_orders": tot_executed,
        "overall_completion_pct": round(tot_executed / tot_planned * 100.0, 1) if tot_planned > 0 else None,
        "avg_slippage_bps": round(sum(slippages_bps) / len(slippages_bps), 1) if slippages_bps else None,
        "summary": {
            "matched_count": matched_count,
            "avg_abs_slippage_pct": avg_abs_slippage_pct,
            "total_planned_orders": tot_planned,
            "total_executed_orders": tot_executed,
        },
        "daily_records": daily_records,
    }


def format_ar3_plan_wechat_markdown(plan: Mapping[str, Any]) -> str:
    """将 AR3 v3.0 今日精确买卖调仓单格式化为手机端一页式微信推送文案。"""
    acct = plan.get("account") or {}
    cf = plan.get("cash_flow") or {}
    cfg = plan.get("config") or {}
    sells = [o for o in (plan.get("sell_orders") or []) if int(o.get("suggested_shares") or 0) > 0]
    buys = plan.get("buy_orders") or []
    me = plan.get("money_effect_20d") or {}

    lines = [
        f"⚡ **AR4.8 今日最终买卖单 ({plan.get('date')})**",
        f"• 主力账号：{acct.get('label')}（总资产 ¥{acct.get('total_assets', 0):,.0f}｜可用 ¥{acct.get('available_cash', 0):,.0f}｜现仓位 {acct.get('position_pct', 0)}%）",
        f"• 大盘五态：**{plan.get('regime_label')}**｜个股模式：`{cfg.get('active_stock_mode')}`｜ETF底座：`{cfg.get('etf_core_mode')}`",
        "",
        f"📉 **【第一步·先卖清单】（共 {len(sells)} 笔，预计回款 ¥{cf.get('est_sell_proceeds', 0):,.0f}）**",
    ]
    if not sells:
        lines.append("• 今日无需卖出调仓")
    else:
        for o in sells:
            lines.append(
                f"• 卖 **{o['name']}({o['code']})** `{o['suggested_shares']}股` @ ≤¥{o['limit_price']} "
                f"（约¥{o['est_amount']:,.0f}｜{o['reason']}）"
            )

    lines.append("")
    lines.append(
        f"📈 **【第二步·后买清单】（现有现金可买 ¥{cf.get('immediate_buy_budget', 0):,.0f}｜卖后可买 ¥{cf.get('post_sell_buy_budget', 0):,.0f}）**"
    )
    if not buys:
        lines.append("• 今日无需买入新仓")
    else:
        for o in buys:
            lines.append(
                f"• 买 **{o['name']}({o['code']})** 现可买 `{o['immediate_shares']}股` / 卖后总买 `{o['post_sell_shares']}股` "
                f"@ ≥¥{o['limit_price']}（目标{o['target_weight_pct']}%｜止损参考 ¥{o['stop_loss_price']}）"
            )
            if o.get("qdii_notice"):
                lines.append(f"  ⚠️ {o['qdii_notice']}")

    if me.get("headline"):
        lines.append("")
        lines.append(f"🧭 **近20日赚钱效应**：{me['headline']}")

    lines.append("")
    lines.append("👉 打开作战台 `/g3/desk` 点「一键顺序预填至同花顺」，核对确认即可执行（零自动下单）。")
    return "\n".join(lines)
