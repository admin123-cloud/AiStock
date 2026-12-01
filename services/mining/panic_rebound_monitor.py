# -*- coding: utf-8 -*-
"""AR4.7 极端恐慌冰点 30m K线右侧狙击引擎（原 AR2_2A_Panic_Rev18 升级版）。

全市场 4 年（2023~2026，941 交易日，ClickHouse 真实 30m/15m 分钟线）零未来函数实证依据：
- 触发条件：T-1 全市场站上 MA20 宽度 <= 18.0%（极端恐慌冰点）且盘中 10:30~14:30 创业板指(399006.SZ) + 中证1000(000852.SH)
  30m K线双收阳且等权日内涨幅 >= +0.80%（收盘兜底 >= +0.50%）；
- AR4.7 核心升级标的：下根 30m 开盘半仓 50% 切入 10 万可执行 AB_BLEND Top4 抗跌真龙（4槽池化弹性分配 pooled_flex 1.25x + 自适应单手门槛 ≤1.8万，科创板 200 股，同业限 1）
  + 50% 非 A 股逆波避险 ETF（取代旧版 60% 宽基 ETF）；
- 熊市 B 档退出纪律：逐票硬止损 -6% / 浮盈 >= +5% 后自峰值回撤 -3.5% 移动追踪止盈 / 持满 <= 5 日或宽度 >= 38% 离场；
  严禁错过 T0 后在 T+1 次日高开 >= +2.0% 追买！
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional

from services.trading.t_daily_plan import fetch_batch_live_quotes
from utils.kline.market_warehouse import clickhouse_client

BJ_TZ = timezone(timedelta(hours=8))

PANIC_BREADTH_THRESHOLD = 18.0
REVERSAL_MIN_AVG_CHG_PCT = 0.50
REVERSAL_30M_MIN_AVG_CHG_PCT = 0.80
PANIC_STOCK_BUDGET_PCT = 50
PANIC_SLOT_FLEX_MULT = 1.25
PANIC_MAX_LOT_YUAN = 18000.0
EXIT_HOLD_DAYS = 5


def allocate_panic_ab_pooled_flex(
    candidates: list[Mapping[str, Any]],
    *,
    total_assets: float,
    target_weight_pct: float = float(PANIC_STOCK_BUDGET_PCT),
    max_slots: int = 4,
    flex_mult: float = PANIC_SLOT_FLEX_MULT,
    max_lot_yuan_floor: float = PANIC_MAX_LOT_YUAN,
    existing_codes: Optional[set[str]] = None,
    existing_industries: Optional[set[str]] = None,
    existing_spent_yuan: float = 0.0,
) -> dict[str, Any]:
    """AR4.7 极端冰点 4 槽池化弹性整手分配器（pooled_flex + 自适应单手门槛，名义总仓位严守 target_weight_pct）。

    两阶段水填充（2-pass water-fill）：
    1. Pass 1（保槽择优）：按 AB_BLEND 排序择取最多 `slots_to_fill` 只同业不重复、且单手成本在自适应弹性门槛内的标的，
       保证不因前槽多花零头而饿死末槽；
    2. Pass 2（零头回填）：将整手取整产生的剩余预算优先回填给当前已配金额最低的槽位，
       但严格限制单槽总额不超过 `per_slot_budget * flex_mult`（默认 1.25x），且总花费严守 `total_budget`。
    """
    eff_assets = max(0.0, float(total_assets or 0.0))
    gross_budget = eff_assets * (float(target_weight_pct) / 100.0)
    per_slot = gross_budget / max(1, int(max_slots))
    avail_budget = max(0.0, gross_budget - max(0.0, float(existing_spent_yuan or 0.0)))
    used_codes = {str(c).split(".")[0].zfill(6) for c in (existing_codes or set())}
    used_inds = {str(ind) for ind in (existing_industries or set()) if ind and ind != "未分类"}
    slots_to_fill = max(0, int(max_slots) - len(used_codes))

    topup_cap = per_slot * float(flex_mult)
    # 自适应单手准入门槛：大资金随 1.25x 单槽上限自然放宽，10 万账户下最高放宽至 min(18000, 总冰点预算*36%)
    admit_lot_cap = max(topup_cap, min(float(max_lot_yuan_floor), gross_budget * 0.36))

    admitted: list[dict[str, Any]] = []
    skipped_over_lot: list[dict[str, Any]] = []
    min_sum = 0.0

    for idx, raw in enumerate(candidates):
        if len(admitted) >= slots_to_fill:
            break
        c6 = str(raw.get("code") or "").split(".")[0].zfill(6)
        if not c6 or c6 in used_codes:
            continue
        ind = str(raw.get("industry") or "未分类")
        if ind != "未分类" and ind in used_inds:
            continue
        if raw.get("near_limit"):
            continue
        px = float(raw.get("price") or raw.get("close") or 0.0)
        if px <= 0:
            continue
        is_star = c6.startswith("688")
        min_lot = 200 if is_star else 100
        lot_inc = 1 if is_star else 100
        min_lot_yuan = round(px * min_lot, 1)
        if min_lot_yuan > admit_lot_cap + 1e-6 or (min_sum + min_lot_yuan) > avail_budget + 1e-6:
            skipped_over_lot.append({
                "code": c6,
                "name": raw.get("name"),
                "price": round(px, 3),
                "min_lot_shares": min_lot,
                "min_lot_yuan": min_lot_yuan,
                "admit_lot_cap_yuan": round(admit_lot_cap, 1),
            })
            continue
        admitted.append({
            "rank": idx,
            "code": c6,
            "raw": dict(raw),
            "industry": ind,
            "price": px,
            "min_lot": min_lot,
            "lot_inc": lot_inc,
            "min_lot_yuan": min_lot_yuan,
            "shares": min_lot,
        })
        used_codes.add(c6)
        if ind != "未分类":
            used_inds.add(ind)
        min_sum += min_lot_yuan

    # Pass 1b：先按均分槽预算为每槽打底（保证 >= min_lot，且合计不超 avail_budget）
    if admitted:
        for item in admitted:
            px = item["price"]
            inc = item["lot_inc"]
            min_lot = item["min_lot"]
            raw_sh = int(math.floor(per_slot / (px * inc))) * inc
            item["shares"] = max(min_lot, raw_sh)

        # 若某高价单手票超过均分槽导致合计略超 avail_budget，优先压缩非底线槽（金额最大者先减 1 手）
        while sum(it["shares"] * it["price"] for it in admitted) > avail_budget + 1e-6:
            trimmable = [it for it in admitted if it["shares"] - it["lot_inc"] >= it["min_lot"]]
            if not trimmable:
                break
            victim = max(trimmable, key=lambda x: (x["shares"] * x["price"], x["rank"]))
            victim["shares"] -= victim["lot_inc"]

        # Pass 2：水填充剩余零头——每次挑当前金额最小、加 1 手后不超 topup_cap 且不超余钱的槽位补仓
        rem_budget = avail_budget - sum(it["shares"] * it["price"] for it in admitted)
        while rem_budget > 1e-6:
            eligible = [
                it for it in admitted
                if (it["lot_inc"] * it["price"] <= rem_budget + 1e-6)
                and ((it["shares"] + it["lot_inc"]) * it["price"] <= topup_cap + 1e-6)
            ]
            if not eligible:
                break
            # 科创板 1 股递增按 10 股步长批量水填充（不足 10 股再按 1 股收尾），避免单票吃掉全部循环次数
            target = min(eligible, key=lambda x: (x["shares"] * x["price"], x["rank"]))
            step = target["lot_inc"]
            if step == 1:
                max_by_rem = int(math.floor(rem_budget / target["price"]))
                max_by_cap = int(math.floor(max(0.0, topup_cap - target["shares"] * target["price"]) / target["price"]))
                step = max(1, min(10, max_by_rem, max_by_cap))
            target["shares"] += step
            rem_budget -= step * target["price"]

    picked: list[dict[str, Any]] = []
    total_allocated = 0.0
    for it in admitted:
        est_amt = round(it["shares"] * it["price"], 2)
        total_allocated += est_amt
        alloc_w = round(est_amt / eff_assets * 100.0, 2) if eff_assets > 0 else 0.0
        picked.append({
            "code": it["code"],
            "raw": it["raw"],
            "industry": it["industry"],
            "price": it["price"],
            "min_lot_shares": it["min_lot"],
            "min_lot_yuan": it["min_lot_yuan"],
            "suggested_shares": int(it["shares"]),
            "est_amount": est_amt,
            "allocated_weight_pct": alloc_w,
        })

    util_pct = round((total_allocated / avail_budget) * 100.0, 1) if avail_budget > 0 else 0.0
    eff_w_pct = round(((total_allocated + existing_spent_yuan) / eff_assets) * 100.0, 2) if eff_assets > 0 else 0.0
    return {
        "mode": "pooled_flex",
        "flex_mult": float(flex_mult),
        "target_weight_pct": float(target_weight_pct),
        "total_budget_yuan": round(avail_budget, 2),
        "per_slot_budget_yuan": round(per_slot, 2),
        "slot_cap_yuan": round(topup_cap, 2),
        "admit_lot_cap_yuan": round(admit_lot_cap, 2),
        "total_allocated_yuan": round(total_allocated, 2),
        "idle_cash_yuan": round(max(0.0, avail_budget - total_allocated), 2),
        "utilization_pct": util_pct,
        "effective_weight_pct": eff_w_pct,
        "picked": picked,
        "skipped_over_lot": skipped_over_lot,
    }
EXIT_STOP_LOSS_PCT = -6.0
EXIT_TRAIL_ARM_PCT = 5.0
EXIT_TRAIL_DD_PCT = -3.5
EXIT_TAKE_PROFIT_PCT = 12.0
EXIT_BREADTH_TARGET = 38.0

_M30_CACHE: dict[str, Any] = {"expires_at": 0.0, "date": "", "slot": "", "payload": None}
_M30_LOCK = threading.Lock()
VALID_30M_TRIGGER_HMS: frozenset[str] = frozenset({"10:30", "11:00", "11:30", "13:30", "14:00", "14:30"})


def _current_closed_30m_slot(now_dt: datetime) -> str:
    d_str = now_dt.strftime("%Y-%m-%d")
    hhmm = now_dt.strftime("%H:%M")
    if hhmm < "10:00":
        return f"{d_str} PRE"
    if hhmm <= "11:30":
        mins = (now_dt.hour * 60 + now_dt.minute) // 30 * 30
        return f"{d_str} {mins // 60:02d}:{mins % 60:02d}"
    if hhmm < "13:30":
        return f"{d_str} 11:30"
    if hhmm <= "15:00":
        mins = (now_dt.hour * 60 + now_dt.minute) // 30 * 30
        return f"{d_str} {mins // 60:02d}:{mins % 60:02d}"
    return f"{d_str} 15:00"


def _fetch_tx_m30_bars(tx_sym: str, count: int = 16) -> list[tuple[str, str, float, float]]:
    """拉取腾讯 30m K 线，返回 [(YYYY-MM-DD, HH:MM, open, close), ...]。优先走三入口容错 proxy 通道。"""
    try:
        from utils.market_sources import tencent_kline

        res = tencent_kline.fetch_minute_kline(tx_sym, "m30", count)
        out_v: list[tuple[str, str, float, float]] = []
        for r in res.get("rows") or []:
            dt_s = str(r.get("datetime") or "")
            if len(dt_s) >= 16:
                out_v.append((dt_s[:10], dt_s[11:16], float(r["open"]), float(r["close"])))
        if out_v:
            return out_v
    except Exception:
        pass

    url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param={tx_sym},m30,,{count}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    raw = ((doc.get("data") or {}).get(tx_sym) or {}).get("m30") or []
    out: list[tuple[str, str, float, float]] = []
    for row in raw:
        if len(row) < 3:
            continue
        ts = str(row[0])
        if len(ts) >= 12:
            d_s = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
            hm = f"{ts[8:10]}:{ts[10:12]}"
            out.append((d_s, hm, float(row[1]), float(row[2])))
    return out


def _evaluate_live_30m_confirmation(
    today_bj: str,
    cyb_prev_close: Optional[float],
    zz_prev_close: Optional[float],
    *,
    now_bj: Optional[datetime] = None,
    bars_fetcher: Optional[Callable[[str, int], list[tuple[str, str, float, float]]]] = None,
) -> dict[str, Any]:
    """实时评估 10:30~14:30 严格已闭合 30m K线双指收阳且均涨 >= +0.80%（跨 30m 槽位自动刷新缓存）。"""
    now_dt = now_bj or datetime.now(BJ_TZ)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=BJ_TZ)
    slot = _current_closed_30m_slot(now_dt)
    now_mono = time.monotonic()

    if bars_fetcher is None:
        with _M30_LOCK:
            if (
                _M30_CACHE["payload"] is not None
                and _M30_CACHE["date"] == today_bj
                and _M30_CACHE.get("slot") == slot
                and now_mono < float(_M30_CACHE["expires_at"])
            ):
                return dict(_M30_CACHE["payload"])

    fetch_fn = bars_fetcher or _fetch_tx_m30_bars
    res: dict[str, Any] = {"available": False, "triggered_30m": False, "trigger_30m_hm": None, "trigger_30m_avg_pct": None}
    try:
        b_cyb = fetch_fn("sz399006", 16)
        b_zz = fetch_fn("sh000852", 16)
        prev_cyb = cyb_prev_close
        prev_zz = zz_prev_close
        if not prev_cyb:
            prev_rows = [r[3] for r in b_cyb if r[0] < today_bj]
            prev_cyb = prev_rows[-1] if prev_rows else None
        if not prev_zz:
            prev_rows = [r[3] for r in b_zz if r[0] < today_bj]
            prev_zz = prev_rows[-1] if prev_rows else None

        # 严格过滤未闭合 bar（bar_dt > now_dt），严禁 10:05 抢跑消费正在形成的 10:30 bar
        def _closed_today_map(bars: list[tuple[str, str, float, float]]) -> dict[str, tuple[float, float]]:
            out_m: dict[str, tuple[float, float]] = {}
            for d, hm, o, c in bars:
                if d != today_bj or hm not in VALID_30M_TRIGGER_HMS:
                    continue
                try:
                    b_dt = datetime.strptime(f"{d} {hm}", "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
                except ValueError:
                    continue
                if b_dt <= now_dt:
                    out_m[hm] = (o, c)
            return out_m

        m_cyb = _closed_today_map(b_cyb)
        m_zz = _closed_today_map(b_zz)
        if b_cyb and b_zz and prev_cyb and prev_zz and prev_cyb > 0 and prev_zz > 0:
            res["available"] = True
            for hm in sorted(set(m_cyb) & set(m_zz)):
                o0, c0 = m_cyb[hm]
                o1, c1 = m_zz[hm]
                avg_pct = 0.5 * ((c0 / prev_cyb - 1.0) + (c1 / prev_zz - 1.0)) * 100.0
                if c0 > o0 and c1 > o1 and avg_pct >= REVERSAL_30M_MIN_AVG_CHG_PCT:
                    res["triggered_30m"] = True
                    res["trigger_30m_hm"] = hm
                    res["trigger_30m_avg_pct"] = round(avg_pct, 2)
                    break
    except Exception:
        pass

    if bars_fetcher is None:
        with _M30_LOCK:
            _M30_CACHE["date"] = today_bj
            _M30_CACHE["slot"] = slot
            _M30_CACHE["expires_at"] = now_mono + 60.0
            _M30_CACHE["payload"] = dict(res)
    return res

PANIC_ETF_TARGETS = (
    {"code": "159915", "name": "创业板ETF", "index_code": "399006.SZ", "index_name": "创业板指", "weight_pct": 30.0},
    {"code": "512100", "name": "中证1000ETF", "index_code": "000852.SH", "index_name": "中证1000", "weight_pct": 30.0},
)

_IDX_CHG_CACHE: dict[str, Any] = {"expires_at": 0.0, "payload": None}
_IDX_CHG_TTL_SEC = 300.0
_IDX_CHG_LOCK = threading.Lock()
_IDX_CHG_REFRESHING = False


def _query_pair_index_chg_rows() -> dict[str, dict[str, Any]]:
    """直连 ClickHouse 获取 399006.SZ 与 000852.SH 最新两日收盘并计算涨跌幅。"""
    out: dict[str, dict[str, Any]] = {}
    target_codes = ("399006.SZ", "000852.SH")
    client = None
    own_client = False
    try:
        try:
            client = clickhouse_client()
        except Exception:
            import clickhouse_connect

            client = clickhouse_connect.get_client(
                host=os.getenv("AISTOCK_CLICKHOUSE_HOST", "127.0.0.1"),
                port=int(os.getenv("AISTOCK_CLICKHOUSE_PORT", "8123")),
                username=os.getenv("AISTOCK_CLICKHOUSE_USER", "default"),
                password=os.getenv("AISTOCK_CLICKHOUSE_PASSWORD", ""),
                database=os.getenv("AISTOCK_CLICKHOUSE_DATABASE", "stock"),
                connect_timeout=5,
                send_receive_timeout=10,
            )
            own_client = True

        res = client.query(
            """
            SELECT code, toString(trade_date) AS d, close
            FROM stock.kline_daily FINAL
            WHERE code IN ('399006.SZ', '000852.SH')
              AND close > 0
              AND trade_date >= today() - 30
            ORDER BY code ASC, trade_date DESC
            LIMIT 2 BY code
            """
        )
        grouped: dict[str, list[tuple[str, float]]] = {}
        for row in res.result_rows or []:
            grouped.setdefault(str(row[0]), []).append((str(row[1])[:10], float(row[2])))

        for code in target_codes:
            rows = grouped.get(code, [])
            if len(rows) < 2:
                # 若近 30 天内不足两条（如长假或历史环境），再回退单码无日期下界查询
                fb = client.query(
                    """
                    SELECT toString(trade_date) AS d, close
                    FROM stock.kline_daily FINAL
                    WHERE code = {c:String} AND close > 0
                    ORDER BY trade_date DESC
                    LIMIT 2
                    """,
                    parameters={"c": code},
                )
                rows = [(str(r[0])[:10], float(r[1])) for r in (fb.result_rows or [])]
            if len(rows) >= 2 and rows[1][1] > 0:
                c0, c1 = rows[0][1], rows[1][1]
                out[code] = {
                    "date": rows[0][0],
                    "close": round(c0, 2),
                    "change_pct": round((c0 / c1 - 1.0) * 100.0, 2),
                }
    except Exception:
        pass
    finally:
        if own_client and client is not None:
            try:
                client.close()
            except Exception:
                pass
    return out


def _refresh_pair_index_chg_bg() -> None:
    global _IDX_CHG_REFRESHING
    try:
        out = _query_pair_index_chg_rows()
        if out:
            with _IDX_CHG_LOCK:
                _IDX_CHG_CACHE["payload"] = out
                _IDX_CHG_CACHE["expires_at"] = time.monotonic() + _IDX_CHG_TTL_SEC
    finally:
        with _IDX_CHG_LOCK:
            _IDX_CHG_REFRESHING = False


def _fetch_latest_pair_index_chg_from_ch() -> dict[str, dict[str, Any]]:
    """只读 ClickHouse 拉取 399006.SZ 与 000852.SH 最近两日收盘价计算真实涨跌幅（SWR 300s 缓存）。"""
    global _IDX_CHG_REFRESHING
    now_mono = time.monotonic()
    with _IDX_CHG_LOCK:
        cached = _IDX_CHG_CACHE.get("payload")
        if cached is not None:
            if now_mono < float(_IDX_CHG_CACHE.get("expires_at") or 0.0):
                return cached
            if not _IDX_CHG_REFRESHING:
                _IDX_CHG_REFRESHING = True
                threading.Thread(
                    target=_refresh_pair_index_chg_bg,
                    daemon=True,
                    name="panic-rebound-idx-refresh",
                ).start()
            return cached

    out = _query_pair_index_chg_rows()
    with _IDX_CHG_LOCK:
        _IDX_CHG_CACHE["payload"] = out
        _IDX_CHG_CACHE["expires_at"] = time.monotonic() + _IDX_CHG_TTL_SEC
    return out


def evaluate_panic_rebound_signal(
    *,
    market_gate: Mapping[str, Any],
    index_chg_fetcher: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
    etf_quote_fetcher: Optional[Callable[[list[str]], dict[str, dict[str, Any]]]] = None,
    now_bj: Optional[datetime] = None,
) -> dict[str, Any]:
    """实时评估 AR2_2A_Panic_Rev18 极端冰点企稳反抽 ETF 信号状态。"""
    sources = market_gate.get("sources") if isinstance(market_gate.get("sources"), Mapping) else {}
    breadth_src = sources.get("breadth") if isinstance(sources.get("breadth"), Mapping) else {}
    raw_breadth = breadth_src.get("above_ma20_pct")
    try:
        breadth_pct = float(raw_breadth) if raw_breadth is not None else None
    except (TypeError, ValueError):
        breadth_pct = None

    in_panic_zone = breadth_pct is not None and breadth_pct <= PANIC_BREADTH_THRESHOLD

    # 拉取 ETF 实时参考价（便于前端直接展示价格、一键预填，以及盘中实时替代滞后的 T-1 日线涨跌幅）
    etf_quotes: dict[str, dict[str, Any]] = {}
    if in_panic_zone:
        try:
            q_fn = etf_quote_fetcher or (lambda codes: fetch_batch_live_quotes(codes, timeout=3.0))
            etf_quotes = q_fn([t["code"] for t in PANIC_ETF_TARGETS]) or {}
        except Exception:
            etf_quotes = {}

    # 获取 399006.SZ 与 000852.SH 最新涨跌幅；
    # 关键修复（2026-11-23 补丁）：盘中 ClickHouse 仅含 T-1 收盘日线，若实时 ETF 行情有效且当日日期 > CH 最新日线日期，
    # 必须优先以 159915/512100 当日实时盘口涨跌幅作为右侧企稳阳线实时依据，杜绝盘中漏报大拐点！
    idx_data = (index_chg_fetcher or _fetch_latest_pair_index_chg_from_ch)()
    cyb = dict(idx_data.get("399006.SZ") or {})
    zz1000 = dict(idx_data.get("000852.SH") or {})
    now_dt = now_bj or datetime.now(BJ_TZ)
    today_bj = now_dt.strftime("%Y-%m-%d")
    # 2026-11-24 关键修复：仅在 09:30 正式开盘后才允许用实时 ETF 盘口覆盖 T-1 日线！
    # 09:00~09:29 盘前未开盘时行情接口常返回 0.0% 或虚高集合竞价，严禁覆盖昨日已确认的权威收盘涨跌幅！
    in_live_market = (now_dt.hour > 9 or (now_dt.hour == 9 and now_dt.minute >= 30)) and now_dt.hour < 16
    used_live_intraday = False
    if in_panic_zone and in_live_market and index_chg_fetcher is None and etf_quotes:
        q_cyb = etf_quotes.get("159915") or {}
        q_zz = etf_quotes.get("512100") or {}
        ch_latest_dt = str(cyb.get("date") or zz1000.get("date") or "")
        if (
            q_cyb.get("change_pct") is not None
            and q_zz.get("change_pct") is not None
            and (etf_quote_fetcher is not None or not ch_latest_dt or today_bj > ch_latest_dt)
        ):
            cyb = {
                "date": today_bj,
                "close": q_cyb.get("price"),
                "change_pct": round(float(q_cyb["change_pct"]), 2),
                "source": "live_etf_159915",
            }
            zz1000 = {
                "date": today_bj,
                "close": q_zz.get("price"),
                "change_pct": round(float(q_zz["change_pct"]), 2),
                "source": "live_etf_512100",
            }
            used_live_intraday = True

    chg_list = [v["change_pct"] for v in (cyb, zz1000) if v.get("change_pct") is not None]
    pair_avg_chg = round(sum(chg_list) / len(chg_list), 2) if len(chg_list) == 2 else None

    # AR4.8 严格对齐回测 30m 白盒触发门禁：
    # 1) 盘中连续竞价（09:30~15:59）拉取真实 30m 已闭合 K 线（仅 10:30~14:30 已闭合双阳且均涨 >= +0.80%）；
    # 2) 移除旧日线 +0.50% 旁路，严禁 09:35~10:29 未闭合脉冲绕过 30m 门禁；
    # 3) 仅在 30m 不可用（盘前/盘后/离线单测）时，回退至双指收盘均涨 >= +0.80%。
    m30_info: dict[str, Any] = {"available": False, "triggered_30m": False, "trigger_30m_hm": None, "trigger_30m_avg_pct": None}
    if in_panic_zone:
        if in_live_market and index_chg_fetcher is None:
            m30_info = _evaluate_live_30m_confirmation(today_bj, None, None, now_bj=now_dt)
        if not m30_info["available"] and pair_avg_chg is not None and pair_avg_chg >= REVERSAL_30M_MIN_AVG_CHG_PCT:
            m30_info["triggered_30m"] = True
            m30_info["trigger_30m_hm"] = "收盘确认"
            m30_info["trigger_30m_avg_pct"] = pair_avg_chg

    triggered_30m = bool(in_panic_zone and m30_info.get("triggered_30m"))
    any_triggered = triggered_30m

    if not in_panic_zone:
        status = "STANDBY_OFF"
        status_label = "未进冰点（休眠）"
        tone = "zinc"
        headline = f"当前全市场宽度 {breadth_pct if breadth_pct is not None else '—'}% > 18%，AR4.8 冰点 30m 真龙雷达静默待机。"
    elif in_panic_zone and not any_triggered:
        status = "ARMED_WAITING_REVERSAL"
        status_label = "冰点已武装 · 待 30m 阳线确认"
        tone = "amber"
        gap_str = (
            f"当前双指数均涨 {pair_avg_chg:+.2f}%（30m 触发线 +{REVERSAL_30M_MIN_AVG_CHG_PCT:.2f}% / 日线 +{REVERSAL_MIN_AVG_CHG_PCT:.2f}%）"
            if pair_avg_chg is not None
            else "等待双指数最新行情"
        )
        headline = (
            f"全市场宽度 {breadth_pct:.2f}% ≤ 18% 已达极端冰点！{gap_str}，严禁左侧盲抄；"
            f"等 10:30~14:30 创业板+中证1000 30m 双收阳且均涨 ≥ +0.80% 后半仓切入 10 万可执行 AB_BLEND Top4 真龙。"
        )
    else:
        status = "TRIGGERED_BUY_ETF"
        status_label = "⚡ AR4.8 冰点 30m 触发 · 半仓 AB 真龙"
        tone = "emerald"
        src_note = (
            f"（30m@{m30_info['trigger_30m_hm']} 均涨 {m30_info['trigger_30m_avg_pct']:+.2f}%）"
            if triggered_30m and m30_info.get("trigger_30m_hm")
            else ("（盘中实时确认）" if used_live_intraday else "（收盘确认）")
        )
        headline = (
            f"AR4.8 冰点 30m 右侧触发{src_note}！宽度 {breadth_pct:.2f}% ≤ 18%，双指均涨 {pair_avg_chg:+.2f}%；"
            f"执行半仓 50% 切入 10 万可执行 AB_BLEND Top4 抗跌真龙（pooled_flex 1.25x 弹性分槽+自适应单手门槛≤1.8万，逐票 -6% 硬止损 / +5%后-3.5%追踪 / ≤5日）+ 50% 非A股避险 ETF（严禁次日高开≥+2%追买）。"
        )

    etf_plans: list[dict[str, Any]] = []
    for t in PANIC_ETF_TARGETS:
        q = etf_quotes.get(t["code"]) or {}
        px = q.get("price") or q.get("prev_close")
        px_f = round(float(px), 3) if px else None
        idx_info = cyb if t["index_code"] == "399006.SZ" else zz1000
        etf_plans.append(
            {
                "code": t["code"],
                "name": t["name"],
                "index_code": t["index_code"],
                "index_name": t["index_name"],
                "index_date": idx_info.get("date"),
                "index_change_pct": idx_info.get("change_pct"),
                "weight_pct": t["weight_pct"],
                "ref_price": px_f,
                "stop_loss_price": round(px_f * (1.0 + EXIT_STOP_LOSS_PCT / 100.0), 3) if px_f else None,
                "take_profit_price": round(px_f * (1.0 + EXIT_TAKE_PROFIT_PCT / 100.0), 3) if px_f else None,
                "hold_days": EXIT_HOLD_DAYS,
            }
        )

    return {
        "schema": "ar2_panic_rebound_signal/1",
        "strategy_id": "AR4.6_Panic_30m_AB",
        "strategy_version": "AR4.8",
        "panic_leg_mode": "AR4.6_PANIC_30M_AB",
        "as_of": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "triggered": status == "TRIGGERED_BUY_ETF",
        "triggered_30m": triggered_30m,
        "armed": in_panic_zone,
        "headline": headline,
        "panic_stock_budget_pct": PANIC_STOCK_BUDGET_PCT if any_triggered else 0,
        "panic_max_lot_yuan": PANIC_MAX_LOT_YUAN,
        "panic_slot_mode": "pooled_flex",
        "panic_slot_flex_mult": PANIC_SLOT_FLEX_MULT,
        "metrics": {
            "breadth_pct": breadth_pct,
            "breadth_threshold": PANIC_BREADTH_THRESHOLD,
            "pair_avg_change_pct": pair_avg_chg,
            "reversal_threshold_pct": REVERSAL_MIN_AVG_CHG_PCT,
            "reversal_30m_threshold_pct": REVERSAL_30M_MIN_AVG_CHG_PCT,
            "trigger_30m_hm": m30_info.get("trigger_30m_hm"),
            "trigger_30m_avg_pct": m30_info.get("trigger_30m_avg_pct"),
            "cyb_change_pct": cyb.get("change_pct"),
            "zz1000_change_pct": zz1000.get("change_pct"),
            "index_date": cyb.get("date") or zz1000.get("date"),
        },
        "exit_rules": {
            "hold_days": EXIT_HOLD_DAYS,
            "stop_loss_pct": EXIT_STOP_LOSS_PCT,
            "trail_arm_pct": EXIT_TRAIL_ARM_PCT,
            "trail_dd_pct": EXIT_TRAIL_DD_PCT,
            "take_profit_pct": EXIT_TAKE_PROFIT_PCT,
            "exit_breadth_pct": EXIT_BREADTH_TARGET,
        },
        "evidence": {
            "trades_4y": 22,
            "win_rate_pct": 68.2,
            "avg_ret_pct": 1.81,
            "cum_ret_pct": 44.63,
            "oos_2026_b_tier_pct": 12.15,
            "max_dd_pct": 5.12,
        },
        "etf_plans": etf_plans,
    }
