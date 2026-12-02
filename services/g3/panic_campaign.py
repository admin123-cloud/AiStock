# -*- coding: utf-8 -*-
"""AR4.8 极端冰点 30m 战役跨日持久化与熊市 B 档退出引擎（严格对齐回测基线 A0_Orig_15mClose）。

核心纪律（严格对齐 AR4.8 实证回测 `backtest_benchmark.py` A0 口径，零新增参数）：
1. 冰点 30m 突破触发建仓后，进入 `T0 ~ T0+5` 活跃战役持有期与 `i+6` 冷却锁：
   - T+1 起合规模板真龙属于「策略预期内 · 冰点 B 档持有」，绝不因次日无新 30m 信号而误判为「预期外待清退」；
   - 冷却锁期内不续期、不加仓、不补买换股；提前离场的资金回流现金或避险 ETF（十年国债 511260 / 红利低波 512890）。
2. 熊市 B 档逐票退出判定（T+1 ~ T0+5，严格 15m K 线收盘确认）：
   - 峰值统计：仅纳入 `T0 15:00` 收盘价及 `T+1` 起连续竞价时段已闭合 `15m` K 线收盘价（`09:45, 10:00, ..., 15:00`），严禁 `09:15~09:29` 集合竞价虚盘或盘中未收盘毛刺污染 `peak_price`；
   - 硬止损：已闭合 `15m` 收盘价相对券商成本价 <= -6.0% → 立即清退卖出（豁免早盘防割肉延迟，第一时间保护本金）；
   - 移动追踪止盈：15m 确认峰值累计浮盈 >= +5.0% 后，已闭合 `15m` 收盘价自峰值回撤 <= -3.5% → 止盈离场；
   - 宽度修复止盈：全市场站上 MA20 宽度 >= 38.0% → 全员清退回防 ETF；
   - 时间止损：最晚持满 T0+5 交易日 14:40 收盘前清退离场。
3. 排雷硬违规遗留持仓特例（如上线前漏进的黄灯低催化/刚摘帽标的）：
   - 标记 `screening_violation=True`，不纳入合规目标持仓，保持可一键卖出状态，供人工逢反抽优先处置；若 15m 收盘破 -6% 硬止损同步强制告警。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))

DEFAULT_MAX_HOLD_DAYS = 5
DEFAULT_COOLDOWN_DAYS = 6
HARD_STOP_PCT = -6.0
TRAIL_ARM_PCT = 5.0
TRAIL_DD_PCT = -3.5
BREADTH_EXIT_THRESHOLD = 38.0
TIME_STOP_CUTOFF = dt_time(14, 40)

# A 股连续竞价标准 15m K 线闭合时刻（每日 16 根，与 stock.kline_minute_15 严格一致）
VALID_15M_CLOSE_HMS: frozenset[str] = frozenset({
    "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
})

_M15_CACHE_TTL_SEC = 30.0
_M15_STALE_FALLBACK_SEC = 900.0
_M15_CACHE: dict[str, dict[str, Any]] = {}
_M15_LOCK = threading.Lock()


def _is_15m_close_boundary(t: dt_time) -> bool:
    """判断给定北京时间是否恰好落在标准 15m 闭合时刻（仅用于无 15m K 线时的回退门禁）。"""
    return t.strftime("%H:%M") in VALID_15M_CLOSE_HMS


def _current_closed_15m_slot(now: datetime) -> str:
    """返回当前时刻之前（含当前）最近一个已闭合 15m 槽位键，跨 15m 整点自动失效缓存。"""
    t = now.time()
    d_str = now.strftime("%Y-%m-%d")
    if t < dt_time(9, 45):
        return f"{d_str} PRE"
    if t <= dt_time(11, 30):
        mins = (t.hour * 60 + t.minute) // 15 * 15
        return f"{d_str} {mins // 60:02d}:{mins % 60:02d}"
    if t < dt_time(13, 15):
        return f"{d_str} 11:30"
    if t <= dt_time(15, 0):
        mins = (t.hour * 60 + t.minute) // 15 * 15
        return f"{d_str} {mins // 60:02d}:{mins % 60:02d}"
    return f"{d_str} 15:00"


def _parse_bar_dt_bj(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    return None


def _filter_closed_15m_bars(
    raw_bars: Sequence[Mapping[str, Any]],
    *,
    entry_date: str,
    now_bj: datetime,
) -> tuple[Optional[float], list[tuple[str, str, float]]]:
    """过滤出严格已闭合的连续竞价 15m K 线收盘价（对齐 backtest_benchmark.py A0）。

    返回：
    - t0_close: 入场日 T0 15:00 已闭合收盘价（未到收盘或缺失则为 None）
    - post_entry_bars: T+1 起所有已闭合 15m bar [(YYYY-MM-DD, HH:MM, close), ...]（按时间升序去重）
    """
    t0_close: Optional[float] = None
    dedup: dict[tuple[str, str], float] = {}
    for row in raw_bars:
        if not isinstance(row, Mapping):
            continue
        dt = _parse_bar_dt_bj(row.get("datetime") or row.get("ts"))
        if dt is None or dt > now_bj:
            continue
        hm = dt.strftime("%H:%M")
        if hm not in VALID_15M_CLOSE_HMS:
            continue
        try:
            cl = float(row.get("close") or 0.0)
        except (TypeError, ValueError):
            continue
        if cl <= 0:
            continue
        d_str = dt.strftime("%Y-%m-%d")
        if d_str == entry_date:
            if hm == "15:00":
                t0_close = cl
        elif d_str > entry_date:
            dedup[(d_str, hm)] = cl
    post_bars = [(d_s, hm, dedup[(d_s, hm)]) for d_s, hm in sorted(dedup.keys())]
    return t0_close, post_bars


def fetch_panic_15m_bars(
    codes: Sequence[str],
    *,
    count: int = 128,
    now_bj: Optional[datetime] = None,
) -> dict[str, list[dict[str, Any]]]:
    """拉取活跃冰点持仓的真实 15m K 线（腾讯三入口容错 + 跨 15m 整点自动刷新的 30s 缓存）。"""
    from utils.market_sources import tencent_kline

    now = now_bj or datetime.now(BJ_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ_TZ)
    slot = _current_closed_15m_slot(now)
    now_mono = time.monotonic()

    out: dict[str, list[dict[str, Any]]] = {}
    for raw_code in codes:
        c6 = str(raw_code or "").split(".")[0].strip().zfill(6)
        if not c6:
            continue
        cached_rows: Optional[list[dict[str, Any]]] = None
        stale_rows: Optional[list[dict[str, Any]]] = None
        with _M15_LOCK:
            entry = _M15_CACHE.get(c6)
            if entry is not None:
                age = now_mono - float(entry.get("fetched_mono") or 0.0)
                if entry.get("slot") == slot and age < _M15_CACHE_TTL_SEC:
                    cached_rows = list(entry.get("rows") or [])
                elif age < _M15_STALE_FALLBACK_SEC:
                    stale_rows = list(entry.get("rows") or [])
        if cached_rows is not None:
            out[c6] = cached_rows
            continue
        try:
            res = tencent_kline.fetch_minute_kline(c6, "m15", count)
            rows = [
                {"datetime": str(r["datetime"]), "close": float(r["close"])}
                for r in (res.get("rows") or [])
                if r.get("datetime") and r.get("close") is not None
            ]
            if rows:
                with _M15_LOCK:
                    _M15_CACHE[c6] = {"slot": slot, "fetched_mono": now_mono, "rows": rows}
                out[c6] = rows
                continue
        except Exception:
            pass
        if stale_rows:
            out[c6] = stale_rows
    return out


def _campaign_path(base_dir: Optional[Path] = None) -> Path:
    root = base_dir or runtime_path("acct1_advisor")
    root.mkdir(parents=True, exist_ok=True)
    return root / "active_panic_campaign.json"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_date(val: Any) -> Optional[date]:
    s = str(val or "").strip()[:10]
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_weekday(d: date) -> bool:
    return d.weekday() < 5


def count_trading_days_between(start_str: str, end_str: str) -> int:
    """计算 start_str -> end_str 之间经过的交易日数（T0=0, T+1=1, ..., T+5=5）。"""
    d0 = _parse_date(start_str)
    d1 = _parse_date(end_str)
    if d0 is None or d1 is None or d1 <= d0:
        return 0
    cnt = 0
    cur = d0 + timedelta(days=1)
    while cur <= d1:
        if _is_weekday(cur):
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def add_trading_days(start_str: str, n: int) -> str:
    """从 start_str 往后推 n 个工作日，返回 YYYY-MM-DD。"""
    d0 = _parse_date(start_str)
    if d0 is None:
        return str(start_str or "")
    cur = d0
    rem = max(0, int(n))
    while rem > 0:
        cur += timedelta(days=1)
        if _is_weekday(cur):
            rem -= 1
    return cur.isoformat()


def load_active_panic_campaign(*, base_dir: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """读取当前持久化的 AR4.7 冰点战役档案；不存在或损坏返回 None。"""
    fp = _campaign_path(base_dir)
    if not fp.is_file():
        return None
    try:
        doc = json.loads(fp.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def save_active_panic_campaign(
    doc: Mapping[str, Any],
    *,
    base_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """原子落盘 AR4.7 冰点战役档案。"""
    out = dict(doc)
    _atomic_write_json(_campaign_path(base_dir), out)
    return out


def evaluate_panic_campaign_state(
    *,
    holdings: Sequence[Mapping[str, Any]],
    live_prices: Mapping[str, float],
    breadth_pct: Optional[float],
    now_bj: Optional[datetime] = None,
    account_id: str = "acct1",
    base_dir: Optional[Path] = None,
    persist_updates: bool = True,
    bars_15m_by_code: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> dict[str, Any]:
    """评估活跃冰点战役状态、逐票 B 档退出判决与 i+6 冷却锁。

    返回结构：
    - active: 是否存在未结束的冰点战役（持仓中或冷却期内）
    - in_cooldown: 是否处于 i+6 冷却锁（禁止新增/补买/换股）
    - held_days / max_hold_days / entry_date / exit_deadline_date / cooldown_until_date
    - positions: {code6: {...逐票 B 档判定...}}
    - compliant_hold_codes: set[str]（当前仍应作为策略预期内持有的合规冰点票）
    - exit_signal_codes: dict[str, dict]（已触发 B 档退出或排雷违规需卖出的票及原因）
    """
    now = now_bj or datetime.now(BJ_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BJ_TZ)
    today_str = now.strftime("%Y-%m-%d")

    doc = load_active_panic_campaign(base_dir=base_dir)
    if not doc or str(doc.get("account_id") or "acct1") != str(account_id):
        return {
            "active": False,
            "in_cooldown": False,
            "held_days": 0,
            "max_hold_days": DEFAULT_MAX_HOLD_DAYS,
            "cooldown_days": DEFAULT_COOLDOWN_DAYS,
            "entry_date": None,
            "exit_deadline_date": None,
            "cooldown_until_date": None,
            "positions": {},
            "compliant_hold_codes": [],
            "exit_signals": {},
            "summary": None,
        }

    entry_date = str(doc.get("entry_date") or "").strip()[:10]
    max_hold = int(doc.get("max_hold_trading_days") or DEFAULT_MAX_HOLD_DAYS)
    cooldown_days = int(doc.get("cooldown_trading_days") or DEFAULT_COOLDOWN_DAYS)
    held_days = count_trading_days_between(entry_date, today_str)
    exit_deadline = add_trading_days(entry_date, max_hold)
    cooldown_until = add_trading_days(entry_date, cooldown_days)

    # 若已超过冷却期且状态已结束，返回非活跃
    if str(doc.get("status") or "") == "closed" and held_days >= cooldown_days:
        return {
            "active": False,
            "in_cooldown": False,
            "held_days": held_days,
            "max_hold_days": max_hold,
            "cooldown_days": cooldown_days,
            "entry_date": entry_date,
            "exit_deadline_date": exit_deadline,
            "cooldown_until_date": cooldown_until,
            "positions": {},
            "compliant_hold_codes": [],
            "exit_signals": {},
            "summary": None,
        }

    holdings_map: dict[str, Mapping[str, Any]] = {}
    for h in holdings:
        c6 = str(h.get("code") or "").split(".")[0].strip().zfill(6)
        if c6 and int(h.get("shares") or 0) > 0:
            holdings_map[c6] = h

    raw_positions = doc.get("positions") if isinstance(doc.get("positions"), dict) else {}
    updated_positions: dict[str, dict[str, Any]] = {}
    eval_positions: dict[str, dict[str, Any]] = {}
    compliant_hold_codes: list[str] = []
    exit_signals: dict[str, dict[str, Any]] = {}
    dirty = False

    # 异常空快照防误清零保护：当券商持仓快照为空（如读账超时/残缺快照）时，绝不可将活跃冰点持仓误标为 exited
    snapshot_empty_guard = len(holdings_map) == 0

    still_held_count = 0
    for raw_code, pos in raw_positions.items():
        if not isinstance(pos, dict):
            continue
        c6 = str(raw_code).split(".")[0].strip().zfill(6)
        p_copy = dict(pos)
        h = holdings_map.get(c6)
        if h is None:
            if not snapshot_empty_guard and p_copy.get("status") != "exited":
                p_copy["status"] = "exited"
                p_copy["exited_at"] = today_str
                dirty = True
            updated_positions[c6] = p_copy
            continue

        # 实盘确有持仓时若此前因异常快照被误标为 exited，自动自愈恢复为 open
        if p_copy.get("status") != "open":
            p_copy["status"] = "open"
            p_copy.pop("exited_at", None)
            dirty = True

        still_held_count += 1
        entry_px = float(p_copy.get("entry_price") or h.get("cost_price") or h.get("current_price") or 0.0)
        live_px = float(live_prices.get(c6) or h.get("current_price") or entry_px)
        prev_peak = float(p_copy.get("peak_price") or entry_px)

        # 严格对齐现役回测基线 A0_Orig_15mClose（backtest_benchmark.py）：
        # 1. 优先使用真实已闭合 15m K 线收盘价（T0 15:00 收盘 + T+1 起 09:45~15:00 已闭合 bar）权威重算峰值与确认价，
        #    彻底杜绝 09:15~09:29 集合竞价虚盘或盘中未收盘脉冲污染 peak_price；
        # 2. 若外部未提供 15m K 线（如离线单测或行情暂缺），回退门禁仅在标准 15m 闭合整点允许更新峰值与触发判定。
        eff_peak = prev_peak
        confirm_px: Optional[float] = None
        confirm_bar_dt: Optional[str] = None
        confirm_source = "pending_15m_close"
        has_15m_confirm = False
        is_violation = bool(p_copy.get("screening_violation"))
        violation_note = str(p_copy.get("violation_note") or "AI 排雷硬禁买遗留持仓")

        hist_exit_action: Optional[str] = str(p_copy.get("exit_triggered_action") or "").strip() or None
        hist_exit_reason: str = str(p_copy.get("exit_triggered_reason") or "").strip()

        raw_bars = bars_15m_by_code.get(c6) if isinstance(bars_15m_by_code, Mapping) else None
        if raw_bars:
            t0_close, post_bars = _filter_closed_15m_bars(raw_bars, entry_date=entry_date, now_bj=now)
            if t0_close is not None or post_bars:
                peak_val = entry_px
                peak_ts = str(p_copy.get("peak_updated_at") or f"{entry_date} 15:00:00")
                if t0_close is not None and t0_close > peak_val:
                    peak_val = t0_close
                    peak_ts = f"{entry_date} 15:00:00"
                for b_date, b_hm, b_close in post_bars:
                    if b_close > peak_val:
                        peak_val = b_close
                        peak_ts = f"{b_date} {b_hm}:00"
                    if hist_exit_action is None and entry_px > 0:
                        b_pnl = round((b_close / entry_px - 1.0) * 100.0, 2)
                        b_peak_gain = round((peak_val / entry_px - 1.0) * 100.0, 2)
                        b_dd = round((b_close / peak_val - 1.0) * 100.0, 2) if peak_val > 0 else 0.0
                        b_dt = f"{b_date} {b_hm}"
                        if b_pnl <= HARD_STOP_PCT:
                            hist_exit_action = "SELL_VIOLATION_STOP" if is_violation else "EXIT_HARD_STOP"
                            hist_exit_reason = (
                                f"排雷违规持仓且 15m 收盘({b_dt})已触发 {HARD_STOP_PCT:.0f}% 硬止损（{b_pnl:+.2f}%），立即清退"
                                if is_violation
                                else f"15m 收盘({b_dt})触及冰点 B 档 {HARD_STOP_PCT:.0f}% 硬止损（成本 ¥{entry_px:.2f} → 15m收 ¥{b_close:.2f}，{b_pnl:+.2f}%）"
                            )
                        elif (not is_violation) and b_peak_gain >= TRAIL_ARM_PCT and b_dd <= TRAIL_DD_PCT:
                            b_trail_px = round(peak_val * (1.0 + TRAIL_DD_PCT / 100.0), 2)
                            hist_exit_action = "EXIT_TRAILING_STOP"
                            hist_exit_reason = (
                                f"15m 收盘({b_dt})触及冰点 B 档追踪止盈"
                                f"（15m峰值 +{b_peak_gain:.1f}% → 收盘回撤 {b_dd:.1f}%，跌破 ¥{b_trail_px:.2f}）"
                            )
                eff_peak = round(peak_val, 3)
                if round(prev_peak, 3) != eff_peak or p_copy.get("peak_source") != "15m_close":
                    p_copy["peak_price"] = eff_peak
                    p_copy["peak_updated_at"] = peak_ts
                    p_copy["peak_source"] = "15m_close"
                    dirty = True
            if held_days >= 1 and post_bars:
                last_d, last_hm, last_cl = post_bars[-1]
                confirm_px = last_cl
                confirm_bar_dt = f"{last_d} {last_hm}"
                confirm_source = "15m_close"
                has_15m_confirm = True
        elif held_days >= 1 and _is_15m_close_boundary(now.time()):
            if live_px > eff_peak:
                eff_peak = round(live_px, 3)
                p_copy["peak_price"] = eff_peak
                p_copy["peak_updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
                p_copy["peak_source"] = "15m_boundary_fallback"
                dirty = True
            confirm_px = live_px
            confirm_bar_dt = now.strftime("%Y-%m-%d %H:%M")
            confirm_source = "15m_boundary_fallback"
            has_15m_confirm = True

        pnl_pct = round((live_px / entry_px - 1.0) * 100.0, 2) if entry_px > 0 else 0.0
        peak_gain_pct = round((eff_peak / entry_px - 1.0) * 100.0, 2) if entry_px > 0 else 0.0
        dd_from_peak_pct = round((live_px / eff_peak - 1.0) * 100.0, 2) if eff_peak > 0 else 0.0
        confirm_pnl_pct = (
            round((confirm_px / entry_px - 1.0) * 100.0, 2)
            if (has_15m_confirm and confirm_px is not None and entry_px > 0)
            else None
        )
        confirm_dd_from_peak_pct = (
            round((confirm_px / eff_peak - 1.0) * 100.0, 2)
            if (has_15m_confirm and confirm_px is not None and eff_peak > 0)
            else None
        )
        stop_px = round(entry_px * (1.0 + HARD_STOP_PCT / 100.0), 2) if entry_px > 0 else None
        trail_arm_px = round(entry_px * (1.0 + TRAIL_ARM_PCT / 100.0), 2) if entry_px > 0 else None
        trail_armed = peak_gain_pct >= TRAIL_ARM_PCT
        trail_stop_px = round(eff_peak * (1.0 + TRAIL_DD_PCT / 100.0), 2) if (trail_armed and eff_peak > 0) else None

        action = "HOLD_BTIER"
        exit_reason = ""
        bypass_floor_guard = False

        if is_violation:
            if hist_exit_action == "SELL_VIOLATION_STOP":
                action = "SELL_VIOLATION_STOP"
                exit_reason = hist_exit_reason
                bypass_floor_guard = True
            elif held_days >= 1 and confirm_pnl_pct is not None and confirm_pnl_pct <= HARD_STOP_PCT:
                action = "SELL_VIOLATION_STOP"
                exit_reason = f"排雷违规持仓且 15m 收盘({confirm_bar_dt})已触发 {HARD_STOP_PCT:.0f}% 硬止损（{confirm_pnl_pct:+.2f}%），立即清退"
                bypass_floor_guard = True
            else:
                action = "SELL_VIOLATION"
                exit_reason = f"{violation_note}；逢反抽优先清退（严守 15m 收盘 {HARD_STOP_PCT:.0f}% 止损 ¥{stop_px}）"
                bypass_floor_guard = False
        elif held_days == 0:
            action = "HOLD_T0"
        elif hist_exit_action in ("EXIT_HARD_STOP", "EXIT_TRAILING_STOP"):
            action = hist_exit_action
            exit_reason = hist_exit_reason
            bypass_floor_guard = True
        elif confirm_pnl_pct is not None and confirm_pnl_pct <= HARD_STOP_PCT:
            action = "EXIT_HARD_STOP"
            exit_reason = (
                f"15m 收盘({confirm_bar_dt})触及冰点 B 档 {HARD_STOP_PCT:.0f}% 硬止损"
                f"（成本 ¥{entry_px:.2f} → 15m收 ¥{confirm_px:.2f}，{confirm_pnl_pct:+.2f}%）"
            )
            bypass_floor_guard = True
        elif trail_armed and confirm_dd_from_peak_pct is not None and confirm_dd_from_peak_pct <= TRAIL_DD_PCT:
            action = "EXIT_TRAILING_STOP"
            exit_reason = (
                f"15m 收盘({confirm_bar_dt})触及冰点 B 档追踪止盈"
                f"（15m峰值 +{peak_gain_pct:.1f}% → 收盘回撤 {confirm_dd_from_peak_pct:.1f}%，跌破 ¥{trail_stop_px:.2f}）"
            )
            bypass_floor_guard = True
        elif breadth_pct is not None and float(breadth_pct) >= BREADTH_EXIT_THRESHOLD:
            action = "EXIT_BREADTH_RECOVERY"
            exit_reason = f"全市场宽度已修复至 {float(breadth_pct):.1f}% ≥ {BREADTH_EXIT_THRESHOLD:.0f}%，按冰点纪律清退回防 ETF"
            bypass_floor_guard = True
        elif held_days > max_hold or (held_days == max_hold and now.time() >= TIME_STOP_CUTOFF):
            action = "EXIT_TIME_STOP"
            exit_reason = f"已达冰点最长持仓窗口 T+{held_days}/{max_hold}（截止 {exit_deadline} 尾盘），时间止损离场"
            bypass_floor_guard = True

        if action in ("EXIT_HARD_STOP", "EXIT_TRAILING_STOP", "SELL_VIOLATION_STOP"):
            if p_copy.get("exit_triggered_action") != action:
                p_copy["exit_triggered_action"] = action
                p_copy["exit_triggered_reason"] = exit_reason
                dirty = True

        item_eval = {
            "code": c6,
            "name": str(p_copy.get("name") or h.get("name") or c6),
            "entry_date": entry_date,
            "held_days": held_days,
            "max_hold_days": max_hold,
            "exit_deadline_date": exit_deadline,
            "entry_price": round(entry_px, 3),
            "live_price": round(live_px, 3),
            "confirm_price": round(confirm_px, 3) if confirm_px is not None else None,
            "confirm_bar_dt": confirm_bar_dt,
            "confirm_source": confirm_source,
            "peak_price": round(eff_peak, 3),
            "pnl_pct": pnl_pct,
            "confirm_pnl_pct": confirm_pnl_pct,
            "peak_gain_pct": peak_gain_pct,
            "dd_from_peak_pct": dd_from_peak_pct,
            "confirm_dd_from_peak_pct": confirm_dd_from_peak_pct,
            "stop_loss_price": stop_px,
            "trail_arm_price": trail_arm_px,
            "trail_armed": trail_armed,
            "trail_stop_price": trail_stop_px,
            "screening_violation": is_violation,
            "violation_note": violation_note if is_violation else "",
            "action": action,
            "exit_reason": exit_reason,
            "bypass_floor_guard": bypass_floor_guard,
        }
        eval_positions[c6] = item_eval
        updated_positions[c6] = p_copy

        if action in ("HOLD_BTIER", "HOLD_T0"):
            compliant_hold_codes.append(c6)
        else:
            exit_signals[c6] = item_eval

    in_cooldown = held_days < cooldown_days
    new_status = "active" if still_held_count > 0 else ("cooldown" if in_cooldown else "closed")
    if doc.get("status") != new_status:
        dirty = True

    if persist_updates and dirty:
        new_doc = {
            **doc,
            "status": new_status,
            "positions": updated_positions,
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            save_active_panic_campaign(new_doc, base_dir=base_dir)
        except Exception:
            pass

    active = still_held_count > 0 or in_cooldown
    summary = (
        f"冰点战役 T+{held_days}/{max_hold}（入场 {entry_date} · 最晚 {exit_deadline} 离场 · "
        f"i+6 冷却锁至 {cooldown_until} 不换股）"
        if active
        else None
    )
    return {
        "active": active,
        "status": new_status,
        "in_cooldown": in_cooldown,
        "held_days": held_days,
        "max_hold_days": max_hold,
        "cooldown_days": cooldown_days,
        "entry_date": entry_date,
        "exit_deadline_date": exit_deadline,
        "cooldown_until_date": cooldown_until,
        "still_held_count": still_held_count,
        "positions": eval_positions,
        "compliant_hold_codes": compliant_hold_codes,
        "exit_signals": exit_signals,
        "summary": summary,
    }
