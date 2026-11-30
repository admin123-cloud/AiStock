# -*- coding: utf-8 -*-
"""AR4.8 进攻期个股持久化持仓账本与日收盘趋势退出引擎（严格对齐 simulate_ar45_physical）。

核心纪律（零新增参数，100% 对齐 ar45_calmar_deep_research.py lines 510-542 & 784-790）：
1. 进攻期买入的合规个股，入场后**绝不因涨超买点区间掉出 F2A/F3A 每日选股榜而提前清仓**；
2. 大盘切入 `balanced`（横盘平衡）时，仅停止新开进攻个股，**已有进攻个股继续按日收盘趋势规则持有**；
3. 仅在以下 5 种条件满足时触发卖出（严格基于已收盘日线 `last_close` 与入场后最高日收盘 `peak_close`）：
   - 日收盘硬止损：`last_close / entry_price - 1 <= -10.0%`；
   - 日收盘宽追踪止盈：`last_close / peak_close - 1 <= -10.0%`；
   - 大盘切防守/极端冰点：`regime in ("defensive", "extreme_panic")`；
   - 估值逃顶熔断：`0 < erp_pct < 5.0`；
   - 满期轮换：`days_held >= 60` 交易日。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from services.g3.panic_campaign import count_trading_days_between
from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))

OFFENSIVE_HARD_STOP_PCT = -10.0
OFFENSIVE_TRAIL_DD_PCT = -10.0
OFFENSIVE_MAX_HOLD_DAYS = 60
OFFENSIVE_ERP_EXIT_PCT = 5.0


def _ledger_path(base_dir: Optional[Path] = None) -> Path:
    root = base_dir or runtime_path("acct1_advisor")
    root.mkdir(parents=True, exist_ok=True)
    return root / "active_offensive_positions.json"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_offensive_positions(*, base_dir: Optional[Path] = None) -> dict[str, Any]:
    fp = _ledger_path(base_dir)
    if not fp.is_file():
        return {"schema": "ar48_offensive_positions/1", "account_id": "acct1", "positions": {}}
    try:
        doc = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("positions"), dict):
            return doc
    except Exception:
        pass
    return {"schema": "ar48_offensive_positions/1", "account_id": "acct1", "positions": {}}


def save_offensive_positions(doc: Mapping[str, Any], *, base_dir: Optional[Path] = None) -> dict[str, Any]:
    out = dict(doc)
    _atomic_write_json(_ledger_path(base_dir), out)
    return out


def fetch_offensive_daily_closes(
    codes: Sequence[str],
    *,
    since_date: str,
    max_trade_date: str,
) -> dict[str, list[tuple[str, float]]]:
    """从 ClickHouse stock.kline_daily 拉取已收盘日线收盘价（严格 <= max_trade_date，不含未收盘盘中bar）。"""
    clean_codes = sorted({str(c).split(".")[0].strip().zfill(6) for c in codes if str(c).strip()})
    if not clean_codes or not since_date or not max_trade_date:
        return {}
    try:
        from services.mining.ar4_macro_service import _ch_query_df

        ts_codes = [
            f"{c}.SH" if c.startswith(("6", "9")) else (f"{c}.BJ" if c.startswith(("4", "8")) else f"{c}.SZ")
            for c in clean_codes
        ]
        sc_sql = ",".join(f"'{c}'" for c in ts_codes)
        df = _ch_query_df(
            f"""
            SELECT code, toString(trade_date) AS d, close
            FROM stock.kline_daily FINAL
            WHERE code IN ({sc_sql})
              AND trade_date >= '{since_date}'
              AND trade_date <= '{max_trade_date}'
              AND close > 0
            ORDER BY code, trade_date
            """,
            timeout=10,
        )
        out: dict[str, list[tuple[str, float]]] = {}
        if df is not None and not df.empty:
            for row in df.itertuples(index=False):
                c6 = str(row.code).split(".")[0].zfill(6)
                out.setdefault(c6, []).append((str(row.d)[:10], float(row.close)))
        return out
    except Exception:
        return {}


def evaluate_offensive_positions_state(
    *,
    holdings: Sequence[Mapping[str, Any]],
    live_prices: Mapping[str, float],
    regime: str,
    erp_pct: Optional[float] = None,
    candidate_pool_codes: Optional[Sequence[str]] = None,
    excluded_codes: Optional[Sequence[str]] = None,
    now_bj: Optional[datetime] = None,
    account_id: str = "acct1",
    base_dir: Optional[Path] = None,
    persist_updates: bool = True,
    daily_closes_by_code: Optional[Mapping[str, Sequence[tuple[str, float]]]] = None,
) -> dict[str, Any]:
    """评估 AR4.8 进攻期个股趋势持仓与 5 项日收盘退出判定。"""
    now = now_bj or datetime.now(BJ_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ_TZ)
    today_str = now.strftime("%Y-%m-%d")
    include_today_close = now.time() >= dt_time(15, 5)

    doc = load_offensive_positions(base_dir=base_dir)
    if str(doc.get("account_id") or "acct1") != str(account_id):
        doc = {"schema": "ar48_offensive_positions/1", "account_id": str(account_id), "positions": {}}

    raw_positions: dict[str, Any] = dict(doc.get("positions") or {})
    excluded_set = {str(c).split(".")[0].strip().zfill(6) for c in (excluded_codes or []) if c}
    cand_set = {str(c).split(".")[0].strip().zfill(6) for c in (candidate_pool_codes or []) if c}
    is_offensive = regime in ("offensive", "extreme_offensive")

    holdings_map: dict[str, Mapping[str, Any]] = {}
    for h in holdings:
        if h.get("is_etf"):
            continue
        c6 = str(h.get("code") or "").split(".")[0].strip().zfill(6)
        if c6 and int(h.get("shares") or 0) > 0:
            holdings_map[c6] = h

    snapshot_empty_guard = len(holdings) == 0
    dirty = False

    # 在进攻期自动纳管新成交且处于进攻候选池（F2A/F3A）的合规个股，避免手工补录
    if is_offensive and cand_set:
        for c6, h in holdings_map.items():
            if c6 in excluded_set:
                continue
            existing = raw_positions.get(c6)
            if (not isinstance(existing, dict) or existing.get("status") != "open") and c6 in cand_set:
                ep = float(h.get("cost_price") or h.get("current_price") or live_prices.get(c6) or 0.0)
                if ep > 0:
                    raw_positions[c6] = {
                        "code": c6,
                        "name": str(h.get("name") or c6),
                        "entry_date": today_str,
                        "entry_price": round(ep, 3),
                        "peak_close": round(ep, 3),
                        "last_close": round(ep, 3),
                        "status": "open",
                        "peak_updated_at": today_str,
                    }
                    dirty = True

    updated_positions: dict[str, dict[str, Any]] = {}
    eval_positions: dict[str, dict[str, Any]] = {}
    hold_codes: list[str] = []
    exit_signals: dict[str, dict[str, Any]] = {}

    erp_overheated = erp_pct is not None and 0.0 < float(erp_pct) < OFFENSIVE_ERP_EXIT_PCT

    for raw_code, pos in raw_positions.items():
        if not isinstance(pos, dict):
            continue
        c6 = str(raw_code).split(".")[0].strip().zfill(6)
        p_copy = dict(pos)
        if c6 in excluded_set:
            updated_positions[c6] = p_copy
            continue

        h = holdings_map.get(c6)
        if h is None:
            if not snapshot_empty_guard and p_copy.get("status") != "exited":
                p_copy["status"] = "exited"
                p_copy["exited_at"] = today_str
                dirty = True
            updated_positions[c6] = p_copy
            continue

        if p_copy.get("status") != "open":
            # 已清仓过的旧记录不再自动复活（除非上方进攻期新买重新纳管）
            updated_positions[c6] = p_copy
            continue

        entry_date = str(p_copy.get("entry_date") or today_str).strip()[:10]
        entry_px = float(p_copy.get("entry_price") or h.get("cost_price") or h.get("current_price") or 0.0)
        live_px = float(live_prices.get(c6) or h.get("current_price") or entry_px)
        prev_peak = float(p_copy.get("peak_close") or entry_px)
        prev_last_close = float(p_copy.get("last_close") or entry_px)
        days_held = count_trading_days_between(entry_date, today_str)

        eff_peak = max(entry_px, prev_peak)
        last_close = prev_last_close
        last_close_date = str(p_copy.get("last_close_date") or entry_date)

        # 若有权威日线收盘序列（ClickHouse kline_daily），严格对齐 simulate_ar45_physical 重算 peak_close 与 last_close
        bars = daily_closes_by_code.get(c6) if isinstance(daily_closes_by_code, Mapping) else None
        if bars:
            valid_bars = [
                (str(d)[:10], float(cl))
                for d, cl in bars
                if float(cl) > 0
                and str(d)[:10] >= entry_date
                and (str(d)[:10] <= today_str if include_today_close else str(d)[:10] < today_str)
            ]
            valid_bars.sort(key=lambda x: x[0])
            if valid_bars:
                peak_val = entry_px
                peak_d = entry_date
                for bd, bcl in valid_bars:
                    if bcl > peak_val:
                        peak_val = bcl
                        peak_d = bd
                eff_peak = round(peak_val, 3)
                last_close_date, last_cl = valid_bars[-1]
                last_close = round(last_cl, 3)
                if (
                    round(prev_peak, 3) != eff_peak
                    or round(prev_last_close, 3) != last_close
                    or p_copy.get("last_close_date") != last_close_date
                ):
                    p_copy["peak_close"] = eff_peak
                    p_copy["peak_updated_at"] = peak_d
                    p_copy["last_close"] = last_close
                    p_copy["last_close_date"] = last_close_date
                    dirty = True

        ret_close_pct = round((last_close / entry_px - 1.0) * 100.0, 2) if entry_px > 0 else 0.0
        dd_peak_pct = round((last_close / eff_peak - 1.0) * 100.0, 2) if eff_peak > 0 else 0.0
        peak_gain_pct = round((eff_peak / entry_px - 1.0) * 100.0, 2) if entry_px > 0 else 0.0
        stop_px = round(entry_px * (1.0 + OFFENSIVE_HARD_STOP_PCT / 100.0), 2) if entry_px > 0 else None
        trail_stop_px = round(eff_peak * (1.0 + OFFENSIVE_TRAIL_DD_PCT / 100.0), 2) if eff_peak > 0 else None

        action = "HOLD_OFFENSIVE"
        exit_reason = ""
        bypass_floor_guard = False

        if days_held >= 1 and ret_close_pct <= OFFENSIVE_HARD_STOP_PCT:
            action = "EXIT_HARD_STOP"
            exit_reason = (
                f"日收盘({last_close_date})触及进攻腿 {OFFENSIVE_HARD_STOP_PCT:.0f}% 硬止损"
                f"（成本 ¥{entry_px:.2f} → 日收 ¥{last_close:.2f}，{ret_close_pct:+.2f}%）"
            )
            bypass_floor_guard = True
        elif days_held >= 1 and dd_peak_pct <= OFFENSIVE_TRAIL_DD_PCT:
            action = "EXIT_TRAILING_STOP"
            exit_reason = (
                f"日收盘({last_close_date})触及进攻腿 {OFFENSIVE_TRAIL_DD_PCT:.0f}% 宽追踪止盈"
                f"（日收峰值 ¥{eff_peak:.2f} → 日收 ¥{last_close:.2f}，回撤 {dd_peak_pct:.2f}%）"
            )
            bypass_floor_guard = True
        elif regime in ("defensive", "extreme_panic"):
            action = "EXIT_REGIME_DEFENSIVE"
            exit_reason = f"大盘切入 {regime} 防守周期，按 AR4.8 纪律清仓进攻个股切回防守 ETF"
        elif erp_overheated:
            action = "EXIT_ERP_OVERHEAT"
            exit_reason = f"沪深300 ERP={float(erp_pct):.2f}% < 5.0% 估值过热逃顶，强制清仓进攻个股"
        elif days_held >= OFFENSIVE_MAX_HOLD_DAYS:
            action = "EXIT_MAX_HOLD"
            exit_reason = f"进攻个股已满 {days_held}/{OFFENSIVE_MAX_HOLD_DAYS} 交易日轮换周期"

        item_eval = {
            "code": c6,
            "name": str(p_copy.get("name") or h.get("name") or c6),
            "entry_date": entry_date,
            "days_held": days_held,
            "max_hold_days": OFFENSIVE_MAX_HOLD_DAYS,
            "entry_price": round(entry_px, 3),
            "live_price": round(live_px, 3),
            "last_close": round(last_close, 3),
            "last_close_date": last_close_date,
            "peak_close": round(eff_peak, 3),
            "peak_gain_pct": peak_gain_pct,
            "ret_close_pct": ret_close_pct,
            "dd_from_peak_pct": dd_peak_pct,
            "stop_loss_price": stop_px,
            "trail_stop_price": trail_stop_px,
            "action": action,
            "exit_reason": exit_reason,
            "bypass_floor_guard": bypass_floor_guard,
        }
        eval_positions[c6] = item_eval
        updated_positions[c6] = p_copy

        if action == "HOLD_OFFENSIVE":
            hold_codes.append(c6)
        else:
            exit_signals[c6] = item_eval

    if persist_updates and dirty:
        try:
            save_offensive_positions(
                {
                    **doc,
                    "account_id": str(account_id),
                    "positions": updated_positions,
                    "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                },
                base_dir=base_dir,
            )
        except Exception:
            pass

    return {
        "active": len(hold_codes) > 0 or len(exit_signals) > 0,
        "positions": eval_positions,
        "hold_codes": hold_codes,
        "exit_signals": exit_signals,
    }
